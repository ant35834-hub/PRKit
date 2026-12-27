from __future__ import annotations
from pathlib import Path
import os, sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from prkit.maintenance import AuthorizationError, MaintenanceError, MandateManager, NotFoundError, StaleClaimError

class Clock:
    def __init__(self, t: float = 1000.0) -> None: self.t = t
    def __call__(self) -> float: return self.t

def _mgr(path: Path, clock: Clock | None = None) -> MandateManager:
    return MandateManager(path, clock=clock or Clock(), default_lease_seconds=30.0)

def test_restart_durability_and_claim_by_id(tmp_path: Path) -> None:
    path, clk = tmp_path / "m.json", Clock()
    mgr = _mgr(path, clk)
    m = mgr.create_mandate("proj-a", ["lint"], max_items=2, approved_by="alice")
    w = mgr.enqueue(m.mandate_id, project_id="proj-a", kind="lint", summary="fix", payload={"files": ["a.py"]})
    w.payload["files"].append("mutated.py")
    reopened = _mgr(path, clk)
    assert reopened.get_item(w.item_id, project_id="proj-a").payload == {"files": ["a.py"]}
    c = reopened.claim_by_id(w.item_id, project_id="proj-a", controller_id="c1")
    assert (c.status, c.attempt, c.lease_token) == ("claimed", 1, 1)
    done = reopened.complete(c.item_id, project_id="proj-a", controller_id="c1", lease_token=c.lease_token, receipt="sha256:abc")
    assert (done.status, done.result) == ("completed", "sha256:abc")
    assert [e.action for e in reopened.audit_log(project_id="proj-a")] == ["mandate_created", "item_enqueued", "item_claimed", "item_completed"]

def test_idempotency_quota_and_validation(tmp_path: Path) -> None:
    clk = Clock()
    mgr = _mgr(tmp_path / "m.json", clk)
    m1 = mgr.create_mandate("p1", ["deps"], max_items=1, approved_by="alice")
    m2 = mgr.create_mandate("p1", ["deps"], max_items=2, approved_by="alice")
    w1 = mgr.enqueue(m1.mandate_id, project_id="p1", kind="deps", summary="bump", idempotency_key="k1")
    assert mgr.enqueue(m1.mandate_id, project_id="p1", kind="deps", summary="bump", idempotency_key="k1").item_id == w1.item_id
    with pytest.raises(AuthorizationError): mgr.enqueue(m1.mandate_id, project_id="p1", kind="deps", summary="extra", idempotency_key="k2")
    with pytest.raises(MaintenanceError): mgr.enqueue(m2.mandate_id, project_id="p1", kind="deps", summary="hijack", idempotency_key="k1")
    with pytest.raises(AuthorizationError): mgr.enqueue(m2.mandate_id, project_id="p1", kind="shell", summary="bad")
    with pytest.raises(MaintenanceError): mgr.enqueue(m2.mandate_id, project_id="p1", kind="deps", summary="bad", payload={"x": object()})
    with pytest.raises(MaintenanceError): mgr.create_mandate("p1", ["deps"], max_items=1, approved_by="alice", expires_at=clk.t)

def test_fifo_and_project_isolation(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path / "m.json")
    m1 = mgr.create_mandate("p1", ["lint"], max_items=5, approved_by="a")
    m2 = mgr.create_mandate("p2", ["lint"], max_items=5, approved_by="b")
    a1 = mgr.enqueue(m1.mandate_id, project_id="p1", kind="lint", summary="1")
    b1 = mgr.enqueue(m2.mandate_id, project_id="p2", kind="lint", summary="2")
    a2 = mgr.enqueue(m1.mandate_id, project_id="p1", kind="lint", summary="3")
    assert mgr.claim_next(project_id="p1", controller_id="c1").item_id == a1.item_id
    assert mgr.claim_next(project_id="p1", controller_id="c1").item_id == a2.item_id
    assert mgr.claim_next(project_id="p1", controller_id="c1") is None
    with pytest.raises(NotFoundError): mgr.get_mandate(m2.mandate_id, project_id="p1")
    with pytest.raises(NotFoundError): mgr.get_item(b1.item_id, project_id="p1")
    with pytest.raises(NotFoundError): mgr.claim_by_id(b1.item_id, project_id="p1", controller_id="c1")
    assert all(e.project_id == "p1" for e in mgr.audit_log(project_id="p1"))

def test_pause_resume_and_irreversible_revoke(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path / "m.json")
    m = mgr.create_mandate("p1", ["lint"], max_items=3, approved_by="alice")
    w1 = mgr.enqueue(m.mandate_id, project_id="p1", kind="lint", summary="1")
    assert mgr.pause_mandate(m.mandate_id, project_id="p1").status == "paused"
    with pytest.raises(AuthorizationError): mgr.enqueue(m.mandate_id, project_id="p1", kind="lint", summary="2")
    assert mgr.claim_next(project_id="p1", controller_id="c1") is None
    with pytest.raises(AuthorizationError): mgr.claim_by_id(w1.item_id, project_id="p1", controller_id="c1")
    assert mgr.resume_mandate(m.mandate_id, project_id="p1").status == "active"
    w2 = mgr.enqueue(m.mandate_id, project_id="p1", kind="lint", summary="2")
    mgr.claim_by_id(w1.item_id, project_id="p1", controller_id="c1")
    assert mgr.revoke_mandate(m.mandate_id, project_id="p1", reason="done").status == "revoked"
    assert mgr.revoke_mandate(m.mandate_id, project_id="p1").status == "revoked"
    assert mgr.get_item(w2.item_id, project_id="p1").status == "cancelled"
    assert mgr.get_item(w1.item_id, project_id="p1").status == "claimed"
    with pytest.raises(AuthorizationError): mgr.resume_mandate(m.mandate_id, project_id="p1")
    with pytest.raises(AuthorizationError): mgr.pause_mandate(m.mandate_id, project_id="p1")

