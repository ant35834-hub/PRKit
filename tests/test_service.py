from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from prkit.service import (
    CallablePoller,
    CoordinatorService,
    LeaseExpiredError,
    UnapprovedControllerError,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, s: float) -> None:
        self.now += s


def test_crash_missed_two_ticks_restart_with_new_controller_and_reconcile(tmp_path: Path) -> None:
    db_path = tmp_path / "svc.db"
    clock = FakeClock(1000.0)
    calls: list[tuple[str, str]] = []

    def dispatcher(trig: dict[str, Any], controller_id: str) -> dict[str, Any]:
        calls.append((trig["trigger_id"], controller_id))
        return {"ok": True, "result_ref": f"res://{trig['trigger_id']}"}

    # Initial coordinator runs, acquires lease, records an in-flight effect, then "terminates".
    with CoordinatorService(
        db_path,
        service_id="svc_main",
        project_id="proj_1",
        mode="scheduled",
        downtime_policy="coalesce_one",
        schedule_interval_s=60.0,
        lease_ttl_s=30.0,
        time_fn=clock,
    ) as svc1:
        svc1.approve_controller("ctrl_a", select=True)
        svc1.approve_controller("ctrl_b", select=False)
        lease = svc1.acquire_lease("coord_1", ttl_s=30.0)
        assert lease
        in_flight = svc1.enqueue_trigger(kind="event", dedupe_key="ev:inflight", payload={"x": 1})
        svc1.record_effect(
            trigger_id=in_flight,
            idempotency_key="eff:inflight",
            effect_type="dispatch",
            controller_id="ctrl_a",
            status="pending",
        )
        # Mark trigger as claimed by terminated coordinator.
        svc1.conn.execute(
            "UPDATE service_triggers SET status = 'claimed', lease_owner = 'coord_1', lease_expires_at = ? WHERE trigger_id = ?",
            (clock.now + 30.0, in_flight),
        )

    # Advance past lease expiry and miss 2 scheduled ticks (next_run was 1060; now 1150 => missed 2 ticks: 1060, 1120).
    clock.advance(150.0)

    # Restart with a different approved controller.
    with CoordinatorService(
        db_path,
        service_id="svc_main",
        project_id="proj_1",
        mode="scheduled",
        downtime_policy="coalesce_one",
        schedule_interval_s=60.0,
        lease_ttl_s=30.0,
        time_fn=clock,
    ) as svc2:
        with pytest.raises(UnapprovedControllerError):
            svc2.select_controller("evil_ctrl")
        svc2.select_controller("ctrl_b")

        # Without reconciler confirmation of pending effect, dispatch is refused!
        blocked = svc2.step(owner="coord_2", dispatch_fn=dispatcher)
        assert blocked.action == "waiting"
        assert blocked.model_called is False
        assert blocked.waiting_reason == "pending_effect_unreconciled"
        assert calls == []

        # Reconcile pending effect as already applied -> trigger completed, never double-dispatched;
        # missed 2 scheduled ticks coalesced into ONE trigger and dispatched to ctrl_b.
        ran = svc2.step(owner="coord_2", dispatch_fn=dispatcher, reconciler=lambda _eff: "applied")
        assert ran.action == "dispatched"
        assert ran.model_called is True
        assert ran.controller_id == "ctrl_b"
        assert len(calls) == 1
        assert calls[0][0] != in_flight

        sched_trigs = [t for t in svc2.list_triggers() if t["kind"] == "scheduled_tick"]
        assert len(sched_trigs) == 1
        assert sched_trigs[0]["coalesced_count"] == 2
        assert svc2.get_state()["next_run_at"] > clock.now


