"""Multi-turn agentic coding & testing loop running against an ephemeral sandbox overlay.

Security & least-privilege properties:
- The real repository on disk is NEVER modified; all `write_file` / `apply_edit` tool calls
  mutate only an ephemeral in-memory copy of the pinned snapshot.
- `run_test` executes inside a disposable `--network=none` container (Docker/Podman) when
  available, or an ephemeral temp workspace with stripped environment variables when OS-level
  sandbox fallback is enabled — never against the user's real working tree or host secrets.
- Agents can write new tests and run any test file, test profile, or test command inside the
  isolated sandbox, inspect real redacted stdout/stderr, iterate on fixes, and emit verified
  findings with exact patches.
"""
from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from prkit.config import AgentConfig, ProfilesConfig, TestProfileConfig
from prkit.patches import is_safe_finding_path
from prkit.providers import ProviderResponse, ProviderRouter
from prkit.redact import clean_line, is_private_path, redact_text
from prkit.roles import _match_glob
from prkit.sandbox import (
    find_docker_binary,
    run_command_in_container,
    run_command_in_temp_workspace,
    run_test_profile,
)

AGENTIC_TOOL_CONTRACT = (
    "You have an isolated coding & testing sandbox (the real repository is read-only). "
    "On any turn, you may call one or more tools by returning strict JSON:\n"
    '{"tool_calls": [\n'
    '  {"tool": "read_file", "path": "relative/path.py", "start_line": 1, "end_line": 200},\n'
    '  {"tool": "list_dir", "path": "src"},\n'
    '  {"tool": "glob", "pattern": "**/*.py"},\n'
    '  {"tool": "search", "query": "symbol_or_text"},\n'
    '  {"tool": "write_file", "path": "tests/test_new.py", "content": "..."},\n'
    '  {"tool": "apply_edit", "path": "src/app.py", "old": "exact", "new": "replacement"},\n'
    '  {"tool": "run_test", "test_path": "tests/test_new.py"},\n'
    '  {"tool": "run_test", "profile": "unit"},\n'
    '  {"tool": "run_test", "command": ["pytest", "tests/test_new.py"]},\n'
    '  {"tool": "reset_workspace"}\n'
    "]}\n"
    "Use write_file/apply_edit/run_test to write regression tests, verify fixes fail before and pass after, "
    "and inspect real test output before submitting. "
    "When finished, return strict JSON with your final findings (and no tool_calls)."
)


