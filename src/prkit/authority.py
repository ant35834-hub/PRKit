from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import posixpath
import sqlite3
import time
from typing import Any, Iterator
import uuid

NANO = 1_000_000_000
_LIAB_SQL = (
    "CASE WHEN status IN ('reserved','dispatched','unknown') THEN reserved_nano "
    "WHEN status='settled' THEN MAX(0, settled_nano - refunded_nano) "
    "WHEN status='cancelled' THEN settled_nano ELSE 0 END"
)


class AuthorityError(Exception):
    pass


class UnauthorizedError(AuthorityError):
    pass


class PolicyDeniedError(AuthorityError):
    pass


class ValidationError(PolicyDeniedError, ValueError):
    pass


class BudgetExceededError(PolicyDeniedError):
    pass


class RollbackDetectedError(AuthorityError):
    pass


def _nano(val: Any, name: str, *, allow_zero: bool = True) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError(f"{name} must be finite integer nanodollars")
    if val < 0 or (not allow_zero and val == 0):
        raise ValidationError(f"{name} out of bounds")
    return val


def _ts(val: Any, name: str, *, allow_zero: bool = True) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValidationError(f"{name} must be finite number")
    if val < 0 or (not allow_zero and val == 0):
        raise ValidationError(f"{name} out of bounds")
    return float(val)


def _norm_rel(path: str) -> str:
    if ":" in path or path.startswith(("/", chr(92))) or ".." in path.replace(chr(92), "/").split("/"):
        raise ValidationError("invalid relative path")
    norm = posixpath.normpath(path.replace("\\", "/"))
    if norm in ("", ".") or norm == ".." or norm.startswith("../") or "/../" in f"/{norm}/":
        raise ValidationError(f"invalid path: {path}")
    return norm


def _files_allowed(req_files: tuple[str, ...], allowed: list[str]) -> bool:
    for item in req_files:
        norm = _norm_rel(item)
        ok = False
        for rule in allowed:
            if rule.endswith("/"):
                pref = _norm_rel(rule.rstrip("/")) + "/"
                if norm.startswith(pref):
                    ok = True
                    break
            elif norm == _norm_rel(rule):
                ok = True
                break
        if not ok:
            return False
    return True


def _canon_hash(data: dict[str, Any]) -> str:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class ActionRequest:
    role: str
    action: str
    project: str
    files: tuple[str, ...] = ()
    destination: str = ""
    data_class: str = "internal"
    cost_nanodollars: int = 0
    external: bool = False
    mutation: bool = False
    resource_usage: dict[str, int] = field(default_factory=dict)
    payer_id: str = "default"
    obligation_id: str | None = None
    retry_of: str | None = None
    planned_group_nanodollars: int | None = None
    planned_group_count: int = 1
    grouping_unclear: bool = False
    agent_id: str = "agent"
    provider: str = "local"
    task_id: str = "task"
    adapter_kind: str = "recording"
    content_digest: str = ""

    def payload_dict(self) -> dict[str, Any]:
        return {
            "agent_id":self.agent_id, "provider":self.provider,"task_id":self.task_id,
            "content_digest":self.content_digest,
            "role": self.role, "action": self.action, "project": self.project,
            "files": list(self.files), "destination": self.destination,
            "data_class": self.data_class, "cost_nanodollars": self.cost_nanodollars,
            "external": self.external, "mutation": self.mutation,
            "resource_usage": dict(self.resource_usage), "payer_id": self.payer_id,
            "obligation_id": self.obligation_id, "retry_of": self.retry_of,
            "planned_group_nanodollars": self.planned_group_nanodollars,
            "planned_group_count": self.planned_group_count,
            "grouping_unclear": self.grouping_unclear, "adapter_kind": self.adapter_kind,
        }

    def payload_hash(self) -> str:
        return _canon_hash(self.payload_dict())


@dataclass(frozen=True)
class Preview:
    request_id: str | None
    payload_hash: str
    allowed_by_grant: bool
    grant_id: str | None
    requires_approval: bool
    auto_rule_id: str | None
    reason: str
    remaining_cap_nanodollars: int | None
    commitment_id: str | None
    group_members: tuple[dict[str, Any], ...]
    group_committed_nanodollars: int


@dataclass(frozen=True)
class Reservation:
    operation_id: str
    request_id: str | None
    grant_id: str
    adapter_kind: str
    payload_hash: str
    reserved_nanodollars: int
    status: str
    approval_mode: str
    rule_id: str | None
    commitment_id: str | None
    reason: str
    remaining_cap_nanodollars: int | None


class RecordingAdapter:
    def __init__(self) -> None:
        self.recorded: list[dict[str, Any]] = []

    def record(self, reservation: Reservation, request: ActionRequest) -> dict[str, Any]:
        if reservation.adapter_kind != "recording":
            raise PolicyDeniedError("adapter_kind_mismatch")
        if reservation.status != "reserved":
            raise PolicyDeniedError("reservation_not_active")
        if reservation.payload_hash != request.payload_hash():
            raise PolicyDeniedError("payload_mismatch")
        entry = {
            "operation_id": reservation.operation_id, "action": request.action,
            "destination": request.destination, "cost_nanodollars": reservation.reserved_nanodollars,
            "payload_hash": reservation.payload_hash,
        }
        self.recorded.append(entry)
        return entry