def test_expiry_and_emergency_stop_semantics(tmp_path: Path) -> None:
    clk = Clock()
    mgr = _mgr(tmp_path / "m.json", clk)
    m1 = mgr.create_mandate("p1", ["lint"], max_items=3, approved_by="a")
    m2 = mgr.create_mandate("p1", ["lint"], max_items=2, approved_by="a", expires_at=clk.t + 10)
    m3 = mgr.create_mandate("p1", ["lint"], max_items=1, approved_by="a")
    mgr.revoke_mandate(m3.mandate_id, project_id="p1")
    w1 = mgr.enqueue(m1.mandate_id, project_id="p1", kind="lint", summary="active")
    c1 = mgr.claim_by_id(w1.item_id, project_id="p1", controller_id="c1")
    mgr.emergency_stop(actor="ops", reason="incident")
    assert mgr.is_stopped() is True
    with pytest.raises(AuthorizationError): mgr.enqueue(m1.mandate_id, project_id="p1", kind="lint", summary="blocked")
    with pytest.raises(AuthorizationError): mgr.claim_next(project_id="p1", controller_id="c1")
    assert mgr.complete(c1.item_id, project_id="p1", controller_id="c1", lease_token=c1.lease_token, receipt="ok").status == "completed"
    mgr.clear_emergency_stop(actor="ops")
    assert mgr.is_stopped() is False
    with pytest.raises(AuthorizationError): mgr.resume_mandate(m3.mandate_id, project_id="p1")
    clk.t += 10
    with pytest.raises(AuthorizationError): mgr.enqueue(m2.mandate_id, project_id="p1", kind="lint", summary="exp")

def test_stale_controller_requeue_and_quarantine(tmp_path: Path) -> None:
    clk = Clock()
    mgr = _mgr(tmp_path / "m.json", clk)
    m = mgr.create_mandate("p1", ["lint"], max_items=2, approved_by="a", expires_at=clk.t + 25)
    w1 = mgr.enqueue(m.mandate_id, project_id="p1", kind="lint", summary="1")
    c1 = mgr.claim_by_id(w1.item_id, project_id="p1", controller_id="c1", lease_seconds=10)
    with pytest.raises(StaleClaimError): mgr.complete(w1.item_id, project_id="p1", controller_id="c1", lease_token=99)
    clk.t += 10
    with pytest.raises(StaleClaimError): mgr.complete(w1.item_id, project_id="p1", controller_id="c1", lease_token=c1.lease_token)
    assert [i.status for i in mgr.requeue_expired(project_id="p1")] == ["queued"]
    c2 = mgr.claim_by_id(w1.item_id, project_id="p1", controller_id="c2", lease_seconds=10)
    assert (c2.attempt, c2.lease_token) == (2, 2)
    with pytest.raises(StaleClaimError): mgr.fail(w1.item_id, project_id="p1", controller_id="c1", lease_token=c1.lease_token, reason="late")
    assert mgr.fail(w1.item_id, project_id="p1", controller_id="c2", lease_token=c2.lease_token, reason="bad", quarantine=True).status == "quarantined"
    w2 = mgr.enqueue(m.mandate_id, project_id="p1", kind="lint", summary="2")
    mgr.claim_by_id(w2.item_id, project_id="p1", controller_id="c2", lease_seconds=10)
    clk.t += 20
    q = mgr.requeue_expired()
    assert len(q) == 1 and q[0].status == "quarantined" and q[0].result == "authority_unavailable_on_lease_expiry"

def test_corrupt_state_and_atomic_write_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "m.json"
    mgr = _mgr(path)
    m = mgr.create_mandate("p1", ["lint"], max_items=1, approved_by="a")
    before = path.read_bytes()
    def _boom(src: str, dst: Path) -> None: raise OSError("disk full")
    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError): mgr.enqueue(m.mandate_id, project_id="p1", kind="lint", summary="fail")
    assert path.read_bytes() == before and list(tmp_path.glob(".tmp-maint-*")) == []
    path.write_text("{bad", encoding="utf-8")
    with pytest.raises(MaintenanceError): mgr.list_mandates()
    path.write_text('{"version": 99}', encoding="utf-8")
    with pytest.raises(MaintenanceError): mgr.list_items()

def test_claim_by_id_rejects_non_queued_and_filters(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path / "m.json")
    m = mgr.create_mandate("p1", ["lint"], max_items=1, approved_by="a")
    w = mgr.enqueue(m.mandate_id, project_id="p1", kind="lint", summary="1")
    mgr.claim_by_id(w.item_id, project_id="p1", controller_id="c1")
    with pytest.raises(MaintenanceError): mgr.claim_by_id(w.item_id, project_id="p1", controller_id="c2")
    assert [i.item_id for i in mgr.list_items(project_id="p1", status="claimed")] == [w.item_id]
    assert [x.mandate_id for x in mgr.list_mandates(project_id="p1", status="active")] == [m.mandate_id]
