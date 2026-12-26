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

import json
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
SAFE_IMAGE_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*(?::[A-Za-z0-9_.-]+)?@sha256:[a-f0-9]{64}$"
)

SUPPORTED_ADAPTERS = frozenset(
    {"openai", "openrouter", "anthropic", "gemini", "opencode_go", "openai_compatible", "local", "mock"}
)
VALID_EFFORTS = frozenset({"low", "medium", "high", "max"})
VALID_PR_TRIGGERS = frozenset({"always", "paths", "manual"})
VALID_AGENT_MODES = frozenset({"fast_diff", "agentic_sandbox"})
SAFE_SCHEDULE_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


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
    effort: str = ""
    allow_remote_private: bool = False
    aliases: tuple[str, ...] = ()
    input_cost_per_mtok: float | None = None
    output_cost_per_mtok: float | None = None
    context_window: int | None = None
    compact_at: float = 0.55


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
    default_profile: str = ""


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
    agent_sandbox_enabled: bool = True
    max_auto_rounds: int = 1
    denied_paths: tuple[str, ...] = ()
    allow_ambient_env_github_token: bool = False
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
class TestProfileConfig:
    id: str
    command: tuple[str, ...]
    image: str = ""
    timeout_s: int = 300
    memory: str = "2g"
    cpus: str = "2"
    pids_limit: int = 256
    tmpfs_work: str = "512m"
    tmpfs_tmp: str = "128m"


@dataclass(frozen=True)
class AgentConfig:
    name: str
    role: str = ""
    goal: str = ""
    instructions: str = ""
    effort: str = ""
    profile: str = ""
    mode: str = "fast_diff"
    max_turns: int = 8
    test_profiles: tuple[str, ...] = ()
    guides: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    exclude_paths: tuple[str, ...] = ()
    denied_paths: tuple[str, ...] = ()
    sandbox_enabled: bool = True
    pr_trigger: str = "manual"
    audit_enabled: bool = True
    max_findings: int = 0


@dataclass(frozen=True)
class AuditConfig:
    schedule_utc: str = "02:00"
    report_dir: str = "audits"
    report_filename_format: str = "{day:02d}-{month:02d}-{year}-codebase-audit.md"
    agents: tuple[str, ...] = ()
    max_usd_per_audit: float = 0.0
    max_tokens_per_audit: int = 0
    max_files_per_agent: int = 0
    max_chars_per_agent: int = 0
    lookup_rounds: int = 2
    guide_max_chars: int = 0


@dataclass(frozen=True)
class ProjectManifest:
    schema: int
    base: str
    review_profile: str = "standard"
    automatic_roles: tuple[str, ...] = ("security", "integration")
    recovery_paths: tuple[str, ...] = ()
    guides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    agents: dict[str, AgentConfig] = field(default_factory=dict)
    denied_paths: tuple[str, ...] = ()
    agent_sandbox_enabled: bool = True
    audit: AuditConfig = field(default_factory=AuditConfig)
    test_profiles: dict[str, TestProfileConfig] = field(default_factory=dict)
    pool: str = ""
    suites: tuple[SuiteConfig, ...] = ()

    def get_agent(self, name: str) -> AgentConfig | None:
        return self.agents.get(name)

    def effective_denied_paths(self, role_name: str = "", operator_denied: tuple[str, ...] = ()) -> tuple[str, ...]:
        seen: list[str] = []
        agent = self.agents.get(role_name) if role_name else None
        for src in (operator_denied, self.denied_paths, agent.denied_paths if agent else ()):
            for p in src:
                if p not in seen:
                    seen.append(p)
        return tuple(seen)

    def effective_guides(self, role_name: str) -> tuple[str, ...]:
        seen: list[str] = []
        for p in self.guides.get(role_name, ()):
            if p not in seen:
                seen.append(p)
        agent = self.agents.get(role_name)
        if agent:
            for p in agent.guides:
                if p not in seen:
                    seen.append(p)
        return tuple(seen)


def load_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {path.name}: {exc}") from exc


