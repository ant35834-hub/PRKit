"""Per-user background polling coordinator and signed webhook intake.

Starts with outbound GitHub API polling (zero open inbound ports).
Reconciles open ready PRs across enrolled repositories with ETag conditional
requests, pagination, post-enrollment activation scope, and preview-without-billing.
"""
from __future__ import annotations

import datetime as dt
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from prkit import SCHEMA_VERSION
from prkit.config import RepoEnrollment
from prkit.engine import ReviewEngine
from prkit.errors import ConfigError, PendingError, PolicyError
from prkit.github import verify_webhook_signature
from prkit.state import RepoScope


def _parse_iso_ts(value: str) -> float:
    if not value:
        return 0.0
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


class CoordinatorService:
    """Outbound poller and webhook reconciler sharing one idempotent review path."""

    def __init__(self, engine: ReviewEngine) -> None:
        self.engine = engine

    def reconcile_repo(
        self,
        enrollment: RepoEnrollment,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Poll open PRs for one enrolled repository and trigger missing initial rounds."""
        if not enrollment.enabled:
            return {"repo": enrollment.full_name, "skipped": "disabled", "processed": []}

        scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
        cursor = self.engine.state.get_cursor(scope)
        status, prs, new_etag = self.engine.github.list_open_prs(
            enrollment.full_name, etag=cursor.get("etag", "")
        )
        if status == 304:
            self.engine.state.set_cursor(
                scope, etag=new_etag, last_pr_updated_at=cursor.get("last_pr_updated_at", "")
            )
            return {"repo": enrollment.full_name, "not_modified": True, "processed": []}

        processed: list[dict[str, Any]] = []
        newest_updated = cursor.get("last_pr_updated_at", "")

        for pr in prs:
            num = int(pr.get("number", 0))
            updated = str(pr.get("updated_at", ""))
            if updated > newest_updated:
                newest_updated = updated

            created_ts = _parse_iso_ts(str(pr.get("created_at", "")))
            # Scope automatic activation to PRs opened after enrollment (unless explicitly started).
            if enrollment.enrolled_at > 0 and created_ts > 0 and created_ts < enrollment.enrolled_at:
                processed.append({"pr": num, "action": "skipped_pre_enrollment"})
                continue

            if pr.get("draft"):
                processed.append({"pr": num, "action": "deferred_draft"})
                continue

            base_ref = (pr.get("base") or {}).get("ref", "")
            if base_ref not in enrollment.allowed_bases:
                processed.append({"pr": num, "action": "skipped_base"})
                continue

            head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name", "")
            if head_repo.casefold() != enrollment.full_name.casefold() and not enrollment.allow_forks:
                processed.append({"pr": num, "action": "skipped_fork"})
                continue

            existing = self.engine.state.get_round(scope, num, "initial")
            next_request_id = "initial"
            if existing is not None:
                all_rounds = self.engine.state.list_rounds(scope, num)
                head_sha = (pr.get("head") or {}).get("sha", "")
                latest = all_rounds[-1] if all_rounds else existing
                if (
                    enrollment.max_auto_rounds > 1
                    and latest["state"] == "complete"
                    and head_sha
                    and head_sha != latest["head_sha"]
                    and len(all_rounds) < enrollment.max_auto_rounds
                ):
                    next_request_id = f"auto-{len(all_rounds) + 1}"
                else:
                    processed.append({"pr": num, "action": f"existing_{latest['state']}"})
                    continue

            if dry_run:
                processed.append({"pr": num, "action": "would_review", "round": next_request_id})
                continue

            try:
                res = self.engine.run_review(enrollment, num, request_id=next_request_id, pr_data=pr)
                processed.append({"pr": num, "action": "reviewed", "round": next_request_id, "state": res["state"]})
            except (PendingError, PolicyError) as exc:
                processed.append({"pr": num, "action": "skipped", "reason": exc.code})
            except Exception as exc:
                processed.append({"pr": num, "action": "error", "reason": type(exc).__name__})

        self.engine.state.set_cursor(scope, etag=new_etag, last_pr_updated_at=newest_updated)
        return {"repo": enrollment.full_name, "not_modified": False, "processed": processed}

    def handle_webhook(
        self,
        *,
        secret: str,
        delivery_id: str,
        event: str,
        signature_header: str,
        payload_bytes: bytes,
        enrollment: RepoEnrollment,
    ) -> dict[str, Any]:
        """Validate a signed GitHub webhook, filter replays, and reconcile via the same path."""
        if not verify_webhook_signature(secret, payload_bytes, signature_header):
            raise PolicyError("Invalid webhook signature")
        if not delivery_id or not self.engine.state.record_webhook_delivery(delivery_id):
            return {"accepted": False, "reason": "replay_or_missing_delivery_id"}
        if event != "pull_request":
            return {"accepted": True, "action": "ignored_event"}

        payload = json.loads(payload_bytes.decode("utf-8"))
        action = payload.get("action", "")
        if action not in ("opened", "ready_for_review", "reopened", "synchronize"):
            return {"accepted": True, "action": f"ignored_{action}"}

        repo_payload = payload.get("repository") or {}
        if repo_payload.get("id") is not None and int(repo_payload["id"]) != enrollment.repo_id:
            raise PolicyError("Webhook repository ID does not match enrollment")
        if repo_payload.get("full_name") and str(repo_payload["full_name"]).casefold() != enrollment.full_name.casefold():
            raise PolicyError("Webhook repository full_name does not match enrollment")

        pr = payload.get("pull_request") or {}
        num = int(pr.get("number", 0))
        if num <= 0:
            raise PolicyError("Webhook payload missing pull_request.number")

        scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
        request_id = "initial"
        all_rounds = self.engine.state.list_rounds(scope, num)
        if all_rounds and action == "synchronize" and enrollment.max_auto_rounds > 1:
            latest = all_rounds[-1]
            incoming_sha = (pr.get("head") or {}).get("sha", "")
            if latest["state"] == "complete" and incoming_sha and incoming_sha != latest["head_sha"] and len(all_rounds) < enrollment.max_auto_rounds:
                request_id = f"auto-{len(all_rounds) + 1}"

        # Always reconcile against live GitHub PR state rather than trusting webhook fields blindly.
        res = self.engine.run_review(enrollment, num, request_id=request_id)
        return {"accepted": True, "pr": num, "round": request_id, "state": res["state"]}

    def run_forever(
        self,
        enrollments: list[RepoEnrollment],
        *,
        interval_seconds: int = 45,
        max_cycles: int | None = None,
    ) -> list[dict[str, Any]]:
        cycles = 0
        history: list[dict[str, Any]] = []
        while max_cycles is None or cycles < max_cycles:
            cycle_out = [self.reconcile_repo(e) for e in enrollments]
            history.append({"cycle": cycles + 1, "results": cycle_out})
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            time.sleep(interval_seconds)
        return history


def plan_service_schedule(
    *,
    interval_minutes: int = 5,
    data_dir: Path | None = None,
    task_name: str = "PRKit-PR-Poller",
) -> dict[str, Any]:
    """Generate OS-native scheduling instructions for periodic outbound PR polling."""
    if not isinstance(interval_minutes, int) or interval_minutes < 1 or interval_minutes > 1440:
        raise ConfigError("interval_minutes must be between 1 and 1440")
    cmd_parts = ["prkit"]
    if data_dir is not None:
        cmd_parts.extend(["--data-dir", str(data_dir)])
    cmd_parts.extend(["service", "run-once"])
    command_line = subprocess.list2cmdline(cmd_parts)
    cron_cmd = shlex.join(cmd_parts).replace("%", r"\%")
    cron_expr = f"*/{interval_minutes} * * * *" if interval_minutes < 60 else f"0 */{max(1, interval_minutes // 60)} * * *"
    cron_line = f"{cron_expr} {cron_cmd}"
    arguments = subprocess.list2cmdline(cmd_parts[1:]).replace("'", "''")
    escaped_name = task_name.replace("'", "''")
    ps_command = (
        "$exe = (Get-Command prkit -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source; "
        f"$action = New-ScheduledTaskAction -Execute $exe -Argument '{arguments}'; "
        f"$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        f"-RepetitionInterval (New-TimeSpan -Minutes {interval_minutes}) "
        "-RepetitionDuration (New-TimeSpan -Days 3650); "
        f"Register-ScheduledTask -TaskName '{escaped_name}' -Action $action -Trigger $trigger "
        f"-Description 'PRKit outbound PR review polling (every {interval_minutes} min)' -Force"
    )
    return {
        "schema": SCHEMA_VERSION,
        "platform": sys.platform,
        "interval_minutes": interval_minutes,
        "task_name": task_name,
        "command": command_line,
        "posix_cron": cron_line,
        "windows_powershell": ps_command,
    }
