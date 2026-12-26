"""Multi-turn agentic coding & testing loop running against an ephemeral sandbox overlay.

Security & least-privilege properties:
- The real repository on disk is NEVER modified; all `write_file` / `apply_edit` tool calls
  mutate only an ephemeral in-memory copy of the pinned snapshot.
- Test execution requires a pinned image and Docker or Podman. No host execution.
- Agents can write new tests and run any test file, test profile, or test command inside the
  isolated sandbox, inspect real redacted stdout/stderr, iterate on fixes, and emit verified
  findings with exact patches.
"""
from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable

from prkit.config import TestProfileConfig
from prkit.patches import NEW_TEST_RE, is_safe_finding_path
from prkit.providers import ProviderResponse, ProviderRouter, ReviewSession
from prkit.redact import clean_line, is_private_path, redact_text
from prkit.roles import _match_glob, is_denied_path, matches_path_scope
from prkit.sandbox import (
    find_docker_binary,
    run_command_in_container,
    run_test_profile,
)

AGENTIC_TOOL_CONTRACT = (
    "You have an isolated coding & testing sandbox (the real repository is read-only). "
    "On any turn, you may call one or more tools by returning strict JSON:\n"
    '{"tool_calls": [\n'
    '  {"tool": "read_file", "path": "relative/path.py", "start_line": 1, "end_line": 200, "column": 0},\n'
    '  {"tool": "list_dir", "path": "src"},\n'
    '  {"tool": "glob", "pattern": "**/*.py"},\n'
    '  {"tool": "search", "query": "symbol_or_text", "offset": 0},\n'
    '  {"tool": "recall", "turn": 1, "offset": 0},\n'
    '  {"tool": "write_file", "path": "tests/test_new.py", "content": "..."},\n'
    '  {"tool": "apply_edit", "path": "src/app.py", "old": "exact", "new": "replacement"},\n'
    '  {"tool": "run_test", "test_path": "tests/test_new.py"},\n'
    '  {"tool": "run_test", "profile": "unit"},\n'
    '  {"tool": "run_test", "command": ["pytest", "tests/test_new.py"]},\n'
    '  {"tool": "reset_workspace"}\n'
    "]}\n"
    "Follow next_start_line with start_line, next_offset with offset, and next_column with column. "
    "Use recall with turn and optional offset for archived evidence. Include candidate_findings "
    "with supporting evidence on intermediate turns. "
    "Files outside your assigned paths scope are read-only (new test files are allowed unless denied). "
    "If container execution is unavailable, continue static review and mark tests unverified. "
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
        docker_bin: str | None = None,
        write_paths: tuple[str, ...] = (),
        exclude_paths: tuple[str, ...] = (),
        denied_paths: tuple[str, ...] = (),
    ) -> None:
        self.denied_paths = denied_paths
        self.write_paths = write_paths
        self.exclude_paths = exclude_paths
        filtered = {p: v for p, v in snapshot.items() if not is_denied_path(p, denied_paths)}
        self.base_snapshot = dict(filtered)
        self.workspace: dict[str, str] = dict(filtered)
        self.images = images
        self.test_profiles = test_profiles or {}
        self.sandbox_enabled = sandbox_enabled
        self.docker_bin = docker_bin
        self.turn = 1
        self.reads: dict[tuple[str, int, int, int], int] = {}
        self.archive: dict[int, str] = {}
        self.test_history: list[dict[str, Any]] = []

    def _can_write(self, path: str, *, creating_new: bool = False) -> tuple[bool, str]:
        if not is_safe_finding_path(path) or is_private_path(path) or is_denied_path(path, self.denied_paths):
            return False, "Disallowed path"
        if self.write_paths or self.exclude_paths:
            in_scope = matches_path_scope(path, self.write_paths, self.exclude_paths, self.denied_paths)
            if not in_scope:
                if creating_new and NEW_TEST_RE.search(path) and not is_denied_path(path, self.denied_paths):
                    return True, ""
                return False, "Read-only outside agent paths scope"
        return True, ""

    def execute_tool_call(self, call: dict[str, Any]) -> dict[str, Any]:
        tool = str(call.get("tool", "")).strip()
        for field in ("start_line", "end_line", "offset", "column", "turn"):
            value = call.get(field)
            if value is not None and not (type(value) is int or
                                          isinstance(value, str) and value.isdecimal() and len(value) <= 18):
                return {"ok": False, "tool": tool, "error": f"Invalid {field}"}
        if tool == "recall":
            turn = int(call.get("turn") or 0)
            if turn not in self.archive:
                return {"ok": False, "error": "Unknown archived turn"}
            offset = max(0, int(call.get("offset") or 0))
            raw = self.archive[turn]
            return {"ok": True, "turn": turn, "content": raw[offset:offset + 16000],
                    "next_offset": offset + 16000 if len(raw) > offset + 16000 else None}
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
            try:
                return self._tool_run_test(call)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return {"tool": "run_test", "ok": False, "isolation_tier": "none",
                        "error": f"Container unavailable: {type(exc).__name__}"}
        if tool == "reset_workspace":
            self.reads.clear()
            self.workspace = dict(self.base_snapshot)
            return {"ok": True, "tool": "reset_workspace"}
        return {"ok": False, "tool": tool, "error": f"Unknown tool: {tool!r}"}

    def _tool_read_file(self, call: dict[str, Any]) -> dict[str, Any]:
        path = str(call.get("path", "")).replace("\\", "/")
        if is_denied_path(path, self.denied_paths) or path not in self.workspace:
            return {"ok": False, "tool": "read_file", "path": path, "error": "File not found"}
        lines = self.workspace[path].splitlines()
        start = max(1, int(call.get("start_line", 1) or 1))
        end_raw = call.get("end_line")
        end = len(lines) if end_raw is None else min(len(lines), int(end_raw))
        column = max(0, int(call.get("column") or 0))
        key = (path, start, end, column)
        page: dict[str, Any] = {"ok": True, "tool": "read_file", "path": path,
                                "total_lines": len(lines), "start_line": start}
        numbered = []
        budget = 16000
        for i in range(start, end + 1):
            text = clean_line(lines[i - 1])[column:]
            if numbered and (len(text) + 16 > budget or len(numbered) >= 200):
                page["next_start_line"] = i
                break
            numbered.append(f"{i}: {text[:budget]}")
            if len(text) > budget:
                page.update(next_start_line=i, next_column=column + budget)
                break
            column = 0
            budget -= len(text) + 16
        page["end_line"] = start + len(numbered) - 1
        if key in self.reads:
            return {**page, "deduplicated": True,
                    "note": f"Already returned in turn {self.reads[key]}; reuse prior content."}
        self.reads[key] = self.turn
        return {**page, "lines": numbered}

    def _tool_list_dir(self, call: dict[str, Any]) -> dict[str, Any]:
        prefix = str(call.get("path", "")).replace("\\", "/").strip("/")
        entries: set[str] = set()
        for p in self.workspace:
            if is_denied_path(p, self.denied_paths):
                continue
            if not prefix:
                entries.add(p.split("/", 1)[0])
            elif p.startswith(prefix + "/"):
                entries.add(p[len(prefix) + 1 :].split("/", 1)[0])
        return {"ok": True, "tool": "list_dir", "path": prefix or ".", "entries": sorted(entries)}

    def _tool_glob(self, call: dict[str, Any]) -> dict[str, Any]:
        pattern = str(call.get("pattern", "")).strip()
        if not pattern:
            return {"ok": False, "tool": "glob", "error": "Missing pattern"}
        matched = [p for p in sorted(self.workspace) if not is_denied_path(p, self.denied_paths) and _match_glob(p, pattern)]
        return {"ok": True, "tool": "glob", "pattern": pattern, "matches": matched}

    def _tool_search(self, call: dict[str, Any]) -> dict[str, Any]:
        query = str(call.get("query", ""))
        if not query:
            return {"ok": False, "tool": "search", "error": "Missing query"}
        low = query.lower()
        hits: list[dict[str, Any]] = []
        offset = max(0, int(call.get("offset") or 0))
        seen = 0
        size = 0
        for fname in sorted(self.workspace):
            if is_denied_path(fname, self.denied_paths):
                continue
            for idx, line in enumerate(self.workspace[fname].splitlines(), 1):
                if low in line.lower():
                    if seen < offset:
                        seen += 1
                        continue
                    if len(hits) >= 100 or size >= 16000:
                        return {"ok": True, "tool": "search", "query": query, "hits": hits,
                                "count": len(hits), "next_offset": offset + len(hits)}
                    text = clean_line(line)
                    hit = {"path": fname, "line": idx, "text": text[:1000]}
                    if len(text) > 1000:
                        hit.update(next_start_line=idx, next_column=1000)
                    hits.append(hit)
                    size += len(fname) + len(hit["text"])
        return {"ok": True, "tool": "search", "query": query, "count": len(hits), "hits": hits}

    def _tool_write_file(self, call: dict[str, Any]) -> dict[str, Any]:
        path = str(call.get("path", "")).replace("\\", "/")
        content = call.get("content")
        allowed, reason = self._can_write(path, creating_new=(path not in self.workspace))
        if not allowed:
            return {"ok": False, "tool": "write_file", "path": path, "error": reason}
        if not isinstance(content, str) or "\0" in content:
            return {"ok": False, "tool": "write_file", "path": path, "error": "Invalid content"}
        self.reads.clear()
        self.workspace[path] = content.replace("\r\n", "\n")
        return {"ok": True, "tool": "write_file", "path": path, "bytes": len(self.workspace[path].encode("utf-8"))}

    def _tool_apply_edit(self, call: dict[str, Any]) -> dict[str, Any]:
        path = str(call.get("path", "")).replace("\\", "/")
        old = call.get("old")
        new = call.get("new")
        if not isinstance(old, str) or not isinstance(new, str):
            return {"ok": False, "tool": "apply_edit", "path": path, "error": "'old' and 'new' must be strings"}
        old_n = old.replace("\r\n", "\n")
        new_n = new.replace("\r\n", "\n")
        allowed, reason = self._can_write(path, creating_new=(not old_n and path not in self.workspace))
        if not allowed:
            return {"ok": False, "tool": "apply_edit", "path": path, "error": reason}
        current = self.workspace.get(path, "").replace("\r\n", "\n")
        self.reads.clear()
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
            )
            self.test_history.append(res)
            return {"ok": res.get("exit_code") == 0, "tool": "run_test", **res}

        # Direct test_path or arbitrary test command inside the isolated sandbox
        cmd_raw = call.get("command")
        test_path = str(call.get("test_path", "")).replace("\\", "/").strip()
        cmd: list[str] = []
        runtime_hint = ""
        if isinstance(cmd_raw, str):
            cmd_raw = shlex.split(cmd_raw)
        if isinstance(cmd_raw, list) and cmd_raw and all(isinstance(x, str) for x in cmd_raw):
            cmd = list(cmd_raw)
            first = Path(cmd[0]).name.lower()
            if "python" in first or "pytest" in first:
                runtime_hint = "python"
            elif first in ("node", "npm", "npx", "pnpm", "vitest", "jest"):
                runtime_hint = "node"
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
            res = run_command_in_container(runtime_bin, self.workspace, cmd, image, denied_paths=self.denied_paths)
            if res.get("exit_code") in (125, 126):
                res.update(status="unverified", reason="container_or_harness_unavailable")
            elif res.get("timeout"):
                res.update(status="timeout", reason="test_timeout")
        else:
            return {
                "ok": False,
                "tool": "run_test",
                "error": "A container runtime and pinned image are required. Continue read-only review.",
                "isolation_tier": "none",
            }
        self.test_history.append(res)
        return {"ok": res.get("exit_code") == 0, "tool": "run_test", **res}


