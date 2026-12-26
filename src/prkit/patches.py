"""Safe patch construction, integrity verification, and isolated git apply."""
from __future__ import annotations

import difflib
import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from prkit.errors import PatchError
from prkit.redact import contains_pem_private_key, contains_secret, is_private_path

ALLOWED_EXTENSIONS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".rs", ".go", ".java", ".kt", ".c", ".h", ".cpp", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".scala", ".zig",
    ".vue", ".svelte", ".astro", ".graphql", ".proto",
    ".sh", ".ps1", ".bat", ".cmd",
    ".css", ".scss", ".less", ".html", ".xml", ".svg",
    ".sql", ".md", ".txt", ".json", ".toml", ".yaml", ".yml", ".ini", ".cfg",
})

ALLOWED_DOTFILES = frozenset({".gitignore", ".gitattributes", ".editorconfig", ".prettierrc", ".eslintrc"})

NEW_TEST_RE = re.compile(
    r"(^|/)(?:"
    r"test_[\w-]+\.py|[\w-]+_test\.py"
    r"|[\w.-]+\.(?:test|spec)\.[cm]?[jt]sx?"
    r"|[\w-]+_test\.go|[\w-]+_test\.rs"
    r"|[\w-]+Test\.(?:java|kt|cs)"
    r")$"
)

SENSITIVE_AUTO_APPLY_RE = re.compile(
    r"(?i)(?:^|/)(?:"
    r"\.github/workflows/|\.gitlab-ci\.yml$|CODEOWNERS$"
    r"|\.prkit/|\.claude/|\.codex/|\.agent/|\.git/hooks/"
    r"|AGENTS\.md$|CLAUDE\.md$|GEMINI\.md$"
    r")"
)

WINDOWS_RESERVED_RE = re.compile(
    r"(?i)(?:^|/)(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:[./]|$)"
)

# Allows modern framework paths like Next.js app/[id]/page.tsx, app/(group)/layout.tsx, @slot
SAFE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.@()\[\]+-]+$")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_safe_finding_path(path: str) -> bool:
    """Validate a relative path for reporting a finding (decoupled from auto-apply restrictions).

    Allows reporting real defects in CI workflows, shell scripts, dotfiles, and framework routes.
    """
    if not isinstance(path, str) or not path or "\\" in path or path.startswith("/"):
        return False
    parts = path.split("/")
    if any(not p or p in (".", "..") or not SAFE_PATH_SEGMENT_RE.fullmatch(p) for p in parts):
        return False
    if WINDOWS_RESERVED_RE.search(path):
        return False
    if is_private_path(path):
        return False
    return True


def is_safe_patch_path(path: str) -> bool:
    """Validate a relative file path for safe patch generation and automatic application."""
    if not is_safe_finding_path(path):
        return False
    name = Path(path).name
    if name.startswith(".") and name not in ALLOWED_DOTFILES:
        return False
    if name not in ALLOWED_DOTFILES and Path(path).suffix.lower() not in ALLOWED_EXTENSIONS:
        return False
    if SENSITIVE_AUTO_APPLY_RE.search(path):
        return False
    return True


def build_patch(
    source: dict[str, str],
    edits: list[dict[str, Any]],
    *,
    max_edits: int | None = None,
    max_patch_bytes: int | None = None,
) -> tuple[bytes, dict[str, str], str]:
    """Construct a unified diff from unique literal edits.

    Returns (diff_bytes, changed_files_map, test_id).
    Rejects path traversal, sensitive/workflow paths, secrets, ambiguous matches,
    and binary null bytes. Normalizes CRLF line endings cleanly.
    """
    if not isinstance(edits, list) or not edits:
        raise PatchError("Expected at least 1 edit")
    if max_edits is not None and len(edits) > max_edits:
        raise PatchError(f"Expected 1-{max_edits} edits")

    changed: dict[str, str] = {}
    test_id = ""

    for edit in edits:
        if not isinstance(edit, dict):
            raise PatchError("Each edit must be a JSON object")
        path = edit.get("path")
        old = edit.get("old")
        new = edit.get("new")
        if not isinstance(path, str) or not is_safe_patch_path(path):
            raise PatchError(f"Disallowed or unsafe patch path: {path!r}")
        if not isinstance(old, str) or not isinstance(new, str):
            raise PatchError("Edit 'old' and 'new' must be strings")
        if "\0" in old or "\0" in new:
            raise PatchError("Binary null characters are not allowed in edits")

        # Normalize CRLF so Windows-edited files patch cleanly
        old_norm = old.replace("\r\n", "\n")
        new_norm = new.replace("\r\n", "\n")
        raw_before = changed.get(path, source.get(path, ""))
        before = raw_before.replace("\r\n", "\n")

        if not old_norm:
            if path in source or path in changed or not NEW_TEST_RE.search(path):
                raise PatchError(f"Empty 'old' is only permitted when creating a new test file: {path!r}")
            after = new_norm
            if not test_id:
                test_id = Path(path).stem
        else:
            if before.count(old_norm) != 1:
                raise PatchError(f"Literal 'old' snippet must match exactly once in {path!r}")
            after = before.replace(old_norm, new_norm, 1)

        if any(contains_secret(v) for v in (path, old_norm, new_norm)):
            raise PatchError("Edit contains secret-like material")
        if before == after:
            raise PatchError(f"Edit produced no change in {path!r}")
        changed[path] = after
        if not test_id and NEW_TEST_RE.search(path):
            test_id = Path(path).stem

    diff_bytes = _render_diff(source, changed)
    if max_patch_bytes is not None and len(diff_bytes) > max_patch_bytes:
        raise PatchError("Generated patch exceeds maximum size limit")
    return diff_bytes, changed, test_id


