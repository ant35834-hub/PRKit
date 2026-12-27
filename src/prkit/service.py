from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from prkit.scheduler import canonical_json, immediate_tx, open_db

VALID_MODES = frozenset({"manual", "guided", "autonomous", "scheduled", "continuous"})
VALID_DOWNTIME_POLICIES = frozenset({"skip_missed", "coalesce_one", "wait_for_operator"})


class ServiceError(Exception):
    """Base exception for unattended service persistence errors."""


class LeaseExpiredError(ServiceError):
    """Raised when a coordinator attempts work with an expired or replaced lease."""


class UnapprovedControllerError(ServiceError):
    """Raised when attempting to select a controller not approved by the operator."""


class PollerProtocol(Protocol):
    """Minimal duck-typed protocol compatible with prkit.poller integrations."""

    def poll(self) -> list[dict[str, Any]]: ...


class CallablePoller:
    """Fallback poller wrapper used when no external prkit.poller instance is supplied."""

    def __init__(self, source: Callable[[], list[dict[str, Any]]] | None = None) -> None:
        self._source = source

    def poll(self) -> list[dict[str, Any]]:
        if self._source is None:
            return []
        return list(self._source())


def load_optional_prkit_poller() -> Any | None:
    """Best-effort optional import of prkit.poller without hard-coupling."""
    try:
        from prkit import poller as poller_mod  # type: ignore[import-not-found]

        return poller_mod
    except Exception:
        return None


@dataclass(frozen=True)
class StepResult:
    action: str  # "dispatched", "waiting", "reconciled", "expired", "failed_retry", "failed_permanent"
    model_called: bool
    trigger_id: str | None = None
    controller_id: str | None = None
    waiting_reason: str | None = None
    detail: str | None = None


