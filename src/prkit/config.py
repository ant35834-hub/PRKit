"""Configuration loading and strict schema validation for PRKit.

Trust boundary:
- Operator registry (`registry.toml`) and model routing (`profiles.toml`) live
  in the per-user private PRKit home directory and are controlled exclusively
  by the operator.
- Project manifests (`.prkit/project.toml` and `.prkit/guides.toml`) live in
  the repository and are always loaded from the trusted base branch for an
  active PR—never from an untrusted PR head to authorize itself, lower
  requirements, change model endpoints, or inject commands.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from prkit import SCHEMA_VERSION
from prkit.errors import ConfigError, PolicyError
from prkit.redact import is_private_path
from prkit.secrets import default_data_dir

SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")
SAFE_HOST_RE = re.compile(r"^[a-z0-9.-]{1,128}$")
SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,240}$")
SAFE_IMAGE_RE = re.compile(r"^[a-z0-9._/-]+@sha256:[a-f0-9]{64}$")

SUPPORTED_ADAPTERS = frozenset(
    {"openai", "openrouter", "anthropic", "opencode_go", "local", "mock"}
)
VALID_EFFORTS = frozenset({"high"})


@dataclass(frozen=True)
class RouteConfig:
    name: str
    adapter: str
    model: str
    api_key_ref: str = ""
    base_url: str = ""
    endpoint: str = ""
    reported: str = ""
    thinking: bool = False
    service_tier: str = ""
    aliases: tuple[str, ...] = ()
    input_cost_per_mtok: float | None = None
    output_cost_per_mtok: float | None = None


@dataclass(frozen=True)
class ProfilesConfig:
    effort: str
    workers: int
    timeout: int
    cooldown: int
    max_tokens: int
    strict_precision: bool
    roles: dict[str, str]
    profiles: dict[str, tuple[RouteConfig, ...]]
    images: dict[str, str] = field(default_factory=dict)
    lookup_lines: int = 85
    max_lookups: int = 8
    lookup_max_chars: int = 24_000
    diff_max_chars: int = 120_000
    lookup_rounds: int = 1


@dataclass(frozen=True)
class RepoEnrollment:
    host: str
    installation_id: int
    repo_id: int
    full_name: str
    enabled: bool = True
    allowed_bases: tuple[str, ...] = ("main",)
    external_processing_approved: bool = False
    allow_forks: bool = False
    publish_github_summary: bool = False
    publish_check_run: bool = False
    max_usd_per_pr: float = 2.0
    max_tokens_per_pr: int = 250_000
    enrolled_at: float = 0.0
    app_id: int = 0
    app_key_ref: str = ""
    token_ref: str = ""
    ci_workflow: str = ""
    required_jobs: tuple[str, ...] = ()
    trusted_runners: dict[str, tuple[str, ...]] = field(default_factory=dict)
    sandbox_enabled: bool = False
    state_dir: str = ""

    @property
    def key(self) -> tuple[str, int, int]:
        return (self.host, self.installation_id, self.repo_id)


@dataclass(frozen=True)
class SuiteConfig:
    id: str
    os: str
    entry: str
    kind: str = "unit"
    requires: tuple[str, ...] = ()
    timeout_minutes: int = 20


@dataclass(frozen=True)
class ProjectManifest:
    schema: int
    base: str
    review_profile: str = "standard"
    automatic_roles: tuple[str, ...] = ("security", "integration")
    recovery_paths: tuple[str, ...] = ()
    guides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    pool: str = ""
    suites: tuple[SuiteConfig, ...] = ()


def load_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {path.name}: {exc}") from exc


def parse_profiles(data: dict[str, Any]) -> ProfilesConfig:
    effort = data.get("effort", "high")
    if effort not in VALID_EFFORTS:
        raise ConfigError("effort must be 'high'")
    workers = data.get("workers", 3)
    timeout = data.get("timeout", 420)
    cooldown = data.get("cooldown", 300)
    max_tokens = data.get("max_tokens", 16384)
    strict_precision = bool(data.get("strict_precision", False))
    lookup_lines = data.get("lookup_lines", 85)
    max_lookups = data.get("max_lookups", 8)
    lookup_max_chars = data.get("lookup_max_chars", 24_000)
    diff_max_chars = data.get("diff_max_chars", 120_000)
    lookup_rounds = data.get("lookup_rounds", 1)

    if not (isinstance(workers, int) and 1 <= workers <= 6):
        raise ConfigError("workers must be an integer between 1 and 6")
    if not (isinstance(timeout, int) and 1 <= timeout <= 600):
        raise ConfigError("timeout must be between 1 and 600 seconds")
    if not (isinstance(cooldown, int) and 0 <= cooldown <= 3600):
        raise ConfigError("cooldown must be between 0 and 3600 seconds")
    if not (isinstance(max_tokens, int) and 256 <= max_tokens <= 131072):
        raise ConfigError("max_tokens must be between 256 and 131072")
    if not (isinstance(lookup_lines, int) and 10 <= lookup_lines <= 1000):
        raise ConfigError("lookup_lines must be between 10 and 1000")
    if not (isinstance(max_lookups, int) and 1 <= max_lookups <= 32):
        raise ConfigError("max_lookups must be between 1 and 32")
    if not (isinstance(lookup_max_chars, int) and 2000 <= lookup_max_chars <= 250_000):
        raise ConfigError("lookup_max_chars must be between 2000 and 250000")
    if not (isinstance(diff_max_chars, int) and 4000 <= diff_max_chars <= 500_000):
        raise ConfigError("diff_max_chars must be between 4000 and 500000")
    if not (isinstance(lookup_rounds, int) and 0 <= lookup_rounds <= 3):
        raise ConfigError("lookup_rounds must be between 0 and 3")

    raw_roles = data.get("roles")
    if not isinstance(raw_roles, dict) or not raw_roles:
        raise ConfigError("profiles.toml requires a [roles] mapping")
    roles: dict[str, str] = {}
    for role_name, profile_name in raw_roles.items():
        if not SAFE_ID_RE.fullmatch(role_name) or not isinstance(profile_name, str) or not SAFE_ID_RE.fullmatch(profile_name):
            raise ConfigError(f"Invalid role/profile mapping: {role_name} -> {profile_name}")
        roles[role_name] = profile_name

    profiles: dict[str, tuple[RouteConfig, ...]] = {}
    seen_names: dict[str, RouteConfig] = {}
    for profile_name in set(roles.values()):
        raw_routes = data.get(profile_name)
        if not isinstance(raw_routes, list) or not (1 <= len(raw_routes) <= 8):
            raise ConfigError(f"Profile {profile_name!r} must define 1-8 routes")
        parsed: list[RouteConfig] = []
        for item in raw_routes:
            if not isinstance(item, dict):
                raise ConfigError(f"Invalid route entry in profile {profile_name!r}")
            name = item.get("name", "")
            adapter = item.get("adapter", "")
            model = item.get("model", "")
            if not SAFE_ID_RE.fullmatch(name):
                raise ConfigError(f"Invalid route name: {name!r}")
            if adapter not in SUPPORTED_ADAPTERS:
                raise ConfigError(f"Unsupported adapter {adapter!r} on route {name!r}")
            if not SAFE_MODEL_RE.fullmatch(model):
                raise ConfigError(f"Invalid model identifier {model!r} on route {name!r}")
            endpoint = str(item.get("endpoint", ""))
            reported = str(item.get("reported", ""))
            if adapter == "openrouter" and endpoint and not reported:
                raise ConfigError(f"OpenRouter pinned route {name!r} requires 'reported' provider name")
            route = RouteConfig(
                name=name,
                adapter=adapter,
                model=model,
                api_key_ref=str(item.get("api_key_ref", "")),
                base_url=str(item.get("base_url", "")),
                endpoint=endpoint,
                reported=reported,
                thinking=bool(item.get("thinking", False)),
                service_tier=str(item.get("service_tier", "")),
                aliases=tuple(str(a) for a in item.get("aliases", [])),
                input_cost_per_mtok=item.get("input_cost_per_mtok"),
                output_cost_per_mtok=item.get("output_cost_per_mtok"),
            )
            if name in seen_names and seen_names[name] != route:
                raise ConfigError(f"Ambiguous duplicate route name: {name!r}")
            seen_names[name] = route
            parsed.append(route)
        profiles[profile_name] = tuple(parsed)

    images: dict[str, str] = {}
    raw_images = data.get("images", {})
    if isinstance(raw_images, dict):
        for runtime, digest_ref in raw_images.items():
            if not isinstance(digest_ref, str) or not SAFE_IMAGE_RE.fullmatch(digest_ref):
                raise ConfigError(f"Sandbox image for {runtime!r} must be pinned by @sha256 digest")
            images[runtime] = digest_ref

    return ProfilesConfig(
        effort=effort,
        workers=workers,
        timeout=timeout,
        cooldown=cooldown,
        max_tokens=max_tokens,
        strict_precision=strict_precision,
        roles=roles,
        profiles=profiles,
        images=images,
        lookup_lines=lookup_lines,
        max_lookups=max_lookups,
        lookup_max_chars=lookup_max_chars,
        diff_max_chars=diff_max_chars,
        lookup_rounds=lookup_rounds,
    )


def load_profiles(data_dir: Path | None = None) -> ProfilesConfig:
    path = (data_dir or default_data_dir()) / "profiles.toml"
    return parse_profiles(load_toml(path))


def parse_registry(data: dict[str, Any]) -> dict[tuple[str, int, int], RepoEnrollment]:
    schema = data.get("schema", 1)
    if schema != SCHEMA_VERSION:
        raise ConfigError(f"Unsupported registry schema version: {schema}")
    entries: dict[tuple[str, int, int], RepoEnrollment] = {}
    for item in data.get("repos", []):
        if not isinstance(item, dict):
            raise ConfigError("Invalid repo entry in registry.toml")
        host = str(item.get("host", "github.com")).lower()
        if not SAFE_HOST_RE.fullmatch(host):
            raise ConfigError(f"Invalid GitHub host: {host!r}")
        inst_id = item.get("installation_id")
        repo_id = item.get("repo_id")
        full_name = str(item.get("full_name", ""))
        if not isinstance(inst_id, int) or inst_id < 0:
            raise ConfigError("installation_id must be a non-negative integer")
        if not isinstance(repo_id, int) or repo_id <= 0:
            raise ConfigError("repo_id must be a positive integer")
        if not SAFE_REPO_RE.fullmatch(full_name):
            raise ConfigError(f"Invalid repository full_name: {full_name!r}")
        bases = tuple(str(b) for b in item.get("allowed_bases", ["main"]))
        if not bases or any(not SAFE_BRANCH_RE.fullmatch(b) for b in bases):
            raise ConfigError(f"Invalid allowed_bases for {full_name}")
        raw_runners = item.get("trusted_runners", {})
        trusted_runners: dict[str, tuple[str, ...]] = {}
        if isinstance(raw_runners, dict):
            for plat, names in raw_runners.items():
                if not isinstance(names, list):
                    raise ConfigError(f"Invalid trusted_runners for {plat}")
                trusted_runners[str(plat)] = tuple(str(n) for n in names)
        entry = RepoEnrollment(
            host=host,
            installation_id=inst_id,
            repo_id=repo_id,
            full_name=full_name,
            enabled=bool(item.get("enabled", False)),
            allowed_bases=bases,
            external_processing_approved=bool(item.get("external_processing_approved", False)),
            allow_forks=bool(item.get("allow_forks", False)),
            publish_github_summary=bool(item.get("publish_github_summary", False)),
            publish_check_run=bool(item.get("publish_check_run", False)),
            max_usd_per_pr=float(item.get("max_usd_per_pr", 2.0)),
            max_tokens_per_pr=int(item.get("max_tokens_per_pr", 250_000)),
            enrolled_at=float(item.get("enrolled_at", 0.0)),
            app_id=int(item.get("app_id", 0)),
            app_key_ref=str(item.get("app_key_ref", "")),
            token_ref=str(item.get("token_ref", "")),
            ci_workflow=str(item.get("ci_workflow", "")),
            required_jobs=tuple(str(j) for j in item.get("required_jobs", [])),
            trusted_runners=trusted_runners,
            sandbox_enabled=bool(item.get("sandbox_enabled", False)),
            state_dir=str(item.get("state_dir", "")),
        )
        if entry.key in entries:
            raise ConfigError(f"Duplicate registry enrollment key: {entry.key}")
        entries[entry.key] = entry
    return entries


def load_registry(data_dir: Path | None = None) -> dict[tuple[str, int, int], RepoEnrollment]:
    path = (data_dir or default_data_dir()) / "registry.toml"
    if not path.exists():
        return {}
    return parse_registry(load_toml(path))


def find_enrollment(
    registry: dict[tuple[str, int, int], RepoEnrollment],
    *,
    full_name: str,
    host: str = "github.com",
    repo_id: int | None = None,
) -> RepoEnrollment:
    """Resolve an enrolled repo and reject unknown, disabled, or renamed/transferred mismatches."""
    matches = [
        e for e in registry.values()
        if e.host == host.lower()
        and (
            (repo_id is not None and e.repo_id == repo_id)
            or (repo_id is None and e.full_name.casefold() == full_name.casefold())
        )
    ]
    if not matches:
        raise PolicyError(f"Repository {full_name!r} is not enrolled (unknown projects default to disabled)")
    if len(matches) > 1:
        raise PolicyError(f"Ambiguous enrollment for {full_name!r}")
    entry = matches[0]
    if not entry.enabled:
        raise PolicyError(f"Repository {entry.full_name!r} is disabled in operator registry")
    if entry.full_name.casefold() != full_name.casefold():
        raise PolicyError(
            f"Repository rename/transfer detected: registry expects {entry.full_name!r} for repo_id={entry.repo_id}, got {full_name!r}"
        )
    return entry


def parse_project_manifest(
    data: dict[str, Any],
    *,
    extra_guides: dict[str, Any] | None = None,
    require_e2e_when_suites: bool = True,
) -> ProjectManifest:
    schema = data.get("schema")
    if schema != SCHEMA_VERSION:
        raise ConfigError(f"Unsupported .prkit/project.toml schema version: {schema!r}")
    base = str(data.get("base", ""))
    if not SAFE_BRANCH_RE.fullmatch(base):
        raise ConfigError(f"Invalid base branch in project manifest: {base!r}")
    review_profile = str(data.get("review_profile", "standard"))
    if not SAFE_ID_RE.fullmatch(review_profile):
        raise ConfigError(f"Invalid review_profile: {review_profile!r}")
    raw_roles = data.get("automatic_roles", ["security", "integration"])
    if not isinstance(raw_roles, list) or not raw_roles or any(not isinstance(r, str) or not SAFE_ID_RE.fullmatch(r) for r in raw_roles):
        raise ConfigError("automatic_roles must be a non-empty list of valid role names")
    recovery_paths = tuple(str(p) for p in data.get("recovery_paths", []))

    guides: dict[str, tuple[str, ...]] = {}
    merged_guides: dict[str, Any] = {}
    if isinstance(data.get("guides"), dict):
        merged_guides.update(data["guides"])
    if isinstance(extra_guides, dict):
        merged_guides.update(extra_guides)
    for role_name, paths in merged_guides.items():
        if not SAFE_ID_RE.fullmatch(role_name) or not isinstance(paths, list):
            raise ConfigError(f"Invalid guide list for role {role_name!r}")
        validated_paths: list[str] = []
        for p in paths:
            if not isinstance(p, str) or not SAFE_REL_PATH_RE.fullmatch(p) or is_private_path(p):
                raise ConfigError(f"Unsafe or disallowed guide path: {p!r}")
            validated_paths.append(p)
        guides[role_name] = tuple(validated_paths)

    pool = str(data.get("pool", ""))
    if pool and not SAFE_ID_RE.fullmatch(pool):
        raise ConfigError(f"Invalid runner pool name: {pool!r}")

    suites: list[SuiteConfig] = []
    seen_suite_ids: set[str] = set()
    for raw_suite in data.get("suite", []):
        if not isinstance(raw_suite, dict):
            raise ConfigError("Invalid [[suite]] entry")
        sid = str(raw_suite.get("id", ""))
        sos = str(raw_suite.get("os", ""))
        entry = str(raw_suite.get("entry", ""))
        kind = str(raw_suite.get("kind", "unit"))
        timeout_min = raw_suite.get("timeout_minutes", 20)
        requires = tuple(str(r) for r in raw_suite.get("requires", []))
        if not SAFE_ID_RE.fullmatch(sid) or sid in seen_suite_ids:
            raise ConfigError(f"Invalid or duplicate suite id: {sid!r}")
        if sos not in ("linux", "windows", "macos"):
            raise ConfigError(f"Unsupported suite OS {sos!r} for suite {sid!r}")
        if not SAFE_REL_PATH_RE.fullmatch(entry) or ".." in entry.split("/") or entry.startswith("/"):
            raise ConfigError(f"Unsafe suite entry path {entry!r} for suite {sid!r}")
        if Path(entry).suffix.lower() not in (".sh", ".ps1", ".py"):
            raise ConfigError(f"Suite entry {entry!r} must use an allowed script interpreter (.sh, .ps1, .py)")
        if not isinstance(timeout_min, int) or not (1 <= timeout_min <= 120):
            raise ConfigError(f"Suite timeout_minutes must be 1..120 for suite {sid!r}")
        if any(not SAFE_ID_RE.fullmatch(req) for req in requires):
            raise ConfigError(f"Invalid capability requirement in suite {sid!r}")
        seen_suite_ids.add(sid)
        suites.append(
            SuiteConfig(
                id=sid,
                os=sos,
                entry=entry,
                kind=kind,
                requires=requires,
                timeout_minutes=timeout_min,
            )
        )

    if suites and require_e2e_when_suites and not any(s.kind == "e2e" for s in suites):
        raise ConfigError("Managed runner suites must include at least one genuine kind = 'e2e' entry")

    return ProjectManifest(
        schema=schema,
        base=base,
        review_profile=review_profile,
        automatic_roles=tuple(raw_roles),
        recovery_paths=recovery_paths,
        guides=guides,
        pool=pool,
        suites=tuple(suites),
    )


def load_project_manifest(repo_root: Path) -> ProjectManifest:
    manifest_path = repo_root / ".prkit" / "project.toml"
    data = load_toml(manifest_path)
    guides_path = repo_root / ".prkit" / "guides.toml"
    extra_guides = load_toml(guides_path) if guides_path.is_file() else None
    return parse_project_manifest(data, extra_guides=extra_guides)


def render_default_profiles_toml(*, include_mock: bool = False) -> str:
    if include_mock:
        return (
            'effort = "high"\n'
            "workers = 3\n"
            "timeout = 120\n"
            "cooldown = 60\n"
            "max_tokens = 16384\n"
            "strict_precision = false\n\n"
            "[roles]\n"
            'security = "standard"\n'
            'integration = "standard"\n'
            'recovery = "standard"\n\n'
            "[[standard]]\n"
            'name = "demo-mock"\n'
            'adapter = "mock"\n'
            'model = "prkit-synthetic-v1"\n'
        )
    return (
        'effort = "high"\n'
        "workers = 3\n"
        "timeout = 420\n"
        "cooldown = 300\n"
        "max_tokens = 16384\n"
        "strict_precision = false\n\n"
        "[roles]\n"
        'security = "standard"\n'
        'integration = "standard"\n'
        'recovery = "standard"\n\n'
        "[[standard]]\n"
        'name = "primary-openai"\n'
        'adapter = "openai"\n'
        'model = "gpt-5.4"\n'
        'api_key_ref = "env:OPENAI_API_KEY"\n\n'
        "# Optional fallback route:\n"
        "# [[standard]]\n"
        '# name = "fallback-openrouter"\n'
        '# adapter = "openrouter"\n'
        '# model = "deepseek/deepseek-r1"\n'
        '# endpoint = "provider-slug"\n'
        '# reported = "ProviderName"\n'
        '# api_key_ref = "store:openrouter_api_key"\n'
    )


def render_project_manifest_toml(
    *,
    base: str = "main",
    guides: dict[str, list[str]] | None = None,
    pool: str = "",
    suites: list[dict[str, Any]] | None = None,
) -> str:
    lines = [
        "# PRKit project manifest",
        f"schema = {SCHEMA_VERSION}",
        f'base = "{base}"',
    ]
    if pool:
        lines.append(f'pool = "{pool}"')
    lines.extend([
        'review_profile = "standard"',
        'automatic_roles = ["security", "integration"]',
    ])
    if guides:
        lines.append("")
        lines.append("[guides]")
        for role, paths in guides.items():
            formatted = ", ".join(f'"{p}"' for p in paths)
            lines.append(f"{role} = [{formatted}]")
    if suites:
        for s in suites:
            lines.append("")
            lines.append("[[suite]]")
            lines.append(f'id = "{s["id"]}"')
            lines.append(f'os = "{s["os"]}"')
            lines.append(f'entry = "{s["entry"]}"')
            if s.get("kind") and s["kind"] != "unit":
                lines.append(f'kind = "{s["kind"]}"')
            if s.get("requires"):
                reqs = ", ".join(f'"{r}"' for r in s["requires"])
                lines.append(f"requires = [{reqs}]")
            lines.append(f'timeout_minutes = {int(s.get("timeout_minutes", 20))}')
    return "\n".join(lines) + "\n"
