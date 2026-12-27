"""External orchestrator controller API, versioned local transport, and optional MCP stdio bridge.

Agent Integrations Reference (enrollment, capability checks, reconnect, isolation):
- Enrollment:
  Owners enroll each controller via ``ControllerAPI.enroll_controller(...)`` with a secret
  token (stored salted+SHA256), bounded spend/token limits, and a required isolation profile.
  External autonomous controllers cannot be enrolled without equivalent isolation and metering.
- Capability checks:
  Exposed remote operations are strictly allowlisted: ``project.read``, ``decisions.list``,
  ``delegation.dispatch``, ``decision.record``, and ``handoff.advisory``. Owner-only actions
  (approving controllers, raising spend ceilings, revoking controllers, deleting projects)
  are rejected with ``OwnerOnlyError`` over all remote transports and MCP.
- Reconnect and fencing:
  Every handoff increments the project's monotonic ``generation``. Clients resume by calling
  ``decisions.list`` with ``since_seq`` to retrieve missed decisions, then issue mutations
  carrying the current ``generation``. Stale generations and concurrent controllers are
  rejected. Closing the transport or MCP bridge preserves the project; without a permitted
  successor, the project transitions to ``waiting``.
- Advisory handoff:
  Unsupported clients receive a read-only ``handoff.advisory`` snapshot (``can_mutate=False``).
- Codex compatibility note:
  ``MCPStdioBridge`` provides optional JSON-RPC 2.0 MCP framing over stdin/stdout, but
  ``CODEX_LIVE_VERIFIED`` is ``False``. Real Codex client verification must be performed
  before claiming Codex compatibility.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import socket
import socketserver
import sqlite3
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TextIO

from prkit.scheduler import canonical_json, immediate_tx, open_db, sha256_hex

API_VERSION = "1.0"
MCP_PROTOCOL_VERSION = "2024-11-05"
CODEX_LIVE_VERIFIED = False

EXPOSED_CAPABILITIES = frozenset(
    {
        "project:read",
        "decisions:read",
        "decision:record",
        "delegation:dispatch",
        "handoff:advisory",
    }
)
OWNER_ONLY_CAPABILITIES = frozenset(
    {
        "owner:approve_controller",
        "owner:raise_budget",
        "owner:revoke_controller",
        "owner:delete_project",
        "owner:override_policy",
    }
)
EXPOSED_METHODS = frozenset(
    {
        "project.read",
        "decisions.list",
        "delegation.dispatch",
        "decision.record",
        "handoff.advisory",
    }
)


class ControllerError(Exception):
    code = "CONTROLLER_ERROR"


class UnsupportedVersionError(ControllerError):
    code = "UNSUPPORTED_VERSION"


class AuthenticationError(ControllerError):
    code = "AUTH_FAILED"


class ScopeError(ControllerError):
    code = "SCOPE_DENIED"


class CapabilityError(ControllerError):
    code = "CAPABILITY_DENIED"


class OwnerOnlyError(ControllerError):
    code = "OWNER_ONLY"


class ConcurrentControlError(ControllerError):
    code = "CONCURRENT_CONTROL"


class StaleGenerationError(ControllerError):
    code = "STALE_GENERATION"


class BudgetExceededError(ControllerError):
    code = "UNAUTHORIZED_SPEND"


class IsolationError(ControllerError):
    code = "ISOLATION_REQUIRED"


class NoSuccessorError(ControllerError):
    code = "NO_PERMITTED_SUCCESSOR"


def _hash_secret(secret: str, salt: str | None = None) -> str:
    salt_val = salt or secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt_val}:{secret}".encode("utf-8")).hexdigest()
    return f"{salt_val}${digest}"


def _verify_secret(secret: str, stored: str) -> bool:
    if "$" not in stored:
        return False
    salt_val, expected = stored.split("$", 1)
    actual = hashlib.sha256(f"{salt_val}:{secret}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(actual, expected)


def ensure_controller_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS controller_projects (
            project_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('active', 'waiting', 'completed')),
            owner_token_hash TEXT NOT NULL,
            active_controller_id TEXT,
            generation INTEGER NOT NULL DEFAULT 0,
            lease_expires_at REAL,
            waiting_reason TEXT,
            isolation_profile TEXT NOT NULL,
            budget_limit_cents INTEGER NOT NULL,
            spent_cents INTEGER NOT NULL DEFAULT 0,
            token_limit INTEGER NOT NULL,
            tokens_used INTEGER NOT NULL DEFAULT 0,
            state_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS controllers (
            controller_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('builtin', 'external', 'advisory')),
            token_hash TEXT NOT NULL,
            capabilities_json TEXT NOT NULL,
            max_spend_cents INTEGER NOT NULL,
            max_tokens INTEGER NOT NULL,
            isolation_profile TEXT NOT NULL,
            owner_approved INTEGER NOT NULL DEFAULT 0,
            supports_mcp INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL CHECK (status IN ('enrolled', 'revoked', 'suspended')),
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS controller_decisions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            decision_id TEXT NOT NULL UNIQUE,
            project_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            controller_id TEXT NOT NULL,
            decision_type TEXT NOT NULL,
            summary TEXT NOT NULL,
            ref_uri TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            idempotency_key TEXT,
            created_at REAL NOT NULL,
            UNIQUE (project_id, idempotency_key)
        );

        CREATE TABLE IF NOT EXISTS controller_delegations (
            delegation_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            controller_id TEXT NOT NULL,
            worker TEXT NOT NULL,
            task_ref TEXT NOT NULL,
            cost_cents INTEGER NOT NULL,
            tokens INTEGER NOT NULL,
            status TEXT NOT NULL,
            result_ref TEXT,
            result_summary TEXT,
            created_at REAL NOT NULL,
            completed_at REAL
        );

        CREATE TABLE IF NOT EXISTS controller_metering (
            meter_id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            controller_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            delegation_id TEXT NOT NULL,
            cost_cents INTEGER NOT NULL,
            tokens INTEGER NOT NULL,
            isolation_profile TEXT NOT NULL,
            recorded_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS controller_sessions (
            session_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            controller_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            transport TEXT NOT NULL,
            last_seq INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
            opened_at REAL NOT NULL,
            closed_at REAL
        );
        """
    )