def _render_diff(source: dict[str, str], changed: dict[str, str]) -> bytes:
    diff_parts: list[str] = []
    for path, after in sorted(changed.items()):
        before = source.get(path, "").replace("\r\n", "\n")
        diff_parts.append(f"diff --git a/{path} b/{path}\n")
        if path not in source:
            diff_parts.append("new file mode 100644\n")
        udiff = difflib.unified_diff(
            before.splitlines(True),
            after.splitlines(True),
            f"a/{path}" if path in source else "/dev/null",
            f"b/{path}",
            lineterm="\n",
        )
        for line in udiff:
            if contains_secret(line):
                raise PatchError("Generated diff context contains sensitive material")
            diff_parts.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")

    return "".join(diff_parts).encode("utf-8")


def _run_git(repo_dir: Path, *args: str, data: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        input=data,
        capture_output=True,
        env=env,
        timeout=300,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise PatchError(f"git {' '.join(args[:2])} failed: {err[:300]}")
    return proc.stdout


def _combine_batch(repo: Path, head: str, batch: list[tuple[bytes, dict[str, Any]]],
                   env: dict[str, str]) -> tuple[bytes, dict[str, str]]:
    """Verify each independent result, then merge changed lines in HEAD coordinates."""
    source: dict[str, str] = {}
    changes: dict[str, list[tuple[int, int, list[str]]]] = {}
    changed: dict[str, str] = {}
    for diff, finding in batch:
        _run_git(repo, "read-tree", head, env=env)
        _run_git(repo, "apply", "--cached", "--whitespace=nowarn", "-", data=diff, env=env)
        paths = set(_run_git(repo, "diff", "--cached", "--name-only", "-z", head, env=env)
                    .decode().rstrip("\0").split("\0"))
        if paths != set(finding["patch_files"]):
            raise PatchError("Individual patch file set does not match manifest")
        for path in paths:
            blob = _run_git(repo, "show", f":{path}", env=env)
            if sha256_bytes(blob) != finding.get("patch_outputs", {}).get(path):
                raise PatchError(f"Verified output hash mismatch for {path}")
            if not _run_git(repo, "ls-tree", head, "--", path, env=env):
                if path in changed:
                    raise PatchError(f"Conflicting file creation: {path}")
                try:
                    changed[path] = blob.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise PatchError(f"Non-UTF-8 file cannot be batch-merged: {path}") from exc
                continue
            if path not in source:
                try:
                    source[path] = _run_git(repo, "show", f"{head}:{path}", env=env).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise PatchError(f"Non-UTF-8 file cannot be batch-merged: {path}") from exc
            before = source[path].splitlines(True)
            try:
                after = blob.decode("utf-8").splitlines(True)
            except UnicodeDecodeError as exc:
                raise PatchError(f"Non-UTF-8 file cannot be batch-merged: {path}") from exc
            edits = changes.setdefault(path, [])
            for tag, start, stop, left, right in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
                if tag == "equal":
                    continue
                if any(start == a or (start < b and a < stop) for a, b, _ in edits):
                    raise PatchError(f"Overlapping changes in {path}")
                edits.append((start, stop, after[left:right]))

    for path, edits in changes.items():
        lines = source[path].splitlines(True)
        for start, stop, replacement in sorted(edits, reverse=True):
            lines[start:stop] = replacement
        changed[path] = "".join(lines)
    return _render_diff(source, changed), {p: sha256_bytes(text.encode()) for p, text in changed.items()}


def apply_verified_patches(
    repo_dir: Path,
    patches_batch: list[tuple[bytes, dict[str, Any]]],
    *,
    expected_branch_not: tuple[str, ...] = ("", "main", "master"),
    allow_base_branch: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Verify repo state, HEAD SHA, digests, and outputs in an isolated git index before applying.

    Never auto-commits, pushes, or overwrites dirty user edits.
    """
    branch = _run_git(repo_dir, "branch", "--show-current").decode("utf-8").strip()
    if not allow_base_branch and branch in expected_branch_not:
        raise PatchError(f"Refusing to apply patch on branch {branch!r}; check out a working branch first")

    head_sha = _run_git(repo_dir, "rev-parse", "HEAD").decode("utf-8").strip()
    touched_paths: set[str] = set()
    combined_diff = b""
    shared = False

    for diff_bytes, finding in patches_batch:
        reviewed_sha = finding.get("reviewed_sha", "")
        if reviewed_sha and reviewed_sha != head_sha:
            raise PatchError(
                f"Stale patch for {finding['id']}: reviewed SHA {reviewed_sha[:12]} != current HEAD {head_sha[:12]}"
            )
        expected_digest = finding.get("patch_sha256", "")
        if not expected_digest or sha256_bytes(diff_bytes) != expected_digest:
            raise PatchError(f"Patch digest mismatch for {finding['id']}")
        files = finding.get("patch_files", [])
        if not files:
            raise PatchError(f"Finding {finding['id']} has no patch files")
        if any(not is_safe_patch_path(p) for p in files):
            raise PatchError(f"Finding {finding['id']} touches a disallowed path")
        if touched_paths.intersection(files):
            shared = True
        for rel in files:
            full = repo_dir / rel
            if full.is_symlink():
                raise PatchError(f"Refusing to patch symlink: {rel}")
            root_resolved = repo_dir.resolve()
            parent = full.parent
            while parent != repo_dir and parent != parent.parent:
                if parent.is_symlink():
                    raise PatchError(f"Refusing to patch through symlinked directory: {rel}")
                parent = parent.parent
            try:
                full.resolve(strict=False).relative_to(root_resolved)
            except ValueError as exc:
                raise PatchError(f"Patch target escapes repository root: {rel}") from exc
        touched_paths.update(files)
        combined_diff += diff_bytes

    dirty = _run_git(repo_dir, "status", "--porcelain", "--", *sorted(touched_paths)).strip()
    if dirty:
        raise PatchError("Target files have uncommitted local changes; commit or stash before --apply")

    # Isolated index dry-run validation before touching the user's working tree.
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "prkit-check.index"))
        outputs = {p: digest for _, f in patches_batch for p, digest in (f.get("patch_outputs") or {}).items()}
        if shared:
            combined_diff, outputs = _combine_batch(repo_dir, head_sha, patches_batch, env)
        _run_git(repo_dir, "read-tree", head_sha, env=env)
        _run_git(repo_dir, "apply", "--cached", "--check", "-", data=combined_diff, env=env)
        _run_git(repo_dir, "apply", "--cached", "--whitespace=nowarn", "-", data=combined_diff, env=env)
        raw_names = _run_git(repo_dir, "diff", "--cached", "--name-only", "-z", head_sha, env=env).decode("utf-8")
        actual_paths = {p for p in raw_names.split("\0") if p}
        if actual_paths != touched_paths:
            raise PatchError("Applied file set does not match finding manifest")
        for path, expected_hash in outputs.items():
            actual_blob = _run_git(repo_dir, "show", f":{path}", env=env)
            if sha256_bytes(actual_blob) != expected_hash:
                raise PatchError(f"Verified output hash mismatch for {path}")

    if _run_git(repo_dir, "rev-parse", "HEAD").decode("utf-8").strip() != head_sha:
        raise PatchError("Repository HEAD changed during patch verification")

    if not dry_run:
        _run_git(repo_dir, "apply", "--index", "--whitespace=nowarn", "-", data=combined_diff)

    return {
        "applied": not dry_run,
        "dry_run": dry_run,
        "head_sha": head_sha,
        "branch": branch,
        "files": sorted(touched_paths),
    }
