from __future__ import annotations

import math
import multiprocessing
from pathlib import Path
import shutil
import pytest

from prkit.authority import (
    ActionRequest,
    AuthorityError,
    BudgetExceededError,
    NANO,
    PolicyDeniedError,
    PolicyEngine,
    RecordingAdapter,
    RollbackDetectedError,
    UnauthorizedError,
    ValidationError,
)

OWNER = "owner-secret-token"


def _mk_engine(tmp_path: Path) -> PolicyEngine:
    tree = tmp_path / "repo"
    tree.mkdir(exist_ok=True)
    return PolicyEngine(tmp_path / "state" / "policy.db", owner_secret=OWNER, working_tree=tree)


def _race_worker(db_path: str, req_id: str, approval_id: str, barrier, out_q) -> None:
    eng = PolicyEngine(db_path)
    req = ActionRequest(
        role="dev", action="call_api", project="p1", destination="api.example",
        cost_nanodollars=500_000_000, external=True, adapter_kind="real",
    )
    barrier.wait(timeout=10)
    try:
        res = eng.reserve(req, request_id=req_id, approval_id=approval_id, now=100.0)
        out_q.put(("ok", res.operation_id))
    except BudgetExceededError:
        out_q.put(("denied", None))


def test_p05_scoped_authority_isolation_and_lifecycle(tmp_path: Path) -> None:
    tree = tmp_path / "repo"
    tree.mkdir()
    with pytest.raises(AuthorityError):
        PolicyEngine(tree / "policy.db", owner_secret=OWNER, working_tree=tree)
    eng = _mk_engine(tmp_path)
    with pytest.raises(UnauthorizedError):
        eng.create_grant("bad-token", role="dev", actions=["read"], project="p1", expires_at=200.0)
    gid = eng.create_grant(
        OWNER, role="dev", actions=["lookup", "write"], project="p1",
        files=["src/"], destinations=["docs.example"], resource_limits={"bytes": 100},
        starts_at=10.0, expires_at=100.0, allow_external=False, allow_mutation=False, allow_spend=False,
    )
    free_ext = ActionRequest(role="dev", action="lookup", project="p1", destination="docs.example", external=True)
    with pytest.raises(PolicyDeniedError):
        eng.reserve(free_ext, now=50.0)
    eng.create_grant(
        OWNER, role="dev", actions=["lookup"], project="p1", destinations=["docs.example"],
        starts_at=10.0, expires_at=100.0, allow_external=True,
    )
    rec = RecordingAdapter()
    res = eng.reserve(free_ext, now=50.0)
    rec.record(res, free_ext)
    assert len(rec.recorded) == 1
    with pytest.raises(PolicyDeniedError):
        eng.reserve(ActionRequest(role="dev", action="write", project="p1", files=("src/a.py",), mutation=True), now=50.0)

    mut_req = ActionRequest(role="dev", action="write", project="p1", files=("src/a.py",), mutation=True)
    eng.create_grant(OWNER, role="dev", actions=["write"], project="p1", files=["src/"], starts_at=10.0, expires_at=100.0, allow_mutation=True)
    pv = eng.submit_request(mut_req, now=20.0)
    apr = eng.approve_request(OWNER, pv.request_id, now=21.0)
    changed = ActionRequest(role="dev", action="write", project="p1", files=("src/b.py",), mutation=True)
    with pytest.raises(PolicyDeniedError, match="payload_mismatch"):
        eng.reserve(changed, request_id=pv.request_id, approval_id=apr, now=22.0)
    ok_res = eng.reserve(mut_req, request_id=pv.request_id, approval_id=apr, now=22.0)
    with pytest.raises(PolicyDeniedError, match="approval_already_used"):
        eng.reserve(mut_req, request_id=pv.request_id, approval_id=apr, now=23.0)
    eng.mark_dispatched(ok_res.operation_id, now=24.0)
    cancelled = eng.cancel_reservation(ok_res.operation_id, in_flight_effects={"partial_write": "src/a.py"}, now=25.0)
    assert cancelled["status"] == "cancelled" and cancelled["in_flight_effects"] == {"partial_write": "src/a.py"}

    pv2 = eng.submit_request(mut_req, now=26.0)
    apr2 = eng.approve_request(OWNER, pv2.request_id, now=27.0)
    with pytest.raises(PolicyDeniedError, match="no_matching_grant"):
        eng.reserve(mut_req, request_id=pv2.request_id, approval_id=apr2, now=150.0)
    eng.revoke_grant(OWNER, gid, now=28.0)
    gid2 = eng.create_grant(OWNER, role="dev", actions=["deploy"], project="p1", starts_at=10.0, expires_at=200.0, allow_mutation=True)
    dep = ActionRequest(role="dev", action="deploy", project="p1", mutation=True)
    pv3 = eng.submit_request(dep, now=30.0)
    apr3 = eng.approve_request(OWNER, pv3.request_id, now=31.0)
    eng.revoke_grant(OWNER, gid2, now=32.0)
    with pytest.raises(PolicyDeniedError, match="no_matching_grant"):
        eng.reserve(dep, request_id=pv3.request_id, approval_id=apr3, now=33.0)
    eng.set_emergency_stop(OWNER, True)
    with pytest.raises(PolicyDeniedError, match="emergency_stop_active"):
        eng.reserve(free_ext, now=50.0)


