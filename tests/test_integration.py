from __future__ import annotations

import importlib.util
import threading
from pathlib import Path
from typing import Any

from prkit.integration import FileEdit, IntegrationManager


def _load_exporter(module_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(f"exporter_{abs(hash(str(module_path)))}", str(module_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BASE_EXPORTER = """def encode_row(row):
    return ",".join(str(x) for x in row) + "\\n"


def stream_export(rows):
    chunks = []
    for row in rows:
        chunks.append(encode_row(row))
    return "".join(chunks)
"""


def test_two_change_streaming_failure_isolated_repaired_and_promoted(tmp_path: Path) -> None:
    mgr = IntegrationManager(
        tmp_path / "integ.db",
        required_evidence=["unit_tests", "integration_test"],
        isolate_root=tmp_path / "isolated",
    )
    try:
        mgr.init_target("csv_export", "v1", {"exporter.py": BASE_EXPORTER})

        # Patch A (alice): changes encode_row to emit UTF-8 bytes. Passes alone if consumer handles bytes.
        patch_a = mgr.submit_patch(
            target="csv_export",
            owner="alice",
            base_version="v1",
            edits=[
                FileEdit(
                    path="exporter.py",
                    op="replace_lines",
                    start_line=1,
                    end_line=2,
                    expected_old='def encode_row(row):\n    return ",".join(str(x) for x in row) + "\\n"\n',
                    content='def encode_row(row):\n    return (",".join(str(x) for x in row) + "\\n").encode("utf-8")\n',
                )
            ],
            evidence={"unit_tests": True},
        )
        # Patch B (bob): buffers chunks and joins with str separator (expects str chunks).
        patch_b = mgr.submit_patch(
            target="csv_export",
            owner="bob",
            base_version="v1",
            edits=[
                FileEdit(
                    path="exporter.py",
                    op="replace_lines",
                    start_line=5,
                    end_line=9,
                    expected_old='def stream_export(rows):\n    chunks = []\n    for row in rows:\n        chunks.append(encode_row(row))\n    return "".join(chunks)\n',
                    content='def stream_export(rows):\n    chunks = [encode_row(row) for row in rows]\n    return "".join(chunks).upper()\n',
                )
            ],
            evidence={"unit_tests": True},
        )

        # Verify each part passes independently against its own contract expectation.
        alone_a = mgr.integrate(
            "csv_export",
            [patch_a],
            test_fn=lambda _files, d: {"passed": isinstance(_load_exporter(d / "exporter.py").encode_row([1, 2]), bytes)},
        )
        assert alone_a.status == "passed"

        alone_b = mgr.integrate(
            "csv_export",
            [patch_b],
            test_fn=lambda _files, d: {"passed": _load_exporter(d / "exporter.py").stream_export([["a", "b"]]) == "A,B\n"},
        )
        assert alone_b.status == "passed"

        # Combined integration applies cleanly (non-overlapping lines), yet real export raises TypeError!
        def run_export_test(_files: dict[str, str], d: Path) -> dict[str, Any]:
            mod = _load_exporter(d / "exporter.py")
            out = mod.stream_export([["a", "b"], ["c", "d"]])
            return {"passed": out == b"A,B\nC,D\n" or out == "A,B\nC,D\n"}

        combo = mgr.integrate("csv_export", [patch_a, patch_b], test_fn=run_export_test)
        assert combo.status == "failed"
        assert "TypeError" in (combo.failure_reason or "")
        assert combo.isolated_dir is not None and Path(combo.isolated_dir).exists()

        # Prevent acceptance of failing combination; base remains untouched at v1.
        prom_bad = mgr.promote(combo.run_id, evidence={"integration_test": True})
        assert prom_bad.promoted is False
        assert mgr.get_base("csv_export")[0] == "v1"
        assert len(mgr.list_preserved_patches("csv_export")) >= 2

        # Repair patch B to decode byte chunks cleanly, repeat checks on fresh base, and promote.
        patch_b_repair = mgr.submit_patch(
            target="csv_export",
            owner="bob",
            base_version="v1",
            parent_patch_id=patch_b,
            edits=[
                FileEdit(
                    path="exporter.py",
                    op="replace_lines",
                    start_line=5,
                    end_line=9,
                    content=(
                        "def stream_export(rows):\n"
                        "    chunks = [encode_row(row) for row in rows]\n"
                        '    text = "".join(c.decode("utf-8") if isinstance(c, bytes) else c for c in chunks)\n'
                        "    return text.upper()\n"
                    ),
                )
            ],
            evidence={"unit_tests": True},
        )
        repaired = mgr.integrate("csv_export", [patch_a, patch_b_repair], test_fn=run_export_test)
        assert repaired.status == "passed"
        prom_ok = mgr.promote(repaired.run_id, new_base_version="v2", evidence={"integration_test": True})
        assert prom_ok.promoted is True
        assert mgr.get_base("csv_export")[0] == "v2"
    finally:
        mgr.close()


def test_overlapping_edits_route_to_single_owner_with_both_proposals(tmp_path: Path) -> None:
    with IntegrationManager(tmp_path / "conf.db") as mgr:
        mgr.init_target("proj", "v1", {"app.py": "line1\nline2\nline3\n"})
        mgr.set_ownership("proj", "app.py", "lead_owner")

        pa = mgr.submit_patch(
            target="proj",
            owner="alice",
            base_version="v1",
            edits=[FileEdit(path="app.py", op="replace_lines", start_line=2, end_line=2, content="alice\n")],
        )
        pb = mgr.submit_patch(
            target="proj",
            owner="bob",
            base_version="v1",
            edits=[FileEdit(path="app.py", op="replace_lines", start_line=2, end_line=2, content="bob\n")],
        )
        res = mgr.integrate("proj", [pa, pb])
        assert res.status == "conflict"
        assert len(res.conflicts) == 1
        c = res.conflicts[0]
        assert c["assigned_owner"] == "lead_owner"
        assert c["proposal_a"]["content"] == "alice\n"
        assert c["proposal_b"]["content"] == "bob\n"
        # Both conflicting patches remain preserved.
        assert {p["patch_id"] for p in mgr.list_preserved_patches("proj")} == {pa, pb}


def test_ownership_changed_inputs_evidence_and_human_edit_protection(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("base\n", encoding="utf-8")

    with IntegrationManager(tmp_path / "guards.db", required_evidence=["tests"]) as mgr:
        mgr.init_target("proj", "v1", {"app.py": "base\n", "core.py": "core\n"})
        mgr.set_ownership("proj", "core.py", "owner_core")
        mgr.set_input_version("proj", "spec", "s1")

        # Unauthorized ownership edit rejected at integrate.
        p_wrong_owner = mgr.submit_patch(
            target="proj",
            owner="outsider",
            base_version="v1",
            edits=[FileEdit(path="core.py", op="write", content="tampered\n")],
        )
        r_own = mgr.integrate("proj", [p_wrong_owner])
        assert r_own.status == "rejected"
        assert "ownership_violation" in (r_own.failure_reason or "")

        # Valid patch, but missing evidence blocks promotion.
        p_ok = mgr.submit_patch(
            target="proj",
            owner="dev",
            base_version="v1",
            input_versions={"spec": "s1"},
            edits=[FileEdit(path="app.py", op="write", content="updated\n")],
        )
        r_ok = mgr.integrate("proj", [p_ok])
        assert r_ok.status == "passed"
        assert "missing_evidence" in mgr.promote(r_ok.run_id).reason

        # Changed input blocks promotion and preserves losing patch.
        mgr.set_input_version("proj", "spec", "s2")
        assert "changed_input" in mgr.promote(r_ok.run_id, evidence={"tests": True}).reason
        mgr.set_input_version("proj", "spec", "s1")

        # Local human edit on disk protects file from overwrite.
        (ws / "app.py").write_text("human local edit\n", encoding="utf-8")
        prot = mgr.promote(r_ok.run_id, evidence={"tests": True}, workspace_dir=ws)
        assert prot.promoted is False
        assert "human_edit_protected" in prot.reason
        assert (ws / "app.py").read_text(encoding="utf-8") == "human local edit\n"


def test_simultaneous_promotions_serialize_and_preserve_loser(tmp_path: Path) -> None:
    db_path = tmp_path / "race.db"
    with IntegrationManager(db_path) as setup:
        setup.init_target("proj", "v1", {"a.txt": "a\n", "b.txt": "b\n"})
        p1 = setup.submit_patch(
            target="proj", owner="alice", base_version="v1", edits=[FileEdit(path="a.txt", op="write", content="a2\n")]
        )
        p2 = setup.submit_patch(
            target="proj", owner="bob", base_version="v1", edits=[FileEdit(path="b.txt", op="write", content="b2\n")]
        )
        r1 = setup.integrate("proj", [p1])
        r2 = setup.integrate("proj", [p2])
        assert r1.status == "passed" and r2.status == "passed"

    barrier = threading.Barrier(2)
    results: list[Any] = []

    def worker(run_id: str, ver: str) -> None:
        with IntegrationManager(db_path) as m:
            barrier.wait()
            results.append(m.promote(run_id, new_base_version=ver))

    t1 = threading.Thread(target=worker, args=(r1.run_id, "v2_a"))
    t2 = threading.Thread(target=worker, args=(r2.run_id, "v2_b"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    winners = [r for r in results if r.promoted]
    losers = [r for r in results if not r.promoted]
    assert len(winners) == 1
    assert len(losers) == 1
    assert losers[0].reason == "changed_base"
    assert len(losers[0].preserved_patches) == 1

    with IntegrationManager(db_path) as check:
        preserved = check.list_preserved_patches("proj")
        assert len(preserved) == 1
        assert preserved[0]["patch_id"] in losers[0].preserved_patches
