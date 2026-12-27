from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import subprocess
from types import MappingProxyType
from typing import Any, Callable, Iterator, Mapping, Sequence
import uuid

from prkit.migrations import (
    BASE_MIGRATIONS,
    apply_migrations,
    format_ts,
    open_database,
    resolve_db_path,
)

FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)

DEFAULT_DENY_EXACT: frozenset[str] = frozenset(
    {
        ".env",
        ".netrc",
        "_netrc",
        ".npmrc",
        ".pypirc",
        ".htpasswd",
        ".git-credentials",
        "id_rsa",
        "id_ed25519",
        "id_dsa",
        "id_ecdsa",
        "credentials",
        "credentials.json",
        "aws_credentials",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "secrets.toml",
        "master.key",
        "private.key",
        "token.json",
    }
)

DEFAULT_DENY_EXTENSIONS: tuple[str, ...] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".kdbx",
    ".keystore",
    ".secret",
    ".secrets",
)

DEFAULT_DENY_DIRS: frozenset[str] = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".secrets",
    }
)

DEFAULT_PREREQ_FILES: Mapping[str, str] = MappingProxyType(
    {
        "pyproject.toml": "python-pyproject",
        "requirements.txt": "python-requirements",
        "setup.py": "python-setuptools",
        "setup.cfg": "python-setup-cfg",
        "package.json": "node-package",
        "Cargo.toml": "rust-cargo",
        "go.mod": "go-module",
        "Makefile": "make",
        "CMakeLists.txt": "cmake",
    }
)


class SnapshotError(Exception):
    """Base error for input snapshots."""


class UnsafeInputError(SnapshotError):
    """Raised when unsafe inputs would otherwise enter a snapshot."""

    def __init__(self, violations: Sequence[InputViolation], message: str | None = None) -> None:
        self.violations = tuple(violations)
        summary = ", ".join(f"{v.kind}:{v.path}" for v in self.violations)
        super().__init__(message or f"Unsafe inputs detected: {summary}")


class CandidateSafetyError(SnapshotError):
    """Raised when applying a candidate would overwrite unsafe or modified files."""

    def __init__(self, violations: Sequence[InputViolation], message: str | None = None) -> None:
        self.violations = tuple(violations)
        summary = ", ".join(f"{v.kind}:{v.path}" for v in self.violations)
        super().__init__(message or f"Candidate apply blocked: {summary}")


@dataclass(frozen=True)
class FileEntry:
    path: str
    digest: str
    size_bytes: int
    mode: int
    executable: bool


@dataclass(frozen=True)
class ExcludedInput:
    path: str
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class BuildPrerequisite:
    name: str
    source_path: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class BaseState:
    kind: str
    root_path: str | None = None
    git_ref: str | None = None
    git_commit: str | None = None
    git_tree: str | None = None
    dirty: bool = False
    uncommitted_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class InputViolation:
    kind: str
    path: str
    detail: str = ""


@dataclass(frozen=True)
class WorkspaceDriftReport:
    clean: bool
    changed_files: tuple[str, ...]
    deleted_files: tuple[str, ...]
    added_files: tuple[str, ...]
    consumed_glob_changed: bool
    violations: tuple[InputViolation, ...]


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, set):
        return frozenset(_freeze_value(v) for v in value)
    return value


def _unfreeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _unfreeze_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_unfreeze_value(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_unfreeze_value(v) for v in value)
    return value