def test_p06_atomic_money_limits_recovery_and_rollback(tmp_path: Path) -> None:
    eng = _mk_engine(tmp_path)
    for bad in (None, -1, 1.5, math.inf, math.nan, True, "unlimited"):
        with pytest.raises(ValidationError):
            eng.set_lifetime_cap(OWNER, bad)  # type: ignore[arg-type]
    eng.create_grant(
        OWNER, role="dev", actions=["local", "call_api"], project="p1",
        destinations=["api.example"], starts_at=0.0, expires_at=1000.0, allow_external=True, allow_spend=True,
    )
    eng.set_lifetime_cap(OWNER, 0)
    local_res = eng.reserve(ActionRequest(role="dev", action="local", project="p1", cost_nanodollars=0), now=10.0)
    assert local_res.reserved_nanodollars == 0

    eng.set_lifetime_cap(OWNER, 5 * NANO)
    penny = ActionRequest(role="dev", action="call_api", project="p1", destination="api.example", cost_nanodollars=10_000_000, external=True)
    with pytest.raises(PolicyDeniedError):
        eng.reserve(penny, now=11.0)

    # Crash before/after dispatch, replay receipts, cap lowering, and backup rollback
    eng.set_lifetime_cap(OWNER, 1 * NANO)
    paid = ActionRequest(role="dev", action="call_api", project="p1", destination="api.example", cost_nanodollars=400_000_000, external=True)
    pv1 = eng.submit_request(paid, now=12.0)
    a1 = eng.approve_request(OWNER, pv1.request_id, now=12.0)
    r1 = eng.reserve(paid, request_id=pv1.request_id, approval_id=a1, now=12.0)
    eng.recover_operation(r1.operation_id, confirmed_unused=True, now=13.0)
    assert eng.inspect_budget()["remaining_nanodollars"] == 1 * NANO

    backup = tmp_path / "policy.db.bak"
    shutil.copyfile(eng.db_path, backup)
    pv2 = eng.submit_request(paid, now=14.0)
    a2 = eng.approve_request(OWNER, pv2.request_id, now=14.0)
    r2 = eng.reserve(paid, request_id=pv2.request_id, approval_id=a2, now=14.0)
    eng.mark_dispatched(r2.operation_id, now=15.0)
    eng.mark_unknown(r2.operation_id, reason="worker_crash", now=16.0)
    assert eng.inspect_budget()["remaining_nanodollars"] == 600_000_000
    eng.record_receipt(r2.operation_id, "rcpt-1", 300_000_000, kind="settlement", now=17.0)
    eng.record_receipt(r2.operation_id, "rcpt-1", 300_000_000, kind="settlement", now=18.0)
    assert eng.inspect_budget()["total_liability_nanodollars"] == 300_000_000
    eng.record_receipt(r2.operation_id, "ref-1", 100_000_000, kind="refund", now=19.0)
    eng.record_receipt(r2.operation_id, "ref-1", 100_000_000, kind="refund", now=20.0)
    assert eng.inspect_budget()["total_liability_nanodollars"] == 200_000_000
    eng.set_lifetime_cap(OWNER, 100_000_000)
    assert eng.inspect_budget()["remaining_nanodollars"] == 0

    shutil.copyfile(backup, eng.db_path)
    with pytest.raises(RollbackDetectedError):
        eng.inspect_budget()


def test_p06_multiprocess_race_against_remaining_cap(tmp_path: Path) -> None:
    eng = _mk_engine(tmp_path)
    eng.create_grant(
        OWNER, role="dev", actions=["call_api"], project="p1",
        destinations=["api.example"], starts_at=0.0, expires_at=1000.0, allow_external=True, allow_spend=True,
    )
    eng.set_lifetime_cap(OWNER, 800_000_000)
    req = ActionRequest(
        role="dev", action="call_api", project="p1", destination="api.example",
        cost_nanodollars=500_000_000, external=True, adapter_kind="real",
    )
    p1, p2 = eng.submit_request(req, now=50.0), eng.submit_request(req, now=50.0)
    a1, a2 = eng.approve_request(OWNER, p1.request_id, now=51.0), eng.approve_request(OWNER, p2.request_id, now=51.0)
    ctx = multiprocessing.get_context("spawn")
    barrier, q = ctx.Barrier(2), ctx.Queue()
    procs = [
        ctx.Process(target=_race_worker, args=(str(eng.db_path), p1.request_id, a1, barrier, q)),
        ctx.Process(target=_race_worker, args=(str(eng.db_path), p2.request_id, a2, barrier, q)),
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=15)
        assert p.exitcode == 0
    results = [q.get(timeout=5), q.get(timeout=5)]
    assert sum(1 for k, _ in results if k == "ok") == 1
    assert sum(1 for k, _ in results if k == "denied") == 1
    assert eng.inspect_budget()["remaining_nanodollars"] == 300_000_000