def default_local_swarm_adapter(
    project_id: str,
    delegation_id: str,
    worker: str,
    task_ref: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Deterministic zero-cost local Swarm delegation stub (no external or paid calls)."""
    est_cost = int(params.get("cost_cents", 10))
    est_tokens = int(params.get("tokens", 100))
    digest = sha256_hex(f"{project_id}|{delegation_id}|{worker}|{task_ref}")[:12]
    return {
        "status": "completed",
        "result_ref": f"swarm://{project_id}/{delegation_id}/{digest}",
        "summary": f"Worker {worker} executed {task_ref}",
        "cost_cents": est_cost,
        "tokens": est_tokens,
    }


SwarmAdapter = Callable[[str, str, str, str, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class EnrolledController:
    controller_id: str
    project_id: str
    kind: str
    capabilities: list[str]
    max_spend_cents: int
    max_tokens: int
    isolation_profile: str
    owner_approved: bool


class ControllerAPI:
    """Scoped, fenced, metered controller API backed by SQLite."""

    def __init__(
        self,
        db: str | Path | sqlite3.Connection,
        *,
        swarm_adapter: SwarmAdapter | None = None,
        default_lease_s: float = 300.0,
        time_fn: Any | None = None,
    ) -> None:
        self.conn, self._owns_conn = open_db(db)
        self._swarm_adapter = swarm_adapter or default_local_swarm_adapter
        self._default_lease_s = default_lease_s
        self._time_fn = time_fn or time.time
        ensure_controller_schema(self.conn)

    def close(self) -> None:
        if self._owns_conn:
            self.conn.close()

    def __enter__(self) -> ControllerAPI:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _now(self) -> float:
        return float(self._time_fn())

    def _verify_owner_unlocked(self, project_id: str, owner_token: str) -> sqlite3.Row:
        prow = self.conn.execute("SELECT * FROM controller_projects WHERE project_id = ?", (project_id,)).fetchone()
        if prow is None:
            raise ScopeError(f"Unknown project {project_id!r}")
        if not _verify_secret(owner_token, prow["owner_token_hash"]):
            raise OwnerOnlyError("Invalid owner token")
        return prow

    def create_project(
        self,
        *,
        project_id: str,
        name: str,
        owner_token: str,
        isolation_profile: str = "sandbox-v1",
        budget_limit_cents: int = 1000,
        token_limit: int = 100_000,
        initial_state: dict[str, Any] | None = None,
    ) -> None:
        if not isolation_profile.strip():
            raise IsolationError("Project requires an explicit isolation_profile")
        if budget_limit_cents < 0 or token_limit < 0:
            raise ValueError("Budget and token limits must be non-negative")
        now = self._now()
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO controller_projects (
                    project_id, name, status, owner_token_hash, active_controller_id,
                    generation, lease_expires_at, waiting_reason, isolation_profile,
                    budget_limit_cents, spent_cents, token_limit, tokens_used,
                    state_json, created_at, updated_at
                ) VALUES (?, ?, 'waiting', ?, NULL, 0, NULL, 'no_controller_assigned', ?, ?, 0, ?, 0, ?, ?, ?)
                """,
                (
                    project_id,
                    name,
                    _hash_secret(owner_token),
                    isolation_profile,
                    budget_limit_cents,
                    token_limit,
                    canonical_json(initial_state or {}),
                    now,
                    now,
                ),
            )

    def enroll_controller(
        self,
        *,
        project_id: str,
        owner_token: str,
        controller_id: str,
        controller_token: str,
        kind: str = "external",
        capabilities: list[str] | None = None,
        max_spend_cents: int | None = None,
        max_tokens: int | None = None,
        isolation_profile: str | None = None,
        owner_approved: bool = True,
        supports_mcp: bool = True,
    ) -> EnrolledController:
        if kind not in ("builtin", "external", "advisory"):
            raise ValueError(f"Invalid controller kind {kind!r}")
        caps = sorted(set(capabilities if capabilities is not None else list(EXPOSED_CAPABILITIES)))
        for cap in caps:
            if cap in OWNER_ONLY_CAPABILITIES or cap.startswith("owner:"):
                raise OwnerOnlyError(f"Owner-only capability {cap!r} cannot be granted to controllers")
            if cap not in EXPOSED_CAPABILITIES:
                raise CapabilityError(f"Unknown capability {cap!r}")
        if kind == "advisory":
            caps = [c for c in caps if c in ("project:read", "decisions:read", "handoff:advisory")]

        mutating = any(c in ("delegation:dispatch", "decision:record") for c in caps)
        with immediate_tx(self.conn):
            prow = self._verify_owner_unlocked(project_id, owner_token)
            iso = isolation_profile if isolation_profile is not None else ""
            if mutating and kind != "advisory":
                if not iso.strip():
                    raise IsolationError("Autonomous/mutating controller requires equivalent isolation_profile")
                if max_spend_cents is None or max_tokens is None:
                    raise IsolationError("Autonomous/mutating controller requires explicit spend and token ceilings")
            spend_cap = 0 if max_spend_cents is None else int(max_spend_cents)
            tok_cap = 0 if max_tokens is None else int(max_tokens)
            if spend_cap < 0 or tok_cap < 0:
                raise ValueError("Ceilings must be non-negative")
            if mutating and iso != prow["isolation_profile"]:
                raise IsolationError(
                    f"Controller isolation_profile {iso!r} must match project {prow['isolation_profile']!r}"
                )
            self.conn.execute(
                """
                INSERT INTO controllers (
                    controller_id, project_id, kind, token_hash, capabilities_json,
                    max_spend_cents, max_tokens, isolation_profile, owner_approved,
                    supports_mcp, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'enrolled', ?)
                """,
                (
                    controller_id,
                    project_id,
                    kind,
                    _hash_secret(controller_token),
                    canonical_json(caps),
                    spend_cap,
                    tok_cap,
                    iso or "advisory-readonly",
                    1 if owner_approved else 0,
                    1 if supports_mcp else 0,
                    self._now(),
                ),
            )
            return EnrolledController(
                controller_id=controller_id,
                project_id=project_id,
                kind=kind,
                capabilities=caps,
                max_spend_cents=spend_cap,
                max_tokens=tok_cap,
                isolation_profile=iso or "advisory-readonly",
                owner_approved=owner_approved,
            )

    def acquire_control(
        self,
        *,
        project_id: str,
        controller_id: str,
        controller_token: str,
        lease_s: float | None = None,
        transport: str = "local",
    ) -> dict[str, Any]:
        now = self._now()
        with immediate_tx(self.conn):
            crow = self._authenticate_unlocked(project_id, controller_id, controller_token)
            if not crow["owner_approved"]:
                raise CapabilityError(f"Controller {controller_id!r} is not owner-approved")
            if crow["kind"] == "advisory":
                raise CapabilityError("Advisory-only controller cannot acquire active control")
            prow = self.conn.execute("SELECT * FROM controller_projects WHERE project_id = ?", (project_id,)).fetchone()
            assert prow is not None
            cur_ctrl = prow["active_controller_id"]
            lease_exp = prow["lease_expires_at"]
            if cur_ctrl is not None and cur_ctrl != controller_id and lease_exp is not None and now < float(lease_exp):
                raise ConcurrentControlError(
                    f"Project {project_id!r} is already controlled by {cur_ctrl!r} at generation {prow['generation']}"
                )
            new_gen = int(prow["generation"]) + 1
            new_exp = now + (lease_s if lease_s is not None else self._default_lease_s)
            self.conn.execute(
                """
                UPDATE controller_projects
                SET active_controller_id = ?, generation = ?, lease_expires_at = ?,
                    status = 'active', waiting_reason = NULL, updated_at = ?
                WHERE project_id = ?
                """,
                (controller_id, new_gen, new_exp, now, project_id),
            )
            session_id = f"sess_{uuid.uuid4().hex[:12]}"
            self.conn.execute(
                """
                INSERT INTO controller_sessions (
                    session_id, project_id, controller_id, generation, transport, last_seq, status, opened_at
                ) VALUES (?, ?, ?, ?, ?, 0, 'open', ?)
                """,
                (session_id, project_id, controller_id, new_gen, transport, now),
            )
            self._insert_decision_unlocked(
                project_id=project_id,
                generation=new_gen,
                controller_id=controller_id,
                decision_type="control_acquired",
                summary=f"Control acquired by {controller_id}",
                ref_uri=f"control://{project_id}/gen/{new_gen}",
                payload={"controller_id": controller_id, "generation": new_gen},
                idempotency_key=f"acquire:{new_gen}",
            )
            return {"session_id": session_id, "generation": new_gen, "lease_expires_at": new_exp}

    def handoff_control(
        self,
        *,
        project_id: str,
        owner_token: str,
        to_controller_id: str,
        lease_s: float | None = None,
        reason: str = "operator_switch",
    ) -> dict[str, Any]:
        now = self._now()
        with immediate_tx(self.conn):
            prow = self._verify_owner_unlocked(project_id, owner_token)
            target = self.conn.execute(
                "SELECT * FROM controllers WHERE controller_id = ? AND project_id = ?",
                (to_controller_id, project_id),
            ).fetchone()
            if target is None or target["status"] != "enrolled":
                raise NoSuccessorError(f"Successor {to_controller_id!r} is not enrolled for {project_id!r}")
            if not target["owner_approved"]:
                raise NoSuccessorError(f"Successor {to_controller_id!r} is not owner-approved")
            if target["kind"] == "advisory":
                raise NoSuccessorError("Advisory client cannot take active control")
            if target["isolation_profile"] != prow["isolation_profile"]:
                raise IsolationError("Successor isolation_profile mismatch")

            old_ctrl = prow["active_controller_id"]
            new_gen = int(prow["generation"]) + 1
            new_exp = now + (lease_s if lease_s is not None else self._default_lease_s)
            self.conn.execute(
                """
                UPDATE controller_sessions SET status = 'closed', closed_at = ?
                WHERE project_id = ? AND status = 'open'
                """,
                (now, project_id),
            )
            self.conn.execute(
                """
                UPDATE controller_projects
                SET active_controller_id = ?, generation = ?, lease_expires_at = ?,
                    status = 'active', waiting_reason = NULL, updated_at = ?
                WHERE project_id = ?
                """,
                (to_controller_id, new_gen, new_exp, now, project_id),
            )
            self._insert_decision_unlocked(
                project_id=project_id,
                generation=new_gen,
                controller_id=to_controller_id,
                decision_type="control_handoff",
                summary=f"Control handed off from {old_ctrl} to {to_controller_id}: {reason}",
                ref_uri=f"handoff://{project_id}/gen/{new_gen}",
                payload={"from": old_ctrl, "to": to_controller_id, "reason": reason},
                idempotency_key=f"handoff:{new_gen}",
            )
            return {"from_controller_id": old_ctrl, "to_controller_id": to_controller_id, "generation": new_gen}

    def close_session(
        self,
        *,
        project_id: str,
        controller_id: str,
        generation: int | None = None,
        successor_controller_id: str | None = None,
        owner_token: str | None = None,
        reason: str = "bridge_closed",
    ) -> dict[str, Any]:
        """Close a controller bridge cleanly, preserving project state."""
        now = self._now()
        with immediate_tx(self.conn):
            prow = self.conn.execute("SELECT * FROM controller_projects WHERE project_id = ?", (project_id,)).fetchone()
            if prow is None:
                raise ScopeError(f"Unknown project {project_id!r}")
            self.conn.execute(
                """
                UPDATE controller_sessions SET status = 'closed', closed_at = ?
                WHERE project_id = ? AND controller_id = ? AND status = 'open'
                """,
                (now, project_id, controller_id),
            )
            if prow["active_controller_id"] != controller_id:
                return {"status": prow["status"], "generation": int(prow["generation"]), "waiting_reason": prow["waiting_reason"]}
            if generation is not None and int(prow["generation"]) != generation:
                return {"status": prow["status"], "generation": int(prow["generation"]), "waiting_reason": prow["waiting_reason"]}

            if successor_controller_id and owner_token:
                self._verify_owner_unlocked(project_id, owner_token)
                succ = self.conn.execute(
                    "SELECT * FROM controllers WHERE controller_id = ? AND project_id = ? AND status = 'enrolled' AND owner_approved = 1 AND kind != 'advisory'",
                    (successor_controller_id, project_id),
                ).fetchone()
                if succ is not None and succ["isolation_profile"] == prow["isolation_profile"]:
                    new_gen = int(prow["generation"]) + 1
                    self.conn.execute(
                        """
                        UPDATE controller_projects
                        SET active_controller_id = ?, generation = ?, lease_expires_at = ?,
                            status = 'active', waiting_reason = NULL, updated_at = ?
                        WHERE project_id = ?
                        """,
                        (successor_controller_id, new_gen, now + self._default_lease_s, now, project_id),
                    )
                    return {"status": "active", "generation": new_gen, "active_controller_id": successor_controller_id}

            # No permitted successor: preserve project and pause in waiting.
            wait_reason = f"{reason}_no_permitted_successor"
            self.conn.execute(
                """
                UPDATE controller_projects
                SET active_controller_id = NULL, lease_expires_at = NULL,
                    status = 'waiting', waiting_reason = ?, updated_at = ?
                WHERE project_id = ?
                """,
                (wait_reason, now, project_id),
            )
            return {"status": "waiting", "generation": int(prow["generation"]), "waiting_reason": wait_reason}

    def raise_budget(self, *, project_id: str, owner_token: str, new_limit_cents: int) -> None:
        with immediate_tx(self.conn):
            self._verify_owner_unlocked(project_id, owner_token)
            self.conn.execute(
                "UPDATE controller_projects SET budget_limit_cents = ?, updated_at = ? WHERE project_id = ?",
                (new_limit_cents, self._now(), project_id),
            )

    def _authenticate_unlocked(self, project_id: str, controller_id: str, controller_token: str) -> sqlite3.Row:
        crow = self.conn.execute("SELECT * FROM controllers WHERE controller_id = ?", (controller_id,)).fetchone()
        if crow is None or crow["status"] != "enrolled":
            raise AuthenticationError(f"Unknown or revoked controller {controller_id!r}")
        if crow["project_id"] != project_id:
            raise ScopeError(f"Controller {controller_id!r} is not scoped to project {project_id!r}")
        if not _verify_secret(controller_token, crow["token_hash"]):
            raise AuthenticationError("Invalid controller token")
        return crow

    def _require_cap(self, crow: sqlite3.Row, capability: str) -> None:
        caps = set(json.loads(crow["capabilities_json"]))
        if capability not in caps:
            raise CapabilityError(f"Controller {crow['controller_id']!r} lacks capability {capability!r}")

    def _require_active_unlocked(self, project_id: str, controller_id: str, generation: int) -> sqlite3.Row:
        prow = self.conn.execute("SELECT * FROM controller_projects WHERE project_id = ?", (project_id,)).fetchone()
        if prow is None:
            raise ScopeError(f"Unknown project {project_id!r}")
        if int(prow["generation"]) != generation:
            raise StaleGenerationError(
                f"Stale generation {generation}; current generation is {prow['generation']}"
            )
        if prow["active_controller_id"] != controller_id:
            raise ConcurrentControlError(
                f"Controller {controller_id!r} is not the active controller (active={prow['active_controller_id']!r})"
            )
        lease_exp = prow["lease_expires_at"]
        if lease_exp is not None and self._now() >= float(lease_exp):
            raise StaleGenerationError(f"Control lease expired for {controller_id!r}")
        return prow

    def _insert_decision_unlocked(
        self,
        *,
        project_id: str,
        generation: int,
        controller_id: str,
        decision_type: str,
        summary: str,
        ref_uri: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if idempotency_key:
            existing = self.conn.execute(
                "SELECT * FROM controller_decisions WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                return {
                    "seq": int(existing["seq"]),
                    "decision_id": existing["decision_id"],
                    "generation": int(existing["generation"]),
                    "decision_type": existing["decision_type"],
                    "summary": existing["summary"],
                    "ref_uri": existing["ref_uri"],
                    "duplicate": True,
                }
        did = f"dec_{uuid.uuid4().hex[:12]}"
        cur = self.conn.execute(
            """
            INSERT INTO controller_decisions (
                decision_id, project_id, generation, controller_id,
                decision_type, summary, ref_uri, payload_json, idempotency_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                did,
                project_id,
                generation,
                controller_id,
                decision_type,
                summary,
                ref_uri,
                canonical_json(payload),
                idempotency_key,
                self._now(),
            ),
        )
        return {
            "seq": int(cur.lastrowid),
            "decision_id": did,
            "generation": generation,
            "decision_type": decision_type,
            "summary": summary,
            "ref_uri": ref_uri,
            "duplicate": False,
        }

    def dispatch_rpc(self, envelope: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a versioned local RPC request with strict allowlist and security checks."""
        req_id = envelope.get("id")
        try:
            ver = envelope.get("api_version")
            if ver != API_VERSION:
                raise UnsupportedVersionError(f"Unsupported api_version {ver!r}; expected {API_VERSION!r}")
            method = str(envelope.get("method") or "")
            if method.startswith("owner."):
                raise OwnerOnlyError(f"Owner-only operation {method!r} is forbidden on controller API")
            if method not in EXPOSED_METHODS:
                raise ScopeError(f"Method {method!r} is not exposed by controller API")
            params = dict(envelope.get("params") or {})
            project_id = str(params.get("project_id") or "")
            controller_id = str(params.get("controller_id") or "")
            token = str(params.get("token") or "")
            if not project_id or not controller_id or not token:
                raise AuthenticationError("project_id, controller_id, and token are required")

            result = self._execute_method(method, project_id, controller_id, token, params)
            return {"api_version": API_VERSION, "id": req_id, "ok": True, "result": result}
        except ControllerError as exc:
            return {
                "api_version": API_VERSION,
                "id": req_id,
                "ok": False,
                "error": {"code": exc.code, "message": str(exc)},
            }

    def _execute_method(
        self,
        method: str,
        project_id: str,
        controller_id: str,
        token: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if method == "project.read":
            with immediate_tx(self.conn):
                crow = self._authenticate_unlocked(project_id, controller_id, token)
                self._require_cap(crow, "project:read")
                prow = self.conn.execute("SELECT * FROM controller_projects WHERE project_id = ?", (project_id,)).fetchone()
                assert prow is not None
                deleg_count = int(
                    self.conn.execute(
                        "SELECT COUNT(*) AS c FROM controller_delegations WHERE project_id = ?",
                        (project_id,),
                    ).fetchone()["c"]
                )
                return {
                    "project_id": prow["project_id"],
                    "name": prow["name"],
                    "status": prow["status"],
                    "active_controller_id": prow["active_controller_id"],
                    "generation": int(prow["generation"]),
                    "waiting_reason": prow["waiting_reason"],
                    "isolation_profile": prow["isolation_profile"],
                    "budget_limit_cents": int(prow["budget_limit_cents"]),
                    "spent_cents": int(prow["spent_cents"]),
                    "token_limit": int(prow["token_limit"]),
                    "tokens_used": int(prow["tokens_used"]),
                    "delegation_count": deleg_count,
                    "state": json.loads(prow["state_json"]),
                    "codex_live_verified": CODEX_LIVE_VERIFIED,
                }

        if method == "decisions.list":
            since_seq = int(params.get("since_seq", 0))
            limit = min(int(params.get("limit", 100)), 500)
            with immediate_tx(self.conn):
                crow = self._authenticate_unlocked(project_id, controller_id, token)
                self._require_cap(crow, "decisions:read")
                rows = self.conn.execute(
                    """
                    SELECT * FROM controller_decisions
                    WHERE project_id = ? AND seq > ?
                    ORDER BY seq ASC LIMIT ?
                    """,
                    (project_id, since_seq, limit),
                ).fetchall()
                decisions = [
                    {
                        "seq": int(r["seq"]),
                        "decision_id": r["decision_id"],
                        "generation": int(r["generation"]),
                        "controller_id": r["controller_id"],
                        "decision_type": r["decision_type"],
                        "summary": r["summary"],
                        "ref_uri": r["ref_uri"],
                        "payload": json.loads(r["payload_json"]),
                        "created_at": float(r["created_at"]),
                    }
                    for r in rows
                ]
                last_seq = decisions[-1]["seq"] if decisions else since_seq
                return {"decisions": decisions, "last_seq": last_seq}

        if method == "decision.record":
            generation = params.get("generation")
            if generation is None:
                raise StaleGenerationError("generation is required for decision.record")
            with immediate_tx(self.conn):
                crow = self._authenticate_unlocked(project_id, controller_id, token)
                self._require_cap(crow, "decision:record")
                self._require_active_unlocked(project_id, controller_id, int(generation))
                return self._insert_decision_unlocked(
                    project_id=project_id,
                    generation=int(generation),
                    controller_id=controller_id,
                    decision_type=str(params.get("decision_type") or "decision"),
                    summary=str(params.get("summary") or ""),
                    ref_uri=str(params.get("ref_uri") or f"decision://{project_id}/{uuid.uuid4().hex[:8]}"),
                    payload=dict(params.get("payload") or {}),
                    idempotency_key=params.get("idempotency_key"),
                )

        if method == "delegation.dispatch":
            generation = params.get("generation")
            if generation is None:
                raise StaleGenerationError("generation is required for delegation.dispatch")
            worker = str(params.get("worker") or "")
            task_ref = str(params.get("task_ref") or "")
            est_cost = int(params.get("estimated_cost_cents", params.get("cost_cents", 0)))
            est_tokens = int(params.get("estimated_tokens", params.get("tokens", 0)))
            if est_cost < 0 or est_tokens < 0:
                raise BudgetExceededError("Negative cost or token estimates are rejected")
            if not worker or not task_ref:
                raise ScopeError("worker and task_ref are required")

            with immediate_tx(self.conn):
                crow = self._authenticate_unlocked(project_id, controller_id, token)
                self._require_cap(crow, "delegation:dispatch")
                prow = self._require_active_unlocked(project_id, controller_id, int(generation))
                if crow["isolation_profile"] != prow["isolation_profile"]:
                    raise IsolationError("Controller isolation_profile does not match project")

                ctrl_spent = int(
                    self.conn.execute(
                        "SELECT COALESCE(SUM(cost_cents), 0) AS s FROM controller_metering WHERE project_id = ? AND controller_id = ?",
                        (project_id, controller_id),
                    ).fetchone()["s"]
                )
                ctrl_tokens = int(
                    self.conn.execute(
                        "SELECT COALESCE(SUM(tokens), 0) AS s FROM controller_metering WHERE project_id = ? AND controller_id = ?",
                        (project_id, controller_id),
                    ).fetchone()["s"]
                )
                if ctrl_spent + est_cost > int(crow["max_spend_cents"]):
                    raise BudgetExceededError(
                        f"Controller spend ceiling exceeded: {ctrl_spent} + {est_cost} > {crow['max_spend_cents']}"
                    )
                if ctrl_tokens + est_tokens > int(crow["max_tokens"]):
                    raise BudgetExceededError(
                        f"Controller token ceiling exceeded: {ctrl_tokens} + {est_tokens} > {crow['max_tokens']}"
                    )
                if int(prow["spent_cents"]) + est_cost > int(prow["budget_limit_cents"]):
                    raise BudgetExceededError(
                        f"Project budget exceeded: {prow['spent_cents']} + {est_cost} > {prow['budget_limit_cents']}"
                    )
                if int(prow["tokens_used"]) + est_tokens > int(prow["token_limit"]):
                    raise BudgetExceededError(
                        f"Project token limit exceeded: {prow['tokens_used']} + {est_tokens} > {prow['token_limit']}"
                    )

                delegation_id = f"del_{uuid.uuid4().hex[:12]}"
                now = self._now()
                self.conn.execute(
                    """
                    INSERT INTO controller_delegations (
                        delegation_id, project_id, generation, controller_id,
                        worker, task_ref, cost_cents, tokens, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)
                    """,
                    (delegation_id, project_id, int(generation), controller_id, worker, task_ref, est_cost, est_tokens, now),
                )

            swarm_out = self._swarm_adapter(project_id, delegation_id, worker, task_ref, params)
            actual_cost = int(swarm_out.get("cost_cents", est_cost))
            actual_tokens = int(swarm_out.get("tokens", est_tokens))
            res_status = str(swarm_out.get("status", "completed"))
            res_ref = str(swarm_out.get("result_ref", ""))
            res_summary = str(swarm_out.get("summary", ""))
            done_at = self._now()

            with immediate_tx(self.conn):
                self.conn.execute(
                    """
                    UPDATE controller_delegations
                    SET cost_cents = ?, tokens = ?, status = ?, result_ref = ?, result_summary = ?, completed_at = ?
                    WHERE delegation_id = ?
                    """,
                    (actual_cost, actual_tokens, res_status, res_ref, res_summary, done_at, delegation_id),
                )
                self.conn.execute(
                    """
                    INSERT INTO controller_metering (
                        project_id, controller_id, generation, delegation_id,
                        cost_cents, tokens, isolation_profile, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        controller_id,
                        int(generation),
                        delegation_id,
                        actual_cost,
                        actual_tokens,
                        prow["isolation_profile"],
                        done_at,
                    ),
                )
                self.conn.execute(
                    """
                    UPDATE controller_projects
                    SET spent_cents = spent_cents + ?, tokens_used = tokens_used + ?, updated_at = ?
                    WHERE project_id = ?
                    """,
                    (actual_cost, actual_tokens, done_at, project_id),
                )
                dec = self._insert_decision_unlocked(
                    project_id=project_id,
                    generation=int(generation),
                    controller_id=controller_id,
                    decision_type="delegation_result",
                    summary=res_summary or f"Delegation {delegation_id} {res_status}",
                    ref_uri=res_ref or f"delegation://{delegation_id}",
                    payload={"delegation_id": delegation_id, "worker": worker, "status": res_status},
                    idempotency_key=f"deleg_res:{delegation_id}",
                )
            return {
                "delegation_id": delegation_id,
                "status": res_status,
                "result_ref": res_ref,
                "summary": res_summary,
                "cost_cents": actual_cost,
                "tokens": actual_tokens,
                "decision_seq": dec["seq"],
            }

        if method == "handoff.advisory":
            with immediate_tx(self.conn):
                crow = self._authenticate_unlocked(project_id, controller_id, token)
                self._require_cap(crow, "handoff:advisory")
                prow = self.conn.execute("SELECT * FROM controller_projects WHERE project_id = ?", (project_id,)).fetchone()
                assert prow is not None
                recent = self.conn.execute(
                    "SELECT seq, decision_type, summary, ref_uri FROM controller_decisions WHERE project_id = ? ORDER BY seq DESC LIMIT 10",
                    (project_id,),
                ).fetchall()
                return {
                    "authority": "advisory_only",
                    "can_mutate": False,
                    "project_id": project_id,
                    "status": prow["status"],
                    "generation": int(prow["generation"]),
                    "waiting_reason": prow["waiting_reason"],
                    "remaining_budget_cents": int(prow["budget_limit_cents"]) - int(prow["spent_cents"]),
                    "recent_decisions": [dict(r) for r in reversed(recent)],
                    "instructions": "Unsupported client: provide recommendations to owner; no direct mutation allowed.",
                    "codex_live_verified": CODEX_LIVE_VERIFIED,
                }

        raise ScopeError(f"Unhandled method {method!r}")


class LocalTransportServer:
    """Versioned newline-delimited JSON local transport (in-process or loopback TCP)."""

    def __init__(self, api: ControllerAPI) -> None:
        self.api = api
        self._tcp_server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None

    def handle_line(self, line: str) -> str:
        try:
            envelope = json.loads(line)
        except json.JSONDecodeError as exc:
            return canonical_json(
                {
                    "api_version": API_VERSION,
                    "id": None,
                    "ok": False,
                    "error": {"code": "INVALID_JSON", "message": str(exc)},
                }
            )
        if not isinstance(envelope, dict):
            return canonical_json(
                {
                    "api_version": API_VERSION,
                    "id": None,
                    "ok": False,
                    "error": {"code": "INVALID_REQUEST", "message": "Envelope must be a JSON object"},
                }
            )
        return canonical_json(self.api.dispatch_rpc(envelope))

    def start_loopback(self, host: str = "127.0.0.1", port: int = 0) -> tuple[str, int]:
        if host != "127.0.0.1":
            raise ValueError("Only IPv4 loopback is supported")
        transport = self

        class _Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(10)
                while raw := self.rfile.readline(65537):
                    if len(raw) > 65536:
                        return
                    text = raw.decode("utf-8").strip()
                    if not text:
                        continue
                    resp = transport.handle_line(text) + "\n"
                    self.wfile.write(resp.encode("utf-8"))
                    self.wfile.flush()

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._tcp_server = _Server((host, port), _Handler)
        addr = self._tcp_server.server_address
        self._thread = threading.Thread(target=self._tcp_server.serve_forever, daemon=True)
        self._thread.start()
        return str(addr[0]), int(addr[1])

    def stop(self) -> None:
        if self._tcp_server is not None:
            self._tcp_server.shutdown()
            self._tcp_server.server_close()
            self._tcp_server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


class ExampleControllerClient:
    """Example custom external orchestrator client speaking the versioned local transport."""

    def __init__(
        self,
        *,
        project_id: str,
        controller_id: str,
        token: str,
        api_version: str = API_VERSION,
        send_line: Callable[[str], str] | None = None,
        tcp_address: tuple[str, int] | None = None,
    ) -> None:
        self.project_id = project_id
        self.controller_id = controller_id
        self.token = token
        self.api_version = api_version
        self._send_line = send_line
        self._tcp_address = tcp_address
        self._req_counter = 0
        self.last_seq = 0

    def _call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._req_counter += 1
        payload = dict(params or {})
        payload.setdefault("project_id", self.project_id)
        payload["controller_id"] = self.controller_id
        payload["token"] = self.token
        env = {
            "api_version": self.api_version,
            "id": self._req_counter,
            "method": method,
            "params": payload,
        }
        raw_req = canonical_json(env)
        if self._send_line is not None:
            raw_resp = self._send_line(raw_req)
        elif self._tcp_address is not None:
            with socket.create_connection(self._tcp_address, timeout=5.0) as sock:
                sock.sendall((raw_req + "\n").encode("utf-8"))
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
                raw_resp = b"".join(chunks).decode("utf-8").strip()
        else:
            raise RuntimeError("ExampleControllerClient requires send_line or tcp_address")
        return json.loads(raw_resp)

    def read_project(self) -> dict[str, Any]:
        return self._call("project.read")

    def retrieve_missed_decisions(self, *, since_seq: int | None = None) -> dict[str, Any]:
        cursor = self.last_seq if since_seq is None else since_seq
        resp = self._call("decisions.list", {"since_seq": cursor})
        if resp.get("ok"):
            self.last_seq = int(resp["result"]["last_seq"])
        return resp

    def delegate(
        self,
        *,
        generation: int,
        worker: str,
        task_ref: str,
        estimated_cost_cents: int = 10,
        estimated_tokens: int = 100,
    ) -> dict[str, Any]:
        return self._call(
            "delegation.dispatch",
            {
                "generation": generation,
                "worker": worker,
                "task_ref": task_ref,
                "estimated_cost_cents": estimated_cost_cents,
                "estimated_tokens": estimated_tokens,
            },
        )

    def record_decision(
        self,
        *,
        generation: int,
        decision_type: str,
        summary: str,
        ref_uri: str,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "decision.record",
            {
                "generation": generation,
                "decision_type": decision_type,
                "summary": summary,
                "ref_uri": ref_uri,
                "payload": payload or {},
                "idempotency_key": idempotency_key,
            },
        )

    def advisory_handoff(self) -> dict[str, Any]:
        return self._call("handoff.advisory")

    def raw_call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._call(method, params)


MCP_TOOL_TO_METHOD = {
    "prkit_read_project": "project.read",
    "prkit_list_decisions": "decisions.list",
    "prkit_delegate_swarm": "delegation.dispatch",
    "prkit_record_decision": "decision.record",
    "prkit_advisory_handoff": "handoff.advisory",
}

MCP_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "prkit_read_project",
        "description": "Read scoped project status, generation, and budget.",
        "inputSchema": {"type": "object", "properties": {"project_id": {"type": "string"}}, "required": ["project_id"]},
    },
    {
        "name": "prkit_list_decisions",
        "description": "Retrieve decisions after since_seq.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_id": {"type": "string"}, "since_seq": {"type": "integer"}},
            "required": ["project_id"],
        },
    },
    {
        "name": "prkit_delegate_swarm",
        "description": "Delegate a scoped task directly through Swarm with generation fencing and metering.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "generation": {"type": "integer"},
                "worker": {"type": "string"},
                "task_ref": {"type": "string"},
                "estimated_cost_cents": {"type": "integer"},
                "estimated_tokens": {"type": "integer"},
            },
            "required": ["project_id", "generation", "worker", "task_ref"],
        },
    },
    {
        "name": "prkit_record_decision",
        "description": "Record a fenced controller decision by reference.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "generation": {"type": "integer"},
                "decision_type": {"type": "string"},
                "summary": {"type": "string"},
                "ref_uri": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["project_id", "generation", "decision_type", "summary", "ref_uri"],
        },
    },
    {
        "name": "prkit_advisory_handoff",
        "description": "Produce a read-only advisory handoff for unsupported clients.",
        "inputSchema": {"type": "object", "properties": {"project_id": {"type": "string"}}, "required": ["project_id"]},
    },
]


class MCPStdioBridge:
    """Optional JSON-RPC 2.0 MCP bridge over stdin/stdout for external clients such as Codex.

    Note: ``CODEX_LIVE_VERIFIED`` is False until verified against a live Codex client.
    """

    def __init__(
        self,
        api: ControllerAPI,
        *,
        project_id: str,
        controller_id: str,
        token: str,
        generation: int | None = None,
    ) -> None:
        self.api = api
        self.project_id = project_id
        self.controller_id = controller_id
        self.token = token
        self.generation = generation
        self.closed = False

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        msg_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = dict(msg.get("params") or {})

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "prkit-controller-mcp", "version": API_VERSION},
                    "_meta": {
                        "codex_live_verified": CODEX_LIVE_VERIFIED,
                        "notice": "Demonstrate against a real Codex client before claiming Codex compatibility.",
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": MCP_TOOLS_SPEC}}

        if method == "tools/call":
            name = str(params.get("name") or "")
            args = dict(params.get("arguments") or {})
            rpc_method = MCP_TOOL_TO_METHOD.get(name)
            if rpc_method is None:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "isError": True,
                        "content": [
                            {
                                "type": "text",
                                "text": canonical_json(
                                    {"code": "TOOL_NOT_EXPOSED", "message": f"Tool {name!r} is not exposed"}
                                ),
                            }
                        ],
                    },
                }
            rpc_params = dict(args)
            rpc_params.setdefault("project_id", self.project_id)
            rpc_params["controller_id"] = self.controller_id
            rpc_params["token"] = self.token
            if "generation" not in rpc_params and self.generation is not None:
                rpc_params["generation"] = self.generation
            resp = self.api.dispatch_rpc(
                {"api_version": API_VERSION, "id": msg_id, "method": rpc_method, "params": rpc_params}
            )
            if resp["ok"]:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {"isError": False, "content": [{"type": "text", "text": canonical_json(resp["result"])}]},
                }
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"isError": True, "content": [{"type": "text", "text": canonical_json(resp["error"])}]},
            }

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve(self, inp: TextIO = sys.stdin, out: TextIO = sys.stdout) -> dict[str, Any]:
        """Process JSON-RPC messages until EOF, then close cleanly while preserving the project."""
        try:
            for line in inp:
                text = line.strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError as exc:
                    err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
                    out.write(canonical_json(err) + "\n")
                    out.flush()
                    continue
                resp = self.handle_message(msg)
                if resp is not None:
                    out.write(canonical_json(resp) + "\n")
                    out.flush()
        finally:
            info = self.close()
        return info

    def close(self) -> dict[str, Any]:
        if self.closed:
            return {"status": "already_closed"}
        self.closed = True
        return self.api.close_session(
            project_id=self.project_id,
            controller_id=self.controller_id,
            generation=self.generation,
            reason="mcp_bridge_closed",
        )


def _main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="prkit controller API CLI")
    parser.add_argument("--db", required=True, help="Path to SQLite DB")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--controller-id", required=True)
    import os
    parser.add_argument("--generation", type=int, default=None)
    parser.add_argument("--mode", choices=("mcp-stdio",), default="mcp-stdio")
    args = parser.parse_args(argv)
    with ControllerAPI(args.db) as api:
        bridge = MCPStdioBridge(
            api,
            project_id=args.project_id,
            controller_id=args.controller_id,
            token=os.environ["PRKIT_CONTROLLER_TOKEN"],
            generation=args.generation,
        )
        bridge.serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