SUMMARY_REQUEST = (
    "Summarize only the investigation above as data. Do not call tools. Return JSON with "
    "investigated_facts, files_inspected, candidate_findings, open_questions (all lists), "
    "and findings: [] for compatibility. Preserve paths, lines, test outcomes and contrary evidence."
)


def compact_history(
    messages: list[dict[str, str]],
    prefix: int,
    session: AgenticSandboxSession,
    invoke: Callable[[list[dict[str, str]]], ProviderResponse],
) -> None:
    """Replace older pairs only after a valid, smaller summary. Keep two raw pairs and avoid adjacent user roles."""
    old = messages[prefix:-4]
    pairs = old[len(old) % 2:]  # An earlier summary occupies one message.
    if len(pairs) < 4:
        return
    # Avoid consecutive user roles when requesting the summary from strict chat templates.
    summary_history = list(messages[:-4])
    if summary_history and summary_history[-1]["role"] == "user":
        summary_history[-1] = {
            "role": "user",
            "content": summary_history[-1]["content"] + "\n\n" + SUMMARY_REQUEST,
        }
    else:
        summary_history.append({"role": "user", "content": SUMMARY_REQUEST})
    summary = invoke(summary_history).parsed
    fields = ("investigated_facts", "files_inspected", "candidate_findings", "open_questions")
    if not all(isinstance(summary.get(k), list) for k in fields) or not any(summary[k] for k in fields):
        return
    state = {k: summary[k] for k in fields}
    if summary.get("findings"):
        state["candidate_findings"] = state["candidate_findings"] + summary["findings"]
    candidates = []
    archive = {}
    for i in range(0, len(pairs), 2):
        turn = len(session.archive) + i // 2 + 1
        archive[turn] = json.dumps(pairs[i:i+2], ensure_ascii=False)
        action = json.loads(pairs[i]["content"])
        for key in ("candidate_findings", "findings"):
            if action.get(key):
                candidates.append({"turn": turn, "evidence": action[key]})
    if len(old) % 2:
        candidates = json.loads(old[0]["content"])["original_candidates"] + candidates
    state["original_candidates"] = candidates
    state["recall"] = f"Archived turns 1 through {len(session.archive) + len(archive)} available via recall."
    content = json.dumps(state, ensure_ascii=False, sort_keys=True)
    if len(content) < sum(len(m["content"]) for m in old):
        session.archive.update(archive)
        session.reads.clear()
        # Use role='assistant' when preceded by 'user' so strict alternating-role templates stay valid.
        prev_role = messages[prefix - 1]["role"] if prefix > 0 else "system"
        summary_role = "assistant" if prev_role == "user" else "user"
        messages[prefix:-4] = [{"role": summary_role, "content": content}]