class PolicyEngine:
    def __init__(
        self,
        db_path: str | Path,
        *,
        owner_secret: str | None = None,
        working_tree: str | Path | None = None,
        watermark_path: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        self.watermark_path = Path(watermark_path).resolve() if watermark_path else self.db_path.with_name(self.db_path.name + ".wm")
        if working_tree is not None:
            wt = Path(working_tree).resolve()
            for p in (self.db_path, self.watermark_path):
                if p.is_relative_to(wt):
                    raise AuthorityError("policy state must live outside working tree")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.watermark_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db(owner_secret)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextmanager
    def _tx(self, *, verify: bool = True) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            for i in range(50):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                        raise
                    time.sleep(0.005 * (i + 1))
            else:
                raise AuthorityError("database_busy")
            if verify:
                self._verify_wm(conn)
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_db(self, owner_secret: str | None) -> None:
        with self._tx(verify=False) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS grants(
                    grant_id TEXT PRIMARY KEY, role TEXT NOT NULL, actions_json TEXT NOT NULL,
                    project TEXT NOT NULL, files_json TEXT NOT NULL, destinations_json TEXT NOT NULL,
                    data_classes_json TEXT NOT NULL, resource_limits_json TEXT NOT NULL,
                    starts_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL,
                    allow_external INTEGER NOT NULL, allow_mutation INTEGER NOT NULL, allow_spend INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS payers(
                    payer_id TEXT PRIMARY KEY, lifetime_amount INTEGER NOT NULL, lifetime_count INTEGER NOT NULL,
                    rolling_window_s REAL NOT NULL, rolling_amount INTEGER NOT NULL, rolling_count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS spend_rules(
                    rule_id TEXT PRIMARY KEY, role TEXT NOT NULL, actions_json TEXT NOT NULL,
                    project TEXT NOT NULL, files_json TEXT NOT NULL, destinations_json TEXT NOT NULL,
                    data_classes_json TEXT NOT NULL, payer_id TEXT NOT NULL,
                    starts_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL,
                    max_single INTEGER NOT NULL, lifetime_amount INTEGER NOT NULL, lifetime_count INTEGER NOT NULL,
                    rolling_window_s REAL NOT NULL, rolling_amount INTEGER NOT NULL, rolling_count INTEGER NOT NULL,
                    near_ratio_bps INTEGER NOT NULL, max_near_count INTEGER NOT NULL, max_fan_out INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS requests(
                    request_id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, payload_json TEXT NOT NULL,
                    grant_id TEXT, commitment_id TEXT, status TEXT NOT NULL, approval_id TEXT UNIQUE,
                    decided_at REAL, reason TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operations(
                    operation_id TEXT PRIMARY KEY, request_id TEXT, grant_id TEXT NOT NULL, rule_id TEXT,
                    payer_id TEXT NOT NULL, commitment_id TEXT, agent_id TEXT NOT NULL, provider TEXT NOT NULL,
                    task_id TEXT NOT NULL, adapter_kind TEXT NOT NULL, payload_hash TEXT NOT NULL,
                    approval_mode TEXT NOT NULL, reserved_nano INTEGER NOT NULL, settled_nano INTEGER NOT NULL,
                    refunded_nano INTEGER NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL,
                    updated_at REAL NOT NULL, reason TEXT NOT NULL, in_flight_effects TEXT
                );
                CREATE TABLE IF NOT EXISTS receipts(
                    receipt_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, kind TEXT NOT NULL,
                    amount_nano INTEGER NOT NULL, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL,
                    kind TEXT NOT NULL, detail_json TEXT NOT NULL, created_at REAL NOT NULL
                );
                """
            )
            row = conn.execute("SELECT v FROM meta WHERE k='db_id'").fetchone()
            if row is None:
                if not owner_secret:
                    raise UnauthorizedError("owner_secret required to initialize engine")
                db_id = uuid.uuid4().hex
                oh = hashlib.sha256(owner_secret.encode("utf-8")).hexdigest()
                conn.executemany(
                    "INSERT INTO meta(k,v) VALUES(?,?)",
                    [("db_id", db_id), ("owner_hash", oh), ("tx_seq", "0"), ("high_water", "0"), ("emergency_stop", "0")],
                )
                if self.watermark_path.exists():
                    self._verify_wm(conn)
                else:
                    self._write_wm({"db_id": db_id, "tx_seq": 0, "high_water": 0})
            else:
                self._verify_wm(conn)
                if owner_secret is not None:
                    self._require_owner(conn, owner_secret)

    def _meta(self, conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
        r = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return r["v"] if r else default

    def _set_meta(self, conn: sqlite3.Connection, key: str, val: str) -> None:
        conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, val))

    def _require_owner(self, conn: sqlite3.Connection, token: str | None) -> None:
        if not isinstance(token, str) or not token:
            raise UnauthorizedError("owner_token required")
        cand = hashlib.sha256(token.encode("utf-8")).hexdigest()
        stored = self._meta(conn, "owner_hash", "") or ""
        if not hmac.compare_digest(cand, stored):
            raise UnauthorizedError("invalid owner_token")

    def _total_liability(self, conn: sqlite3.Connection) -> int:
        r = conn.execute(f"SELECT COALESCE(SUM({_LIAB_SQL}),0) AS s FROM operations").fetchone()
        return int(r["s"])

    def _cap(self, conn: sqlite3.Connection) -> int | None:
        v = self._meta(conn, "lifetime_cap")
        return None if v is None else int(v)

    def _verify_wm(self, conn: sqlite3.Connection) -> None:
        if not self.watermark_path.exists():
            raise RollbackDetectedError("Missing owner watermark")
        wm = json.loads(self.watermark_path.read_text("utf-8"))
        db_id = self._meta(conn, "db_id")
        seq = int(self._meta(conn, "tx_seq", "0") or 0)
        hw = int(self._meta(conn, "high_water", "0") or 0)
        if wm.get("db_id") != db_id or seq < int(wm.get("tx_seq", 0)) or hw < int(wm.get("high_water", 0)):
            raise RollbackDetectedError("database rollback or older backup detected")

    def _write_wm(self, data: dict[str, Any]) -> None:
        tmp = self.watermark_path.with_name(f"{self.watermark_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), "utf-8")
        os.replace(tmp, self.watermark_path)

    def _bump_wm(self, conn: sqlite3.Connection) -> None:
        seq = int(self._meta(conn, "tx_seq", "0") or 0) + 1
        hw = max(int(self._meta(conn, "high_water", "0") or 0), self._total_liability(conn))
        self._set_meta(conn, "tx_seq", str(seq))
        self._set_meta(conn, "high_water", str(hw))
        self._write_wm({"db_id": self._meta(conn, "db_id"), "tx_seq": seq, "high_water": hw})

    def _log(self, conn: sqlite3.Connection, op_id: str, kind: str, detail: dict[str, Any], ts: float) -> None:
        conn.execute(
            "INSERT INTO events(operation_id,kind,detail_json,created_at) VALUES(?,?,?,?)",
            (op_id, kind, json.dumps(detail, sort_keys=True), ts),
        )

    def _validate_req(self, req: ActionRequest) -> None:
        _nano(req.cost_nanodollars, "cost_nanodollars")
        if req.planned_group_nanodollars is not None:
            _nano(req.planned_group_nanodollars, "planned_group_nanodollars")
        _nano(req.planned_group_count, "planned_group_count", allow_zero=False)
        for k, v in req.resource_usage.items():
            _nano(v, f"resource_usage.{k}")
        if req.adapter_kind not in ("recording", "real"):
            raise ValidationError("unsupported adapter_kind")

    def create_grant(
        self, owner_token: str, *, role: str, actions: tuple[str, ...] | list[str], project: str,
        files: tuple[str, ...] | list[str] = (), destinations: tuple[str, ...] | list[str] = (),
        data_classes: tuple[str, ...] | list[str] = ("internal",),
        resource_limits: dict[str, int] | None = None, starts_at: float = 0.0, expires_at: float,
        allow_external: bool = False, allow_mutation: bool = False, allow_spend: bool = False,
    ) -> str:
        s, e = _ts(starts_at, "starts_at"), _ts(expires_at, "expires_at", allow_zero=False)
        if e <= s:
            raise ValidationError("expires_at must be > starts_at")
        rl = {k: _nano(v, f"resource_limits.{k}") for k, v in (resource_limits or {}).items()}
        gid = "gr_" + uuid.uuid4().hex[:12]
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            conn.execute(
                "INSERT INTO grants VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?,?,?)",
                (gid, role, json.dumps(list(actions)), project, json.dumps(list(files)),
                 json.dumps(list(destinations)), json.dumps(list(data_classes)), json.dumps(rl),
                 s, e, int(bool(allow_external)), int(bool(allow_mutation)), int(bool(allow_spend))),
            )
            self._bump_wm(conn)
        return gid

    def revoke_grant(self, owner_token: str, grant_id: str, *, now: float | None = None) -> None:
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            cur = conn.execute("UPDATE grants SET revoked_at=? WHERE grant_id=?", (ts, grant_id))
            if cur.rowcount == 0:
                raise PolicyDeniedError("unknown_grant")
            self._bump_wm(conn)

    def set_emergency_stop(self, owner_token: str, active: bool) -> None:
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            self._set_meta(conn, "emergency_stop", "1" if active else "0")
            self._bump_wm(conn)

    def set_lifetime_cap(self, owner_token: str, cap_nanodollars: int) -> None:
        cap = _nano(cap_nanodollars, "lifetime_cap")
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            self._set_meta(conn, "lifetime_cap", str(cap))
            self._bump_wm(conn)

    def set_payer_limits(
        self, owner_token: str, payer_id: str, *, lifetime_amount: int, lifetime_count: int,
        rolling_window_s: float, rolling_amount: int, rolling_count: int,
    ) -> None:
        la = _nano(lifetime_amount, "lifetime_amount")
        lc = _nano(lifetime_count, "lifetime_count", allow_zero=False)
        rw = _ts(rolling_window_s, "rolling_window_s", allow_zero=False)
        ra = _nano(rolling_amount, "rolling_amount")
        rc = _nano(rolling_count, "rolling_count", allow_zero=False)
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            conn.execute(
                "INSERT INTO payers VALUES(?,?,?,?,?,?) ON CONFLICT(payer_id) DO UPDATE SET "
                "lifetime_amount=excluded.lifetime_amount, lifetime_count=excluded.lifetime_count, "
                "rolling_window_s=excluded.rolling_window_s, rolling_amount=excluded.rolling_amount, "
                "rolling_count=excluded.rolling_count",
                (payer_id, la, lc, rw, ra, rc),
            )
            self._bump_wm(conn)

    def create_spend_rule(
        self, owner_token: str, *, role: str, actions: tuple[str, ...] | list[str], project: str,
        files: tuple[str, ...] | list[str] = (), destinations: tuple[str, ...] | list[str] = (),
        data_classes: tuple[str, ...] | list[str] = ("internal",), payer_id: str = "default",
        starts_at: float = 0.0, expires_at: float, max_single_nanodollars: int,
        lifetime_amount: int, lifetime_count: int, rolling_window_s: float,
        rolling_amount: int, rolling_count: int, near_ratio_bps: int = 8000,
        max_near_count: int = 2, max_fan_out: int = 5,
    ) -> str:
        s, e = _ts(starts_at, "starts_at"), _ts(expires_at, "expires_at", allow_zero=False)
        if e <= s:
            raise ValidationError("expires_at must be > starts_at")
        ms = _nano(max_single_nanodollars, "max_single_nanodollars", allow_zero=False)
        la, lc = _nano(lifetime_amount, "lifetime_amount", allow_zero=False), _nano(lifetime_count, "lifetime_count", allow_zero=False)
        rw = _ts(rolling_window_s, "rolling_window_s", allow_zero=False)
        ra, rc = _nano(rolling_amount, "rolling_amount", allow_zero=False), _nano(rolling_count, "rolling_count", allow_zero=False)
        nr = _nano(near_ratio_bps, "near_ratio_bps", allow_zero=False)
        if nr > 10000:
            raise ValidationError("near_ratio_bps <= 10000")
        mn, mf = _nano(max_near_count, "max_near_count", allow_zero=False), _nano(max_fan_out, "max_fan_out", allow_zero=False)
        rid = "sr_" + uuid.uuid4().hex[:12]
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            conn.execute(
                "INSERT INTO spend_rules VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?)",
                (rid, role, json.dumps(list(actions)), project, json.dumps(list(files)),
                 json.dumps(list(destinations)), json.dumps(list(data_classes)), payer_id,
                 s, e, ms, la, lc, rw, ra, rc, nr, mn, mf),
            )
            self._bump_wm(conn)
        return rid

    def revoke_spend_rule(self, owner_token: str, rule_id: str, *, now: float | None = None) -> None:
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            conn.execute("UPDATE spend_rules SET revoked_at=? WHERE rule_id=?", (ts, rule_id))
            self._bump_wm(conn)

    def _find_grant(self, conn: sqlite3.Connection, req: ActionRequest, ts: float) -> str | None:
        rows = conn.execute(
            "SELECT * FROM grants WHERE role=? AND project=? AND revoked_at IS NULL AND starts_at<=? AND expires_at>?",
            (req.role, req.project, ts, ts),
        ).fetchall()
        for r in rows:
            if req.action not in json.loads(r["actions_json"]):
                continue
            if req.data_class not in json.loads(r["data_classes_json"]):
                continue
            if req.destination and req.destination not in json.loads(r["destinations_json"]):
                continue
            if req.files and not _files_allowed(req.files, json.loads(r["files_json"])):
                continue
            if req.external and not r["allow_external"]:
                continue
            if req.mutation and not r["allow_mutation"]:
                continue
            if req.cost_nanodollars > 0 and not r["allow_spend"]:
                continue
            limits = json.loads(r["resource_limits_json"])
            if any(k not in limits or v > limits[k] for k, v in req.resource_usage.items()):
                continue
            return str(r["grant_id"])
        return None

    def _resolve_commitment(self, conn: sqlite3.Connection, req: ActionRequest) -> str | None:
        if req.retry_of:
            row = conn.execute("SELECT commitment_id FROM operations WHERE operation_id=?", (req.retry_of,)).fetchone()
            if not row:
                raise PolicyDeniedError("unknown_retry_source")
            return str(row["commitment_id"] or req.retry_of)
        return req.obligation_id

    def _group_info(self, conn: sqlite3.Connection, cid: str | None) -> tuple[list[dict[str, Any]], int, int]:
        if not cid:
            return [], 0, 0
        rows = conn.execute(
            f"SELECT operation_id,agent_id,provider,task_id,status,reserved_nano,settled_nano,refunded_nano,created_at,({_LIAB_SQL}) AS liab "
            "FROM operations WHERE commitment_id=? ORDER BY created_at ASC",
            (cid,),
        ).fetchall()
        members = [dict(r) for r in rows]
        active = [r for r in members if r["status"] != "failed"]
        return members, sum(int(r["liab"]) for r in active), len(active)

    def _eval_auto(self, conn: sqlite3.Connection, req: ActionRequest, cid: str | None, ts: float) -> tuple[str | None, str]:
        if req.grouping_unclear or not cid:
            return None, "unclear_grouping"
        rows = conn.execute(
            "SELECT * FROM spend_rules WHERE role=? AND project=? AND payer_id=? AND revoked_at IS NULL AND starts_at<=? AND expires_at>?",
            (req.role, req.project, req.payer_id, ts, ts),
        ).fetchall()
        _, grp_nano, grp_cnt = self._group_info(conn, cid)
        cost = req.cost_nanodollars
        proj_nano = max(grp_nano + cost, req.planned_group_nanodollars or 0)
        proj_cnt = max(grp_cnt + 1, req.planned_group_count)
        last_reason = "no_matching_spend_rule"
        payer = conn.execute("SELECT * FROM payers WHERE payer_id=?", (req.payer_id,)).fetchone()
        for r in rows:
            if req.action not in json.loads(r["actions_json"]):
                continue
            if req.data_class not in json.loads(r["data_classes_json"]):
                continue
            if req.destination and req.destination not in json.loads(r["destinations_json"]):
                continue
            if req.files and not _files_allowed(req.files, json.loads(r["files_json"])):
                continue
            ms = int(r["max_single"])
            if cost >= ms:
                last_reason = "threshold_exceeded"
                continue
            if proj_nano >= ms:
                last_reason = "group_threshold_exceeded"
                continue
            if proj_cnt > int(r["max_fan_out"]):
                last_reason = "fan_out_exceeded"
                continue
            rid = str(r["rule_id"])
            rl_row = conn.execute(
                f"SELECT COALESCE(SUM({_LIAB_SQL}),0) AS s, COUNT(*) AS c FROM operations WHERE rule_id=? AND status!='failed'", (rid,)
            ).fetchone()
            if int(rl_row["s"]) + cost > int(r["lifetime_amount"]) or int(rl_row["c"]) + 1 > int(r["lifetime_count"]):
                last_reason = "rule_lifetime_exceeded"
                continue
            win = ts - float(r["rolling_window_s"])
            rr_row = conn.execute(
                f"SELECT COALESCE(SUM({_LIAB_SQL}),0) AS s, COUNT(*) AS c FROM operations WHERE rule_id=? AND status!='failed' AND created_at>=?",
                (rid, win),
            ).fetchone()
            if int(rr_row["s"]) + cost > int(r["rolling_amount"]) or int(rr_row["c"]) + 1 > int(r["rolling_count"]):
                last_reason = "rule_rolling_exceeded"
                continue
            if cost * 10000 >= ms * int(r["near_ratio_bps"]):
                nc = conn.execute(
                    "SELECT COUNT(*) AS c FROM operations WHERE rule_id=? AND status!='failed' AND created_at>=? AND reserved_nano*10000>=?",
                    (rid, win, ms * int(r["near_ratio_bps"])),
                ).fetchone()
                if int(nc["c"]) + 1 > int(r["max_near_count"]):
                    last_reason = "near_threshold_limit"
                    continue
            if payer is not None:
                pl = conn.execute(
                    f"SELECT COALESCE(SUM({_LIAB_SQL}),0) AS s, COUNT(*) AS c FROM operations WHERE payer_id=? AND status!='failed'",
                    (req.payer_id,),
                ).fetchone()
                pr = conn.execute(
                    f"SELECT COALESCE(SUM({_LIAB_SQL}),0) AS s, COUNT(*) AS c FROM operations WHERE payer_id=? AND status!='failed' AND created_at>=?",
                    (req.payer_id, ts - float(payer["rolling_window_s"])),
                ).fetchone()
                if (int(pl["s"]) + cost > int(payer["lifetime_amount"]) or int(pl["c"]) + 1 > int(payer["lifetime_count"])
                        or int(pr["s"]) + cost > int(payer["rolling_amount"]) or int(pr["c"]) + 1 > int(payer["rolling_count"])):
                    last_reason = "payer_limit_exceeded"
                    continue
            return rid, "auto_approved"
        return None, last_reason

    def _eval(self, conn: sqlite3.Connection, req: ActionRequest, ts: float, req_id: str | None) -> Preview:
        self._validate_req(req)
        ph = req.payload_hash()
        cap, used = self._cap(conn), self._total_liability(conn)
        rem = None if cap is None else max(0, cap - used)
        cid = self._resolve_commitment(conn, req)
        members, grp_nano, _ = self._group_info(conn, cid)
        if self._meta(conn, "emergency_stop") == "1":
            return Preview(req_id, ph, False, None, True, None, "emergency_stop_active", rem, cid, tuple(members), grp_nano)
        gid = self._find_grant(conn, req, ts)
        if not gid:
            return Preview(req_id, ph, False, None, True, None, "no_matching_grant", rem, cid, tuple(members), grp_nano)
        if req.cost_nanodollars == 0:
            return Preview(req_id, ph, True, gid, False, None, "grant_free", rem, cid, tuple(members), grp_nano)
        if cap is None:
            return Preview(req_id, ph, True, gid, True, None, "lifetime_cap_unset", None, cid, tuple(members), grp_nano)
        if used + req.cost_nanodollars > cap:
            return Preview(req_id, ph, True, gid, True, None, "lifetime_cap_exceeded", rem, cid, tuple(members), grp_nano)
        rid, reason = self._eval_auto(conn, req, cid, ts)
        return Preview(req_id, ph, True, gid, rid is None, rid, reason, rem, cid, tuple(members), grp_nano)

    def preview(self, req: ActionRequest, *, now: float | None = None) -> Preview:
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            return self._eval(conn, req, ts, None)

    def preview_plan(self, requests: list[ActionRequest], *, now: float | None = None) -> list[Preview]:
        ts = _ts(time.time() if now is None else now, "now")
        totals: dict[str, int] = {}
        counts: dict[str, int] = {}
        for r in requests:
            if r.obligation_id:
                totals[r.obligation_id] = totals.get(r.obligation_id, 0) + _nano(r.cost_nanodollars, "cost")
                counts[r.obligation_id] = counts.get(r.obligation_id, 0) + 1
        out: list[Preview] = []
        with self._tx() as conn:
            for r in requests:
                if r.obligation_id:
                    r2 = ActionRequest(**{**r.__dict__,
                        "planned_group_nanodollars": max(r.planned_group_nanodollars or 0, totals[r.obligation_id]),
                        "planned_group_count": max(r.planned_group_count, counts[r.obligation_id])})
                else:
                    r2 = r
                out.append(self._eval(conn, r2, ts, None))
        return out

    def submit_request(self, req: ActionRequest, *, now: float | None = None) -> Preview:
        ts = _ts(time.time() if now is None else now, "now")
        rid = "req_" + uuid.uuid4().hex[:12]
        with self._tx() as conn:
            pv = self._eval(conn, req, ts, rid)
            conn.execute(
                "INSERT INTO requests VALUES(?,?,?,?,?,'pending',NULL,NULL,?)",
                (rid, pv.payload_hash, json.dumps(req.payload_dict(), sort_keys=True), pv.grant_id, pv.commitment_id, pv.reason),
            )
            self._bump_wm(conn)
            return pv

    def approve_request(self, owner_token: str, request_id: str, *, now: float | None = None) -> str:
        ts = _ts(time.time() if now is None else now, "now")
        aid = "apr_" + uuid.uuid4().hex[:16]
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            row = conn.execute("SELECT status FROM requests WHERE request_id=?", (request_id,)).fetchone()
            if not row or row["status"] != "pending":
                raise PolicyDeniedError("request_not_pending")
            conn.execute("UPDATE requests SET status='approved', approval_id=?, decided_at=? WHERE request_id=?", (aid, ts, request_id))
            self._bump_wm(conn)
        return aid

    def deny_request(self, owner_token: str, request_id: str, *, reason: str = "denied_by_owner", now: float | None = None) -> None:
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            self._require_owner(conn, owner_token)
            conn.execute("UPDATE requests SET status='denied', decided_at=?, reason=? WHERE request_id=?", (ts, reason, request_id))
            self._bump_wm(conn)

    def reserve(
        self, req: ActionRequest, *, request_id: str | None = None, approval_id: str | None = None, now: float | None = None
    ) -> Reservation:
        ts = _ts(time.time() if now is None else now, "now")
        self._validate_req(req)
        ph = req.payload_hash()
        op_id = "op_" + uuid.uuid4().hex[:12]
        with self._tx() as conn:
            if self._meta(conn, "emergency_stop") == "1":
                raise PolicyDeniedError("emergency_stop_active")
            gid = self._find_grant(conn, req, ts)
            if not gid:
                raise PolicyDeniedError("no_matching_grant")
            cid = self._resolve_commitment(conn, req)
            cap, used = self._cap(conn), self._total_liability(conn)
            rule_id: str | None = None
            if approval_id is not None:
                row = conn.execute("SELECT * FROM requests WHERE approval_id=?", (approval_id,)).fetchone()
                if not row or (request_id and row["request_id"] != request_id):
                    raise PolicyDeniedError("unknown_approval")
                if row["status"] != "approved":
                    raise PolicyDeniedError("approval_already_used")
                if row["payload_hash"] != ph:
                    raise PolicyDeniedError("payload_mismatch")
                if req.cost_nanodollars > 0:
                    if cap is None:
                        raise BudgetExceededError("lifetime_cap_unset")
                    if used + req.cost_nanodollars > cap:
                        raise BudgetExceededError("lifetime_cap_exceeded")
                conn.execute("UPDATE requests SET status='consumed' WHERE approval_id=?", (approval_id,))
                mode, reason = "explicit", "explicit_owner_approval"
                request_id = str(row["request_id"])
            elif req.cost_nanodollars == 0:
                mode, reason = "grant_free", "grant_free"
            else:
                if cap is None:
                    raise BudgetExceededError("lifetime_cap_unset")
                if used + req.cost_nanodollars > cap:
                    raise BudgetExceededError("lifetime_cap_exceeded")
                rule_id, reason = self._eval_auto(conn, req, cid, ts)
                if not rule_id:
                    raise PolicyDeniedError(reason)
                mode = "auto_rule"
            conn.execute(
                "INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,'reserved',?,?,?,NULL)",
                (op_id, request_id, gid, rule_id, req.payer_id, cid, req.agent_id, req.provider,
                 req.task_id, req.adapter_kind, ph, mode, req.cost_nanodollars, ts, ts, reason),
            )
            self._log(conn, op_id, "reserved", {"reserved_nano": req.cost_nanodollars, "mode": mode, "rule_id": rule_id}, ts)
            self._bump_wm(conn)
            rem = None if cap is None else max(0, cap - self._total_liability(conn))
            return Reservation(op_id, request_id, gid, req.adapter_kind, ph, req.cost_nanodollars, "reserved", mode, rule_id, cid, reason, rem)

    def mark_dispatched(self, operation_id: str, *, detail: dict[str, Any] | None = None, now: float | None = None) -> dict[str, Any]:
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if not row or row["status"] != "reserved":
                raise PolicyDeniedError("operation_not_reserved")
            if self._meta(conn, "emergency_stop") == "1":
                raise PolicyDeniedError("emergency_stop_active")
            if not conn.execute("SELECT 1 FROM grants WHERE grant_id=? AND revoked_at IS NULL AND starts_at<=? AND expires_at>?",(row["grant_id"],ts,ts)).fetchone():
                raise PolicyDeniedError("grant_inactive")
            if row["rule_id"] and not conn.execute("SELECT 1 FROM spend_rules WHERE rule_id=? AND revoked_at IS NULL AND starts_at<=? AND expires_at>?",(row["rule_id"],ts,ts)).fetchone():
                raise PolicyDeniedError("rule_inactive")
            if row["reserved_nano"] and self._total_liability(conn) > (self._cap(conn) or 0):
                raise BudgetExceededError("lifetime_cap_exceeded")
            conn.execute("UPDATE operations SET status='dispatched', updated_at=? WHERE operation_id=?", (ts, operation_id))
            self._log(conn, operation_id, "dispatched", detail or {}, ts)
            self._bump_wm(conn)
            return self._op_dict(conn, operation_id)

    def record_receipt(
        self, operation_id: str, receipt_id: str, amount_nanodollars: int, *, kind: str = "settlement", now: float | None = None
    ) -> dict[str, Any]:
        ts = _ts(time.time() if now is None else now, "now")
        amt = _nano(amount_nanodollars, "amount_nanodollars")
        if kind not in ("settlement", "refund"):
            raise ValidationError("invalid receipt kind")
        with self._tx() as conn:
            dup = conn.execute("SELECT operation_id,kind,amount_nano FROM receipts WHERE receipt_id=?", (receipt_id,)).fetchone()
            if dup:
                if (dup["operation_id"],dup["kind"],dup["amount_nano"]) != (operation_id,kind,amt):
                    raise PolicyDeniedError("receipt_id_reused")
                return self._op_dict(conn, operation_id)
            op = conn.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if not op:
                raise PolicyDeniedError("unknown_operation")
            if kind == "settlement":
                if op["status"] not in ("reserved", "dispatched", "unknown", "cancelled"):
                    raise PolicyDeniedError("cannot_settle_status")
                conn.execute("UPDATE operations SET status='settled', settled_nano=?, updated_at=? WHERE operation_id=?", (amt, ts, operation_id))
            else:
                if op["status"] != "settled":
                    raise PolicyDeniedError("refund_requires_settled")
                if int(op["refunded_nano"]) + amt > int(op["settled_nano"]):
                    raise PolicyDeniedError("refund_exceeds_settled")
                conn.execute("UPDATE operations SET refunded_nano=refunded_nano+?, updated_at=? WHERE operation_id=?", (amt, ts, operation_id))
            conn.execute("INSERT INTO receipts VALUES(?,?,?,?,?)", (receipt_id, operation_id, kind, amt, ts))
            self._log(conn, operation_id, f"receipt_{kind}", {"receipt_id": receipt_id, "amount_nano": amt}, ts)
            self._bump_wm(conn)
            return self._op_dict(conn, operation_id)

    def mark_unknown(self, operation_id: str, *, reason: str = "unknown_outcome", now: float | None = None) -> dict[str, Any]:
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            op = conn.execute("SELECT status FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if not op or op["status"] not in ("reserved", "dispatched"):
                raise PolicyDeniedError("cannot_mark_unknown")
            conn.execute("UPDATE operations SET status='unknown', updated_at=?, reason=? WHERE operation_id=?", (ts, reason, operation_id))
            self._log(conn, operation_id, "unknown", {"reason": reason}, ts)
            self._bump_wm(conn)
            return self._op_dict(conn, operation_id)

    def cancel_reservation(
        self, operation_id: str, *, in_flight_effects: dict[str, Any] | None = None,
        retained_nanodollars: int | None = None, now: float | None = None,
    ) -> dict[str, Any]:
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            op = conn.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if not op or op["status"] not in ("reserved", "dispatched"):
                raise PolicyDeniedError("cannot_cancel")
            ret = int(op["reserved_nano"]) if (retained_nanodollars is None and op["status"] == "dispatched") else _nano(retained_nanodollars or 0, "retained_nanodollars")
            eff = json.dumps(in_flight_effects or {}, sort_keys=True)
            conn.execute(
                "UPDATE operations SET status='cancelled', settled_nano=?, in_flight_effects=?, updated_at=? WHERE operation_id=?",
                (ret, eff, ts, operation_id),
            )
            self._log(conn, operation_id, "cancelled", {"retained_nano": ret, "in_flight_effects": in_flight_effects or {}}, ts)
            self._bump_wm(conn)
            return self._op_dict(conn, operation_id)

    def recover_operation(
        self, operation_id: str, *, confirmed_unused: bool = False,
        receipt_id: str | None = None, settled_nanodollars: int | None = None, now: float | None = None,
    ) -> dict[str, Any]:
        if receipt_id is not None:
            return self.record_receipt(operation_id, receipt_id, _nano(settled_nanodollars, "settled_nanodollars"), kind="settlement", now=now)
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            op = conn.execute("SELECT status FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if not op:
                raise PolicyDeniedError("unknown_operation")
            if confirmed_unused:
                if op["status"] != "reserved":
                    raise PolicyDeniedError("only_undispatched_can_abort")
                conn.execute("UPDATE operations SET status='failed', updated_at=?, reason='aborted_before_dispatch' WHERE operation_id=?", (ts, operation_id))
                self._log(conn, operation_id, "recovered_unused", {}, ts)
            else:
                conn.execute("UPDATE operations SET status='unknown', updated_at=?, reason='recovery_pending_receipt' WHERE operation_id=?", (ts, operation_id))
                self._log(conn, operation_id, "recovered_unknown", {}, ts)
            self._bump_wm(conn)
            return self._op_dict(conn, operation_id)

    def _op_dict(self, conn: sqlite3.Connection, op_id: str) -> dict[str, Any]:
        row = conn.execute(f"SELECT *, ({_LIAB_SQL}) AS liability_nano FROM operations WHERE operation_id=?", (op_id,)).fetchone()
        if not row:
            raise PolicyDeniedError("unknown_operation")
        d = dict(row)
        d["in_flight_effects"] = json.loads(d["in_flight_effects"]) if d["in_flight_effects"] else None
        d["receipts"] = [dict(r) for r in conn.execute("SELECT * FROM receipts WHERE operation_id=?", (op_id,)).fetchall()]
        d["events"] = [dict(r) for r in conn.execute("SELECT * FROM events WHERE operation_id=? ORDER BY event_id", (op_id,)).fetchall()]
        return d

    def inspect_budget(self) -> dict[str, Any]:
        with self._tx() as conn:
            cap, used = self._cap(conn), self._total_liability(conn)
            return {"lifetime_cap_nanodollars": cap, "total_liability_nanodollars": used,
                    "remaining_nanodollars": None if cap is None else max(0, cap - used),
                    "emergency_stop": self._meta(conn, "emergency_stop") == "1"}

    def inspect_operation(self, operation_id: str) -> dict[str, Any]:
        with self._tx() as conn:
            return self._op_dict(conn, operation_id)

    def inspect_obligation(self, commitment_id: str) -> dict[str, Any]:
        with self._tx() as conn:
            members, total, cnt = self._group_info(conn, commitment_id)
            cap, used = self._cap(conn), self._total_liability(conn)
            return {"commitment_id": commitment_id, "members": members, "member_count": cnt,
                    "total_liability_nanodollars": total,
                    "remaining_cap_nanodollars": None if cap is None else max(0, cap - used)}

    def inspect_request(self, request_id: str) -> dict[str, Any]:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM requests WHERE request_id=?", (request_id,)).fetchone()
            if not row:
                raise PolicyDeniedError("unknown_request")
            members, total, _ = self._group_info(conn, row["commitment_id"])
            cap, used = self._cap(conn), self._total_liability(conn)
            return {**dict(row), "group_members": members, "group_committed_nanodollars": total,
                    "remaining_cap_nanodollars": None if cap is None else max(0, cap - used)}

    def inspect_rule(self, rule_id: str, *, now: float | None = None) -> dict[str, Any]:
        ts = _ts(time.time() if now is None else now, "now")
        with self._tx() as conn:
            r = conn.execute("SELECT * FROM spend_rules WHERE rule_id=?", (rule_id,)).fetchone()
            if not r:
                raise PolicyDeniedError("unknown_rule")
            lt = conn.execute(f"SELECT COALESCE(SUM({_LIAB_SQL}),0) AS s, COUNT(*) AS c FROM operations WHERE rule_id=? AND status!='failed'", (rule_id,)).fetchone()
            rl = conn.execute(f"SELECT COALESCE(SUM({_LIAB_SQL}),0) AS s, COUNT(*) AS c FROM operations WHERE rule_id=? AND status!='failed' AND created_at>=?", (rule_id, ts - float(r["rolling_window_s"]))).fetchone()
            return {"rule_id": rule_id, "remaining_lifetime_nanodollars": max(0, int(r["lifetime_amount"]) - int(lt["s"])),
                    "remaining_lifetime_count": max(0, int(r["lifetime_count"]) - int(lt["c"])),
                    "remaining_rolling_nanodollars": max(0, int(r["rolling_amount"]) - int(rl["s"])),
                    "remaining_rolling_count": max(0, int(r["rolling_count"]) - int(rl["c"]))}