@dataclass(frozen=True)
class InputManifest:
    snapshot_id: str
    project_id: str
    source_kind: str
    created_at: str
    base: BaseState
    files: Mapping[str, FileEntry]
    excluded_inputs: tuple[ExcludedInput, ...]
    build_prerequisites: tuple[BuildPrerequisite, ...]
    consumed_globs: tuple[str, ...]
    consumed_glob_matches: Mapping[str, tuple[str, ...]]
    consumed_glob_digest: str
    metadata: Mapping[str, Any]
    manifest_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "files",
            MappingProxyType(dict(sorted(self.files.items()))),
        )
        object.__setattr__(
            self,
            "consumed_glob_matches",
            MappingProxyType(
                {k: tuple(v) for k, v in sorted(self.consumed_glob_matches.items())}
            ),
        )
        object.__setattr__(self, "metadata", _freeze_value(dict(self.metadata)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "project_id": self.project_id,
            "source_kind": self.source_kind,
            "created_at": self.created_at,
            "base": {
                "kind": self.base.kind,
                "root_path": self.base.root_path,
                "git_ref": self.base.git_ref,
                "git_commit": self.base.git_commit,
                "git_tree": self.base.git_tree,
                "dirty": self.base.dirty,
                "uncommitted_paths": list(self.base.uncommitted_paths),
            },
            "files": {
                path: {
                    "path": entry.path,
                    "digest": entry.digest,
                    "size_bytes": entry.size_bytes,
                    "mode": entry.mode,
                    "executable": entry.executable,
                }
                for path, entry in sorted(self.files.items())
            },
            "excluded_inputs": [
                {"path": e.path, "reason": e.reason, "detail": e.detail}
                for e in self.excluded_inputs
            ],
            "build_prerequisites": [
                {"name": b.name, "source_path": b.source_path, "detail": b.detail}
                for b in self.build_prerequisites
            ],
            "consumed_globs": list(self.consumed_globs),
            "consumed_glob_matches": {
                k: list(v) for k, v in sorted(self.consumed_glob_matches.items())
            },
            "consumed_glob_digest": self.consumed_glob_digest,
            "metadata": _unfreeze_value(self.metadata),
            "manifest_digest": self.manifest_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InputManifest:
        base_raw = data["base"]
        base = BaseState(
            kind=str(base_raw["kind"]),
            root_path=base_raw.get("root_path"),
            git_ref=base_raw.get("git_ref"),
            git_commit=base_raw.get("git_commit"),
            git_tree=base_raw.get("git_tree"),
            dirty=bool(base_raw.get("dirty", False)),
            uncommitted_paths=tuple(base_raw.get("uncommitted_paths", ())),
        )
        files = {
            str(path): FileEntry(
                path=str(item["path"]),
                digest=str(item["digest"]),
                size_bytes=int(item["size_bytes"]),
                mode=int(item["mode"]),
                executable=bool(item["executable"]),
            )
            for path, item in data["files"].items()
        }
        excluded = tuple(
            ExcludedInput(
                path=str(e["path"]),
                reason=str(e["reason"]),
                detail=str(e.get("detail", "")),
            )
            for e in data["excluded_inputs"]
        )
        prereqs = tuple(
            BuildPrerequisite(
                name=str(b["name"]),
                source_path=b.get("source_path"),
                detail=str(b.get("detail", "")),
            )
            for b in data["build_prerequisites"]
        )
        matches = {
            str(k): tuple(str(p) for p in v)
            for k, v in data["consumed_glob_matches"].items()
        }
        return cls(
            snapshot_id=str(data["snapshot_id"]),
            project_id=str(data["project_id"]),
            source_kind=str(data["source_kind"]),
            created_at=str(data["created_at"]),
            base=base,
            files=files,
            excluded_inputs=excluded,
            build_prerequisites=prereqs,
            consumed_globs=tuple(str(g) for g in data["consumed_globs"]),
            consumed_glob_matches=matches,
            consumed_glob_digest=str(data["consumed_glob_digest"]),
            metadata=dict(data.get("metadata", {})),
            manifest_digest=str(data["manifest_digest"]),
        )


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = pattern.replace("\\", "/").strip("/")
    i = 0
    n = len(norm)
    parts: list[str] = ["^"]
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def glob_match(rel_path: str, pattern: str) -> bool:
    norm_path = rel_path.replace("\\", "/").lstrip("/")
    norm_pat = pattern.replace("\\", "/")
    if norm_pat.endswith("/"):
        prefix = norm_pat.rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    regex = _glob_to_regex(norm_pat)
    return regex.match(norm_path) is not None


def _matches_ignore_rule(rel_path: str, rule: str) -> bool:
    clean = rule.strip().replace("\\", "/")
    if not clean or clean.startswith("#"):
        return False
    anchored = clean.startswith("/")
    clean = clean.lstrip("/")
    if clean.endswith("/"):
        dir_pat = clean.rstrip("/")
        parts = rel_path.split("/")
        if anchored:
            return rel_path == dir_pat or rel_path.startswith(dir_pat + "/")
        return any(fnmatch.fnmatch(part, dir_pat) for part in parts) or glob_match(
            rel_path, f"**/{dir_pat}/**"
        )
    if anchored or "/" in clean:
        return glob_match(rel_path, clean)
    name = rel_path.rsplit("/", 1)[-1]
    return fnmatch.fnmatch(name, clean) or glob_match(rel_path, f"**/{clean}")


def is_denied_path(rel_path: str, extra_deny_patterns: Sequence[str] = ()) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    parts = [p.lower() for p in norm.split("/") if p]
    if not parts:
        return False
    if any(part in DEFAULT_DENY_DIRS for part in parts):
        return True
    name = parts[-1]
    if name in DEFAULT_DENY_EXACT:
        return True
    if name.startswith(".env.") and name not in (".env.example", ".env.sample", ".env.template"):
        return True
    if any(name.endswith(ext) for ext in DEFAULT_DENY_EXTENSIONS):
        return True
    if norm.lower() == ".git/config":
        return True
    for pat in extra_deny_patterns:
        if _matches_ignore_rule(norm, pat):
            return True
    return False


def _is_junction_stat(st: os.stat_result) -> bool:
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    if reparse_tag == IO_REPARSE_TAG_MOUNT_POINT:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if (attrs & FILE_ATTRIBUTE_REPARSE_POINT) and not stat.S_ISLNK(st.st_mode):
        if reparse_tag in (0, IO_REPARSE_TAG_MOUNT_POINT):
            return True
    return False


def _is_symlink_stat(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    return reparse_tag == IO_REPARSE_TAG_SYMLINK


def _is_within_root(resolved_target: Path, resolved_root: Path) -> bool:
    try:
        resolved_target.relative_to(resolved_root)
        return True
    except ValueError:
        return False


def _load_ignore_files(root: Path) -> list[str]:
    rules: list[str] = []
    for filename in (".gitignore", ".prkitignore"):
        ignore_path = root / filename
        if ignore_path.is_file():
            try:
                for line in ignore_path.read_text(encoding="utf-8").splitlines():
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        rules.append(stripped)
            except OSError:
                pass
    return rules


def _compute_consumed_globs(
    files: Mapping[str, FileEntry],
    consumed_globs: Sequence[str],
) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]], str]:
    normalized_globs = tuple(sorted({g.replace("\\", "/") for g in consumed_globs if g.strip()}))
    matches: dict[str, tuple[str, ...]] = {}
    digest_payload: dict[str, list[list[str]]] = {}
    sorted_paths = sorted(files.keys())
    for pat in normalized_globs:
        matched = tuple(p for p in sorted_paths if glob_match(p, pat))
        matches[pat] = matched
        digest_payload[pat] = [[p, files[p].digest] for p in matched]
    canonical = json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return normalized_globs, matches, hashlib.sha256(canonical).hexdigest()


