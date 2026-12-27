from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
from types import SimpleNamespace

import pytest

from prkit.projects import Projects
from prkit.snapshots import (
    CandidateSafetyError,
    FILE_ATTRIBUTE_REPARSE_POINT,
    IO_REPARSE_TAG_MOUNT_POINT,
    SnapshotStore,
    UnsafeInputError,
    apply_candidate,
    freeze_directory,
    freeze_empty,
    freeze_git_tree,
    guard_candidate_apply,
    verify_workspace,
)


def test_empty_project_and_plain_directory_work_without_git_installed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Block git completely to verify zero Git dependency for empty & plain directories.
    monkeypatch.setenv("PATH", "")

    def _forbid_subprocess(*args: object, **kwargs: object) -> object:
        raise AssertionError("Plain directory snapshot must not invoke git or subprocess")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    db_path = tmp_path / "snap.db"
    pid = Projects(db_path).create("No-git directory project")

    empty_manifest = freeze_empty(pid, build_prerequisites=("python>=3.11",))
    assert empty_manifest.source_kind == "empty"
    assert len(empty_manifest.files) == 0
    assert empty_manifest.base.kind == "empty"
    assert empty_manifest.build_prerequisites[0].name == "python>=3.11"

    # Immutability check on InputManifest.
    with pytest.raises(AttributeError):
        empty_manifest.manifest_digest = "tampered"  # type: ignore[misc]
    with pytest.raises(TypeError):
        empty_manifest.files["injected.py"] = None  # type: ignore[index]

    workspace = tmp_path / "plain_dir"
    (workspace / "src").mkdir(parents=True)
    (workspace / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (workspace / ".gitignore").write_text("*.log\nbuild/\n", encoding="utf-8")
    (workspace / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (workspace / "debug.log").write_text("ignored log\n", encoding="utf-8")
    (workspace / ".env").write_text("DB_PASSWORD=topsecret\n", encoding="utf-8")
    (workspace / "private.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (workspace / ".ssh").mkdir()
    (workspace / ".ssh" / "id_rsa").write_text("ssh-secret\n", encoding="utf-8")

    manifest = freeze_directory(
        pid,
        workspace,
        consumed_globs=("src/**/*.py",),
    )
    assert manifest.source_kind == "directory"
    assert "src/app.py" in manifest.files
    assert "pyproject.toml" in manifest.files
    assert "debug.log" not in manifest.files
    assert ".env" not in manifest.files
    assert "private.pem" not in manifest.files
    assert ".ssh/id_rsa" not in manifest.files

    excluded_by_path = {e.path: e.reason for e in manifest.excluded_inputs}
    assert excluded_by_path["debug.log"] == "ignored"
    assert excluded_by_path[".env"] == "denied"
    assert excluded_by_path["private.pem"] == "denied"
    assert excluded_by_path[".ssh"] == "denied"

    prereq_names = {p.name for p in manifest.build_prerequisites}
    assert "python-pyproject" in prereq_names

    # Persist and reload immutable manifest through SnapshotStore.
    store = SnapshotStore(db_path)
    store.save(manifest)
    loaded = store.get(pid, manifest.snapshot_id)
    assert loaded.manifest_digest == manifest.manifest_digest
    assert loaded.files["src/app.py"].digest == manifest.files["src/app.py"].digest


def test_new_file_matching_consumed_glob_changes_recorded_input(tmp_path: Path) -> None:
    workspace = tmp_path / "glob_dir"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (workspace / "docs").mkdir()
    (workspace / "docs" / "readme.txt").write_text("doc\n", encoding="utf-8")

    m1 = freeze_directory("prj_glob", workspace, consumed_globs=("src/**/*.py",))
    assert m1.consumed_glob_matches["src/**/*.py"] == ("src/a.py",)

    # Adding an unrelated file outside the consumed glob does not alter consumed_glob_digest.
    (workspace / "docs" / "notes.txt").write_text("more notes\n", encoding="utf-8")
    m2 = freeze_directory("prj_glob", workspace, consumed_globs=("src/**/*.py",))
    assert m2.consumed_glob_matches["src/**/*.py"] == ("src/a.py",)
    assert m2.consumed_glob_digest == m1.consumed_glob_digest
    assert m2.manifest_digest != m1.manifest_digest

    # Adding a new file matching the consumed glob changes consumed_glob_matches & digests.
    (workspace / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
    drift = verify_workspace(m1, workspace)
    assert drift.consumed_glob_changed is True
    assert "src/b.py" in drift.added_files

    m3 = freeze_directory("prj_glob", workspace, consumed_globs=("src/**/*.py",))
    assert m3.consumed_glob_matches["src/**/*.py"] == ("src/a.py", "src/b.py")
    assert m3.consumed_glob_digest != m1.consumed_glob_digest
    assert m3.manifest_digest != m2.manifest_digest


def test_git_tree_snapshot_preserves_uncommitted_work_and_rejects_case_collision(
    tmp_path: Path,
) -> None:
    git_bin = shutil.which("git")
    if git_bin is None:
        pytest.skip("git executable not available in environment")

    repo = tmp_path / "git_repo"
    repo.mkdir()

    def git(*args: str) -> str:
        proc = subprocess.run(
            [git_bin, *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    git("init")
    git("config", "user.email", "dev@example.invalid")
    git("config", "user.name", "Dev Tester")

    (repo / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=should_not_enter\n", encoding="utf-8")
    git("add", "app.py", ".env")
    git("commit", "-m", "initial")

    # User has uncommitted edits and an untracked file.
    (repo / "app.py").write_text("VERSION = 2  # uncommitted local work\n", encoding="utf-8")
    (repo / "scratch.txt").write_text("user notes\n", encoding="utf-8")

    manifest = freeze_git_tree("prj_git", repo, ref="HEAD", consumed_globs=("*.py",))
    assert manifest.source_kind == "git_tree"
    assert manifest.base.git_commit is not None
    assert manifest.base.dirty is True
    assert "app.py" in manifest.base.uncommitted_paths
    assert "scratch.txt" in manifest.base.uncommitted_paths
    assert "app.py" in manifest.files
    assert ".env" not in manifest.files
    assert any(e.path == ".env" and e.reason == "denied" for e in manifest.excluded_inputs)

    # Verify uncommitted work was completely preserved on disk.
    assert (repo / "app.py").read_text(encoding="utf-8") == (
        "VERSION = 2  # uncommitted local work\n"
    )
    assert (repo / "scratch.txt").read_text(encoding="utf-8") == "user notes\n"

    # Build a synthetic commit containing an ambiguous case collision (Notes.txt & notes.txt).
    oid1 = git("hash-object", "-w", "--stdin") if False else subprocess.run(
        [git_bin, "hash-object", "-w", "--stdin"],
        cwd=str(repo),
        input=b"upper\n",
        capture_output=True,
        check=True,
    ).stdout.decode("ascii").strip()
    oid2 = subprocess.run(
        [git_bin, "hash-object", "-w", "--stdin"],
        cwd=str(repo),
        input=b"lower\n",
        capture_output=True,
        check=True,
    ).stdout.decode("ascii").strip()

    tree_input = f"100644 blob {oid1}\tNotes.txt\n100644 blob {oid2}\tnotes.txt\n".encode("utf-8")
    collision_tree = subprocess.run(
        [git_bin, "mktree"],
        cwd=str(repo),
        input=tree_input,
        capture_output=True,
        check=True,
    ).stdout.decode("ascii").strip()
    collision_commit = subprocess.run(
        [git_bin, "commit-tree", collision_tree, "-m", "case collision"],
        cwd=str(repo),
        capture_output=True,
        check=True,
    ).stdout.decode("ascii").strip()

    with pytest.raises(UnsafeInputError) as exc_info:
        freeze_git_tree("prj_git", repo, ref=collision_commit)
    assert any(v.kind == "case_collision" for v in exc_info.value.violations)


def test_changed_local_file_cannot_be_silently_overwritten_by_candidate(tmp_path: Path) -> None:
    workspace = tmp_path / "drift_ws"
    workspace.mkdir()
    target = workspace / "main.py"
    target.write_bytes(b"v1 = 1\n")

    manifest = freeze_directory("prj_drift", workspace)

    # Local user edits main.py after freeze.
    target.write_bytes(b"v1 = 999  # local edit\n")
    with pytest.raises(CandidateSafetyError) as exc_info:
        apply_candidate(manifest, workspace, {"main.py": b"candidate overwrite\n"})
    assert any(v.kind == "changed_local_file" for v in exc_info.value.violations)
    assert target.read_bytes() == b"v1 = 999  # local edit\n"

    # Untracked local file cannot be silently overwritten either.
    untracked = workspace / "local_only.txt"
    untracked.write_bytes(b"precious local file")
    with pytest.raises(CandidateSafetyError) as exc_info2:
        apply_candidate(manifest, workspace, {"local_only.txt": b"clobber"})
    assert any(v.kind == "changed_local_file" for v in exc_info2.value.violations)
    assert untracked.read_bytes() == b"precious local file"

    # Clean new file succeeds when no hazards exist.
    target.write_bytes(b"v1 = 1\n")
    applied = apply_candidate(manifest, workspace, {"main.py": b"v2 = 2\n", "new.py": b"ok = True\n"})
    assert applied == ["main.py", "new.py"]
    assert target.read_bytes() == b"v2 = 2\n"
    assert (workspace / "new.py").read_bytes() == b"ok = True\n"


def test_external_link_cannot_enter_snapshot_or_be_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("outside data", encoding="utf-8")

    workspace = tmp_path / "symlink_ws"
    workspace.mkdir()
    (workspace / "ok.txt").write_text("safe", encoding="utf-8")
    base_manifest = freeze_directory("prj_sym", workspace)

    link_path = workspace / "escape.txt"
    created_real_symlink = False
    try:
        os.symlink(outside, link_path)
        created_real_symlink = True
    except OSError:
        link_path.write_text("placeholder", encoding="utf-8")

    if created_real_symlink:
        with pytest.raises(UnsafeInputError) as exc_info:
            freeze_directory("prj_sym", workspace)
        assert any(v.kind == "external_link" and v.path == "escape.txt" for v in exc_info.value.violations)

        with pytest.raises(CandidateSafetyError) as cand_exc:
            apply_candidate(base_manifest, workspace, {"escape.txt": b"overwrite"})
        assert any(v.kind == "external_link" for v in cand_exc.value.violations)
        assert outside.read_text(encoding="utf-8") == "outside data"
    else:
        real_lstat = os.lstat
        real_realpath = os.path.realpath

        def fake_lstat(p: str | os.PathLike[str]) -> os.stat_result:
            if Path(p) == link_path:
                return SimpleNamespace(  # type: ignore[return-value]
                    st_mode=stat.S_IFLNK | 0o777,
                    st_file_attributes=0,
                    st_reparse_tag=0,
                )
            return real_lstat(p)

        def fake_realpath(p: str) -> str:
            if Path(p) == link_path:
                return str(outside)
            return real_realpath(p)

        monkeypatch.setattr(os.path, "realpath", fake_realpath)
        with pytest.raises(UnsafeInputError) as exc_info:
            freeze_directory("prj_sym", workspace, lstat_fn=fake_lstat)
        assert any(v.kind == "external_link" and v.path == "escape.txt" for v in exc_info.value.violations)

        with pytest.raises(CandidateSafetyError) as cand_exc:
            apply_candidate(base_manifest, workspace, {"escape.txt": b"overwrite"}, lstat_fn=fake_lstat)
        assert any(v.kind == "external_link" for v in cand_exc.value.violations)
        assert outside.read_text(encoding="utf-8") == "outside data"


def test_junction_cannot_enter_snapshot_or_be_overwritten(tmp_path: Path) -> None:
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "target.txt"
    outside_file.write_text("outside target", encoding="utf-8")

    workspace = tmp_path / "junction_ws"
    workspace.mkdir()
    (workspace / "keep.txt").write_text("safe", encoding="utf-8")
    base_manifest = freeze_directory("prj_junc", workspace)

    junc_path = workspace / "junc_dir"
    created_real_junction = False
    if os.name == "nt":
        try:
            import _winapi

            _winapi.CreateJunction(str(outside_dir), str(junc_path))
            created_real_junction = True
        except Exception:
            created_real_junction = False

    if created_real_junction:
        try:
            with pytest.raises(UnsafeInputError) as exc_info:
                freeze_directory("prj_junc", workspace)
            assert any(v.kind == "junction" and v.path == "junc_dir" for v in exc_info.value.violations)

            with pytest.raises(CandidateSafetyError) as cand_exc:
                apply_candidate(base_manifest, workspace, {"junc_dir/target.txt": b"overwrite"})
            assert any(v.kind == "junction" for v in cand_exc.value.violations)
            assert outside_file.read_text(encoding="utf-8") == "outside target"
        finally:
            if junc_path.exists():
                os.rmdir(junc_path)
    else:
        # CreateJunction may leave an empty ordinary directory on access denial.
        junc_path.mkdir(exist_ok=True)
        real_lstat = os.lstat

        def fake_junction_lstat(p: str | os.PathLike[str]) -> os.stat_result:
            if Path(p) == junc_path:
                return SimpleNamespace(  # type: ignore[return-value]
                    st_mode=stat.S_IFDIR | 0o755,
                    st_file_attributes=FILE_ATTRIBUTE_REPARSE_POINT,
                    st_reparse_tag=IO_REPARSE_TAG_MOUNT_POINT,
                )
            return real_lstat(p)

        with pytest.raises(UnsafeInputError) as exc_info:
            freeze_directory("prj_junc", workspace, lstat_fn=fake_junction_lstat)
        assert any(v.kind == "junction" and v.path == "junc_dir" for v in exc_info.value.violations)

        with pytest.raises(CandidateSafetyError) as cand_exc:
            apply_candidate(
                base_manifest,
                workspace,
                {"junc_dir/target.txt": b"overwrite"},
                lstat_fn=fake_junction_lstat,
            )
        assert any(v.kind == "junction" for v in cand_exc.value.violations)


def test_ambiguous_case_collision_and_unreadable_input_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "case_ws"
    workspace.mkdir()
    (workspace / "Report.txt").write_text("original report", encoding="utf-8")
    manifest = freeze_directory("prj_case", workspace)

    # Candidate targeting case-colliding path against snapshot is blocked.
    with pytest.raises(CandidateSafetyError) as cand_exc:
        guard_candidate_apply(manifest, workspace, {"report.txt": b"clobber"})
    assert any(v.kind == "case_collision" for v in cand_exc.value.violations)

    # Candidate with two case-colliding new files is blocked.
    with pytest.raises(CandidateSafetyError) as cand_exc2:
        guard_candidate_apply(manifest, workspace, {"NewFile.py": b"a", "newfile.py": b"b"})
    assert any(v.kind == "case_collision" for v in cand_exc2.value.violations)

    # Directory freeze detects ambiguous case collision (real on case-sensitive FS, simulated otherwise).
    real_listdir = os.listdir

    def colliding_listdir(path: Path) -> list[str]:
        if path == Path(os.path.realpath(str(workspace))):
            return ["Report.txt", "report.txt"]
        return real_listdir(path)

    with pytest.raises(UnsafeInputError) as dir_exc:
        freeze_directory("prj_case", workspace, listdir_fn=colliding_listdir)
    assert any(v.kind == "case_collision" for v in dir_exc.value.violations)

    # Unreadable input cannot silently enter snapshot or be overwritten by candidate.
    unreadable = workspace / "locked.txt"
    unreadable.write_bytes(b"locked content")
    os_enforced = False
    try:
        os.chmod(unreadable, 0o000)
        try:
            unreadable.read_bytes()
        except PermissionError:
            os_enforced = True
    except OSError:
        os_enforced = False

    try:
        if os_enforced:
            with pytest.raises(UnsafeInputError) as u_exc:
                freeze_directory("prj_case", workspace)
            assert any(v.kind == "unreadable" and v.path == "locked.txt" for v in u_exc.value.violations)

            with pytest.raises(CandidateSafetyError) as uc_exc:
                apply_candidate(manifest, workspace, {"locked.txt": b"overwrite"})
            assert any(v.kind == "unreadable" for v in uc_exc.value.violations)
        else:
            def deny_read(p: Path) -> bytes:
                if Path(os.path.realpath(str(p))) == Path(os.path.realpath(str(unreadable))):
                    raise PermissionError("Access denied")
                return p.read_bytes()

            with pytest.raises(UnsafeInputError) as u_exc:
                freeze_directory("prj_case", workspace, read_bytes_fn=deny_read)
            assert any(v.kind == "unreadable" and v.path == "locked.txt" for v in u_exc.value.violations)

            with pytest.raises(CandidateSafetyError) as uc_exc:
                apply_candidate(manifest, workspace, {"locked.txt": b"overwrite"}, read_bytes_fn=deny_read)
            assert any(v.kind == "unreadable" for v in uc_exc.value.violations)
            assert unreadable.read_bytes() == b"locked content"
    finally:
        try:
            os.chmod(unreadable, 0o644)
        except OSError:
            pass