class AgenticSandboxSession:
    """Executes typed read/write/test tool calls against an ephemeral sandbox copy."""

    def __init__(
        self,
        *,
        snapshot: dict[str, str],
        images: dict[str, str],
        test_profiles: dict[str, TestProfileConfig] | None = None,
        sandbox_enabled: bool = True,
        allow_os_fallback: bool = True,
        docker_bin: str | None = None,
    ) -> None:
        self.base_snapshot = dict(snapshot)
        self.workspace: dict[str, str] = dict(snapshot)
        self.images = images
        self.test_profiles = test_profiles or {}
        self.sandbox_enabled = sandbox_enabled
        self.allow_os_fallback = allow_os_fallback
        self.docker_bin = docker_bin
        self.test_history: list[dict[str, Any]] = []

    def execute_tool_call(self, call: dict[str, Any]) -> dict[str, Any]:
        tool = str(call.get("tool", "")).strip()
        if tool == "read_file":
            return self._tool_read_file(call)
        if tool == "list_dir":
            return self._tool_list_dir(call)
        if tool == "glob":
            return self._tool_glob(call)
        if tool == "search":
            return self._tool_search(call)
        if tool == "write_file":
            return self._tool_write_file(call)
        if tool == "apply_edit":
            return self._tool_apply_edit(call)
        if tool == "run_test":
            return self._tool_run_test(call)
        if tool == "reset_workspace":
            self.workspace = dict(self.base_snapshot)
            return {"ok": True, "tool": "reset_workspace"}
        return {"ok": False, "tool": tool, "error": f"Unknown tool: {tool!r}"}

    def _tool_read_file(self, call: dict[str, Any]) -> dict[str, Any]:
        path = str(call.get("path", "")).replace("\\", "/")
        if path not in self.workspace:
            return {"ok": False, "tool": "read_file", "path": path, "error": "File not found"}
        lines = self.workspace[path].splitlines()
        start = max(1, int(call.get("start_line", 1) or 1))
        end_raw = call.get("end_line")
        end = len(lines) if end_raw is None else min(len(lines), int(end_raw))
        numbered = [f"{i}: {clean_line(lines[i - 1])}" for i in range(start, end + 1)]
        return {
            "ok": True,
            "tool": "read_file",
            "path": path,
            "total_lines": len(lines),
            "start_line": start,
            "end_line": end,
            "lines": numbered,
        }

    def _tool_list_dir(self, call: dict[str, Any]) -> dict[str, Any]:
        prefix = str(call.get("path", "")).replace("\\", "/").strip("/")
        entries: set[str] = set()
        for p in self.workspace:
            if not prefix:
                entries.add(p.split("/", 1)[0])
            elif p.startswith(prefix + "/"):
                entries.add(p[len(prefix) + 1 :].split("/", 1)[0])
        return {"ok": True, "tool": "list_dir", "path": prefix or ".", "entries": sorted(entries)}

    def _tool_glob(self, call: dict[str, Any]) -> dict[str, Any]:
        pattern = str(call.get("pattern", "")).strip()
        if not pattern:
            return {"ok": False, "tool": "glob", "error": "Missing pattern"}
        matched = [p for p in sorted(self.workspace) if _match_glob(p, pattern)]
        return {"ok": True, "tool": "glob", "pattern": pattern, "matches": matched}

    def _tool_search(self, call: dict[str, Any]) -> dict[str, Any]:
        query = str(call.get("query", ""))
        if not query:
            return {"ok": False, "tool": "search", "error": "Missing query"}
        low = query.lower()
        hits: list[dict[str, Any]] = []
        for fname in sorted(self.workspace):
            for idx, line in enumerate(self.workspace[fname].splitlines(), 1):
                if low in line.lower():
                    hits.append({"path": fname, "line": idx, "text": clean_line(line)})
        return {"ok": True, "tool": "search", "query": query, "count": len(hits), "hits": hits}

    def _tool_write_file(self, call: dict[str, Any]) -> dict[str, Any]:
        path = str(call.get("path", "")).replace("\\", "/")
        content = call.get("content")
        if not is_safe_finding_path(path) or is_private_path(path):
            return {"ok": False, "tool": "write_file", "path": path, "error": "Disallowed path"}
        if not isinstance(content, str) or "\0" in content:
            return {"ok": False, "tool": "write_file", "path": path, "error": "Invalid content"}
        self.workspace[path] = content.replace("\r\n", "\n")
        return {"ok": True, "tool": "write_file", "path": path, "bytes": len(self.workspace[path].encode("utf-8"))}

    def _tool_apply_edit(self, call: dict[str, Any]) -> dict[str, Any]:
        path = str(call.get("path", "")).replace("\\", "/")
        old = call.get("old")
        new = call.get("new")
        if not is_safe_finding_path(path) or is_private_path(path):
            return {"ok": False, "tool": "apply_edit", "path": path, "error": "Disallowed path"}
        if not isinstance(old, str) or not isinstance(new, str):
            return {"ok": False, "tool": "apply_edit", "path": path, "error": "'old' and 'new' must be strings"}
        current = self.workspace.get(path, "").replace("\r\n", "\n")
        old_n = old.replace("\r\n", "\n")
        new_n = new.replace("\r\n", "\n")
        if not old_n:
            self.workspace[path] = new_n
            return {"ok": True, "tool": "apply_edit", "path": path, "created": path not in self.base_snapshot}
        if current.count(old_n) != 1:
            return {
                "ok": False,
                "tool": "apply_edit",
                "path": path,
                "error": f"Expected exactly 1 match for 'old', found {current.count(old_n)}",
            }
        self.workspace[path] = current.replace(old_n, new_n, 1)
        return {"ok": True, "tool": "apply_edit", "path": path}

    def _tool_run_test(self, call: dict[str, Any]) -> dict[str, Any]:
        if not self.sandbox_enabled:
            return {"ok": False, "tool": "run_test", "error": "Sandbox execution is disabled", "isolation_tier": "none"}

        profile_id = str(call.get("profile", "")).strip()
        if profile_id:
            tp = self.test_profiles.get(profile_id)
            if tp is None:
                return {
                    "ok": False,
                    "tool": "run_test",
                    "error": f"Unknown test profile {profile_id!r}; available: {sorted(self.test_profiles)}",
                }
            res = run_test_profile(
                self.workspace,
                tp,
                container_bin=self.docker_bin,
                allow_os_fallback=self.allow_os_fallback,
            )
            self.test_history.append(res)
            return {"ok": res.get("exit_code") == 0, "tool": "run_test", **res}

        # Direct test_path or arbitrary test command inside the isolated sandbox
        cmd_raw = call.get("command")
        test_path = str(call.get("test_path", "")).replace("\\", "/").strip()
        cmd: list[str] = []
        runtime_hint = ""
        if isinstance(cmd_raw, list) and cmd_raw and all(isinstance(x, str) for x in cmd_raw):
            cmd = list(cmd_raw)
            first = Path(cmd[0]).name.lower()
            if "python" in first or "pytest" in first:
                runtime_hint = "python"
            elif first in ("node", "npm", "npx", "pnpm", "vitest", "jest"):
                runtime_hint = "node"
        elif isinstance(cmd_raw, str) and cmd_raw.strip():
            cmd = shlex.split(cmd_raw)
        elif test_path:
            if not is_safe_finding_path(test_path) or test_path not in self.workspace:
                return {"ok": False, "tool": "run_test", "error": f"Test file not found in sandbox: {test_path!r}"}
            if test_path.endswith(".py"):
                runtime_hint = "python"
                cmd = [
                    "python", "-B", "-m", "unittest", "discover",
                    "-s", Path(test_path).parent.as_posix(),
                    "-p", Path(test_path).name,
                ]
            elif test_path.endswith((".js", ".mjs", ".cjs")):
                runtime_hint = "node"
                cmd = ["node", "--test", "./" + test_path]
            else:
                return {"ok": False, "tool": "run_test", "error": f"Pass explicit 'command' for {test_path!r}"}
        else:
            return {"ok": False, "tool": "run_test", "error": "Provide 'profile', 'test_path', or 'command'"}

        runtime_bin = self.docker_bin or find_docker_binary()
        image = self.images.get(runtime_hint, "") if runtime_hint else ""
        if runtime_bin and image:
            res = run_command_in_container(runtime_bin, self.workspace, cmd, image)
        elif self.allow_os_fallback:
            res = run_command_in_temp_workspace(self.workspace, cmd)
        else:
            return {
                "ok": False,
                "tool": "run_test",
                "error": "No container image configured and OS sandbox fallback is disabled",
                "isolation_tier": "none",
            }
        self.test_history.append(res)
        return {"ok": res.get("exit_code") == 0, "tool": "run_test", **res}