def _detect_prerequisites(
    files: Mapping[str, FileEntry],
    explicit: Sequence[BuildPrerequisite | str],
) -> tuple[BuildPrerequisite, ...]:
    found: dict[tuple[str, str | None], BuildPrerequisite] = {}
    for item in explicit:
        if isinstance(item, BuildPrerequisite):
            found[(item.name, item.source_path)] = item
        else:
            found[(str(item), None)] = BuildPrerequisite(name=str(item))
    for path in sorted(files.keys()):
        basename = path.rsplit("/", 1)[-1]
        if basename in DEFAULT_PREREQ_FILES:
            name = DEFAULT_PREREQ_FILES[basename]
            found[(name, path)] = BuildPrerequisite(
                name=name,
                source_path=path,
                detail=f"detected from {path}",
            )
    return tuple(found[k] for k in sorted(found.keys(), key=lambda x: (x[0], x[1] or "")))


def _build_manifest(
    *,
    project_id: str,
    source_kind: str,
    base: BaseState,
    files: Mapping[str, FileEntry],
    excluded_inputs: Sequence[ExcludedInput],
    build_prerequisites: Sequence[BuildPrerequisite | str],
    consumed_globs: Sequence[str],
    metadata: Mapping[str, Any] | None = None,
) -> InputManifest:
    snapshot_id = f"snp_{uuid.uuid4().hex}"
    created_at = format_ts()
    norm_globs, glob_matches, glob_digest = _compute_consumed_globs(files, consumed_globs)
    prereqs = _detect_prerequisites(files, build_prerequisites)
    sorted_excluded = tuple(sorted(excluded_inputs, key=lambda e: (e.path, e.reason)))
    meta_dict = dict(metadata) if metadata is not None else {}

    digest_body = {
        "source_kind": source_kind,
        "base": {
            "kind": base.kind,
            "git_ref": base.git_ref,
            "git_commit": base.git_commit,
            "git_tree": base.git_tree,
            "dirty": base.dirty,
            "uncommitted_paths": list(base.uncommitted_paths),
        },
        "files": [
            {
                "path": e.path,
                "digest": e.digest,
                "size_bytes": e.size_bytes,
                "mode": e.mode,
                "executable": e.executable,
            }
            for _, e in sorted(files.items())
        ],
        "excluded_inputs": [
            {"path": e.path, "reason": e.reason} for e in sorted_excluded
        ],
        "build_prerequisites": [
            {"name": b.name, "source_path": b.source_path} for b in prereqs
        ],
        "consumed_globs": list(norm_globs),
        "consumed_glob_digest": glob_digest,
    }
    manifest_digest = hashlib.sha256(
        json.dumps(digest_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return InputManifest(
        snapshot_id=snapshot_id,
        project_id=project_id,
        source_kind=source_kind,
        created_at=created_at,
        base=base,
        files=files,
        excluded_inputs=sorted_excluded,
        build_prerequisites=prereqs,
        consumed_globs=norm_globs,
        consumed_glob_matches=glob_matches,
        consumed_glob_digest=glob_digest,
        metadata=meta_dict,
        manifest_digest=manifest_digest,
    )


def freeze_empty(
    project_id: str,
    *,
    build_prerequisites: Sequence[BuildPrerequisite | str] = (),
    consumed_globs: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
) -> InputManifest:
    return _build_manifest(
        project_id=project_id,
        source_kind="empty",
        base=BaseState(kind="empty"),
        files={},
        excluded_inputs=(),
        build_prerequisites=build_prerequisites,
        consumed_globs=consumed_globs,
        metadata=metadata,
    )


def _default_read_bytes(path: Path) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _scan_directory(
    root: Path,
    *,
    ignore_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
    deny_patterns: Sequence[str] = (),
    lstat_fn: Callable[[str | os.PathLike[str]], os.stat_result] = os.lstat,
    read_bytes_fn: Callable[[Path], bytes] = _default_read_bytes,
    listdir_fn: Callable[[Path], list[str]] | None = None,
) -> tuple[dict[str, FileEntry], list[ExcludedInput], list[InputViolation]]:
    resolved_root = Path(os.path.realpath(str(root)))
    files: dict[str, FileEntry] = {}
    excluded: list[ExcludedInput] = []
    violations: list[InputViolation] = []
    seen_casefold: dict[str, str] = {}

    file_ignores = _load_ignore_files(resolved_root)
    all_ignores = tuple(file_ignores) + tuple(ignore_patterns)
    all_excludes = tuple(exclude_patterns)

    def walk_dir(current_dir: Path, rel_prefix: str) -> None:
        try:
            if listdir_fn is not None:
                names = sorted(listdir_fn(current_dir))
            else:
                with os.scandir(current_dir) as it:
                    names = sorted(entry.name for entry in it)
        except OSError as exc:
            violations.append(
                InputViolation(
                    kind="unreadable",
                    path=rel_prefix or ".",
                    detail=str(exc),
                )
            )
            return

        for name in names:
            rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
            full_path = current_dir / name

            if rel_path == ".git":
                excluded.append(
                    ExcludedInput(path=".git", reason="vcs_metadata", detail="git directory excluded")
                )
                continue

            try:
                st = lstat_fn(full_path)
            except OSError as exc:
                violations.append(
                    InputViolation(kind="unreadable", path=rel_path, detail=str(exc))
                )
                continue

            if _is_junction_stat(st):
                violations.append(
                    InputViolation(
                        kind="junction",
                        path=rel_path,
                        detail="Directory junction or reparse mount point is not allowed",
                    )
                )
                continue

            if _is_symlink_stat(st):
                try:
                    real_target = Path(os.path.realpath(str(full_path)))
                except OSError as exc:
                    violations.append(
                        InputViolation(kind="external_link", path=rel_path, detail=str(exc))
                    )
                    continue
                if not _is_within_root(real_target, resolved_root):
                    violations.append(
                        InputViolation(
                            kind="external_link",
                            path=rel_path,
                            detail=f"Symlink resolves outside root: {real_target}",
                        )
                    )
                    continue
                rel_target = real_target.relative_to(resolved_root).as_posix()
                if is_denied_path(rel_target, deny_patterns):
                    excluded.append(
                        ExcludedInput(
                            path=rel_path,
                            reason="denied",
                            detail="Symlink points to denied file",
                        )
                    )
                    continue
                if not real_target.exists():
                    violations.append(
                        InputViolation(
                            kind="external_link",
                            path=rel_path,
                            detail="Broken symlink cannot enter snapshot",
                        )
                    )
                    continue
                if real_target.is_dir():
                    violations.append(
                        InputViolation(
                            kind="external_link",
                            path=rel_path,
                            detail="Directory symlink is not allowed",
                        )
                    )
                    continue
                try:
                    st = os.stat(real_target)
                except OSError as exc:
                    violations.append(
                        InputViolation(kind="unreadable", path=rel_path, detail=str(exc))
                    )
                    continue

            if is_denied_path(rel_path, deny_patterns):
                excluded.append(
                    ExcludedInput(
                        path=rel_path,
                        reason="denied",
                        detail="Credential or sensitive path excluded",
                    )
                )
                continue

            if any(_matches_ignore_rule(rel_path, pat) for pat in all_excludes):
                excluded.append(
                    ExcludedInput(path=rel_path, reason="excluded", detail="Matched exclude pattern")
                )
                continue

            if any(_matches_ignore_rule(rel_path, pat) for pat in all_ignores):
                excluded.append(
                    ExcludedInput(path=rel_path, reason="ignored", detail="Matched ignore pattern")
                )
                continue

            folded = rel_path.casefold()
            if folded in seen_casefold and seen_casefold[folded] != rel_path:
                violations.append(
                    InputViolation(
                        kind="case_collision",
                        path=rel_path,
                        detail=f"Case collision with {seen_casefold[folded]}",
                    )
                )
                continue
            seen_casefold[folded] = rel_path

            if stat.S_ISDIR(st.st_mode):
                walk_dir(full_path, rel_path)
            elif stat.S_ISREG(st.st_mode):
                try:
                    content = read_bytes_fn(full_path)
                except OSError as exc:
                    violations.append(
                        InputViolation(kind="unreadable", path=rel_path, detail=str(exc))
                    )
                    continue
                digest = hashlib.sha256(content).hexdigest()
                mode = stat.S_IMODE(st.st_mode)
                files[rel_path] = FileEntry(
                    path=rel_path,
                    digest=digest,
                    size_bytes=len(content),
                    mode=mode,
                    executable=bool(mode & 0o111),
                )
            else:
                violations.append(
                    InputViolation(
                        kind="unreadable",
                        path=rel_path,
                        detail="Unsupported special file type",
                    )
                )

    walk_dir(resolved_root, "")
    return files, excluded, violations


def freeze_directory(
    project_id: str,
    root: Path | str,
    *,
    ignore_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
    deny_patterns: Sequence[str] = (),
    consumed_globs: Sequence[str] = (),
    build_prerequisites: Sequence[BuildPrerequisite | str] = (),
    metadata: Mapping[str, Any] | None = None,
    lstat_fn: Callable[[str | os.PathLike[str]], os.stat_result] = os.lstat,
    read_bytes_fn: Callable[[Path], bytes] = _default_read_bytes,
    listdir_fn: Callable[[Path], list[str]] | None = None,
) -> InputManifest:
    root_path = Path(root)
    if not root_path.exists() or not root_path.is_dir():
        raise FileNotFoundError(f"Directory does not exist: {root_path}")

    resolved_root = Path(os.path.realpath(str(root_path)))
    files, excluded, violations = _scan_directory(
        resolved_root,
        ignore_patterns=ignore_patterns,
        exclude_patterns=exclude_patterns,
        deny_patterns=deny_patterns,
        lstat_fn=lstat_fn,
        read_bytes_fn=read_bytes_fn,
        listdir_fn=listdir_fn,
    )
    if violations:
        raise UnsafeInputError(violations)

    return _build_manifest(
        project_id=project_id,
        source_kind="directory",
        base=BaseState(kind="directory", root_path=str(resolved_root)),
        files=files,
        excluded_inputs=excluded,
        build_prerequisites=build_prerequisites,
        consumed_globs=consumed_globs,
        metadata=metadata,
    )


def _run_git(repo_root: Path, args: Sequence[str], *, git_executable: str = "git") -> bytes:
    proc = subprocess.run(
        [git_executable, "-c", "core.fsmonitor=false", *args],
        cwd=str(repo_root),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SnapshotError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout


def freeze_git_tree(
    project_id: str,
    repo_root: Path | str,
    *,
    ref: str = "HEAD",
    ignore_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
    deny_patterns: Sequence[str] = (),
    consumed_globs: Sequence[str] = (),
    build_prerequisites: Sequence[BuildPrerequisite | str] = (),
    metadata: Mapping[str, Any] | None = None,
    git_executable: str = "git",
) -> InputManifest:
    root_path = Path(os.path.realpath(str(repo_root)))
    commit_oid = _run_git(
        root_path, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], git_executable=git_executable
    ).decode("utf-8").strip()
    tree_oid = _run_git(
        root_path, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{tree}}"], git_executable=git_executable
    ).decode("utf-8").strip()

    status_raw = _run_git(
        root_path, ["status", "--porcelain", "-z"], git_executable=git_executable
    )
    uncommitted: list[str] = []
    for entry in status_raw.split(b"\x00"):
        if not entry:
            continue
        decoded = entry.decode("utf-8", errors="replace")
        if len(decoded) >= 4:
            uncommitted.append(decoded[3:])

    ls_raw = _run_git(
        root_path, ["ls-tree", "-r", "-z", tree_oid], git_executable=git_executable
    )
    files: dict[str, FileEntry] = {}
    excluded: list[ExcludedInput] = []
    violations: list[InputViolation] = []
    seen_casefold: dict[str, str] = {}

    for record in ls_raw.split(b"\x00"):
        if not record:
            continue
        meta_part, path_part = record.split(b"\t", 1)
        mode_str, obj_type, oid = meta_part.decode("ascii").split(" ")
        rel_path = path_part.decode("utf-8")

        if is_denied_path(rel_path, deny_patterns):
            excluded.append(
                ExcludedInput(
                    path=rel_path,
                    reason="denied",
                    detail="Credential or sensitive path excluded from Git tree",
                )
            )
            continue
        if any(_matches_ignore_rule(rel_path, pat) for pat in exclude_patterns):
            excluded.append(
                ExcludedInput(path=rel_path, reason="excluded", detail="Matched exclude pattern")
            )
            continue
        if any(_matches_ignore_rule(rel_path, pat) for pat in ignore_patterns):
            excluded.append(
                ExcludedInput(path=rel_path, reason="ignored", detail="Matched ignore pattern")
            )
            continue

        folded = rel_path.casefold()
        if folded in seen_casefold and seen_casefold[folded] != rel_path:
            violations.append(
                InputViolation(
                    kind="case_collision",
                    path=rel_path,
                    detail=f"Case collision with {seen_casefold[folded]} in Git tree",
                )
            )
            continue
        seen_casefold[folded] = rel_path

        if mode_str == "120000":
            link_target = _run_git(
                root_path, ["cat-file", "-p", oid], git_executable=git_executable
            ).decode("utf-8", errors="replace")
            parent_posix = PurePosixPath(rel_path).parent
            combined = os.path.normpath(str(parent_posix / link_target)).replace("\\", "/")
            if link_target.startswith("/") or combined.startswith("..") or combined == "..":
                violations.append(
                    InputViolation(
                        kind="external_link",
                        path=rel_path,
                        detail=f"Git symlink escapes repository root: {link_target}",
                    )
                )
            else:
                violations.append(
                    InputViolation(
                        kind="external_link",
                        path=rel_path,
                        detail=f"Symlink entry in Git tree rejected: {link_target}",
                    )
                )
            continue

        if obj_type != "blob":
            excluded.append(
                ExcludedInput(
                    path=rel_path,
                    reason="excluded",
                    detail=f"Non-blob Git entry ({obj_type})",
                )
            )
            continue

        blob_bytes = _run_git(
            root_path, ["cat-file", "-p", oid], git_executable=git_executable
        )
        mode_int = int(mode_str, 8) & 0o777
        files[rel_path] = FileEntry(
            path=rel_path,
            digest=hashlib.sha256(blob_bytes).hexdigest(),
            size_bytes=len(blob_bytes),
            mode=mode_int,
            executable=bool(mode_int & 0o111),
        )

    if violations:
        raise UnsafeInputError(violations)

    return _build_manifest(
        project_id=project_id,
        source_kind="git_tree",
        base=BaseState(
            kind="git_tree",
            root_path=str(root_path),
            git_ref=ref,
            git_commit=commit_oid,
            git_tree=tree_oid,
            dirty=bool(uncommitted),
            uncommitted_paths=tuple(sorted(set(uncommitted))),
        ),
        files=files,
        excluded_inputs=excluded,
        build_prerequisites=build_prerequisites,
        consumed_globs=consumed_globs,
        metadata=metadata,
    )


def verify_workspace(
    manifest: InputManifest,
    target_root: Path | str,
    *,
    ignore_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
    deny_patterns: Sequence[str] = (),
    lstat_fn: Callable[[str | os.PathLike[str]], os.stat_result] = os.lstat,
    read_bytes_fn: Callable[[Path], bytes] = _default_read_bytes,
) -> WorkspaceDriftReport:
    resolved = Path(os.path.realpath(str(target_root)))
    current_files, _, violations = _scan_directory(
        resolved,
        ignore_patterns=ignore_patterns,
        exclude_patterns=exclude_patterns,
        deny_patterns=deny_patterns,
        lstat_fn=lstat_fn,
        read_bytes_fn=read_bytes_fn,
    )
    changed: list[str] = []
    deleted: list[str] = []
    added: list[str] = []

    for path, expected in manifest.files.items():
        if path not in current_files:
            deleted.append(path)
        elif current_files[path].digest != expected.digest:
            changed.append(path)
    for path in current_files:
        if path not in manifest.files:
            added.append(path)

    _, _, current_glob_digest = _compute_consumed_globs(current_files, manifest.consumed_globs)
    glob_changed = current_glob_digest != manifest.consumed_glob_digest
    clean = not (changed or deleted or added or violations)
    return WorkspaceDriftReport(
        clean=clean,
        changed_files=tuple(sorted(changed)),
        deleted_files=tuple(sorted(deleted)),
        added_files=tuple(sorted(added)),
        consumed_glob_changed=glob_changed,
        violations=tuple(violations),
    )


def _validate_candidate_rel_path(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if not norm or norm.startswith("/") or "\x00" in norm:
        raise ValueError(f"Invalid candidate relative path: {rel_path!r}")
    parts = norm.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Path traversal or empty segment in candidate path: {rel_path!r}")
    if ":" in norm or any(part.endswith((" ", ".")) for part in parts):
        raise ValueError(f"Drive-prefixed path not allowed: {rel_path!r}")
    return norm


def guard_candidate_apply(
    manifest: InputManifest,
    target_root: Path | str,
    candidate_writes: Mapping[str, bytes | None],
    *,
    deny_patterns: Sequence[str] = (),
    lstat_fn: Callable[[str | os.PathLike[str]], os.stat_result] = os.lstat,
    read_bytes_fn: Callable[[Path], bytes] = _default_read_bytes,
) -> None:
    resolved_root = Path(os.path.realpath(str(target_root)))
    violations: list[InputViolation] = []
    seen_candidate_case: dict[str, str] = {}
    manifest_case_map = {p.casefold(): p for p in manifest.files.keys()}

    for raw_path in sorted(candidate_writes.keys()):
        try:
            rel_path = _validate_candidate_rel_path(raw_path)
        except ValueError as exc:
            violations.append(InputViolation(kind="invalid_path", path=raw_path, detail=str(exc)))
            continue

        if is_denied_path(rel_path, deny_patterns):
            violations.append(
                InputViolation(
                    kind="denied",
                    path=rel_path,
                    detail="Candidate cannot write to denied or credential path",
                )
            )
            continue

        folded = rel_path.casefold()
        if folded in seen_candidate_case and seen_candidate_case[folded] != rel_path:
            violations.append(
                InputViolation(
                    kind="case_collision",
                    path=rel_path,
                    detail=f"Candidate collides with {seen_candidate_case[folded]}",
                )
            )
            continue
        seen_candidate_case[folded] = rel_path

        if folded in manifest_case_map and manifest_case_map[folded] != rel_path:
            violations.append(
                InputViolation(
                    kind="case_collision",
                    path=rel_path,
                    detail=f"Candidate collides with snapshot file {manifest_case_map[folded]}",
                )
            )
            continue

        parts = rel_path.split("/")
        cur = resolved_root
        path_blocked = False
        for idx, part in enumerate(parts):
            cur = cur / part
            cur_rel = "/".join(parts[: idx + 1])
            if cur.parent.exists():
                try:
                    siblings = os.listdir(cur.parent)
                except OSError as exc:
                    violations.append(
                        InputViolation(kind="unreadable", path=cur_rel, detail=str(exc))
                    )
                    path_blocked = True
                    break
                for sib in siblings:
                    if sib.casefold() == part.casefold() and sib != part:
                        violations.append(
                            InputViolation(
                                kind="case_collision",
                                path=cur_rel,
                                detail=f"Collides with existing disk entry {sib!r}",
                            )
                        )
                        path_blocked = True
                        break
                if path_blocked:
                    break
            try:
                st = lstat_fn(cur)
            except FileNotFoundError:
                break
            except OSError as exc:
                violations.append(
                    InputViolation(kind="unreadable", path=cur_rel, detail=str(exc))
                )
                path_blocked = True
                break

            if _is_junction_stat(st):
                violations.append(
                    InputViolation(
                        kind="junction",
                        path=cur_rel,
                        detail="Cannot traverse or overwrite directory junction",
                    )
                )
                path_blocked = True
                break

            if _is_symlink_stat(st):
                violations.append(
                    InputViolation(
                        kind="external_link",
                        path=cur_rel,
                        detail="Cannot traverse or overwrite symlink",
                    )
                )
                path_blocked = True
                break

        if path_blocked:
            continue

        full_target = resolved_root / Path(*parts)
        expected = manifest.files.get(rel_path)
        if full_target.exists():
            try:
                disk_bytes = read_bytes_fn(full_target)
            except OSError as exc:
                violations.append(
                    InputViolation(kind="unreadable", path=rel_path, detail=str(exc))
                )
                continue
            disk_digest = hashlib.sha256(disk_bytes).hexdigest()
            if expected is None:
                violations.append(
                    InputViolation(
                        kind="changed_local_file",
                        path=rel_path,
                        detail="Untracked local file exists and would be overwritten",
                    )
                )
            elif disk_digest != expected.digest:
                violations.append(
                    InputViolation(
                        kind="changed_local_file",
                        path=rel_path,
                        detail="Local file changed since snapshot was frozen",
                    )
                )
        elif expected is not None:
            violations.append(
                InputViolation(
                    kind="changed_local_file",
                    path=rel_path,
                    detail="Tracked file was deleted locally since snapshot was frozen",
                )
            )

    if violations:
        raise CandidateSafetyError(violations)


def apply_candidate(
    manifest: InputManifest,
    target_root: Path | str,
    candidate_writes: Mapping[str, bytes | None],
    *,
    deny_patterns: Sequence[str] = (),
    lstat_fn: Callable[[str | os.PathLike[str]], os.stat_result] = os.lstat,
    read_bytes_fn: Callable[[Path], bytes] = _default_read_bytes,
) -> list[str]:
    guard_candidate_apply(
        manifest,
        target_root,
        candidate_writes,
        deny_patterns=deny_patterns,
        lstat_fn=lstat_fn,
        read_bytes_fn=read_bytes_fn,
    )
    resolved_root = Path(os.path.realpath(str(target_root)))
    applied: list[str] = []
    for raw_path, content in sorted(candidate_writes.items()):
        rel_path = _validate_candidate_rel_path(raw_path)
        dest = resolved_root / Path(*rel_path.split("/"))
        if content is None:
            if dest.exists():
                dest.unlink()
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        applied.append(rel_path)
    return applied


class SnapshotStore:
    """SQLite persistence for immutable InputManifest records."""

    def __init__(self, path: Path | str) -> None:
        self.db_path = resolve_db_path(path)
        apply_migrations(self.db_path, migrations=BASE_MIGRATIONS)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = open_database(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def _readonly(self) -> Iterator[sqlite3.Connection]:
        conn = open_database(self.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def save(self, manifest: InputManifest) -> InputManifest:
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    snapshot_id, project_id, source_kind, root_path,
                    manifest_digest, manifest_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    manifest.snapshot_id,
                    manifest.project_id,
                    manifest.source_kind,
                    manifest.base.root_path,
                    manifest.manifest_digest,
                    json.dumps(manifest.to_dict(), sort_keys=True),
                    manifest.created_at,
                ),
            )
        return manifest

    def get(self, project_id: str, snapshot_id: str) -> InputManifest:
        with self._readonly() as conn:
            row = conn.execute(
                "SELECT * FROM snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Snapshot not found: {snapshot_id}")
            if str(row["project_id"]) != project_id:
                raise PermissionError(
                    f"Project {project_id!r} cannot access snapshot {snapshot_id!r}"
                )
            return InputManifest.from_dict(json.loads(row["manifest_json"]))