def ensure_service_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS service_state (
            service_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            mode TEXT NOT NULL CHECK (mode IN ('manual', 'guided', 'autonomous', 'scheduled', 'continuous')),
            downtime_policy TEXT NOT NULL CHECK (downtime_policy IN ('skip_missed', 'coalesce_one', 'wait_for_operator')),
            schedule_interval_s REAL,
            next_run_at REAL,
            last_run_at REAL,
            lease_owner TEXT,
            lease_token TEXT,
            lease_expires_at REAL,
            approved_controller_id TEXT,
            approved_generation INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 3,
            retry_backoff_s REAL NOT NULL DEFAULT 5.0,
            waiting_reason TEXT,
            status TEXT NOT NULL DEFAULT 'idle',
            os_service_installed INTEGER NOT NULL DEFAULT 0,
            os_service_config_json TEXT,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS service_approved_controllers (
            service_id TEXT NOT NULL,
            controller_id TEXT NOT NULL,
            approved_by TEXT NOT NULL,
            approved_at REAL NOT NULL,
            PRIMARY KEY (service_id, controller_id)
        );

        CREATE TABLE IF NOT EXISTS service_triggers (
            trigger_id TEXT PRIMARY KEY,
            service_id TEXT NOT NULL,
            dedupe_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            eligible INTEGER NOT NULL DEFAULT 1,
            operator_confirmed INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL CHECK (
                status IN ('pending', 'claimed', 'completed', 'expired', 'failed_permanent', 'waiting_reconcile')
            ),
            coalesced_count INTEGER NOT NULL DEFAULT 1,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 3,
            available_at REAL NOT NULL,
            expires_at REAL,
            lease_owner TEXT,
            lease_token TEXT,
            lease_expires_at REAL,
            last_error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS service_effects (
            effect_id TEXT PRIMARY KEY,
            service_id TEXT NOT NULL,
            trigger_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            effect_type TEXT NOT NULL,
            controller_id TEXT,
            status TEXT NOT NULL CHECK (
                status IN ('pending', 'applied', 'failed', 'reconciled_noop', 'reconciled_applied')
            ),
            result_ref TEXT,
            detail_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS service_run_log (
            run_id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id TEXT NOT NULL,
            trigger_id TEXT,
            controller_id TEXT,
            outcome TEXT NOT NULL,
            waiting_reason TEXT,
            model_called INTEGER NOT NULL DEFAULT 0,
            detail_json TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        """
    )


DispatchFn = Callable[[dict[str, Any], str], dict[str, Any]]
ReconcileFn = Callable[[dict[str, Any]], str]  # returns "applied", "not_applied", or "unknown"


class CoordinatorService:
    """Persistent wrapper around a coordinator supporting unattended execution modes."""

    def __init__(
        self,
        db: str | Path | sqlite3.Connection,
        *,
        service_id: str,
        project_id: str,
        mode: str = "manual",
        downtime_policy: str = "coalesce_one",
        schedule_interval_s: float | None = None,
        max_retries: int = 3,
        retry_backoff_s: float = 5.0,
        lease_ttl_s: float = 60.0,
        poller: PollerProtocol | None = None,
        time_fn: Any | None = None,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}")
        if downtime_policy not in VALID_DOWNTIME_POLICIES:
            raise ValueError(f"Invalid downtime_policy {downtime_policy!r}")
        if max_retries < 1:
            raise ValueError("max_retries must be >= 1")
        if mode == "scheduled" and (schedule_interval_s is None or schedule_interval_s <= 0):
            raise ValueError("scheduled mode requires positive schedule_interval_s")

        self.service_id = service_id
        self.project_id = project_id
        self._lease_ttl_s = lease_ttl_s
        self._poller = poller or CallablePoller()
        self._time_fn = time_fn or time.time
        self.conn, self._owns_conn = open_db(db)
        ensure_service_schema(self.conn)
        now = self._now()
        with immediate_tx(self.conn):
            row = self.conn.execute("SELECT service_id FROM service_state WHERE service_id = ?", (service_id,)).fetchone()
            if row is None:
                initial_next = (now + schedule_interval_s) if (mode == "scheduled" and schedule_interval_s) else None
                self.conn.execute(
                    """
                    INSERT INTO service_state (
                        service_id, project_id, mode, downtime_policy, schedule_interval_s,
                        next_run_at, max_retries, retry_backoff_s, waiting_reason, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'no_approved_controller', 'waiting', ?)
                    """,
                    (
                        service_id,
                        project_id,
                        mode,
                        downtime_policy,
                        schedule_interval_s,
                        initial_next,
                        max_retries,
                        retry_backoff_s,
                        now,
                    ),
                )

    def close(self) -> None:
        if self._owns_conn:
            self.conn.close()

    def __enter__(self) -> CoordinatorService:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _now(self) -> float:
        return float(self._time_fn())

    def get_state(self) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM service_state WHERE service_id = ?", (self.service_id,)).fetchone()
        assert row is not None
        data = dict(row)
        data["os_service_installed"] = bool(data["os_service_installed"])
        data["os_service_config"] = json.loads(data.pop("os_service_config_json")) if data["os_service_config_json"] else None
        return data

    def set_mode(
        self,
        mode: str,
        *,
        schedule_interval_s: float | None = None,
        downtime_policy: str | None = None,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"Invalid mode {mode!r}")
        if downtime_policy is not None and downtime_policy not in VALID_DOWNTIME_POLICIES:
            raise ValueError(f"Invalid downtime_policy {downtime_policy!r}")
        now = self._now()
        with immediate_tx(self.conn):
            cur = self.conn.execute("SELECT * FROM service_state WHERE service_id = ?", (self.service_id,)).fetchone()
            assert cur is not None
            interval = schedule_interval_s if schedule_interval_s is not None else cur["schedule_interval_s"]
            next_run = None if mode == "manual" else (cur["next_run_at"] if mode == "scheduled" else None)
            if mode == "scheduled":
                if interval is None or float(interval) <= 0:
                    raise ValueError("scheduled mode requires positive schedule_interval_s")
                if next_run is None:
                    next_run = now + float(interval)
            policy = downtime_policy or cur["downtime_policy"]
            self.conn.execute(
                """
                UPDATE service_state
                SET mode = ?, downtime_policy = ?, schedule_interval_s = ?, next_run_at = ?, updated_at = ?
                WHERE service_id = ?
                """,
                (mode, policy, interval, next_run, now, self.service_id),
            )

    def approve_controller(self, controller_id: str, *, approved_by: str = "operator", select: bool = False) -> None:
        now = self._now()
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO service_approved_controllers (service_id, controller_id, approved_by, approved_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(service_id, controller_id) DO UPDATE SET approved_by = excluded.approved_by, approved_at = excluded.approved_at
                """,
                (self.service_id, controller_id, approved_by, now),
            )
            if select:
                self.conn.execute(
                    """
                    UPDATE service_state
                    SET approved_controller_id = ?, approved_generation = approved_generation + 1, updated_at = ?
                    WHERE service_id = ?
                    """,
                    (controller_id, now, self.service_id),
                )

    def select_controller(self, controller_id: str) -> int:
        now = self._now()
        with immediate_tx(self.conn):
            app = self.conn.execute(
                "SELECT 1 FROM service_approved_controllers WHERE service_id = ? AND controller_id = ?",
                (self.service_id, controller_id),
            ).fetchone()
            if app is None:
                raise UnapprovedControllerError(
                    f"Controller {controller_id!r} is not operator-approved for service {self.service_id!r}"
                )
            self.conn.execute(
                """
                UPDATE service_state
                SET approved_controller_id = ?, approved_generation = approved_generation + 1, updated_at = ?
                WHERE service_id = ?
                """,
                (controller_id, now, self.service_id),
            )
            row = self.conn.execute(
                "SELECT approved_generation FROM service_state WHERE service_id = ?",
                (self.service_id,),
            ).fetchone()
            return int(row["approved_generation"])

    def acquire_lease(self, owner: str, *, ttl_s: float | None = None) -> str:
        now = self._now()
        ttl = ttl_s if ttl_s is not None else self._lease_ttl_s
        token = f"lease_{uuid.uuid4().hex[:12]}"
        with immediate_tx(self.conn):
            row = self.conn.execute("SELECT * FROM service_state WHERE service_id = ?", (self.service_id,)).fetchone()
            assert row is not None
            exp = row["lease_expires_at"]
            if row["lease_owner"] is not None and row["lease_owner"] != owner and exp is not None and now < float(exp):
                raise ServiceError(f"Service lease currently held by {row['lease_owner']!r}")
            self.conn.execute(
                """
                UPDATE service_state
                SET lease_owner = ?, lease_token = ?, lease_expires_at = ?, updated_at = ?
                WHERE service_id = ?
                """,
                (owner, token, now + ttl, now, self.service_id),
            )
        return token

    def release_lease(self, lease_token: str) -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                UPDATE service_state
                SET lease_owner = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ?
                WHERE service_id = ? AND lease_token = ?
                """,
                (self._now(), self.service_id, lease_token),
            )

    def enqueue_trigger(
        self,
        *,
        kind: str = "event",
        dedupe_key: str | None = None,
        payload: dict[str, Any] | None = None,
        eligible: bool = True,
        operator_confirmed: bool = False,
        expires_at: float | None = None,
        available_at: float | None = None,
        max_retries: int | None = None,
    ) -> str:
        now = self._now()
        dkey = dedupe_key or f"{kind}:{uuid.uuid4().hex[:12]}"
        avail = now if available_at is None else float(available_at)
        with immediate_tx(self.conn):
            existing = self.conn.execute(
                """
                SELECT trigger_id, coalesced_count FROM service_triggers
                WHERE service_id = ? AND dedupe_key = ? AND status = 'pending'
                """,
                (self.service_id, dkey),
            ).fetchone()
            if existing is not None:
                self.conn.execute(
                    """
                    UPDATE service_triggers
                    SET coalesced_count = coalesced_count + 1, updated_at = ?
                    WHERE trigger_id = ?
                    """,
                    (now, existing["trigger_id"]),
                )
                return str(existing["trigger_id"])

            st = self.conn.execute(
                "SELECT max_retries FROM service_state WHERE service_id = ?",
                (self.service_id,),
            ).fetchone()
            retries = int(max_retries if max_retries is not None else st["max_retries"])
            tid = f"trg_{uuid.uuid4().hex[:12]}"
            self.conn.execute(
                """
                INSERT INTO service_triggers (
                    trigger_id, service_id, dedupe_key, kind, payload_json,
                    eligible, operator_confirmed, status, coalesced_count, attempts,
                    max_retries, available_at, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 1, 0, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    self.service_id,
                    dkey,
                    kind,
                    canonical_json(payload or {}),
                    1 if eligible else 0,
                    1 if operator_confirmed else 0,
                    retries,
                    avail,
                    expires_at,
                    now,
                    now,
                ),
            )
            return tid

    def confirm_trigger(self, trigger_id: str) -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                "UPDATE service_triggers SET operator_confirmed = 1, updated_at = ? WHERE trigger_id = ? AND service_id = ?",
                (self._now(), trigger_id, self.service_id),
            )

    def record_effect(
        self,
        *,
        trigger_id: str,
        idempotency_key: str,
        effect_type: str,
        controller_id: str | None = None,
        status: str = "pending",
        result_ref: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> str:
        now = self._now()
        with immediate_tx(self.conn):
            existing = self.conn.execute(
                "SELECT effect_id FROM service_effects WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                return str(existing["effect_id"])
            eid = f"eff_{uuid.uuid4().hex[:12]}"
            self.conn.execute(
                """
                INSERT INTO service_effects (
                    effect_id, service_id, trigger_id, idempotency_key, effect_type,
                    controller_id, status, result_ref, detail_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    self.service_id,
                    trigger_id,
                    idempotency_key,
                    effect_type,
                    controller_id,
                    status,
                    result_ref,
                    canonical_json(detail or {}),
                    now,
                    now,
                ),
            )
            return eid

    def reconcile_schedule(self) -> int:
        """Apply downtime policy for missed scheduled ticks. Returns missed tick count."""
        now = self._now()
        with immediate_tx(self.conn):
            st = self.conn.execute("SELECT * FROM service_state WHERE service_id = ?", (self.service_id,)).fetchone()
            assert st is not None
            if st["mode"] != "scheduled" or st["next_run_at"] is None or st["schedule_interval_s"] is None:
                return 0
            next_run = float(st["next_run_at"])
            interval = float(st["schedule_interval_s"])
            if now < next_run:
                return 0
            missed = int((now - next_run) // interval) + 1
            future_next = next_run + missed * interval
            policy = st["downtime_policy"]

            if policy == "skip_missed":
                self.conn.execute(
                    "UPDATE service_state SET next_run_at = ?, waiting_reason = ?, updated_at = ? WHERE service_id = ?",
                    (future_next, f"skipped_{missed}_missed_ticks", now, self.service_id),
                )
                return missed

            if policy == "wait_for_operator":
                self.conn.execute(
                    "UPDATE service_state SET status = 'waiting', waiting_reason = ?, updated_at = ? WHERE service_id = ?",
                    (f"missed_{missed}_ticks_awaiting_operator", now, self.service_id),
                )
                return missed

            # coalesce_one: collapse all missed ticks into exactly one pending scheduled_tick trigger.
            dkey = f"scheduled_tick:{self.service_id}"
            existing = self.conn.execute(
                """
                SELECT trigger_id, coalesced_count FROM service_triggers
                WHERE service_id = ? AND dedupe_key = ? AND status = 'pending'
                """,
                (self.service_id, dkey),
            ).fetchone()
            if existing is not None:
                self.conn.execute(
                    """
                    UPDATE service_triggers
                    SET coalesced_count = coalesced_count + ?, updated_at = ?
                    WHERE trigger_id = ?
                    """,
                    (missed, now, existing["trigger_id"]),
                )
            else:
                tid = f"trg_{uuid.uuid4().hex[:12]}"
                self.conn.execute(
                    """
                    INSERT INTO service_triggers (
                        trigger_id, service_id, dedupe_key, kind, payload_json,
                        eligible, operator_confirmed, status, coalesced_count, attempts,
                        max_retries, available_at, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, 'scheduled_tick', ?, 1, 1, 'pending', ?, 0, ?, ?, NULL, ?, ?)
                    """,
                    (
                        tid,
                        self.service_id,
                        dkey,
                        canonical_json({"missed_ticks": missed}),
                        missed,
                        int(st["max_retries"]),
                        now,
                        now,
                        now,
                    ),
                )
            self.conn.execute(
                "UPDATE service_state SET next_run_at = ?, updated_at = ? WHERE service_id = ?",
                (future_next, now, self.service_id),
            )
            return missed

    def reconcile_pending_effects(self, reconciler: ReconcileFn | None = None) -> dict[str, int]:
        """Reconcile pending effects from crashed coordinators before dispatching new work."""
        now = self._now()
        counts = {"reconciled_applied": 0, "reconciled_noop": 0, "unresolved": 0, "recovered_triggers": 0}
        with immediate_tx(self.conn):
            effects = self.conn.execute(
                "SELECT * FROM service_effects WHERE service_id = ? AND status = 'pending' ORDER BY created_at",
                (self.service_id,),
            ).fetchall()
            for eff in effects:
                verdict = reconciler(dict(eff)) if reconciler is not None else "unknown"
                if verdict == "applied":
                    self.conn.execute(
                        "UPDATE service_effects SET status = 'reconciled_applied', updated_at = ? WHERE effect_id = ?",
                        (now, eff["effect_id"]),
                    )
                    self.conn.execute(
                        "UPDATE service_triggers SET status = 'completed', updated_at = ? WHERE trigger_id = ?",
                        (now, eff["trigger_id"]),
                    )
                    counts["reconciled_applied"] += 1
                elif verdict == "not_applied":
                    self.conn.execute(
                        "UPDATE service_effects SET status = 'reconciled_noop', updated_at = ? WHERE effect_id = ?",
                        (now, eff["effect_id"]),
                    )
                    trig = self.conn.execute(
                        "SELECT * FROM service_triggers WHERE trigger_id = ?",
                        (eff["trigger_id"],),
                    ).fetchone()
                    if trig is not None and trig["status"] in ("claimed", "waiting_reconcile"):
                        if trig["expires_at"] is not None and now >= float(trig["expires_at"]):
                            self.conn.execute(
                                "UPDATE service_triggers SET status = 'expired', updated_at = ? WHERE trigger_id = ?",
                                (now, trig["trigger_id"]),
                            )
                        elif int(trig["attempts"]) >= int(trig["max_retries"]):
                            self.conn.execute(
                                "UPDATE service_triggers SET status = 'failed_permanent', updated_at = ? WHERE trigger_id = ?",
                                (now, trig["trigger_id"]),
                            )
                        else:
                            self.conn.execute(
                                """
                                UPDATE service_triggers
                                SET status = 'pending', lease_owner = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ?
                                WHERE trigger_id = ?
                                """,
                                (now, trig["trigger_id"]),
                            )
                            counts["recovered_triggers"] += 1
                    counts["reconciled_noop"] += 1
                else:
                    self.conn.execute(
                        "UPDATE service_triggers SET status = 'waiting_reconcile', updated_at = ? WHERE trigger_id = ? AND status = 'claimed'",
                        (now, eff["trigger_id"]),
                    )
                    counts["unresolved"] += 1

            # Recover claimed triggers whose leases expired without pending effects.
            stale_claimed = self.conn.execute(
                """
                SELECT * FROM service_triggers
                WHERE service_id = ? AND status = 'claimed' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
                """,
                (self.service_id, now),
            ).fetchall()
            for trig in stale_claimed:
                has_pending = self.conn.execute(
                    "SELECT 1 FROM service_effects WHERE trigger_id = ? AND status = 'pending'",
                    (trig["trigger_id"],),
                ).fetchone()
                if has_pending:
                    continue
                if trig["expires_at"] is not None and now >= float(trig["expires_at"]):
                    self.conn.execute(
                        "UPDATE service_triggers SET status = 'expired', updated_at = ? WHERE trigger_id = ?",
                        (now, trig["trigger_id"]),
                    )
                else:
                    self.conn.execute(
                        """
                        UPDATE service_triggers
                        SET status = 'pending', lease_owner = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ?
                        WHERE trigger_id = ?
                        """,
                        (now, trig["trigger_id"]),
                    )
                    counts["recovered_triggers"] += 1
        return counts

    def _log_unlocked(
        self,
        *,
        outcome: str,
        model_called: bool,
        trigger_id: str | None = None,
        controller_id: str | None = None,
        waiting_reason: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO service_run_log (
                service_id, trigger_id, controller_id, outcome, waiting_reason, model_called, detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.service_id,
                trigger_id,
                controller_id,
                outcome,
                waiting_reason,
                1 if model_called else 0,
                canonical_json(detail or {}),
                self._now(),
            ),
        )

    def poll_events(self) -> list[str]:
        """Poll external/optional poller source and enqueue deduplicated triggers."""
        events = self._poller.poll()
        tids: list[str] = []
        for ev in events:
            tids.append(
                self.enqueue_trigger(
                    kind=str(ev.get("kind", "event")),
                    dedupe_key=ev.get("dedupe_key"),
                    payload=dict(ev.get("payload") or ev),
                    eligible=bool(ev.get("eligible", True)),
                    expires_at=ev.get("expires_at"),
                )
            )
        return tids

    def trigger_manual(
        self,
        *,
        dispatch_fn: DispatchFn,
        payload: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        owner: str = "cli",
        reconciler: ReconcileFn | None = None,
    ) -> StepResult:
        """Run a single manual action; never schedules another run."""
        tid = self.enqueue_trigger(
            kind="manual",
            dedupe_key=dedupe_key,
            payload=payload,
            eligible=True,
            operator_confirmed=True,
        )
        res = self.step(owner=owner, dispatch_fn=dispatch_fn, reconciler=reconciler, only_trigger_id=tid)
        with immediate_tx(self.conn):
            st = self.conn.execute("SELECT mode FROM service_state WHERE service_id = ?", (self.service_id,)).fetchone()
            if st is not None and st["mode"] == "manual":
                self.conn.execute(
                    "UPDATE service_state SET next_run_at = NULL, updated_at = ? WHERE service_id = ?",
                    (self._now(), self.service_id),
                )
        return res

    def step(
        self,
        *,
        owner: str,
        dispatch_fn: DispatchFn,
        reconciler: ReconcileFn | None = None,
        only_trigger_id: str | None = None,
        lease_token: str | None = None,
    ) -> StepResult:
        """Perform one crash-safe reconcile + eligibility + dispatch cycle."""
        now = self._now()
        if only_trigger_id is None:
            self.poll_events()
            self.reconcile_schedule()

        reconcile_counts = self.reconcile_pending_effects(reconciler=reconciler)

        with immediate_tx(self.conn):
            st = self.conn.execute("SELECT * FROM service_state WHERE service_id = ?", (self.service_id,)).fetchone()
            assert st is not None

            if lease_token is not None:
                if st["lease_token"] != lease_token or (
                    st["lease_expires_at"] is not None and now >= float(st["lease_expires_at"])
                ):
                    raise LeaseExpiredError("Coordinator lease is expired or superseded")
            else:
                if st["lease_owner"] is not None and st["lease_owner"] != owner and st["lease_expires_at"] is not None and now < float(st["lease_expires_at"]):
                    return StepResult(
                        action="waiting",
                        model_called=False,
                        waiting_reason=f"lease_held_by:{st['lease_owner']}",
                    )
                lease_token = f"lease_{uuid.uuid4().hex[:12]}"
                self.conn.execute(
                    """
                    UPDATE service_state
                    SET lease_owner = ?, lease_token = ?, lease_expires_at = ?, updated_at = ?
                    WHERE service_id = ?
                    """,
                    (owner, lease_token, now + self._lease_ttl_s, now, self.service_id),
                )

            if reconcile_counts["unresolved"] > 0:
                reason = "pending_effect_unreconciled"
                self.conn.execute(
                    "UPDATE service_state SET status = 'waiting', waiting_reason = ?, updated_at = ? WHERE service_id = ?",
                    (reason, now, self.service_id),
                )
                self._log_unlocked(outcome="waiting", model_called=False, waiting_reason=reason, detail=reconcile_counts)
                return StepResult(action="waiting", model_called=False, waiting_reason=reason)

            # Expire any pending triggers past expires_at before selection.
            expired_rows = self.conn.execute(
                """
                SELECT trigger_id FROM service_triggers
                WHERE service_id = ? AND status = 'pending' AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (self.service_id, now),
            ).fetchall()
            for er in expired_rows:
                self.conn.execute(
                    "UPDATE service_triggers SET status = 'expired', last_error = 'expired_before_dispatch', updated_at = ? WHERE trigger_id = ?",
                    (now, er["trigger_id"]),
                )
                self._log_unlocked(outcome="expired", model_called=False, trigger_id=er["trigger_id"], waiting_reason="trigger_expired")

            controller_id = st["approved_controller_id"]
            if not controller_id:
                reason = "no_approved_controller"
                self.conn.execute(
                    "UPDATE service_state SET status = 'waiting', waiting_reason = ?, updated_at = ? WHERE service_id = ?",
                    (reason, now, self.service_id),
                )
                self._log_unlocked(outcome="waiting", model_called=False, waiting_reason=reason)
                return StepResult(action="waiting", model_called=False, waiting_reason=reason)

            approved = self.conn.execute(
                "SELECT 1 FROM service_approved_controllers WHERE service_id = ? AND controller_id = ?",
                (self.service_id, controller_id),
            ).fetchone()
            if approved is None:
                reason = "controller_not_approved"
                self.conn.execute(
                    "UPDATE service_state SET status = 'waiting', waiting_reason = ?, updated_at = ? WHERE service_id = ?",
                    (reason, now, self.service_id),
                )
                self._log_unlocked(outcome="waiting", model_called=False, waiting_reason=reason)
                return StepResult(action="waiting", model_called=False, waiting_reason=reason)

            mode = str(st["mode"])
            if only_trigger_id is not None:
                trig = self.conn.execute(
                    "SELECT * FROM service_triggers WHERE service_id = ? AND trigger_id = ?",
                    (self.service_id, only_trigger_id),
                ).fetchone()
                if trig is None or trig["status"] == "expired":
                    return StepResult(action="expired", model_called=False, trigger_id=only_trigger_id, waiting_reason="trigger_expired")
                if (trig["status"] != "pending" or not trig["eligible"] or trig["available_at"] > now
                        or mode in ("manual", "guided") and not trig["operator_confirmed"]
                        or mode == "manual" and trig["kind"] != "manual"):
                    return StepResult(action="waiting", model_called=False, trigger_id=only_trigger_id, waiting_reason="trigger_ineligible")
            else:
                query = """
                    SELECT * FROM service_triggers
                    WHERE service_id = ? AND status = 'pending' AND eligible = 1 AND available_at <= ?
                """
                params: list[Any] = [self.service_id, now]
                if mode == "guided":
                    query += " AND operator_confirmed = 1"
                elif mode == "manual":
                    query += " AND kind = 'manual' AND operator_confirmed = 1"
                query += " ORDER BY available_at ASC, created_at ASC LIMIT 1"
                trig = self.conn.execute(query, params).fetchone()

            if trig is None:
                reason = "no_eligible_event" if mode != "guided" else "awaiting_operator_guidance"
                if expired_rows and only_trigger_id is None:
                    self._log_unlocked(outcome="waiting", model_called=False, waiting_reason=reason)
                    self.conn.execute(
                        "UPDATE service_state SET status = 'waiting', waiting_reason = ?, updated_at = ? WHERE service_id = ?",
                        (reason, now, self.service_id),
                    )
                    return StepResult(action="expired", model_called=False, waiting_reason="trigger_expired")
                self.conn.execute(
                    "UPDATE service_state SET status = 'waiting', waiting_reason = ?, updated_at = ? WHERE service_id = ?",
                    (reason, now, self.service_id),
                )
                self._log_unlocked(outcome="waiting", model_called=False, waiting_reason=reason)
                return StepResult(action="waiting", model_called=False, waiting_reason=reason)

            attempts = int(trig["attempts"]) + 1
            self.conn.execute(
                """
                UPDATE service_triggers
                SET status = 'claimed', attempts = ?, lease_owner = ?, lease_token = ?, lease_expires_at = ?, updated_at = ?
                WHERE trigger_id = ?
                """,
                (attempts, owner, lease_token, now + self._lease_ttl_s, now, trig["trigger_id"]),
            )
            trig_dict = dict(trig)
            trig_dict["payload"] = json.loads(trig_dict.pop("payload_json"))
            trig_dict["attempts"] = attempts
            idem_key = f"{self.service_id}:{trig['trigger_id']}:attempt:{attempts}"
            self.conn.execute(
                """
                INSERT OR IGNORE INTO service_effects (
                    effect_id, service_id, trigger_id, idempotency_key, effect_type,
                    controller_id, status, detail_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'dispatch', ?, 'pending', '{}', ?, ?)
                """,
                (f"eff_{uuid.uuid4().hex[:12]}", self.service_id, trig["trigger_id"], idem_key, controller_id, now, now),
            )
            backoff = float(st["retry_backoff_s"])

        # Execute dispatch outside the DB transaction.
        error_msg: str | None = None
        retryable = True
        dispatch_out: dict[str, Any] = {}
        try:
            dispatch_out = dict(dispatch_fn(trig_dict, controller_id))
            ok = bool(dispatch_out.get("ok", True))
            if not ok:
                error_msg = str(dispatch_out.get("error") or "dispatch_failed")
                retryable = bool(dispatch_out.get("retryable", True))
        except Exception as exc:
            ok = False
            error_msg = f"{type(exc).__name__}: {exc}"

        done_at = self._now()
        with immediate_tx(self.conn):
            st_now = self.conn.execute("SELECT * FROM service_state WHERE service_id = ?", (self.service_id,)).fetchone()
            assert st_now is not None
            if st_now["lease_token"] != lease_token or (
                st_now["lease_expires_at"] is not None and done_at >= float(st_now["lease_expires_at"])
            ):
                raise LeaseExpiredError("Lease expired before dispatch result could be committed")

            if ok:
                self.conn.execute(
                    "UPDATE service_effects SET status = 'applied', result_ref = ?, updated_at = ? WHERE idempotency_key = ?",
                    (dispatch_out.get("result_ref"), done_at, idem_key),
                )
                self.conn.execute(
                    "UPDATE service_triggers SET status = 'completed', lease_owner = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ? WHERE trigger_id = ?",
                    (done_at, trig["trigger_id"]),
                )
                self.conn.execute(
                    "UPDATE service_state SET last_run_at = ?, status = 'idle', waiting_reason = NULL, updated_at = ? WHERE service_id = ?",
                    (done_at, done_at, self.service_id),
                )
                self._log_unlocked(
                    outcome="dispatched",
                    model_called=True,
                    trigger_id=trig["trigger_id"],
                    controller_id=controller_id,
                    detail=dispatch_out,
                )
                return StepResult(
                    action="dispatched",
                    model_called=True,
                    trigger_id=trig["trigger_id"],
                    controller_id=controller_id,
                    detail=str(dispatch_out.get("result_ref") or "ok"),
                )

            self.conn.execute(
                "UPDATE service_effects SET status = 'failed', detail_json = ?, updated_at = ? WHERE idempotency_key = ?",
                (canonical_json({"error": error_msg}), done_at, idem_key),
            )
            max_r = int(trig["max_retries"])
            if not retryable or attempts >= max_r:
                self.conn.execute(
                    "UPDATE service_triggers SET status = 'failed_permanent', last_error = ?, updated_at = ? WHERE trigger_id = ?",
                    (error_msg, done_at, trig["trigger_id"]),
                )
                self.conn.execute(
                    "UPDATE service_state SET status = 'waiting', waiting_reason = 'max_retries_exhausted', updated_at = ? WHERE service_id = ?",
                    (done_at, self.service_id),
                )
                self._log_unlocked(
                    outcome="failed_permanent",
                    model_called=True,
                    trigger_id=trig["trigger_id"],
                    controller_id=controller_id,
                    waiting_reason="max_retries_exhausted",
                    detail={"error": error_msg, "attempts": attempts},
                )
                return StepResult(
                    action="failed_permanent",
                    model_called=True,
                    trigger_id=trig["trigger_id"],
                    controller_id=controller_id,
                    waiting_reason="max_retries_exhausted",
                    detail=error_msg,
                )

            next_avail = done_at + backoff * (2 ** max(0, attempts - 1))
            if trig["expires_at"] is not None and next_avail >= float(trig["expires_at"]):
                self.conn.execute(
                    "UPDATE service_triggers SET status = 'expired', last_error = ?, updated_at = ? WHERE trigger_id = ?",
                    (error_msg, done_at, trig["trigger_id"]),
                )
                return StepResult(
                    action="expired",
                    model_called=True,
                    trigger_id=trig["trigger_id"],
                    controller_id=controller_id,
                    waiting_reason="retry_past_expiry",
                    detail=error_msg,
                )
            self.conn.execute(
                """
                UPDATE service_triggers
                SET status = 'pending', available_at = ?, last_error = ?,
                    lease_owner = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ?
                WHERE trigger_id = ?
                """,
                (next_avail, error_msg, done_at, trig["trigger_id"]),
            )
            self._log_unlocked(
                outcome="failed_retry",
                model_called=True,
                trigger_id=trig["trigger_id"],
                controller_id=controller_id,
                waiting_reason="retry_backoff",
                detail={"error": error_msg, "attempts": attempts, "next_available_at": next_avail},
            )
            return StepResult(
                action="failed_retry",
                model_called=True,
                trigger_id=trig["trigger_id"],
                controller_id=controller_id,
                waiting_reason="retry_backoff",
                detail=error_msg,
            )

    def list_triggers(self, *, status: str | None = None) -> list[dict[str, Any]]:
        if status is None:
            rows = self.conn.execute(
                "SELECT * FROM service_triggers WHERE service_id = ? ORDER BY created_at, trigger_id",
                (self.service_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM service_triggers WHERE service_id = ? AND status = ? ORDER BY created_at, trigger_id",
                (self.service_id, status),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json"))
            d["eligible"] = bool(d["eligible"])
            d["operator_confirmed"] = bool(d["operator_confirmed"])
            out.append(d)
        return out

    def list_effects(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM service_effects WHERE service_id = ? ORDER BY created_at, effect_id",
            (self.service_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json"))
            out.append(d)
        return out

    def run_log(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM service_run_log WHERE service_id = ? ORDER BY run_id",
            (self.service_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["model_called"] = bool(d["model_called"])
            d["detail"] = json.loads(d.pop("detail_json"))
            out.append(d)
        return out

    def generate_os_service_spec(self, *, platform: str, executable: str = "python3 -m prkit.service") -> str:
        """Render an OS service definition without installing or executing anything."""
        plat = platform.lower()
        if plat == "systemd":
            return (
                "[Unit]\n"
                f"Description=prkit coordinator service ({self.service_id})\n"
                "After=network.target\n\n"
                "[Service]\n"
                f"ExecStart={executable}\n"
                "Restart=on-failure\n\n"
                "[Install]\n"
                "WantedBy=default.target\n"
            )
        if plat == "launchd":
            return (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                "<plist version=\"1.0\"><dict>\n"
                f"  <key>Label</key><string>prkit.{self.service_id}</string>\n"
                f"  <key>Program</key><string>{executable}</string>\n"
                "  <key>RunAtLoad</key><true/>\n"
                "</dict></plist>\n"
            )
        if plat == "windows":
            return (
                f"<Task><RegistrationInfo><Description>prkit {self.service_id}</Description></RegistrationInfo>"
                f"<Actions><Exec><Command>{executable}</Command></Exec></Actions></Task>\n"
            )
        raise ValueError(f"Unsupported platform {platform!r}")

    def install_os_service(
        self,
        *,
        platform: str,
        opt_in: bool = False,
        executable: str = "python3 -m prkit.service",
        installer: Callable[[str, str], None] | None = None,
    ) -> dict[str, Any]:
        """Persist opt-in OS service configuration; refuses unless opt_in=True."""
        if not opt_in:
            raise ValueError("OS service installation is opt-in; pass opt_in=True explicitly")
        spec = self.generate_os_service_spec(platform=platform, executable=executable)
        cfg = {"platform": platform, "executable": executable, "spec": spec}
        if installer is not None:
            installer(platform, spec)
        with immediate_tx(self.conn):
            self.conn.execute(
                "UPDATE service_state SET os_service_installed = 1, os_service_config_json = ?, updated_at = ? WHERE service_id = ?",
                (canonical_json(cfg), self._now(), self.service_id),
            )
        return cfg