def run_agentic_loop(
    *,
    router: ProviderRouter,
    role: str,
    session_id: str,
    messages: list[dict[str, str]],
    session: AgenticSandboxSession,
    max_turns: int = 8,
    external_approved: bool = False,
    profile_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[ProviderResponse | None, int, int, int, float | None, list[dict[str, Any]]]:
    """Execute a multi-turn tool-calling loop until the model emits final findings or max_turns is hit.

    Returns (final_resp, attempts, total_prompt_tokens, total_completion_tokens, total_cost_usd, test_history).
    """
    attempts = 0
    total_pt = 0
    total_ct = 0
    total_cost: float | None = None
    final_resp: ProviderResponse | None = None

    for step in range(max_turns + 1):
        attempts += 1
        resp = router.invoke(
            role,
            f"{session_id}-t{step}",
            messages,
            external_approved=external_approved,
            profile_override=profile_override,
            effort_override=effort_override,
        )
        total_pt += resp.prompt_tokens
        total_ct += resp.completion_tokens
        if resp.cost_usd is not None:
            total_cost = (total_cost or 0.0) + resp.cost_usd

        parsed = resp.parsed
        tool_calls = parsed.get("tool_calls") or parsed.get("actions")
        if step < max_turns and isinstance(tool_calls, list) and tool_calls:
            results = [
                session.execute_tool_call(tc) if isinstance(tc, dict) else {"ok": False, "error": "Invalid tool call"}
                for tc in tool_calls
            ]
            remaining = max_turns - step - 1
            if remaining > 0:
                tail = f"\nRemaining tool-call turns: {remaining}. Continue calling tools or return final JSON findings now."
            else:
                tail = (
                    '\nThis is your FINAL turn (0 tool-call turns remaining). '
                    'Do NOT emit tool_calls or lookups. Return ONLY the final JSON object '
                    '{"diagnosis": "...", "findings": [...]} based on evidence gathered so far (use [] if none).'
                )
            messages.append({"role": "assistant", "content": json.dumps(parsed, ensure_ascii=False)})
            messages.append({
                "role": "user",
                "content": (
                    "Sandbox tool results:\n"
                    + redact_text(json.dumps(results, ensure_ascii=False))
                    + tail
                ),
            })
            continue
        if step < max_turns and isinstance(parsed.get("lookups"), list):
            # Also support legacy lookups seamlessly inside agentic mode
            results = []
            for q in parsed["lookups"]:
                if not isinstance(q, dict):
                    continue
                if "file" in q:
                    results.append(session.execute_tool_call({"tool": "read_file", "path": q["file"], "start_line": q.get("line", 1)}))
                elif "search" in q:
                    results.append(session.execute_tool_call({"tool": "search", "query": q["search"]}))
                elif "glob" in q:
                    results.append(session.execute_tool_call({"tool": "glob", "pattern": q["glob"]}))
                elif "list_dir" in q:
                    results.append(session.execute_tool_call({"tool": "list_dir", "path": q["list_dir"]}))
            remaining = max_turns - step - 1
            if remaining > 0:
                tail = f"\nRemaining tool-call turns: {remaining}. Continue calling tools or return final JSON findings now."
            else:
                tail = (
                    '\nThis is your FINAL turn (0 tool-call turns remaining). '
                    'Do NOT emit tool_calls or lookups. Return ONLY the final JSON object '
                    '{"diagnosis": "...", "findings": [...]} based on evidence gathered so far (use [] if none).'
                )
            messages.append({"role": "assistant", "content": json.dumps(parsed, ensure_ascii=False)})
            messages.append({
                "role": "user",
                "content": "Read-only lookup results:\n" + redact_text(json.dumps(results, ensure_ascii=False)) + tail,
            })
            continue

        final_resp = resp
        break

    if final_resp is not None and not isinstance(final_resp.parsed.get("findings"), list):
        messages.append({"role": "assistant", "content": json.dumps(final_resp.parsed, ensure_ascii=False)})
        messages.append({
            "role": "user",
            "content": (
                'Tool budget exhausted. No more tool_calls or lookups are permitted. '
                'Return ONLY the final JSON object {"diagnosis": "...", "findings": [...]} '
                'now based on the evidence already gathered.'
            ),
        })
        attempts += 1
        synth_resp = router.invoke(
            role,
            f"{session_id}-final",
            messages,
            external_approved=external_approved,
            profile_override=profile_override,
            effort_override=effort_override,
        )
        total_pt += synth_resp.prompt_tokens
        total_ct += synth_resp.completion_tokens
        if synth_resp.cost_usd is not None:
            total_cost = (total_cost or 0.0) + synth_resp.cost_usd
        final_resp = synth_resp

    return final_resp, attempts, total_pt, total_ct, total_cost, session.test_history