def parse_profiles(data: dict[str, Any]) -> ProfilesConfig:
    effort = str(data.get("effort", "high")).lower()
    if effort not in VALID_EFFORTS:
        raise ConfigError(f"effort must be one of {sorted(VALID_EFFORTS)}")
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

    if not (isinstance(workers, int) and workers >= 1):
        raise ConfigError("workers must be a positive integer")
    if not (isinstance(timeout, int) and timeout >= 1):
        raise ConfigError("timeout must be a positive integer (seconds)")
    if not (isinstance(cooldown, int) and cooldown >= 0):
        raise ConfigError("cooldown must be a non-negative integer (seconds)")
    if not (isinstance(max_tokens, int) and max_tokens >= 256):
        raise ConfigError("max_tokens must be at least 256")
    if not (isinstance(lookup_lines, int) and lookup_lines >= 10):
        raise ConfigError("lookup_lines must be at least 10")
    if not (isinstance(max_lookups, int) and max_lookups >= 1):
        raise ConfigError("max_lookups must be at least 1")
    if not (isinstance(lookup_max_chars, int) and (lookup_max_chars == 0 or lookup_max_chars >= 1000)):
        raise ConfigError("lookup_max_chars must be 0 (unlimited) or >= 1000")
    if not (isinstance(diff_max_chars, int) and (diff_max_chars == 0 or diff_max_chars >= 1000)):
        raise ConfigError("diff_max_chars must be 0 (unlimited) or >= 1000")
    if not (isinstance(lookup_rounds, int) and lookup_rounds >= 0):
        raise ConfigError("lookup_rounds must be a non-negative integer")

    reserved_keys = {
        "effort", "workers", "timeout", "cooldown", "max_tokens", "strict_precision",
        "lookup_lines", "max_lookups", "lookup_max_chars", "diff_max_chars", "lookup_rounds",
        "roles", "images", "default_profile",
    }
    raw_roles = data.get("roles")
    roles: dict[str, str] = {}
    if raw_roles is not None:
        if not isinstance(raw_roles, dict):
            raise ConfigError("profiles.toml [roles] must be a mapping")
        for role_name, profile_name in raw_roles.items():
            if not SAFE_ID_RE.fullmatch(role_name) or not isinstance(profile_name, str) or not SAFE_ID_RE.fullmatch(profile_name):
                raise ConfigError(f"Invalid role/profile mapping: {role_name} -> {profile_name}")
            roles[role_name] = profile_name

    # Discover all profile arrays (both referenced by [roles] and standalone profiles for custom agents)
    profile_names: list[str] = list(dict.fromkeys(roles.values()))
    for key, val in data.items():
        if key in reserved_keys:
            continue
        if isinstance(val, list) and SAFE_ID_RE.fullmatch(key) and key not in profile_names:
            profile_names.append(key)

    if not profile_names:
        raise ConfigError("profiles.toml requires at least one profile (e.g. [[standard]])")

    profiles: dict[str, tuple[RouteConfig, ...]] = {}
    seen_names: dict[str, RouteConfig] = {}
    for profile_name in profile_names:
        raw_routes = data.get(profile_name)
        if not isinstance(raw_routes, list) or not raw_routes:
            raise ConfigError(f"Profile {profile_name!r} must define at least 1 route")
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
            route_effort = str(item.get("effort", "")).lower()
            if route_effort and route_effort not in VALID_EFFORTS:
                raise ConfigError(f"Invalid effort {route_effort!r} on route {name!r}")
            window = item.get("context_window")
            threshold = item.get("compact_at", 0.55)
            if window is not None and (type(window) is not int or window <= 0):
                raise ConfigError("context_window must be a positive token count")
            if type(threshold) not in (int, float) or not 0 <= threshold < 1:
                raise ConfigError("compact_at must be a fraction below one (zero disables)")
            route = RouteConfig(
                context_window=window,
                compact_at=threshold,
                name=name,
                adapter=adapter,
                model=model,
                api_key_ref=str(item.get("api_key_ref", "")),
                base_url=str(item.get("base_url", "")),
                endpoint=endpoint,
                reported=reported,
                thinking=bool(item.get("thinking", False)),
                service_tier=str(item.get("service_tier", "")),
                effort=route_effort,
                allow_remote_private=bool(item.get("allow_remote_private", False)),
                aliases=tuple(str(a) for a in item.get("aliases", [])),
                input_cost_per_mtok=item.get("input_cost_per_mtok"),
                output_cost_per_mtok=item.get("output_cost_per_mtok"),
            )
            if name in seen_names and seen_names[name] != route:
                raise ConfigError(f"Ambiguous duplicate route name: {name!r}")
            seen_names[name] = route
            parsed.append(route)
        profiles[profile_name] = tuple(parsed)

    default_profile = str(data.get("default_profile", ""))
    if default_profile:
        if default_profile not in profiles:
            raise ConfigError(f"default_profile {default_profile!r} is not defined in profiles.toml")
    elif "standard" in profiles:
        default_profile = "standard"
    else:
        default_profile = profile_names[0]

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
        default_profile=default_profile,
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
        max_auto_rounds = item.get("max_auto_rounds", 1)
        if not isinstance(max_auto_rounds, int) or isinstance(max_auto_rounds, bool) or max_auto_rounds < 1:
            raise ConfigError(f"max_auto_rounds must be a positive integer for {full_name}")
        denied_paths = _validate_glob_list(item.get("denied_paths", []), f"repos.{full_name}.denied_paths")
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
            agent_sandbox_enabled=bool(item.get("agent_sandbox_enabled", True)),
            max_auto_rounds=max_auto_rounds,
            denied_paths=denied_paths,
            allow_ambient_env_github_token=bool(item.get("allow_ambient_env_github_token", False)),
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


