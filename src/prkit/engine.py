"""Core PRKit review orchestrator, disposition workflow, and verification."""
from __future__ import annotations

import concurrent.futures
import getpass
import json
import re
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any

from prkit import SCHEMA_VERSION
from prkit.config import ProfilesConfig, ProjectManifest, RepoEnrollment, parse_project_manifest
from prkit.errors import (
    ActionRequiredError,
    ConfigError,
    PatchError,
    PendingError,
    PolicyError,
)
from prkit.github import GitHubClient
from prkit.patches import apply_verified_patches, build_patch, is_safe_patch_path, sha256_bytes
from prkit.providers import ProviderResponse, ProviderRouter
from prkit.redact import clean_line, scrub_markdown
from prkit.roles import build_messages, prepare_diff, safe_lookup, select_roles
from prkit.sandbox import validate_patch_in_sandbox
from prkit.state import RepoScope, StateStore

REQUEST_ID_RE = re.compile(r"^(?:initial|[A-Za-z0-9_-]{4,64})$")
VALID_SEVERITIES = frozenset({"critical", "high", "medium", "low"})


class ReviewEngine:
    """Coordinates independent specialist reviews, patch artifacts, decisions, and verification."""

    def __init__(
        self,
        *,
        data_dir: Path,
        profiles: ProfilesConfig,
        state: StateStore,
        router: ProviderRouter,
        github: GitHubClient,
    ) -> None:
        self.data_dir = data_dir
        self.profiles = profiles
        self.state = state
        self.router = router
        self.github = github

    def _round_dir(self, scope: RepoScope, pr_number: int, request_id: str) -> Path:
        return (
            self.data_dir
            / "artifacts"
            / scope.host
            / str(scope.installation_id)
            / str(scope.repo_id)
            / f"pr-{pr_number}"
            / request_id
        )

    def _load_trusted_manifest(self, base_snapshot: dict[str, str]) -> ProjectManifest | None:
        raw_proj = base_snapshot.get(".prkit/project.toml")
        if not raw_proj:
            return None
        data = tomllib.loads(raw_proj)
        raw_guides = base_snapshot.get(".prkit/guides.toml")
        extra_guides = tomllib.loads(raw_guides) if raw_guides else None
        return parse_project_manifest(data, extra_guides=extra_guides, require_e2e_when_suites=False)

    def _check_pr_eligibility(self, enrollment: RepoEnrollment, pr: dict[str, Any]) -> None:
        if pr.get("state") != "open":
            raise PolicyError("PR is not open")
        if pr.get("draft"):
            raise PendingError("PR is still a draft; initial review is deferred until ready")
        base_ref = (pr.get("base") or {}).get("ref", "")
        if base_ref not in enrollment.allowed_bases:
            raise PolicyError(f"Base branch {base_ref!r} is not in allowed_bases {list(enrollment.allowed_bases)}")
        head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name", "")
        is_fork = head_repo.casefold() != enrollment.full_name.casefold()
        if is_fork and not enrollment.allow_forks:
            raise PolicyError("Untrusted fork PRs are disabled by default; explicit opt-in required")

    def run_review(
        self,
        enrollment: RepoEnrollment,
        pr_number: int,
        *,
        request_id: str = "initial",
        explicit_role: str | None = None,
        focus: str = "",
        retry: bool = False,
        pr_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run or resume a review round for a pull request."""
        if not REQUEST_ID_RE.fullmatch(request_id):
            raise ConfigError(f"Invalid request_id: {request_id!r}")
        if request_id == "initial" and explicit_role:
            raise ConfigError("Initial automatic round cannot be restricted to a single role")

        scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
        pr = pr_data if pr_data is not None else self.github.get_pr(enrollment.full_name, pr_number)
        self._check_pr_eligibility(enrollment, pr)

        head_sha = (pr.get("head") or {}).get("sha", "")
        base_sha = (pr.get("base") or {}).get("sha", "")
        if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", head_sha) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", base_sha):
            raise PolicyError("PR head or base SHA is invalid")

        marker = f"<!-- prkit-review-v{SCHEMA_VERSION}:{enrollment.repo_id}:{pr_number}:{request_id}:{head_sha} -->"
        acquired, round_row = self.state.claim_round(
            scope,
            pr_number=pr_number,
            request_id=request_id,
            head_sha=head_sha,
            base_sha=base_sha,
            role_filter=explicit_role or "",
            focus=clean_line(focus, max_len=400),
            marker=marker,
            allow_resume=retry,
        )
        if not acquired:
            return self.get_round_view(enrollment, pr_number, request_id)

        # Enforce total per-PR budget before spending tokens
        self.state.check_budget(
            scope,
            pr_number,
            max_usd=enrollment.max_usd_per_pr,
            max_tokens=enrollment.max_tokens_per_pr,
        )

        round_dir = self._round_dir(scope, pr_number, request_id)
        round_dir.mkdir(parents=True, exist_ok=True)
        effective_role = explicit_role or (round_row["role_filter"] or None)
        effective_focus = focus or round_row["focus"]

        try:
            files = self.github.list_pr_files(enrollment.full_name, pr_number)
            diff_text, allowed_lines, omitted_files = prepare_diff(files, max_chars=self.profiles.diff_max_chars)
            if not diff_text:
                raise PolicyError("PR diff is empty or all changed files were excluded by privacy filters")

            changed_set = {json.loads(line)[0] for line in diff_text.splitlines() if line.strip()}
            missing_files = max(0, int(pr.get("changed_files", len(files))) - len(files))

            head_snapshot = self.github.get_snapshot(enrollment.full_name, head_sha)
            base_snapshot = self.github.get_snapshot(enrollment.full_name, base_sha)
            source_lines = {p: text.splitlines() for p, text in head_snapshot.items()}

            manifest = self._load_trusted_manifest(base_snapshot)
            roles = select_roles(manifest, changed_set, explicit_role=effective_role)

            # Reuse already-completed role runs when resuming an incomplete round
            existing_roles = {
                r["role"]: r
                for r in self.state.list_role_runs(scope, pr_number, request_id)
                if r["state"] == "complete"
            }

            def run_one_role(role: str) -> tuple[str, dict[str, Any]]:
                cache_file = round_dir / f"role-{role}.json"
                if role in existing_roles and cache_file.is_file():
                    return role, json.loads(cache_file.read_text(encoding="utf-8"))

                guide_paths = (manifest.guides.get(role, ()) if manifest else ())
                messages = build_messages(
                    role=role,
                    diff_text=diff_text,
                    source_lines=source_lines,
                    base_snapshot=base_snapshot,
                    guide_paths=guide_paths,
                    focus=effective_focus,
                    lookup_lines=self.profiles.lookup_lines,
                    max_lookups=self.profiles.max_lookups,
                    lookup_max_chars=self.profiles.lookup_max_chars,
                )
                session_id = f"prkit-{enrollment.repo_id}-{pr_number}-{request_id}-{role}"
                attempts = 0
                final_resp: ProviderResponse | None = None

                for step in range(self.profiles.lookup_rounds + 1):
                    attempts += 1
                    try:
                        resp = self.router.invoke(
                            role,
                            f"{session_id}-s{step}",
                            messages,
                            external_approved=enrollment.external_processing_approved,
                        )
                    except Exception as exc:
                        uncertain = getattr(exc, "code", "") == "provider_timeout"
                        self.state.upsert_role_run(
                            scope,
                            pr_number,
                            request_id,
                            role,
                            state="failed",
                            attempts=attempts,
                            error_category=getattr(exc, "code", type(exc).__name__),
                            billing_uncertain=uncertain,
                        )
                        raise

                    parsed = resp.parsed
                    if step < self.profiles.lookup_rounds and isinstance(parsed.get("lookups"), list):
                        retrieved = safe_lookup(
                            source_lines,
                            parsed["lookups"],
                            max_queries=self.profiles.max_lookups,
                            window_lines=self.profiles.lookup_lines,
                            max_chars=self.profiles.lookup_max_chars,
                        )
                        messages.append({"role": "assistant", "content": json.dumps(parsed)})
                        messages.append({
                            "role": "user",
                            "content": f"Read-only lookup results. Return final JSON now.\n{retrieved}",
                        })
                        continue
                    final_resp = resp
                    break

                if final_resp is None or not isinstance(final_resp.parsed.get("findings"), list):
                    self.state.upsert_role_run(
                        scope,
                        pr_number,
                        request_id,
                        role,
                        state="failed",
                        attempts=attempts,
                        error_category="incomplete_response",
                    )
                    raise ConfigError(f"Role {role!r} did not return a valid findings list")

                raw_findings = final_resp.parsed["findings"][:6]
                diagnosis = scrub_markdown(str(final_resp.parsed.get("diagnosis", "")), max_len=1000)

                normalized: list[dict[str, Any]] = []
                for idx, item in enumerate(raw_findings, start=1):
                    if not isinstance(item, dict):
                        continue
                    fpath = item.get("path", "")
                    fline = item.get("line", 1)
                    evidence = str(item.get("evidence") or item.get("body") or "").strip()
                    if not isinstance(fpath, str) or not is_safe_patch_path(fpath) or not isinstance(fline, int) or not evidence:
                        continue
                    sev = str(item.get("severity", "medium")).lower()
                    if sev not in VALID_SEVERITIES:
                        sev = "medium"

                    fid = f"F-{role[:3]}-{idx}" if request_id == "initial" else f"F-{request_id[:6]}-{role[:3]}-{idx}"
                    record: dict[str, Any] = {
                        "id": fid,
                        "role": role,
                        "severity": sev,
                        "path": fpath,
                        "line": fline,
                        "evidence": scrub_markdown(evidence, max_len=600),
                        "reproduction": scrub_markdown(str(item.get("reproduction", "")), max_len=400),
                        "consequence": scrub_markdown(str(item.get("consequence", "")), max_len=400),
                        "proposed_fix": scrub_markdown(str(item.get("proposed_fix", "")), max_len=400),
                        "patch_sha256": "",
                        "patch_files": [],
                        "patch_outputs": {},
                        "test_id": "",
                        "validation": "unverified",
                        "validation_detail": {"status": "unverified", "reason": "no_patch"},
                    }

                    edits = item.get("edits")
                    if not edits and isinstance(item.get("replacement"), str) and (fpath, fline) in allowed_lines:
                        src_lines = source_lines.get(fpath, [])
                        if 0 < fline <= len(src_lines):
                            edits = [{"path": fpath, "old": src_lines[fline - 1], "new": item["replacement"]}]

                    if edits:
                        try:
                            diff_bytes, changed_map, test_id = build_patch(head_snapshot, edits)
                            (round_dir / f"{fid}.patch").write_bytes(diff_bytes)
                            record["patch_sha256"] = sha256_bytes(diff_bytes)
                            record["patch_files"] = sorted(changed_map.keys())
                            record["patch_outputs"] = {
                                p: sha256_bytes(v.encode("utf-8")) for p, v in changed_map.items()
                            }
                            record["test_id"] = test_id
                            val = validate_patch_in_sandbox(
                                head_snapshot,
                                changed_map,
                                self.profiles.images,
                                enabled=enrollment.sandbox_enabled,
                            )
                            record["validation"] = val["status"]
                            record["validation_detail"] = val
                        except PatchError as exc:
                            record["validation"] = "unverified"
                            record["validation_detail"] = {"status": "unverified", "error": str(exc)}

                    normalized.append(record)

                self.state.upsert_role_run(
                    scope,
                    pr_number,
                    request_id,
                    role,
                    state="complete",
                    attempts=attempts,
                    route_label=final_resp.route_label,
                    provider=final_resp.provider,
                    model=final_resp.model,
                    generation_id=final_resp.generation_id,
                    prompt_tokens=final_resp.prompt_tokens,
                    completion_tokens=final_resp.completion_tokens,
                    cost_usd=final_resp.cost_usd,
                    diagnosis=diagnosis,
                )
                role_out = {
                    "route_label": final_resp.route_label,
                    "diagnosis": diagnosis,
                    "findings": normalized,
                }
                cache_file.write_text(json.dumps(role_out, indent=2), encoding="utf-8")
                return role, role_out

            role_results: dict[str, dict[str, Any]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(self.profiles.workers, max(1, len(roles)))) as pool:
                futures = {pool.submit(run_one_role, role): role for role in roles}
                for fut in concurrent.futures.as_completed(futures):
                    role_name, res = fut.result()
                    role_results[role_name] = res

            # Consolidate and deduplicate findings across roles
            seen_keys: set[tuple[str, int, str]] = set()
            all_findings: list[dict[str, Any]] = []
            for role in roles:
                for f in role_results[role]["findings"]:
                    dedup_key = (f["path"], f["line"], f["evidence"].lower())
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    self.state.save_finding(scope, pr_number, request_id, f)
                    all_findings.append(f)

            summary_lines = [
                f"**PRKit review ({self.profiles.effort})** · snapshot `{head_sha[:12]}` · "
                f"{len(changed_set)} file(s) reviewed · {len(omitted_files) + missing_files} omitted.",
                "Roles: " + ", ".join(f"{r} ({role_results[r]['route_label']})" for r in roles),
            ]
            for f in all_findings:
                summary_lines.append(
                    f"- **{f['id']}** [{f['severity']}] `{f['path']}:{f['line']}` ({f['validation']}) — {f['evidence']}"
                )
            if not all_findings:
                summary_lines.append("No findings reported in this round.")
            summary_lines.append("Findings are advisory. Inspect patches locally via `prkit review show`.")
            summary = "\n\n".join(summary_lines)

            if enrollment.publish_github_summary:
                self.github.post_review_comment(
                    enrollment.full_name, pr_number, head_sha, f"{summary}\n\n{marker}"
                )

            snapshot_doc = {
                "schema": SCHEMA_VERSION,
                "pr": pr_number,
                "round": request_id,
                "reviewed_sha": head_sha,
                "base_sha": base_sha,
                "roles": roles,
                "omitted": omitted_files,
                "missing_files": missing_files,
                "findings": all_findings,
            }
            (round_dir / "snapshot.json").write_text(json.dumps(snapshot_doc, indent=2), encoding="utf-8")

            self.state.update_round(
                scope,
                pr_number,
                request_id,
                state="complete",
                summary=summary,
                omitted_json=json.dumps(omitted_files),
                missing_files=missing_files,
                finished_at=time.time(),
            )
            return self.get_round_view(enrollment, pr_number, request_id)

        except Exception as exc:
            self.state.update_round(
                scope,
                pr_number,
                request_id,
                state="incomplete",
                error_code=getattr(exc, "code", type(exc).__name__),
                lease_expires_at=0,
            )
            raise

    def get_round_view(self, enrollment: RepoEnrollment, pr_number: int, request_id: str) -> dict[str, Any]:
        scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
        row = self.state.get_round(scope, pr_number, request_id)
        if row is None:
            raise ConfigError(f"Round {request_id!r} not found for PR #{pr_number}")
        roles = self.state.list_role_runs(scope, pr_number, request_id)
        findings = self.state.list_findings(scope, pr_number, request_id=request_id)
        return {
            "schema": SCHEMA_VERSION,
            "pr": pr_number,
            "round": request_id,
            "state": row["state"],
            "reviewed_sha": row["head_sha"],
            "base_sha": row["base_sha"],
            "error": row["error_code"],
            "omitted": json.loads(row["omitted_json"] or "[]"),
            "missing_files": row["missing_files"],
            "roles": {
                r["role"]: {
                    "state": r["state"],
                    "route": r["route_label"],
                    "attempts": r["attempts"],
                    "prompt_tokens": r["prompt_tokens"],
                    "completion_tokens": r["completion_tokens"],
                    "cost_usd": r["cost_usd"],
                    "diagnosis": r["diagnosis"],
                }
                for r in roles
            },
            "findings": findings,
            "summary": row["summary"],
        }

    def status(self, enrollment: RepoEnrollment, pr_number: int, *, current_sha: str = "") -> dict[str, Any]:
        scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
        rounds = self.state.list_rounds(scope, pr_number)
        findings = self.state.list_findings(scope, pr_number)
        usage = self.state.pr_usage_totals(scope, pr_number)
        open_findings = [f for f in findings if f["resolution"] == "open"]
        latest_reviewed = rounds[-1]["head_sha"] if rounds else ""
        return {
            "schema": SCHEMA_VERSION,
            "repo": enrollment.full_name,
            "pr": pr_number,
            "current_sha": current_sha or latest_reviewed,
            "rounds": [
                {
                    "round": r["request_id"],
                    "state": r["state"],
                    "reviewed_sha": r["head_sha"],
                    "error": r["error_code"],
                    "omitted_count": len(json.loads(r["omitted_json"] or "[]")) + r["missing_files"],
                }
                for r in rounds
            ],
            "unreviewed_head_changes": bool(current_sha and latest_reviewed and current_sha != latest_reviewed),
            "findings_total": len(findings),
            "findings_open": len(open_findings),
            "usage": usage,
        }

    def show_finding(self, enrollment: RepoEnrollment, pr_number: int, finding_id: str) -> dict[str, Any]:
        scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
        finding = self.state.get_finding(scope, pr_number, finding_id)
        if finding is None:
            raise ConfigError(f"Finding {finding_id!r} not found for PR #{pr_number}")
        patch_text = None
        if finding["patch_sha256"]:
            pfile = self._round_dir(scope, pr_number, finding["round"]) / f"{finding_id}.patch"
            if pfile.is_file():
                raw = pfile.read_bytes()
                if sha256_bytes(raw) != finding["patch_sha256"]:
                    raise PatchError(f"Stored patch artifact for {finding_id} failed integrity check")
                patch_text = raw.decode("utf-8")
        return {
            "schema": SCHEMA_VERSION,
            "pr": pr_number,
            "reviewed_sha": finding["reviewed_sha"],
            "round": finding["round"],
            "finding": finding,
            "patch": patch_text,
        }

    def decide_finding(
        self,
        enrollment: RepoEnrollment,
        pr_number: int,
        finding_id: str,
        *,
        action: str,
        reason: str = "",
        evidence: str = "",
        apply_patch: bool = False,
        repo_dir: Path | None = None,
        actor: str = "",
        allow_base_branch: bool = False,
    ) -> dict[str, Any]:
        scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
        finding = self.state.get_finding(scope, pr_number, finding_id)
        if finding is None:
            raise ConfigError(f"Finding {finding_id!r} not found for PR #{pr_number}")
        if action not in ("accept", "modify", "reject", "resolve"):
            raise ConfigError(f"Unsupported action: {action!r}")
        if action in ("modify", "reject") and not reason.strip():
            raise ConfigError(f"Action {action!r} requires --reason")
        if action == "resolve" and not (evidence.strip() or reason.strip()):
            raise ConfigError("Action 'resolve' requires --evidence or --reason")

        apply_result = None
        if apply_patch:
            if action not in ("accept", "modify"):
                raise ConfigError("--apply is only valid with accept or modify")
            if not finding["patch_sha256"]:
                raise PatchError(f"Finding {finding_id} does not include an applicable patch")
            pfile = self._round_dir(scope, pr_number, finding["round"]) / f"{finding_id}.patch"
            if not pfile.is_file():
                raise PatchError(f"Patch artifact missing for {finding_id}")
            apply_result = apply_verified_patches(
                repo_dir or Path.cwd(),
                [(pfile.read_bytes(), finding)],
                allow_base_branch=allow_base_branch,
            )

        resolution_map = {
            "accept": "resolved",
            "modify": "open",  # Remains open until modified fix is tested & resolved
            "reject": "dismissed",
            "resolve": "resolved",
        }
        updated = self.state.record_decision(
            scope,
            pr_number,
            finding_id,
            decision=action,
            resolution=resolution_map[action],
            reason=clean_line(reason, max_len=400),
            actor=actor or getpass.getuser(),
            evidence=clean_line(evidence, max_len=400),
            extra={"applied": bool(apply_result)},
        )
        return {
            "schema": SCHEMA_VERSION,
            "action": action,
            "finding": updated,
            "apply": apply_result,
        }

    def verify(
        self,
        enrollment: RepoEnrollment,
        pr_number: int,
        *,
        pr_data: dict[str, Any] | None = None,
        check_runs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Verify review completion, finding dispositions, head alignment, and CI status.

        Reports separate facts for original review coverage, subsequent unreviewed
        changes, unresolved findings, and CI status. Never fabricates a passing CI
        gate when CI is absent.
        """
        scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
        rounds = self.state.list_rounds(scope, pr_number)
        if not rounds or not any(r["request_id"] == "initial" for r in rounds):
            raise PendingError(f"PR #{pr_number} is missing its initial review round")
        incomplete = [r["request_id"] for r in rounds if r["state"] != "complete"]
        if incomplete:
            raise PendingError(f"PR #{pr_number} has incomplete review round(s): {', '.join(incomplete)}")

        findings = self.state.list_findings(scope, pr_number)
        unresolved = [f["id"] for f in findings if f["resolution"] == "open"]
        if unresolved:
            raise ActionRequiredError(
                f"PR #{pr_number} has unresolved finding(s): {', '.join(unresolved)}"
            )

        pr = pr_data if pr_data is not None else self.github.get_pr(enrollment.full_name, pr_number)
        if pr.get("state") != "open" or pr.get("draft"):
            raise PolicyError("PR must be open and ready for review")
        current_sha = (pr.get("head") or {}).get("sha", "")
        base_sha = (pr.get("base") or {}).get("sha", "")

        # Inspect CI check runs on the current head if available
        runs = check_runs if check_runs is not None else self.github.get_check_runs(enrollment.full_name, current_sha)
        if not runs:
            ci_status = "unavailable"
            ci_detail: dict[str, Any] = {"status": "unavailable", "checks": []}
        else:
            conclusions = {r.get("name", ""): r.get("conclusion") for r in runs}
            missing_required = [j for j in enrollment.required_jobs if j not in conclusions]
            failed = [
                name for name, concl in conclusions.items()
                if concl not in ("success", "neutral")
            ]
            if missing_required:
                raise PendingError(f"Missing required CI job(s): {', '.join(missing_required)}")
            if failed:
                raise PolicyError(f"CI check(s) not passing on {current_sha[:12]}: {', '.join(failed)}")
            ci_status = "passing"
            ci_detail = {"status": "passing", "checks": conclusions}

        reviewed_shas = {r["request_id"]: r["head_sha"] for r in rounds}
        initial_sha = reviewed_shas.get("initial", "")
        return {
            "schema": SCHEMA_VERSION,
            "verified": True,
            "pr": pr_number,
            "current_sha": current_sha,
            "base_sha": base_sha,
            "initial_reviewed_sha": initial_sha,
            "unreviewed_subsequent_changes": bool(current_sha and initial_sha and current_sha != initial_sha),
            "rounds": reviewed_shas,
            "findings_resolved": len(findings),
            "ci": ci_detail,
            "ci_status": ci_status,
            "remaining": "Primary agent or human verifies subsequent edits, omissions, and required GitHub approvals before merge.",
        }