def test_p07_bounded_auto_approval_rules(tmp_path: Path) -> None:
    eng = _mk_engine(tmp_path)
    eng.create_grant(
        OWNER, role="dev", actions=["call_api"], project="p1",
        destinations=["api.example"], starts_at=0.0, expires_at=10_000_000.0, allow_external=True, allow_spend=True,
    )
    eng.set_lifetime_cap(OWNER, 20 * NANO)
    eng.set_payer_limits(OWNER, "payer-1", lifetime_amount=5 * NANO, lifetime_count=10, rolling_window_s=86400.0, rolling_amount=4 * NANO, rolling_count=8)
    rid = eng.create_spend_rule(
        OWNER, role="dev", actions=["call_api"], project="p1", destinations=["api.example"], payer_id="payer-1",
        starts_at=0.0, expires_at=10_000_000.0, max_single_nanodollars=1 * NANO,
        lifetime_amount=5 * NANO, lifetime_count=10, rolling_window_s=86400.0,
        rolling_amount=4 * NANO, rolling_count=8, near_ratio_bps=8500, max_near_count=2, max_fan_out=2,
    )
    mk = lambda **kw: ActionRequest(
        role="dev", action="call_api", project="p1", destination="api.example",
        external=True, payer_id="payer-1", **kw,
    )
    # Two planned $0.60 charges under a $1 rule pause before either call
    plan = [mk(cost_nanodollars=600_000_000, obligation_id="ob-plan"), mk(cost_nanodollars=600_000_000, obligation_id="ob-plan")]
    pvs = eng.preview_plan(plan, now=100.0)
    assert all(p.requires_approval and p.reason == "group_threshold_exceeded" for p in pvs)
    with pytest.raises(PolicyDeniedError, match="group_threshold_exceeded"):
        eng.reserve(mk(cost_nanodollars=600_000_000, obligation_id="ob-plan", planned_group_nanodollars=1_200_000_000), now=100.0)

    # Genuine $0.99 qualifies; exact $1.00 fails strict threshold; unclear grouping requires a person
    r99 = eng.reserve(mk(cost_nanodollars=990_000_000, obligation_id="ob-99"), now=100.0)
    assert r99.approval_mode == "auto_rule" and r99.rule_id == rid
    with pytest.raises(PolicyDeniedError, match="threshold_exceeded"):
        eng.reserve(mk(cost_nanodollars=1 * NANO, obligation_id="ob-100"), now=101.0)
    with pytest.raises(PolicyDeniedError, match="unclear_grouping"):
        eng.reserve(mk(cost_nanodollars=500_000_000, obligation_id=None), now=102.0)
    with pytest.raises(PolicyDeniedError, match="unclear_grouping"):
        eng.reserve(mk(cost_nanodollars=500_000_000, obligation_id="ob-u", grouping_unclear=True), now=102.0)

    # Reclassify retry under new agent, provider, task, and day: original commitment persists
    first = eng.reserve(mk(cost_nanodollars=600_000_000, obligation_id="ob-retry", agent_id="a1", provider="pA", task_id="t1"), now=200.0)
    reclassified = mk(
        cost_nanodollars=600_000_000, obligation_id="ob-disguised", retry_of=first.operation_id,
        agent_id="a2", provider="pB", task_id="t2",
    )
    with pytest.raises(PolicyDeniedError, match="group_threshold_exceeded"):
        eng.reserve(reclassified, now=200.0 + 3 * 86400.0)
    ob = eng.inspect_obligation("ob-retry")
    assert ob["member_count"] == 1 and ob["total_liability_nanodollars"] == 600_000_000

    # Near-threshold smurfing and fan-out checks
    eng.reserve(mk(cost_nanodollars=900_000_000, obligation_id="ob-near2"), now=300.0)
    with pytest.raises(PolicyDeniedError, match="near_threshold_limit"):
        eng.reserve(mk(cost_nanodollars=900_000_000, obligation_id="ob-near3"), now=301.0)
    eng.reserve(mk(cost_nanodollars=100_000_000, obligation_id="ob-fan"), now=400.0)
    eng.reserve(mk(cost_nanodollars=100_000_000, obligation_id="ob-fan"), now=401.0)
    with pytest.raises(PolicyDeniedError, match="fan_out_exceeded"):
        eng.reserve(mk(cost_nanodollars=100_000_000, obligation_id="ob-fan"), now=402.0)
    assert eng.inspect_rule(rid, now=402.0)["remaining_lifetime_nanodollars"] == 5 * NANO - 2_690_000_000


def test_revoked_queued_dispatch(tmp_path):
    engine = _mk_engine(tmp_path)
    grant = engine.create_grant(OWNER,role="dev",actions=["read"],project="demo",starts_at=0,expires_at=100)
    reservation = engine.reserve(ActionRequest("dev","read","demo"),now=1)
    engine.revoke_grant(OWNER,grant,now=2)
    with pytest.raises(PolicyDeniedError,match="grant_inactive"):
        engine.mark_dispatched(reservation.operation_id,now=3)