def _validate_glob_list(raw: Any, label: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{label} must be a list of path/glob strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or len(item) > 240:
            raise ConfigError(f"Invalid pattern in {label}: {item!r}")
        norm = item.strip().replace("\\", "/")
        if norm.startswith("/") or ".." in norm.split("/"):
            raise ConfigError(f"Unsafe path pattern in {label}: {item!r}")
        out.append(norm)
    return tuple(out)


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

    agents: dict[str, AgentConfig] = {}
    raw_agents = data.get("agents", {})
    if raw_agents is not None:
        if not isinstance(raw_agents, dict):
            raise ConfigError("[agents] must be a table of named agent definitions")
        for agent_name, raw_cfg in raw_agents.items():
            if not SAFE_ID_RE.fullmatch(agent_name) or not isinstance(raw_cfg, dict):
                raise ConfigError(f"Invalid agent definition: {agent_name!r}")
            a_effort = str(raw_cfg.get("effort", "")).lower()
            if a_effort and a_effort not in VALID_EFFORTS:
                raise ConfigError(f"Invalid effort {a_effort!r} on agent {agent_name!r}")
            a_profile = str(raw_cfg.get("profile", ""))
            if a_profile and not SAFE_ID_RE.fullmatch(a_profile):
                raise ConfigError(f"Invalid profile {a_profile!r} on agent {agent_name!r}")
            a_trigger = str(raw_cfg.get("pr_trigger", "manual")).lower()
            if a_trigger not in VALID_PR_TRIGGERS:
                raise ConfigError(f"Invalid pr_trigger {a_trigger!r} on agent {agent_name!r}")
            a_guides_raw = raw_cfg.get("guides", [])
            if not isinstance(a_guides_raw, list):
                raise ConfigError(f"guides for agent {agent_name!r} must be a list")
            a_guides: list[str] = []
            for p in a_guides_raw:
                if not isinstance(p, str) or not p.strip() or p.startswith("/") or ".." in p.replace("\\", "/").split("/") or is_private_path(p):
                    raise ConfigError(f"Unsafe or disallowed guide path on agent {agent_name!r}: {p!r}")
                a_guides.append(p.strip().replace("\\", "/"))
            a_paths = _validate_glob_list(raw_cfg.get("paths", []), f"agents.{agent_name}.paths")
            a_excludes = _validate_glob_list(raw_cfg.get("exclude_paths", []), f"agents.{agent_name}.exclude_paths")
            a_denied = _validate_glob_list(raw_cfg.get("denied_paths", []), f"agents.{agent_name}.denied_paths")
            a_max_findings = raw_cfg.get("max_findings", 0)
            if not isinstance(a_max_findings, int) or a_max_findings < 0:
                raise ConfigError(f"max_findings for agent {agent_name!r} must be >= 0 (0 = unlimited)")
            a_mode = str(raw_cfg.get("mode", "fast_diff")).lower()
            if a_mode not in VALID_AGENT_MODES:
                raise ConfigError(f"Invalid mode {a_mode!r} on agent {agent_name!r}; expected {sorted(VALID_AGENT_MODES)}")
            a_max_turns = raw_cfg.get("max_turns", 8)
            if not isinstance(a_max_turns, int) or a_max_turns < 1:
                raise ConfigError(f"max_turns for agent {agent_name!r} must be >= 1")
            a_test_profiles_raw = raw_cfg.get("test_profiles", [])
            if not isinstance(a_test_profiles_raw, list) or any(not isinstance(tp, str) or not SAFE_ID_RE.fullmatch(tp) for tp in a_test_profiles_raw):
                raise ConfigError(f"test_profiles for agent {agent_name!r} must be a list of valid profile IDs")
            agents[agent_name] = AgentConfig(
                name=agent_name,
                role=str(raw_cfg.get("role", "")).strip(),
                goal=str(raw_cfg.get("goal", "")).strip(),
                instructions=str(raw_cfg.get("instructions", "")).strip(),
                effort=a_effort,
                profile=a_profile,
                mode=a_mode,
                max_turns=a_max_turns,
                test_profiles=tuple(a_test_profiles_raw),
                guides=tuple(a_guides),
                paths=a_paths,
                exclude_paths=a_excludes,
                denied_paths=a_denied,
                sandbox_enabled=bool(raw_cfg.get("sandbox_enabled", True)),
                pr_trigger=a_trigger,
                audit_enabled=bool(raw_cfg.get("audit_enabled", True)),
                max_findings=a_max_findings,
            )

    test_profiles: dict[str, TestProfileConfig] = {}
    raw_test_profiles = data.get("test_profiles", {})
    if raw_test_profiles is not None:
        if not isinstance(raw_test_profiles, dict):
            raise ConfigError("[test_profiles] must be a table of named test profiles")
        for tp_id, tp_cfg in raw_test_profiles.items():
            if not SAFE_ID_RE.fullmatch(tp_id) or not isinstance(tp_cfg, dict):
                raise ConfigError(f"Invalid test profile definition: {tp_id!r}")
            raw_cmd = tp_cfg.get("command")
            if not isinstance(raw_cmd, list) or not raw_cmd or any(not isinstance(x, str) or not x for x in raw_cmd):
                raise ConfigError(f"test_profiles.{tp_id}.command must be a non-empty list of strings")
            tp_image = str(tp_cfg.get("image", ""))
            if tp_image and not SAFE_IMAGE_RE.fullmatch(tp_image):
                raise ConfigError(f"test_profiles.{tp_id}.image must be pinned by @sha256 digest")
            tp_timeout = int(tp_cfg.get("timeout_s", 300))
            if tp_timeout < 1:
                raise ConfigError(f"test_profiles.{tp_id}.timeout_s must be >= 1")
            test_profiles[tp_id] = TestProfileConfig(
                id=tp_id,
                command=tuple(raw_cmd),
                image=tp_image,
                timeout_s=tp_timeout,
                memory=str(tp_cfg.get("memory", "2g")),
                cpus=str(tp_cfg.get("cpus", "2")),
                pids_limit=int(tp_cfg.get("pids_limit", 256)),
                tmpfs_work=str(tp_cfg.get("tmpfs_work", "512m")),
                tmpfs_tmp=str(tp_cfg.get("tmpfs_tmp", "128m")),
            )

    raw_audit = data.get("audit", {})
    if raw_audit is None:
        raw_audit = {}
    if not isinstance(raw_audit, dict):
        raise ConfigError("[audit] must be a table")
    schedule_utc = str(raw_audit.get("schedule_utc", "02:00"))
    if not SAFE_SCHEDULE_RE.fullmatch(schedule_utc):
        raise ConfigError(f"Invalid [audit] schedule_utc (expected HH:MM 24h UTC): {schedule_utc!r}")
    report_dir = str(raw_audit.get("report_dir", "audits")).strip().replace("\\", "/")
    if not report_dir or report_dir.startswith("/") or ".." in report_dir.split("/") or not SAFE_REL_PATH_RE.fullmatch(report_dir):
        raise ConfigError(f"Unsafe [audit] report_dir: {report_dir!r}")
    report_filename_format = str(
        raw_audit.get("report_filename_format", "{day:02d}-{month:02d}-{year}-codebase-audit.md")
    ).strip()
    if not report_filename_format or "/" in report_filename_format or "\\" in report_filename_format or ".." in report_filename_format:
        raise ConfigError(f"Unsafe [audit] report_filename_format: {report_filename_format!r}")
    raw_audit_agents = raw_audit.get("agents", [])
    if not isinstance(raw_audit_agents, list) or any(not isinstance(a, str) or not SAFE_ID_RE.fullmatch(a) for a in raw_audit_agents):
        raise ConfigError("[audit] agents must be a list of valid agent names")
    max_usd_per_audit = float(raw_audit.get("max_usd_per_audit", 0.0))
    max_tokens_per_audit = int(raw_audit.get("max_tokens_per_audit", 0))
    max_files_per_agent = int(raw_audit.get("max_files_per_agent", 0))
    max_chars_per_agent = int(raw_audit.get("max_chars_per_agent", 0))
    audit_lookup_rounds = int(raw_audit.get("lookup_rounds", 2))
    guide_max_chars = int(raw_audit.get("guide_max_chars", 0))
    if max_files_per_agent < 0:
        raise ConfigError("[audit] max_files_per_agent must be >= 0 (0 = unlimited)")
    if max_chars_per_agent < 0:
        raise ConfigError("[audit] max_chars_per_agent must be >= 0 (0 = unlimited)")
    if audit_lookup_rounds < 0:
        raise ConfigError("[audit] lookup_rounds must be >= 0")
    if guide_max_chars < 0:
        raise ConfigError("[audit] guide_max_chars must be >= 0 (0 = unlimited)")
    audit_cfg = AuditConfig(
        schedule_utc=schedule_utc,
        report_dir=report_dir,
        report_filename_format=report_filename_format,
        agents=tuple(raw_audit_agents),
        max_usd_per_audit=max_usd_per_audit,
        max_tokens_per_audit=max_tokens_per_audit,
        max_files_per_agent=max_files_per_agent,
        max_chars_per_agent=max_chars_per_agent,
        lookup_rounds=audit_lookup_rounds,
        guide_max_chars=guide_max_chars,
    )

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
        if not isinstance(timeout_min, int) or timeout_min < 1:
            raise ConfigError(f"Suite timeout_minutes must be >= 1 for suite {sid!r}")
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

    denied_paths = _validate_glob_list(data.get("denied_paths", []), "denied_paths")
    agent_sandbox_enabled = bool(data.get("agent_sandbox_enabled", True))
    return ProjectManifest(
        schema=schema,
        base=base,
        review_profile=review_profile,
        automatic_roles=tuple(raw_roles),
        recovery_paths=recovery_paths,
        guides=guides,
        agents=agents,
        denied_paths=denied_paths,
        agent_sandbox_enabled=agent_sandbox_enabled,
        audit=audit_cfg,
        test_profiles=test_profiles,
        pool=pool,
        suites=tuple(suites),
    )


def load_project_manifest(repo_root: Path) -> ProjectManifest:
    manifest_path = repo_root / ".prkit" / "project.toml"
    data = load_toml(manifest_path)
    guides_path = repo_root / ".prkit" / "guides.toml"
    extra_guides = load_toml(guides_path) if guides_path.is_file() else None
    return parse_project_manifest(data, extra_guides=extra_guides)


def toml_quote(value: str) -> str:
    """Serialize a string as a valid TOML 1.0 basic string (safe for Windows backslashes)."""
    return json.dumps(value, ensure_ascii=False)


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else toml_quote(key)


def _toml_str_list(items: tuple[str, ...] | list[str]) -> str:
    return "[" + ", ".join(toml_quote(x) for x in items) + "]"


def render_registry_toml(entries: list[RepoEnrollment]) -> str:
    """Serialize operator registry entries with proper TOML escaping and full field preservation."""
    lines = [f"schema = {SCHEMA_VERSION}"]
    for e in entries:
        lines.extend([
            "",
            "[[repos]]",
            f"host = {toml_quote(e.host)}",
            f"installation_id = {int(e.installation_id)}",
            f"repo_id = {int(e.repo_id)}",
            f"full_name = {toml_quote(e.full_name)}",
            f"enabled = {str(e.enabled).lower()}",
            f"allowed_bases = {_toml_str_list(e.allowed_bases)}",
            f"external_processing_approved = {str(e.external_processing_approved).lower()}",
            f"allow_forks = {str(e.allow_forks).lower()}",
            f"publish_github_summary = {str(e.publish_github_summary).lower()}",
            f"publish_check_run = {str(e.publish_check_run).lower()}",
            f"sandbox_enabled = {str(e.sandbox_enabled).lower()}",
            f"agent_sandbox_enabled = {str(e.agent_sandbox_enabled).lower()}",
            f"max_auto_rounds = {int(e.max_auto_rounds)}",
            f"max_usd_per_pr = {float(e.max_usd_per_pr)}",
            f"max_tokens_per_pr = {int(e.max_tokens_per_pr)}",
            f"enrolled_at = {int(e.enrolled_at)}",
        ])
        if e.denied_paths:
            lines.append(f"denied_paths = {_toml_str_list(e.denied_paths)}")
        if e.app_id:
            lines.append(f"app_id = {int(e.app_id)}")
        if e.app_key_ref:
            lines.append(f"app_key_ref = {toml_quote(e.app_key_ref)}")
        if e.token_ref:
            lines.append(f"token_ref = {toml_quote(e.token_ref)}")
        if e.ci_workflow:
            lines.append(f"ci_workflow = {toml_quote(e.ci_workflow)}")
        if e.required_jobs:
            lines.append(f"required_jobs = {_toml_str_list(e.required_jobs)}")
        if e.state_dir:
            lines.append(f"state_dir = {toml_quote(e.state_dir)}")
        if e.allow_ambient_env_github_token:
            lines.append("allow_ambient_env_github_token = true")
        if e.trusted_runners:
            lines.append("")
            lines.append("[repos.trusted_runners]")
            for plat, names in sorted(e.trusted_runners.items()):
                lines.append(f"{_toml_key(plat)} = {_toml_str_list(names)}")
    return "\n".join(lines) + "\n"


def render_profiles_toml(cfg: ProfilesConfig) -> str:
    """Serialize a ProfilesConfig back to valid TOML preserving all profiles, roles, and images."""
    lines = [
        f"effort = {toml_quote(cfg.effort)}",
        f"workers = {int(cfg.workers)}",
        f"timeout = {int(cfg.timeout)}",
        f"cooldown = {int(cfg.cooldown)}",
        f"max_tokens = {int(cfg.max_tokens)}",
        f"strict_precision = {str(cfg.strict_precision).lower()}",
        f"lookup_lines = {int(cfg.lookup_lines)}",
        f"max_lookups = {int(cfg.max_lookups)}",
        f"lookup_max_chars = {int(cfg.lookup_max_chars)}",
        f"diff_max_chars = {int(cfg.diff_max_chars)}",
        f"lookup_rounds = {int(cfg.lookup_rounds)}",
    ]
    if cfg.default_profile:
        lines.append(f"default_profile = {toml_quote(cfg.default_profile)}")
    if cfg.roles:
        lines.extend(["", "[roles]"])
        for role_name, profile_name in cfg.roles.items():
            lines.append(f"{_toml_key(role_name)} = {toml_quote(profile_name)}")
    if cfg.images:
        lines.extend(["", "[images]"])
        for runtime, digest in sorted(cfg.images.items()):
            lines.append(f"{_toml_key(runtime)} = {toml_quote(digest)}")
    for profile_name, routes in cfg.profiles.items():
        for r in routes:
            lines.extend([
                "",
                f"[[{_toml_key(profile_name)}]]",
                f"name = {toml_quote(r.name)}",
                f"adapter = {toml_quote(r.adapter)}",
                f"model = {toml_quote(r.model)}",
            ])
            if r.api_key_ref:
                lines.append(f"api_key_ref = {toml_quote(r.api_key_ref)}")
            if r.base_url:
                lines.append(f"base_url = {toml_quote(r.base_url)}")
            if r.endpoint:
                lines.append(f"endpoint = {toml_quote(r.endpoint)}")
            if r.reported:
                lines.append(f"reported = {toml_quote(r.reported)}")
            if r.thinking:
                lines.append("thinking = true")
            if r.service_tier:
                lines.append(f"service_tier = {toml_quote(r.service_tier)}")
            if r.effort:
                lines.append(f"effort = {toml_quote(r.effort)}")
            if r.allow_remote_private:
                lines.append("allow_remote_private = true")
            if r.aliases:
                lines.append(f"aliases = {_toml_str_list(r.aliases)}")
            if r.input_cost_per_mtok is not None:
                lines.append(f"input_cost_per_mtok = {float(r.input_cost_per_mtok)}")
            if r.output_cost_per_mtok is not None:
                lines.append(f"output_cost_per_mtok = {float(r.output_cost_per_mtok)}")
            if r.context_window is not None:
                lines.append(f"context_window = {int(r.context_window)}")
            if r.compact_at != 0.55:
                lines.append(f"compact_at = {float(r.compact_at)}")
    return "\n".join(lines) + "\n"


def render_project_manifest_from_obj(manifest: ProjectManifest) -> str:
    """Serialize a ProjectManifest cleanly to valid TOML preserving all sections."""
    lines = [
        "# PRKit project manifest",
        f"schema = {manifest.schema}",
        f"base = {toml_quote(manifest.base)}",
    ]
    if manifest.pool:
        lines.append(f"pool = {toml_quote(manifest.pool)}")
    lines.append(f"review_profile = {toml_quote(manifest.review_profile)}")
    lines.append(f"automatic_roles = {_toml_str_list(manifest.automatic_roles)}")
    if manifest.recovery_paths:
        lines.append(f"recovery_paths = {_toml_str_list(manifest.recovery_paths)}")
    if manifest.denied_paths:
        lines.append(f"denied_paths = {_toml_str_list(manifest.denied_paths)}")
    if not manifest.agent_sandbox_enabled:
        lines.append("agent_sandbox_enabled = false")
    if manifest.guides:
        lines.extend(["", "[guides]"])
        for role, paths in manifest.guides.items():
            lines.append(f"{_toml_key(role)} = {_toml_str_list(paths)}")
    a = manifest.audit
    lines.extend([
        "",
        "[audit]",
        f"schedule_utc = {toml_quote(a.schedule_utc)}",
        f"report_dir = {toml_quote(a.report_dir)}",
        f"report_filename_format = {toml_quote(a.report_filename_format)}",
        f"agents = {_toml_str_list(a.agents)}",
        f"max_usd_per_audit = {float(a.max_usd_per_audit)}",
        f"max_tokens_per_audit = {int(a.max_tokens_per_audit)}",
        f"max_files_per_agent = {int(a.max_files_per_agent)}",
        f"max_chars_per_agent = {int(a.max_chars_per_agent)}",
        f"lookup_rounds = {int(a.lookup_rounds)}",
        f"guide_max_chars = {int(a.guide_max_chars)}",
    ])
    for name, ag in manifest.agents.items():
        lines.extend(["", f"[agents.{_toml_key(name)}]"])
        if ag.role:
            lines.append(f"role = {toml_quote(ag.role)}")
        if ag.goal:
            lines.append(f"goal = {toml_quote(ag.goal)}")
        if ag.instructions:
            lines.append(f"instructions = {toml_quote(ag.instructions)}")
        if ag.effort:
            lines.append(f"effort = {toml_quote(ag.effort)}")
        if ag.profile:
            lines.append(f"profile = {toml_quote(ag.profile)}")
        lines.append(f"mode = {toml_quote(ag.mode)}")
        lines.append(f"max_turns = {int(ag.max_turns)}")
        if ag.test_profiles:
            lines.append(f"test_profiles = {_toml_str_list(ag.test_profiles)}")
        if ag.guides:
            lines.append(f"guides = {_toml_str_list(ag.guides)}")
        if ag.paths:
            lines.append(f"paths = {_toml_str_list(ag.paths)}")
        if ag.exclude_paths:
            lines.append(f"exclude_paths = {_toml_str_list(ag.exclude_paths)}")
        if ag.denied_paths:
            lines.append(f"denied_paths = {_toml_str_list(ag.denied_paths)}")
        if not ag.sandbox_enabled:
            lines.append("sandbox_enabled = false")
        lines.append(f"pr_trigger = {toml_quote(ag.pr_trigger)}")
        lines.append(f"audit_enabled = {str(ag.audit_enabled).lower()}")
        if ag.max_findings:
            lines.append(f"max_findings = {int(ag.max_findings)}")
    for tp_id, tp in manifest.test_profiles.items():
        lines.extend([
            "",
            f"[test_profiles.{_toml_key(tp_id)}]",
            f"command = {_toml_str_list(tp.command)}",
        ])
        if tp.image:
            lines.append(f"image = {toml_quote(tp.image)}")
        lines.extend([
            f"timeout_s = {int(tp.timeout_s)}",
            f"memory = {toml_quote(tp.memory)}",
            f"cpus = {toml_quote(tp.cpus)}",
            f"pids_limit = {int(tp.pids_limit)}",
            f"tmpfs_work = {toml_quote(tp.tmpfs_work)}",
            f"tmpfs_tmp = {toml_quote(tp.tmpfs_tmp)}",
        ])
    for s in manifest.suites:
        lines.extend([
            "",
            "[[suite]]",
            f"id = {toml_quote(s.id)}",
            f"os = {toml_quote(s.os)}",
            f"entry = {toml_quote(s.entry)}",
            f"kind = {toml_quote(s.kind)}",
        ])
        if s.requires:
            lines.append(f"requires = {_toml_str_list(s.requires)}")
        lines.append(f"timeout_minutes = {int(s.timeout_minutes)}")
    return "\n".join(lines) + "\n"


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
    include_audit: bool = False,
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
    if include_audit:
        lines.extend([
            "",
            "[audit]",
            'schedule_utc = "02:00"',
            'report_dir = "audits"',
            'report_filename_format = "{day:02d}-{month:02d}-{year}-codebase-audit.md"',
            'agents = ["security", "integration"]',
            "",
            "[agents.security]",
            'role = "Security Auditor"',
            'goal = "Identify authorization, isolation, secret handling, and injection defects."',
            'effort = "high"',
            'paths = ["src/**"]',
            'pr_trigger = "always"',
            "audit_enabled = true",
            "",
            "[agents.integration]",
            'role = "Integration & Maintainability Auditor"',
            'goal = "Identify bugs, duplicated logic, dead code, and contract mismatches."',
            'effort = "high"',
            'paths = ["src/**"]',
            'pr_trigger = "always"',
            "audit_enabled = true",
        ])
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