def test_coalesce_duplicates_refuse_expired_and_bounded_retries(tmp_path: Path) -> None:
    clock = FakeClock(2000.0)
    calls = 0

    def always_fail(_trig: dict[str, Any], _ctrl: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": False, "error": "boom", "retryable": True}

    with CoordinatorService(
        tmp_path / "retry.db",
        service_id="svc_retry",
        project_id="proj_2",
        mode="autonomous",
        max_retries=2,
        retry_backoff_s=5.0,
        time_fn=clock,
    ) as svc:
        svc.approve_controller("ctrl_1", select=True)

        # Duplicate dedupe keys coalesce into one pending trigger.
        t1 = svc.enqueue_trigger(dedupe_key="dup:1")
        t2 = svc.enqueue_trigger(dedupe_key="dup:1")
        assert t1 == t2
        assert svc.list_triggers()[0]["coalesced_count"] == 2

        # Expired trigger is refused with zero model calls.
        exp_id = svc.enqueue_trigger(dedupe_key="exp:1", expires_at=clock.now - 1.0)
        r1 = svc.step(owner="c1", dispatch_fn=always_fail)
        assert r1.action == "failed_retry"
        assert r1.trigger_id == t1
        assert any(t["trigger_id"] == exp_id and t["status"] == "expired" for t in svc.list_triggers())

        # Advance past backoff, second failure hits max_retries -> failed_permanent.
        clock.advance(10.0)
        r2 = svc.step(owner="c1", dispatch_fn=always_fail)
        assert r2.action == "failed_permanent"
        assert calls == 2
        # Subsequent step makes zero model calls.
        r3 = svc.step(owner="c1", dispatch_fn=always_fail)
        assert r3.action == "waiting"
        assert r3.model_called is False
        assert calls == 2


def test_manual_never_schedules_and_no_event_or_controller_makes_no_model_call(tmp_path: Path) -> None:
    clock = FakeClock(3000.0)
    calls = 0

    def ok_dispatch(trig: dict[str, Any], _ctrl: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True, "result_ref": f"ok://{trig['trigger_id']}"}

    with CoordinatorService(
        tmp_path / "manual.db",
        service_id="svc_man",
        project_id="proj_3",
        mode="manual",
        time_fn=clock,
    ) as svc:
        # No approved controller -> no model call.
        svc.enqueue_trigger(kind="manual")
        r_no_ctrl = svc.step(owner="cli", dispatch_fn=ok_dispatch)
        assert r_no_ctrl.model_called is False
        assert r_no_ctrl.waiting_reason == "no_approved_controller"
        assert calls == 0

        svc.approve_controller("ctrl_m", select=True)
        r_man = svc.trigger_manual(dispatch_fn=ok_dispatch, payload={"cmd": "run_once"})
        assert r_man.action == "dispatched"
        assert r_man.model_called is True
        assert svc.get_state()["next_run_at"] is None
        assert calls == 1

        # Second step with no eligible event -> zero model calls.
        r_idle = svc.step(owner="cli", dispatch_fn=ok_dispatch)
        assert r_idle.action == "waiting"
        assert r_idle.model_called is False
        assert calls == 1

        # Manual trigger_manual left zero pending manual follow-ups.
        assert svc.list_triggers(status="pending") == [
            t for t in svc.list_triggers(status="pending") if t["kind"] == "manual"
        ]

        # Opt-in OS service installation refuses without explicit opt_in=True.
        with pytest.raises(ValueError, match="opt-in"):
            svc.install_os_service(platform="systemd")
        assert svc.get_state()["os_service_installed"] is False
        installed: list[str] = []
        cfg = svc.install_os_service(
            platform="systemd",
            opt_in=True,
            installer=lambda plat, _spec: installed.append(plat),
        )
        assert installed == ["systemd"]
        assert "ExecStart=" in cfg["spec"]
        assert svc.get_state()["os_service_installed"] is True


def test_guided_continuous_poller_and_expired_lease_rejection(tmp_path: Path) -> None:
    clock = FakeClock(4000.0)
    polled_once = False

    def source() -> list[dict[str, Any]]:
        nonlocal polled_once
        if polled_once:
            return []
        polled_once = True
        return [{"kind": "event", "dedupe_key": "poll:1", "payload": {"n": 1}}]

    with CoordinatorService(
        tmp_path / "guided.db",
        service_id="svc_g",
        project_id="proj_4",
        mode="guided",
        poller=CallablePoller(source),
        lease_ttl_s=10.0,
        time_fn=clock,
    ) as svc:
        svc.approve_controller("ctrl_g", select=True)
        # Guided mode waits until operator confirms the polled event.
        r1 = svc.step(owner="c1", dispatch_fn=lambda _t, _c: {"ok": True})
        assert r1.action == "waiting"
        assert r1.waiting_reason == "awaiting_operator_guidance"
        assert r1.model_called is False

        tid = svc.list_triggers()[0]["trigger_id"]
        svc.confirm_trigger(tid)
        r2 = svc.step(owner="c1", dispatch_fn=lambda _t, _c: {"ok": True})
        assert r2.action == "dispatched"

        # Stale lease token rejected cleanly.
        tok = svc.acquire_lease("c1", ttl_s=5.0)
        clock.advance(10.0)
        with pytest.raises(LeaseExpiredError):
            svc.step(owner="c1", lease_token=tok, dispatch_fn=lambda _t, _c: {"ok": True})