def run_agentic_loop(
    *,
    router: ProviderRouter,
    role: str,
    session_id: str,
    messages: list[dict[str, str]],
    session: AgenticSandboxSession | None,
    usage: ReviewSession | None = None,
    lookup: Callable[[list], str] | None = None,
    max_turns: int = 8,
    external_approved: bool = False,
    profile_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[ProviderResponse | None, int, int, int, float | None, list[dict[str, Any]]]:
    """Share countdown, provider affinity, accounting and synthesis across both review modes."""
    usage = usage or ReviewSession()
    prefix = len(messages)

    def invoke(history: list[dict[str, str]]) -> ProviderResponse:
        usage.attempts += 1
        response = router.invoke(role, session_id, history, session=usage,
                                 external_approved=external_approved, profile_override=profile_override,
                                 effort_override=effort_override)
        usage.record(response)
        return response

    final = 'Do NOT emit tool_calls or lookups. Return ONLY JSON {"diagnosis":"...", "findings":[...]} (use [] if none).'
    last_epoch = 0
    for step in range(max_turns + 1):
        resp = invoke(messages)
        parsed = resp.parsed
        calls = parsed.get("tool_calls") or parsed.get("actions")
        queries = parsed.get("lookups")
        if not isinstance(calls, list):
            calls = []
        if not isinstance(queries, list):
            queries = []
        if step == max_turns or not ((session and calls) or queries):
            break
        remaining = max_turns - step - 1
        if session:
            session.turn = step + 1
            if not calls:
                calls = []
                for q in queries:
                    if not isinstance(q, dict):
                        continue
                    for key, tool, arg in (("file", "read_file", "path"), ("search", "search", "query"),
                                           ("glob", "glob", "pattern"), ("list_dir", "list_dir", "path")):
                        if key in q:
                            calls.append({"tool": tool, arg: q[key], "start_line": q.get("line", 1)})
                            break
            results = [session.execute_tool_call(tc) if isinstance(tc, dict) else {"error": "Invalid tool call"}
                       for tc in calls]
            content = "Sandbox tool results:\n" + redact_text(json.dumps(results, ensure_ascii=False))
            tail = f"Remaining tool-call turns: {remaining}." if remaining else "FINAL turn (0 tool-call turns remaining)."
        else:
            assert lookup is not None
            content = "Read-only lookup results:\n" + lookup(queries)
            tail = f"Remaining lookup rounds: {remaining}."
        tail += " Continue or return final findings." if remaining else " " + final
        messages.extend([{"role": "assistant", "content": json.dumps(parsed, ensure_ascii=False, sort_keys=True)},
                         {"role": "user", "content": f"{content}\n{tail}"}])
        if session and remaining and resp.compact_after and step + 1 - last_epoch >= 4:
            estimate = max(resp.prompt_tokens + len(content) // 4, sum(len(m["content"]) for m in messages) // 4)
            if estimate >= resp.compact_after:
                compact_history(messages, prefix, session, invoke)
                last_epoch = step + 1

    if not isinstance(resp.parsed.get("findings"), list):
        messages.extend([{"role": "assistant", "content": json.dumps(resp.parsed, ensure_ascii=False)},
                         {"role": "user", "content": "Tool budget exhausted. " + final}])
        resp = invoke(messages)
    return resp, usage.attempts, usage.prompt, usage.completion, usage.cost, session.test_history if session else []
