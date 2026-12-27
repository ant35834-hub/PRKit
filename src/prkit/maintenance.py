from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
import json, os, tempfile, sqlite3, time, uuid, math
from contextlib import contextmanager

class MaintenanceError(Exception): pass
class AuthorizationError(MaintenanceError): pass
class StaleClaimError(MaintenanceError): pass
class NotFoundError(MaintenanceError): pass

@dataclass(frozen=True)
class Mandate:
    mandate_id: str
    project_id: str
    allowed_kinds: tuple[str, ...]
    max_items: int
    expires_at: float | None
    status: str
    approved_by: str
    used_count: int
    updated_at: float
    note: str = ""

@dataclass(frozen=True)
class WorkItem:
    item_id: str
    mandate_id: str
    project_id: str
    kind: str
    summary: str
    payload: dict[str, Any]
    idempotency_key: str | None
    status: str
    attempt: int
    controller_id: str | None
    lease_token: int
    lease_expires_at: float | None
    result: str | None
    updated_at: float

@dataclass(frozen=True)
class AuditEvent:
    seq: int
    at: float
    action: str
    project_id: str | None
    target_id: str
    detail: str

def _text(val: str, name: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise MaintenanceError(f"{name} must be a non-empty string")
    return val.strip()

def _payload(data: dict[str, Any] | None) -> dict[str, Any]:
    obj = {} if data is None else data
    if not isinstance(obj, dict):
        raise MaintenanceError("payload must be a dict")
    try:
        return json.loads(json.dumps(obj, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise MaintenanceError(f"payload must be JSON-serializable: {exc}") from exc

def _kinds(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise MaintenanceError("allowed_kinds must be an iterable of strings")
    out = tuple(sorted({_text(v, "kind") for v in values}))
    if not out:
        raise MaintenanceError("allowed_kinds must not be empty")
    return out

def _mandate(row: dict[str, Any]) -> Mandate:
    return Mandate(**{**row, "allowed_kinds": tuple(row["allowed_kinds"])})

def _item(row: dict[str, Any]) -> WorkItem:
    return WorkItem(**{**row, "payload": json.loads(json.dumps(row["payload"], allow_nan=False))})

class MandateManager:
    def __init__(self, state_path: str | Path, *, clock: Callable[[], float] = time.time, default_lease_seconds: float = 300.0) -> None:
        if isinstance(default_lease_seconds, bool) or default_lease_seconds <= 0:
            raise MaintenanceError("default_lease_seconds must be positive")
        self.state_path, self._clock = Path(state_path), clock
        self._lease = float(default_lease_seconds)
        self.state_path.parent.mkdir(parents=True,exist_ok=True)

    @contextmanager
    def _guard(self):
        lock = sqlite3.connect(str(self.state_path)+".lock",timeout=10)
        try:
            lock.execute("BEGIN IMMEDIATE")
            yield
        finally:
            lock.close()

    def _load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"version": 1, "stopped": False, "stop_reason": "", "seq": 1, "mandates": {}, "items": {}, "order": [], "audit": []}
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MaintenanceError(f"cannot read state: {exc}") from exc
        if not isinstance(state, dict) or state.get("version") != 1 or not {"mandates", "items", "order", "audit"} <= state.keys():
            raise MaintenanceError("corrupt or unsupported maintenance state")
        return state

    def _save(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        blob = json.dumps(state, sort_keys=True, indent=2, allow_nan=False).encode("utf-8")
        fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, prefix=".tmp-maint-", suffix=".json")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob); fh.flush(); os.fsync(fh.fileno())
            os.replace(tmp, self.state_path)
        except BaseException:
            if os.path.exists(tmp): os.unlink(tmp)
            raise

    def _audit(self, state: dict[str, Any], action: str, project_id: str | None, target_id: str, detail: str = "") -> None:
        state["audit"].append({"seq": state["seq"], "at": self._clock(), "action": action, "project_id": project_id, "target_id": target_id, "detail": detail})
        state["seq"] += 1

    def _row(self, state: dict[str, Any], bucket: str, key: str, project_id: str | None) -> dict[str, Any]:
        row = state[bucket].get(key)
        if row is None or (project_id is not None and row["project_id"] != project_id):
            raise NotFoundError(f"{key} not found")
        return row

    def _check_active(self, row: dict[str, Any], now: float, *, kind: str | None = None, quota: bool = False) -> None:
        if row["status"] != "active": raise AuthorizationError(f"mandate {row['mandate_id']} is {row['status']}")
        if row["expires_at"] is not None and row["expires_at"] <= now: raise AuthorizationError(f"mandate {row['mandate_id']} expired")
        if kind is not None and kind not in row["allowed_kinds"]: raise AuthorizationError(f"kind {kind!r} not authorized")
        if quota and row["used_count"] >= row["max_items"]: raise AuthorizationError(f"mandate {row['mandate_id']} quota exhausted")

    def _claim_row(self, state: dict[str, Any], row: dict[str, Any], mrow: dict[str, Any], controller: str, now: float, lease_seconds: float | None) -> WorkItem:
        raw_ttl = self._lease if lease_seconds is None else lease_seconds
        if isinstance(raw_ttl, bool) or raw_ttl <= 0: raise MaintenanceError("lease_seconds must be positive")
        self._check_active(mrow, now, kind=row["kind"])
        row.update(status="claimed", attempt=row["attempt"] + 1, controller_id=controller, lease_token=row["lease_token"] + 1, lease_expires_at=now + float(raw_ttl), updated_at=now)
        self._audit(state, "item_claimed", row["project_id"], row["item_id"], f"{controller}#{row['lease_token']}")
        self._save(state)
        return _item(row)

    def _finish(self, item_id: str, project_id: str, controller_id: str, lease_token: int, status: str, result: str) -> WorkItem:
        project_id, controller_id = _text(project_id, "project_id"), _text(controller_id, "controller_id")
        with self._guard():
            state, now = self._load(), self._clock()
            row = self._row(state, "items", item_id, project_id)
            if row["status"] != "claimed" or row["controller_id"] != controller_id or row["lease_token"] != lease_token:
                raise StaleClaimError(f"stale or invalid claim for {item_id}")
            if row["lease_expires_at"] is not None and row["lease_expires_at"] <= now:
                raise StaleClaimError(f"lease expired for {item_id}")
            row.update(status=status, lease_expires_at=None, result=result, updated_at=now)
            self._audit(state, f"item_{status}", project_id, item_id, result)
            self._save(state)
            return _item(row)

    def create_mandate(self, project_id: str, allowed_kinds: Iterable[str], *, max_items: int, approved_by: str, expires_at: float | None = None, note: str = "", mandate_id: str | None = None) -> Mandate:
        project_id, approved_by, kinds = _text(project_id, "project_id"), _text(approved_by, "approved_by"), _kinds(allowed_kinds)
        if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1: raise MaintenanceError("max_items must be >= 1")
        mid = f"mnd-{uuid.uuid4().hex[:12]}" if mandate_id is None else _text(mandate_id, "mandate_id")
        with self._guard():
            state, now = self._load(), self._clock()
            if mid in state["mandates"]: raise MaintenanceError(f"mandate {mid} already exists")
            if expires_at is not None and (isinstance(expires_at, bool) or not math.isfinite(float(expires_at)) or float(expires_at) <= now): raise MaintenanceError("expires_at must be in the future")
            row = {"mandate_id": mid, "project_id": project_id, "allowed_kinds": list(kinds), "max_items": max_items, "expires_at": None if expires_at is None else float(expires_at), "status": "active", "approved_by": approved_by, "used_count": 0, "updated_at": now, "note": note}
            state["mandates"][mid] = row
            self._audit(state, "mandate_created", project_id, mid, approved_by)
            self._save(state)
            return _mandate(row)

    def get_mandate(self, mandate_id: str, *, project_id: str | None = None) -> Mandate:
        with self._guard(): return _mandate(self._row(self._load(), "mandates", mandate_id, project_id))

    def list_mandates(self, *, project_id: str | None = None, status: str | None = None) -> list[Mandate]:
        with self._guard():
            return [_mandate(r) for r in self._load()["mandates"].values() if (project_id is None or r["project_id"] == project_id) and (status is None or r["status"] == status)]

    def _set_mandate(self, mandate_id: str, project_id: str, target: str, reason: str) -> Mandate:
        project_id = _text(project_id, "project_id")
        with self._guard():
            state, now = self._load(), self._clock()
            row = self._row(state, "mandates", mandate_id, project_id)
            if target == "revoked" and row["status"] == "revoked": return _mandate(row)
            if row["status"] == "revoked": raise AuthorizationError(f"mandate {mandate_id} is revoked")
            if target == "active" and state["stopped"]: raise AuthorizationError("emergency stop is active")
            if target == "active" and row["expires_at"] is not None and row["expires_at"] <= now: raise AuthorizationError(f"mandate {mandate_id} expired")
            if target == "paused" and row["status"] != "active": raise AuthorizationError(f"cannot pause {row['status']} mandate")
            if target == "active" and row["status"] != "paused": raise AuthorizationError(f"cannot resume {row['status']} mandate")
            row.update(status=target, updated_at=now)
            if target == "revoked":
                for it in state["items"].values():
                    if it["mandate_id"] == mandate_id and it["status"] == "queued":
                        it.update(status="cancelled", result="mandate_revoked", updated_at=now)
                        self._audit(state, "item_cancelled", project_id, it["item_id"], "mandate_revoked")
            self._audit(state, f"mandate_{target}", project_id, mandate_id, reason)
            self._save(state)
            return _mandate(row)

    def pause_mandate(self, mandate_id: str, *, project_id: str, reason: str = "") -> Mandate: return self._set_mandate(mandate_id, project_id, "paused", reason)
    def resume_mandate(self, mandate_id: str, *, project_id: str, reason: str = "") -> Mandate: return self._set_mandate(mandate_id, project_id, "active", reason)
    def revoke_mandate(self, mandate_id: str, *, project_id: str, reason: str = "") -> Mandate: return self._set_mandate(mandate_id, project_id, "revoked", reason)

    def emergency_stop(self, *, reason: str = "emergency stop", actor: str = "operator") -> None:
        actor = _text(actor, "actor")
        with self._guard():
            state = self._load(); state.update(stopped=True, stop_reason=reason)
            self._audit(state, "emergency_stop", None, "global", f"{actor}: {reason}"); self._save(state)

    def clear_emergency_stop(self, *, actor: str, reason: str = "") -> None:
        actor = _text(actor, "actor")
        with self._guard():
            state = self._load(); state.update(stopped=False, stop_reason="")
            self._audit(state, "emergency_stop_cleared", None, "global", f"{actor}: {reason}"); self._save(state)

    def is_stopped(self) -> bool:
        with self._guard(): return bool(self._load()["stopped"])

    def enqueue(self, mandate_id: str, *, project_id: str, kind: str, summary: str, payload: dict[str, Any] | None = None, idempotency_key: str | None = None, item_id: str | None = None) -> WorkItem:
        project_id, kind, summary, data = _text(project_id, "project_id"), _text(kind, "kind"), _text(summary, "summary"), _payload(payload)
        ikey = None if idempotency_key is None else _text(idempotency_key, "idempotency_key")
        iid = f"work-{uuid.uuid4().hex[:12]}" if item_id is None else _text(item_id, "item_id")
        with self._guard():
            state, now = self._load(), self._clock()
            mrow = self._row(state, "mandates", mandate_id, project_id)
            if ikey is not None:
                for ex in state["items"].values():
                    if ex["project_id"] == project_id and ex["idempotency_key"] == ikey:
                        if ex["mandate_id"] != mandate_id: raise MaintenanceError("idempotency_key belongs to another mandate")
                        return _item(ex)
            if state["stopped"]: raise AuthorizationError("emergency stop is active")
            self._check_active(mrow, now, kind=kind, quota=True)
            if iid in state["items"]: raise MaintenanceError(f"item {iid} already exists")
            row = {"item_id": iid, "mandate_id": mandate_id, "project_id": project_id, "kind": kind, "summary": summary, "payload": data, "idempotency_key": ikey, "status": "queued", "attempt": 0, "controller_id": None, "lease_token": 0, "lease_expires_at": None, "result": None, "updated_at": now}
            state["items"][iid] = row; state["order"].append(iid)
            mrow["used_count"] += 1; mrow["updated_at"] = now
            self._audit(state, "item_enqueued", project_id, iid, f"{mandate_id}:{kind}")
            self._save(state)
            return _item(row)

    def get_item(self, item_id: str, *, project_id: str | None = None) -> WorkItem:
        with self._guard(): return _item(self._row(self._load(), "items", item_id, project_id))

    def list_items(self, *, project_id: str | None = None, mandate_id: str | None = None, status: str | None = None) -> list[WorkItem]:
        with self._guard():
            state = self._load()
            return [_item(r) for iid in state["order"] if (r := state["items"][iid]) and (project_id is None or r["project_id"] == project_id) and (mandate_id is None or r["mandate_id"] == mandate_id) and (status is None or r["status"] == status)]

    def claim_next(self, *, project_id: str, controller_id: str, lease_seconds: float | None = None) -> WorkItem | None:
        project_id, controller_id = _text(project_id, "project_id"), _text(controller_id, "controller_id")
        with self._guard():
            state, now = self._load(), self._clock()
            if state["stopped"]: raise AuthorizationError("emergency stop is active")
            for iid in state["order"]:
                row = state["items"][iid]
                if row["project_id"] != project_id or row["status"] != "queued": continue
                mrow = state["mandates"][row["mandate_id"]]
                if mrow["status"] != "active" or (mrow["expires_at"] is not None and mrow["expires_at"] <= now): continue
                return self._claim_row(state, row, mrow, controller_id, now, lease_seconds)
            return None

    def claim_by_id(self, item_id: str, *, project_id: str, controller_id: str, lease_seconds: float | None = None) -> WorkItem:
        project_id, controller_id = _text(project_id, "project_id"), _text(controller_id, "controller_id")
        with self._guard():
            state, now = self._load(), self._clock()
            if state["stopped"]: raise AuthorizationError("emergency stop is active")
            row = self._row(state, "items", item_id, project_id)
            if row["status"] != "queued": raise MaintenanceError(f"item {item_id} is {row['status']}")
            return self._claim_row(state, row, state["mandates"][row["mandate_id"]], controller_id, now, lease_seconds)

    def complete(self, item_id: str, *, project_id: str, controller_id: str, lease_token: int, receipt: str = "ok") -> WorkItem:
        return self._finish(item_id, project_id, controller_id, lease_token, "completed", _text(receipt, "receipt"))

    def fail(self, item_id: str, *, project_id: str, controller_id: str, lease_token: int, reason: str, quarantine: bool = False) -> WorkItem:
        return self._finish(item_id, project_id, controller_id, lease_token, "quarantined" if quarantine else "failed", _text(reason, "reason"))

    def requeue_expired(self, *, project_id: str | None = None) -> list[WorkItem]:
        with self._guard():
            state, now, changed = self._load(), self._clock(), []
            for iid in state["order"]:
                row = state["items"][iid]
                if (project_id is not None and row["project_id"] != project_id) or row["status"] != "claimed": continue
                if row["lease_expires_at"] is None or row["lease_expires_at"] > now: continue
                mrow = state["mandates"][row["mandate_id"]]
                retry = not state["stopped"] and mrow["status"] == "active" and (mrow["expires_at"] is None or mrow["expires_at"] > now)
                status, detail = ("queued", "lease_expired_requeued") if retry else ("quarantined", "authority_unavailable_on_lease_expiry")
                row.update(status=status, controller_id=None, lease_expires_at=None, result=None if retry else detail, updated_at=now)
                self._audit(state, "item_requeued" if retry else "item_quarantined", row["project_id"], iid, detail)
                changed.append(_item(row))
            if changed: self._save(state)
            return changed

    def audit_log(self, *, project_id: str | None = None) -> list[AuditEvent]:
        with self._guard():
            return [AuditEvent(**e) for e in self._load()["audit"] if project_id is None or e["project_id"] == project_id]
