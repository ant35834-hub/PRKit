from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

ALLOWED_AGENT_ROLES = frozenset({"orchestrator", "developer", "reviewer"})
FORBIDDEN_ROLE_TOKENS = ("manager", "management", "supervisor", "sub_orchestrator", "proxy_lead")

TASK_STATUSES = (
    "pending",
    "running",
    "awaiting_review",
    "in_review",
    "accepted",
    "rejected",
    "blocked",
    "failed",
    "cancelled",
)


class SchedulerError(Exception):
    """Base exception for scheduling subsystem errors."""


class CycleError(SchedulerError):
    """Raised when task dependencies contain a cycle."""

    def __init__(self, cycle: list[str]) -> None:
        self.cycle = cycle
        super().__init__(f"Dependency cycle detected: {' -> '.join(cycle)}")


class CouplingViolationError(SchedulerError):
    """Raised when coupled changes would be split across different owners."""


class PolicyViolationError(SchedulerError):
    """Raised on forbidden roles, private discussions, or misrouted reports."""


class CapacityError(SchedulerError):
    """Raised when concurrency or review capacity limits would be exceeded."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def open_db(target: str | Path | sqlite3.Connection) -> tuple[sqlite3.Connection, bool]:
    """Open a SQLite connection configured for explicit transactions and concurrency."""
    if isinstance(target, sqlite3.Connection):
        target.row_factory = sqlite3.Row
        target.execute("PRAGMA foreign_keys = ON")
        target.execute("PRAGMA busy_timeout = 5000")
        return target, False
    path = Path(target)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=10.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if str(path) != ":memory:":
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            pass
    return conn, True


_TX_LOCAL = threading.local()


@contextlib.contextmanager
def immediate_tx(conn: sqlite3.Connection, *, retries: int = 8) -> Iterator[sqlite3.Connection]:
    """Execute a SQLite BEGIN IMMEDIATE transaction with savepoint nesting and lock retry."""
    depth_map: dict[int, int] = getattr(_TX_LOCAL, "depths", None) or {}
    if not hasattr(_TX_LOCAL, "depths"):
        _TX_LOCAL.depths = depth_map
    cid = id(conn)
    depth = depth_map.get(cid, 0)
    if depth > 0 or conn.in_transaction:
        sp = f"sp_{depth}_{uuid.uuid4().hex[:8]}"
        conn.execute(f"SAVEPOINT {sp}")
        depth_map[cid] = depth + 1
        try:
            yield conn
            conn.execute(f"RELEASE SAVEPOINT {sp}")
        except BaseException:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            conn.execute(f"RELEASE SAVEPOINT {sp}")
            raise
        finally:
            depth_map[cid] = depth
        return

    delay = 0.005
    for attempt in range(retries):
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if attempt == retries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.2)

    depth_map[cid] = 1
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        depth_map[cid] = 0


def validate_agent_name_and_role(name: str, role: str) -> None:
    role_l = role.strip().lower()
    name_l = name.strip().lower()
    if role_l not in ALLOWED_AGENT_ROLES:
        raise PolicyViolationError(
            f"Disallowed agent role {role!r}; allowed roles are {sorted(ALLOWED_AGENT_ROLES)}"
        )
    for token in FORBIDDEN_ROLE_TOKENS:
        if token in role_l or token in name_l:
            raise PolicyViolationError(
                f"Management agents are forbidden: name={name!r}, role={role!r}"
            )


@dataclass(frozen=True)
class ResourceClaim:
    resource: str
    mode: str = "exclusive"  # "exclusive" or "shared"

    def __post_init__(self) -> None:
        if self.mode not in ("exclusive", "shared"):
            raise ValueError(f"Invalid claim mode {self.mode!r}")

    def to_dict(self) -> dict[str, str]:
        return {"resource": self.resource, "mode": self.mode}


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    title: str
    depends_on: list[str] = field(default_factory=list)
    input_versions: dict[str, str] = field(default_factory=dict)
    claims: list[ResourceClaim] = field(default_factory=list)
    owner: str | None = None
    coupled_group: str | None = None
    produces_interface: str | None = None
    consumes_interfaces: list[str] = field(default_factory=list)
    priority: int = 0
    deadline_at: float | None = None
    missing_answers: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DispatchDecision:
    task_id: str
    owner: str
    coupled_group: str | None
    effective_priority: float
    reason: str


@dataclass(frozen=True)
class ScheduleResult:
    dispatched: list[DispatchDecision]
    wait_reason: str | None
    running_count: int
    in_review_count: int
    awaiting_review_count: int
    blocked_summary: dict[str, dict[str, Any]]


def ensure_scheduler_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS scheduler_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            max_model_slots INTEGER NOT NULL,
            max_review_queue INTEGER NOT NULL,
            default_owner_limit INTEGER NOT NULL,
            aging_interval_s REAL NOT NULL,
            aging_boost_per_interval REAL NOT NULL,
            max_aging_boost REAL NOT NULL,
            deadline_urgency_window_s REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scheduler_owners (
            owner TEXT PRIMARY KEY,
            role TEXT NOT NULL,
            max_concurrent INTEGER NOT NULL,
            last_assigned_seq INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS scheduler_input_versions (
            input_key TEXT PRIMARY KEY,
            version TEXT NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scheduler_interfaces (
            name TEXT PRIMARY KEY,
            version INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL CHECK (status IN ('unsettled', 'accepted')),
            owner TEXT,
            spec_hash TEXT,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scheduler_group_owners (
            coupled_group TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            assigned_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scheduler_tasks (
            task_id TEXT PRIMARY KEY,
            enqueue_seq INTEGER NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL CHECK (
                status IN (
                    'pending', 'running', 'awaiting_review', 'in_review',
                    'accepted', 'rejected', 'blocked', 'failed', 'cancelled'
                )
            ),
            owner TEXT,
            preferred_owner TEXT,
            coupled_group TEXT,
            produces_interface TEXT,
            consumes_interfaces_json TEXT NOT NULL,
            input_versions_json TEXT NOT NULL,
            claims_json TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0,
            deadline_at REAL,
            submitted_at REAL NOT NULL,
            started_at REAL,
            completed_at REAL,
            reviewed_by TEXT,
            skipped_count INTEGER NOT NULL DEFAULT 0,
            last_wait_reason TEXT
        );

        CREATE TABLE IF NOT EXISTS scheduler_dependencies (
            task_id TEXT NOT NULL,
            depends_on_task_id TEXT NOT NULL,
            PRIMARY KEY (task_id, depends_on_task_id)
        );

        CREATE TABLE IF NOT EXISTS scheduler_blockers (
            blocker_key TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
            affected_tasks_json TEXT NOT NULL,
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            first_seen_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            resolved_at REAL
        );

        CREATE TABLE IF NOT EXISTS scheduler_reports (
            report_id TEXT PRIMARY KEY,
            task_id TEXT,
            producer TEXT NOT NULL,
            recipient TEXT NOT NULL CHECK (recipient = 'orchestrator'),
            ref_uri TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            summary TEXT NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scheduler_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )


class Scheduler:
    """SQLite-backed scheduler for independent, coupled, and contract-bound tasks."""

    def __init__(
        self,
        db: str | Path | sqlite3.Connection,
        *,
        max_model_slots: int = 2,
        max_review_queue: int = 1,
        default_owner_limit: int = 1,
        aging_interval_s: float = 10.0,
        aging_boost_per_interval: float = 5.0,
        max_aging_boost: float = 500.0,
        deadline_urgency_window_s: float = 60.0,
        time_fn: Any | None = None,
    ) -> None:
        if max_model_slots < 1:
            raise ValueError("max_model_slots must be >= 1")
        if max_review_queue < 1:
            raise ValueError("max_review_queue must be >= 1")
        if default_owner_limit < 1:
            raise ValueError("default_owner_limit must be >= 1")

        self.conn, self._owns_conn = open_db(db)
        self._time_fn = time_fn or time.time
        ensure_scheduler_schema(self.conn)
        with immediate_tx(self.conn):
            row = self.conn.execute("SELECT id FROM scheduler_config WHERE id = 1").fetchone()
            if row is None:
                self.conn.execute(
                    """
                    INSERT INTO scheduler_config (
                        id, max_model_slots, max_review_queue, default_owner_limit,
                        aging_interval_s, aging_boost_per_interval, max_aging_boost,
                        deadline_urgency_window_s
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        max_model_slots,
                        max_review_queue,
                        default_owner_limit,
                        aging_interval_s,
                        aging_boost_per_interval,
                        max_aging_boost,
                        deadline_urgency_window_s,
                    ),
                )
            else:
                self.conn.execute(
                    """
                    UPDATE scheduler_config
                    SET max_model_slots = ?, max_review_queue = ?, default_owner_limit = ?,
                        aging_interval_s = ?, aging_boost_per_interval = ?, max_aging_boost = ?,
                        deadline_urgency_window_s = ?
                    WHERE id = 1
                    """,
                    (
                        max_model_slots,
                        max_review_queue,
                        default_owner_limit,
                        aging_interval_s,
                        aging_boost_per_interval,
                        max_aging_boost,
                        deadline_urgency_window_s,
                    ),
                )

    def close(self) -> None:
        if self._owns_conn:
            self.conn.close()

    def __enter__(self) -> Scheduler:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _now(self) -> float:
        return float(self._time_fn())

    def _next_seq(self, key: str) -> int:
        row = self.conn.execute("SELECT value FROM scheduler_meta WHERE key = ?", (key,)).fetchone()
        val = int(row["value"]) + 1 if row else 1
        self.conn.execute(
            "INSERT INTO scheduler_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(val)),
        )
        return val

    def _config(self) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM scheduler_config WHERE id = 1").fetchone()
        assert row is not None
        return row

    def register_owner(
        self,
        owner: str,
        *,
        role: str = "developer",
        max_concurrent: int | None = None,
    ) -> None:
        validate_agent_name_and_role(owner, role)
        limit = max_concurrent if max_concurrent is not None else int(self._config()["default_owner_limit"])
        if limit < 1:
            raise ValueError("max_concurrent must be >= 1")
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO scheduler_owners (owner, role, max_concurrent, active)
                VALUES (?, ?, ?, 1)
                ON CONFLICT(owner) DO UPDATE SET role = excluded.role, max_concurrent = excluded.max_concurrent, active = 1
                """,
                (owner, role.lower(), limit),
            )

    def list_agents(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT owner, role, max_concurrent, active FROM scheduler_owners ORDER BY owner").fetchall()
        return [dict(r) for r in rows]

    def set_input_version(self, input_key: str, version: str) -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO scheduler_input_versions (input_key, version, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(input_key) DO UPDATE SET version = excluded.version, updated_at = excluded.updated_at
                """,
                (input_key, version, self._now()),
            )

            self._resolve_blocker_unlocked(f"input_version:{input_key}:{version}")

    def register_interface(
        self,
        name: str,
        *,
        status: str = "unsettled",
        version: int = 1,
        owner: str | None = None,
        spec: Any | None = None,
    ) -> None:
        if status not in ("unsettled", "accepted"):
            raise ValueError(f"Invalid interface status {status!r}")
        spec_hash = sha256_hex(canonical_json(spec)) if spec is not None else None
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO scheduler_interfaces (name, version, status, owner, spec_hash, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    version = excluded.version,
                    status = excluded.status,
                    owner = COALESCE(excluded.owner, scheduler_interfaces.owner),
                    spec_hash = COALESCE(excluded.spec_hash, scheduler_interfaces.spec_hash),
                    updated_at = excluded.updated_at
                """,
                (name, version, status, owner, spec_hash, self._now()),
            )

    def accept_interface(self, name: str, *, version: int | None = None, spec: Any | None = None) -> None:
        with immediate_tx(self.conn):
            row = self.conn.execute("SELECT * FROM scheduler_interfaces WHERE name = ?", (name,)).fetchone()
            new_ver = version if version is not None else (int(row["version"]) if row else 1)
            spec_hash = sha256_hex(canonical_json(spec)) if spec is not None else (row["spec_hash"] if row else None)
            self.conn.execute(
                """
                INSERT INTO scheduler_interfaces (name, version, status, owner, spec_hash, updated_at)
                VALUES (?, ?, 'accepted', NULL, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    version = excluded.version,
                    status = 'accepted',
                    spec_hash = COALESCE(excluded.spec_hash, scheduler_interfaces.spec_hash),
                    updated_at = excluded.updated_at
                """,
                (name, new_ver, spec_hash, self._now()),
            )
            self._resolve_blocker_unlocked(f"interface:{name}")

    def add_task(self, spec: TaskSpec, *, check_cycle: bool = True) -> None:
        if spec.owner is not None:
            owner_row = self.conn.execute("SELECT role FROM scheduler_owners WHERE owner = ?", (spec.owner,)).fetchone()
            if owner_row is not None:
                validate_agent_name_and_role(spec.owner, owner_row["role"])
            else:
                validate_agent_name_and_role(spec.owner, "developer")
        now = self._now()
        with immediate_tx(self.conn):
            if spec.coupled_group and spec.owner:
                existing_go = self.conn.execute(
                    "SELECT owner FROM scheduler_group_owners WHERE coupled_group = ?",
                    (spec.coupled_group,),
                ).fetchone()
                if existing_go is not None and existing_go["owner"] != spec.owner:
                    raise CouplingViolationError(
                        f"Coupled group {spec.coupled_group!r} is bound to owner "
                        f"{existing_go['owner']!r}, cannot assign {spec.owner!r}"
                    )
                if existing_go is None:
                    self.conn.execute(
                        "INSERT INTO scheduler_group_owners (coupled_group, owner, assigned_at) VALUES (?, ?, ?)",
                        (spec.coupled_group, spec.owner, now),
                    )
            seq = self._next_seq("task_enqueue_seq")
            claims_data = [c.to_dict() if isinstance(c, ResourceClaim) else dict(c) for c in spec.claims]
            self.conn.execute(
                """
                INSERT INTO scheduler_tasks (
                    task_id, enqueue_seq, title, status, owner, preferred_owner,
                    coupled_group, produces_interface, consumes_interfaces_json,
                    input_versions_json, claims_json, priority, deadline_at, submitted_at
                ) VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec.task_id,
                    seq,
                    spec.title,
                    spec.owner if spec.coupled_group else None,
                    spec.owner,
                    spec.coupled_group,
                    spec.produces_interface,
                    canonical_json(sorted(set(spec.consumes_interfaces))),
                    canonical_json(spec.input_versions),
                    canonical_json(claims_data),
                    spec.priority,
                    spec.deadline_at,
                    now,
                ),
            )
            if spec.produces_interface:
                existing_iface = self.conn.execute(
                    "SELECT name FROM scheduler_interfaces WHERE name = ?",
                    (spec.produces_interface,),
                ).fetchone()
                if existing_iface is None:
                    self.conn.execute(
                        "INSERT INTO scheduler_interfaces (name, version, status, owner, updated_at) "
                        "VALUES (?, 1, 'unsettled', ?, ?)",
                        (spec.produces_interface, spec.owner, now),
                    )
            for dep in spec.depends_on:
                self.conn.execute(
                    "INSERT OR IGNORE INTO scheduler_dependencies (task_id, depends_on_task_id) VALUES (?, ?)",
                    (spec.task_id, dep),
                )
            for qid in spec.missing_answers:
                self._record_blocker_unlocked(
                    f"missing_answer:{qid}",
                    category="missing_answer",
                    reason=f"Awaiting answer for {qid}",
                    task_ids=[spec.task_id],
                )
            if check_cycle:
                cycles = self._detect_cycles_unlocked()
                if cycles:
                    raise CycleError(cycles[0])

    def add_dependency(self, task_id: str, depends_on_task_id: str, *, check_cycle: bool = True) -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                "INSERT OR IGNORE INTO scheduler_dependencies (task_id, depends_on_task_id) VALUES (?, ?)",
                (task_id, depends_on_task_id),
            )
            if check_cycle:
                cycles = self._detect_cycles_unlocked()
                if cycles:
                    raise CycleError(cycles[0])

    def _detect_cycles_unlocked(self) -> list[list[str]]:
        graph: dict[str, list[str]] = {}
        rows = self.conn.execute("SELECT task_id, depends_on_task_id FROM scheduler_dependencies").fetchall()
        for r in rows:
            graph.setdefault(r["task_id"], []).append(r["depends_on_task_id"])
            graph.setdefault(r["depends_on_task_id"], [])
        for k in graph:
            graph[k].sort()

        color: dict[str, int] = {}  # 0=white, 1=gray, 2=black
        stack: list[str] = []
        cycles: list[list[str]] = []
        seen_signatures: set[tuple[str, ...]] = set()

        def dfs(node: str) -> None:
            color[node] = 1
            stack.append(node)
            for nxt in graph.get(node, ()):
                state = color.get(nxt, 0)
                if state == 0:
                    dfs(nxt)
                elif state == 1:
                    idx = stack.index(nxt)
                    cyc = stack[idx:] + [nxt]
                    sig = tuple(sorted(stack[idx:]))
                    if sig not in seen_signatures:
                        seen_signatures.add(sig)
                        cycles.append(cyc)
            stack.pop()
            color[node] = 2

        for node in sorted(graph):
            if color.get(node, 0) == 0:
                dfs(node)
        return cycles

    def detect_cycles(self) -> list[list[str]]:
        return self._detect_cycles_unlocked()

    def _record_blocker_unlocked(
        self,
        blocker_key: str,
        *,
        category: str,
        reason: str,
        task_ids: list[str],
    ) -> None:
        now = self._now()
        row = self.conn.execute(
            "SELECT * FROM scheduler_blockers WHERE blocker_key = ?",
            (blocker_key,),
        ).fetchone()
        if row is None:
            self.conn.execute(
                """
                INSERT INTO scheduler_blockers (
                    blocker_key, category, reason, status, affected_tasks_json,
                    occurrence_count, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, 'open', ?, 1, ?, ?)
                """,
                (blocker_key, category, reason, canonical_json(sorted(set(task_ids))), now, now),
            )
        else:
            merged = sorted(set(json.loads(row["affected_tasks_json"])) | set(task_ids))
            self.conn.execute(
                """
                UPDATE scheduler_blockers
                SET reason = ?, status = 'open', affected_tasks_json = ?,
                    occurrence_count = occurrence_count + 1, last_seen_at = ?, resolved_at = NULL
                WHERE blocker_key = ?
                """,
                (reason, canonical_json(merged), now, blocker_key),
            )

    def _resolve_blocker_unlocked(self, blocker_key: str) -> None:
        self.conn.execute(
            "UPDATE scheduler_blockers SET status = 'resolved', resolved_at = ? "
            "WHERE blocker_key = ? AND status = 'open'",
            (self._now(), blocker_key),
        )

    def report_blocker(
        self,
        blocker_key: str,
        *,
        category: str = "missing_answer",
        reason: str,
        task_ids: list[str],
    ) -> None:
        with immediate_tx(self.conn):
            self._record_blocker_unlocked(
                blocker_key,
                category=category,
                reason=reason,
                task_ids=task_ids,
            )

    def resolve_blocker(self, blocker_key: str) -> None:
        with immediate_tx(self.conn):
            self._resolve_blocker_unlocked(blocker_key)

    def grouped_blockers(self, *, include_resolved: bool = False) -> dict[str, dict[str, Any]]:
        if include_resolved:
            rows = self.conn.execute("SELECT * FROM scheduler_blockers ORDER BY blocker_key").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM scheduler_blockers WHERE status = 'open' ORDER BY blocker_key"
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for r in rows:
            result[r["blocker_key"]] = {
                "blocker_key": r["blocker_key"],
                "category": r["category"],
                "reason": r["reason"],
                "status": r["status"],
                "affected_tasks": json.loads(r["affected_tasks_json"]),
                "occurrence_count": int(r["occurrence_count"]),
                "first_seen_at": float(r["first_seen_at"]),
                "last_seen_at": float(r["last_seen_at"]),
                "resolved_at": r["resolved_at"],
            }
        return result

    def record_report(
        self,
        *,
        producer: str,
        ref_uri: str,
        summary: str,
        task_id: str | None = None,
        recipient: str = "orchestrator",
        private: bool = False,
        content_hash: str | None = None,
    ) -> str:
        if private:
            raise PolicyViolationError("Private discussions are forbidden; route reports to orchestrator")
        if recipient != "orchestrator":
            raise PolicyViolationError(
                f"Reports must be routed directly to 'orchestrator', got {recipient!r}"
            )
        if not ref_uri or not ref_uri.strip():
            raise ValueError("Report must include a non-empty ref_uri")
        if len(summary) > 1000:
            raise ValueError("Report summary must be concise and passed by reference")
        producer_row = self.conn.execute("SELECT role FROM scheduler_owners WHERE owner = ?", (producer,)).fetchone()
        if producer_row is not None:
            validate_agent_name_and_role(producer, producer_row["role"])
        else:
            validate_agent_name_and_role(producer, "developer")
        report_id = f"rep_{uuid.uuid4().hex[:12]}"
        digest = content_hash or sha256_hex(f"{ref_uri}|{summary}")
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO scheduler_reports (
                    report_id, task_id, producer, recipient, ref_uri, content_hash, summary, created_at
                ) VALUES (?, ?, ?, 'orchestrator', ?, ?, ?, ?)
                """,
                (report_id, task_id, producer, ref_uri, digest, summary, self._now()),
            )
        return report_id

    def list_reports(self, *, task_id: str | None = None) -> list[dict[str, Any]]:
        if task_id is None:
            rows = self.conn.execute("SELECT * FROM scheduler_reports ORDER BY created_at, report_id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM scheduler_reports WHERE task_id = ? ORDER BY created_at, report_id",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def _claims_conflict(
        self,
        new_claims: list[dict[str, str]],
        active_claims: list[dict[str, str]],
    ) -> str | None:
        for nc in new_claims:
            for ac in active_claims:
                if nc["resource"] == ac["resource"]:
                    if nc["mode"] == "exclusive" or ac["mode"] == "exclusive":
                        return f"resource_conflict:{nc['resource']}"
        return None

    def _effective_priority(self, task: sqlite3.Row, cfg: sqlite3.Row, now: float) -> float:
        base = float(task["priority"])
        waited = max(0.0, now - float(task["submitted_at"]))
        aging_intervals = waited / max(0.001, float(cfg["aging_interval_s"]))
        skip_boost = float(task["skipped_count"]) * float(cfg["aging_boost_per_interval"])
        age_boost = min(
            float(cfg["max_aging_boost"]),
            aging_intervals * float(cfg["aging_boost_per_interval"]) + skip_boost,
        )
        deadline_boost = 0.0
        if task["deadline_at"] is not None:
            remaining = float(task["deadline_at"]) - now
            window = float(cfg["deadline_urgency_window_s"])
            if remaining <= 0:
                deadline_boost = 1000.0
            elif remaining < window:
                deadline_boost = 200.0 * (1.0 - remaining / max(0.001, window))
        # Once a task has waited long enough, FIFO takes precedence over initial priority.
        ceiling = float(cfg["max_aging_boost"])
        return (ceiling if age_boost >= ceiling else min(ceiling, base + age_boost)) + deadline_boost

    def _open_blocker_map(self) -> dict[str, list[str]]:
        task_to_blockers: dict[str, list[str]] = {}
        rows = self.conn.execute(
            "SELECT blocker_key, affected_tasks_json FROM scheduler_blockers WHERE status = 'open'"
        ).fetchall()
        for r in rows:
            for tid in json.loads(r["affected_tasks_json"]):
                task_to_blockers.setdefault(tid, []).append(r["blocker_key"])
        return task_to_blockers

    def _check_task_readiness(
        self,
        task: sqlite3.Row,
        statuses: dict[str, str],
        deps_by_task: dict[str, list[str]],
        interfaces: dict[str, sqlite3.Row],
        input_versions: dict[str, str],
        active_producers: set[str],
        blocker_map: dict[str, list[str]],
        directly_blocked_deps: set[str],
    ) -> tuple[bool, str | None, str | None]:
        tid = task["task_id"]
        if tid in blocker_map:
            return False, f"blocked:{blocker_map[tid][0]}", None

        for dep in deps_by_task.get(tid, ()):
            dep_status = statuses.get(dep)
            if dep_status != "accepted":
                if dep in directly_blocked_deps:
                    self._record_blocker_unlocked(
                        f"dependency:{dep}",
                        category="dependency",
                        reason=f"Waiting on blocked dependency {dep}",
                        task_ids=[tid],
                    )
                return False, f"dependency_unmet:{dep}", None

        req_versions: dict[str, str] = json.loads(task["input_versions_json"])
        for key, expected in req_versions.items():
            actual = input_versions.get(key)
            if actual != expected:
                bkey = f"input_version:{key}:{expected}"
                self._record_blocker_unlocked(
                    bkey,
                    category="input_version",
                    reason=f"Input {key!r} is {actual!r}, requires {expected!r}",
                    task_ids=[tid],
                )
                return False, f"input_version_mismatch:{key}", bkey

        produces = task["produces_interface"]
        if produces:
            iface = interfaces.get(produces)
            if produces in active_producers:
                return False, f"interface_busy:{produces}", None

        consumes: list[str] = json.loads(task["consumes_interfaces_json"])
        for iface_name in consumes:
            iface = interfaces.get(iface_name)
            if iface is None or iface["status"] != "accepted":
                bkey = f"interface:{iface_name}"
                self._record_blocker_unlocked(
                    bkey,
                    category="interface",
                    reason=f"Interface {iface_name!r} is unsettled",
                    task_ids=[tid],
                )
                return False, f"unsettled_interface:{iface_name}", bkey

        return True, None, None

    def _choose_owner(
        self,
        task: sqlite3.Row,
        owners: list[sqlite3.Row],
        owner_running: dict[str, int],
        group_owners: dict[str, str],
    ) -> tuple[str | None, str | None]:
        coupled = task["coupled_group"]
        preferred = task["preferred_owner"]

        if coupled and coupled in group_owners:
            bound = group_owners[coupled]
            owner_row = next((o for o in owners if o["owner"] == bound and o["active"]), None)
            if owner_row is None:
                return None, f"coupled_owner_unavailable:{bound}"
            if owner_running.get(bound, 0) >= int(owner_row["max_concurrent"]):
                return None, f"owner_capacity_full:{bound}"
            return bound, None

        if preferred:
            owner_row = next((o for o in owners if o["owner"] == preferred and o["active"]), None)
            if owner_row is not None and owner_running.get(preferred, 0) < int(owner_row["max_concurrent"]):
                return preferred, None
            if owner_row is not None:
                return None, f"owner_capacity_full:{preferred}"

        dev_owners = [o for o in owners if o["role"] == "developer" and o["active"]]
        if not dev_owners:
            return None, "no_developer_owners"
        eligible = [
            o for o in dev_owners if owner_running.get(o["owner"], 0) < int(o["max_concurrent"])
        ]
        if not eligible:
            return None, "all_owners_at_capacity"
        eligible.sort(key=lambda o: (owner_running.get(o["owner"], 0), int(o["last_assigned_seq"]), o["owner"]))
        return str(eligible[0]["owner"]), None

    def _promote_awaiting_review_unlocked(self, max_review_queue: int) -> None:
        in_review = int(
            self.conn.execute("SELECT COUNT(*) AS c FROM scheduler_tasks WHERE status = 'in_review'").fetchone()["c"]
        )
        free = max_review_queue - in_review
        if free <= 0:
            return
        rows = self.conn.execute(
            """
            SELECT task_id FROM scheduler_tasks
            WHERE status = 'awaiting_review'
            ORDER BY completed_at ASC, enqueue_seq ASC
            LIMIT ?
            """,
            (free,),
        ).fetchall()
        for r in rows:
            self.conn.execute(
                "UPDATE scheduler_tasks SET status = 'in_review' WHERE task_id = ?",
                (r["task_id"],),
            )

    def dispatch_ready(self) -> ScheduleResult:
        """Select and dispatch ready tasks honoring slots, review queue, claims, coupling, and fairness."""
        now = self._now()
        with immediate_tx(self.conn):
            cycles = self._detect_cycles_unlocked()
            if cycles:
                raise CycleError(cycles[0])

            cfg = self._config()
            max_slots = int(cfg["max_model_slots"])
            max_review = int(cfg["max_review_queue"])

            self._promote_awaiting_review_unlocked(max_review)

            rows = self.conn.execute("SELECT * FROM scheduler_tasks ORDER BY enqueue_seq ASC").fetchall()
            statuses = {r["task_id"]: str(r["status"]) for r in rows}
            running_rows = [r for r in rows if r["status"] == "running"]
            in_review_count = sum(1 for r in rows if r["status"] == "in_review")
            awaiting_review_count = sum(1 for r in rows if r["status"] == "awaiting_review")

            if in_review_count + awaiting_review_count >= max_review:
                return ScheduleResult(
                    dispatched=[],
                    wait_reason="review_queue_full",
                    running_count=len(running_rows),
                    in_review_count=in_review_count,
                    awaiting_review_count=awaiting_review_count,
                    blocked_summary=self.grouped_blockers(),
                )

            available_slots = max_slots - len(running_rows)
            if available_slots <= 0:
                return ScheduleResult(
                    dispatched=[],
                    wait_reason="model_slots_full",
                    running_count=len(running_rows),
                    in_review_count=in_review_count,
                    awaiting_review_count=awaiting_review_count,
                    blocked_summary=self.grouped_blockers(),
                )

            deps_by_task: dict[str, list[str]] = {}
            for d in self.conn.execute("SELECT task_id, depends_on_task_id FROM scheduler_dependencies").fetchall():
                deps_by_task.setdefault(d["task_id"], []).append(d["depends_on_task_id"])

            interfaces = {
                r["name"]: r for r in self.conn.execute("SELECT * FROM scheduler_interfaces").fetchall()
            }
            input_versions = {
                r["input_key"]: str(r["version"])
                for r in self.conn.execute("SELECT input_key, version FROM scheduler_input_versions").fetchall()
            }
            owners = self.conn.execute("SELECT * FROM scheduler_owners ORDER BY owner").fetchall()
            group_owners = {
                r["coupled_group"]: str(r["owner"])
                for r in self.conn.execute("SELECT coupled_group, owner FROM scheduler_group_owners").fetchall()
            }

            owner_running: dict[str, int] = {}
            active_claims: list[dict[str, str]] = []
            active_producers: set[str] = set()
            for r in running_rows:
                if r["owner"]:
                    owner_running[r["owner"]] = owner_running.get(r["owner"], 0) + 1
                active_claims.extend(json.loads(r["claims_json"]))
                if r["produces_interface"]:
                    active_producers.add(r["produces_interface"])

            blocker_map = self._open_blocker_map()
            directly_blocked_deps = set(blocker_map.keys())
            pending_rows = [r for r in rows if r["status"] in ("pending", "blocked")]
            pending_rows.sort(
                key=lambda r: (
                    -self._effective_priority(r, cfg, now),
                    int(r["enqueue_seq"]),
                )
            )

            dispatched: list[DispatchDecision] = []
            last_wait: str | None = None
            skipped_ready: list[str] = []

            for task in pending_rows:
                if available_slots <= 0:
                    skipped_ready.append(task["task_id"])
                    continue

                ready, wait_reason, _ = self._check_task_readiness(
                    task,
                    statuses,
                    deps_by_task,
                    interfaces,
                    input_versions,
                    active_producers,
                    blocker_map,
                    directly_blocked_deps,
                )
                if not ready:
                    last_wait = wait_reason
                    self.conn.execute(
                        "UPDATE scheduler_tasks SET last_wait_reason = ? WHERE task_id = ?",
                        (wait_reason, task["task_id"]),
                    )
                    continue

                t_claims: list[dict[str, str]] = json.loads(task["claims_json"])
                conflict = self._claims_conflict(t_claims, active_claims)
                if conflict:
                    last_wait = conflict
                    skipped_ready.append(task["task_id"])
                    self.conn.execute(
                        "UPDATE scheduler_tasks SET last_wait_reason = ? WHERE task_id = ?",
                        (conflict, task["task_id"]),
                    )
                    continue

                chosen_owner, owner_wait = self._choose_owner(task, owners, owner_running, group_owners)
                if chosen_owner is None:
                    last_wait = owner_wait
                    skipped_ready.append(task["task_id"])
                    self.conn.execute(
                        "UPDATE scheduler_tasks SET last_wait_reason = ? WHERE task_id = ?",
                        (owner_wait, task["task_id"]),
                    )
                    continue

                coupled = task["coupled_group"]
                if coupled:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO scheduler_group_owners (coupled_group, owner, assigned_at) VALUES (?, ?, ?)",
                        (coupled, chosen_owner, now),
                    )
                    group_owners[coupled] = chosen_owner

                assign_seq = self._next_seq("owner_assign_seq")
                eff = self._effective_priority(task, cfg, now)
                self.conn.execute(
                    """
                    UPDATE scheduler_tasks
                    SET status = 'running', owner = ?, started_at = ?, last_wait_reason = NULL
                    WHERE task_id = ?
                    """,
                    (chosen_owner, now, task["task_id"]),
                )
                self.conn.execute(
                    "UPDATE scheduler_owners SET last_assigned_seq = ? WHERE owner = ?",
                    (assign_seq, chosen_owner),
                )
                for o in owners:
                    if o["owner"] == chosen_owner:
                        pass
                owners = self.conn.execute("SELECT * FROM scheduler_owners ORDER BY owner").fetchall()

                available_slots -= 1
                owner_running[chosen_owner] = owner_running.get(chosen_owner, 0) + 1
                active_claims.extend(t_claims)
                if task["produces_interface"]:
                    active_producers.add(task["produces_interface"])
                statuses[task["task_id"]] = "running"

                dispatched.append(
                    DispatchDecision(
                        task_id=task["task_id"],
                        owner=chosen_owner,
                        coupled_group=coupled,
                        effective_priority=eff,
                        reason="dispatched",
                    )
                )

            for tid in skipped_ready:
                self.conn.execute(
                    "UPDATE scheduler_tasks SET skipped_count = skipped_count + 1 WHERE task_id = ?",
                    (tid,),
                )

            return ScheduleResult(
                dispatched=dispatched,
                wait_reason=None if dispatched else (last_wait or "no_ready_tasks"),
                running_count=len(running_rows) + len(dispatched),
                in_review_count=in_review_count,
                awaiting_review_count=awaiting_review_count,
                blocked_summary=self.grouped_blockers(),
            )

    def complete_task(
        self,
        task_id: str,
        *,
        ref_uri: str | None = None,
        summary: str = "candidate ready",
    ) -> str:
        """Mark a running task finished, moving it to review or awaiting_review without exceeding queue cap."""
        now = self._now()
        with immediate_tx(self.conn):
            task = self.conn.execute("SELECT * FROM scheduler_tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task is None:
                raise SchedulerError(f"Unknown task {task_id!r}")
            if task["status"] != "running":
                raise SchedulerError(f"Task {task_id!r} is {task['status']!r}, expected 'running'")

            max_review = int(self._config()["max_review_queue"])
            in_review = int(
                self.conn.execute("SELECT COUNT(*) AS c FROM scheduler_tasks WHERE status = 'in_review'").fetchone()["c"]
            )
            next_status = "in_review" if in_review < max_review else "awaiting_review"
            self.conn.execute(
                "UPDATE scheduler_tasks SET status = ?, completed_at = ? WHERE task_id = ?",
                (next_status, now, task_id),
            )
            if ref_uri is not None and task["owner"] is not None:
                report_id = f"rep_{uuid.uuid4().hex[:12]}"
                self.conn.execute(
                    """
                    INSERT INTO scheduler_reports (
                        report_id, task_id, producer, recipient, ref_uri, content_hash, summary, created_at
                    ) VALUES (?, ?, ?, 'orchestrator', ?, ?, ?, ?)
                    """,
                    (report_id, task_id, task["owner"], ref_uri, sha256_hex(f"{ref_uri}|{summary}"), summary, now),
                )
            return next_status

    def finish_review(self, task_id: str, *, reviewer: str, accepted: bool, reason: str = "") -> str:
        """Complete review of an in_review task and promote awaiting_review if queue opens."""
        reviewer_row = self.conn.execute("SELECT role FROM scheduler_owners WHERE owner = ?", (reviewer,)).fetchone()
        if reviewer_row is not None:
            validate_agent_name_and_role(reviewer, reviewer_row["role"])
            if reviewer_row["role"] != "reviewer":
                raise PolicyViolationError(f"Agent {reviewer!r} does not have role 'reviewer'")
        else:
            raise PolicyViolationError("Reviewer must be registered")
        now = self._now()
        with immediate_tx(self.conn):
            task = self.conn.execute("SELECT * FROM scheduler_tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task is None:
                raise SchedulerError(f"Unknown task {task_id!r}")
            if task["status"] != "in_review":
                raise SchedulerError(f"Task {task_id!r} is {task['status']!r}, expected 'in_review'")
            new_status = "accepted" if accepted else "pending"
            if accepted:
                self.conn.execute(
                    "UPDATE scheduler_tasks SET status = 'accepted', reviewed_by = ?, last_wait_reason = NULL WHERE task_id = ?",
                    (reviewer, task_id),
                )
                self._resolve_blocker_unlocked(f"dependency:{task_id}")
            else:
                self.conn.execute(
                    "UPDATE scheduler_tasks SET status = 'pending', reviewed_by = ?, last_wait_reason = ? WHERE task_id = ?",
                    (reviewer, f"review_rejected:{reason}" if reason else "review_rejected", task_id),
                )
            self._promote_awaiting_review_unlocked(int(self._config()["max_review_queue"]))
            return new_status

    def get_task(self, task_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM scheduler_tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise SchedulerError(f"Unknown task {task_id!r}")
        data = dict(row)
        data["consumes_interfaces"] = json.loads(data.pop("consumes_interfaces_json"))
        data["input_versions"] = json.loads(data.pop("input_versions_json"))
        data["claims"] = json.loads(data.pop("claims_json"))
        return data

    def counts(self) -> dict[str, int]:
        out = {s: 0 for s in TASK_STATUSES}
        for r in self.conn.execute("SELECT status, COUNT(*) AS c FROM scheduler_tasks GROUP BY status").fetchall():
            out[r["status"]] = int(r["c"])
        return out
