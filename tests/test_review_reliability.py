import argparse
import json
import sqlite3
import time

import pytest

from prkit.agent_loop import AgenticSandboxSession, run_agentic_loop, SUMMARY_REQUEST
from prkit.audit import plan_audit_schedule
from prkit.cli import build_parser, _hoist_global_flags, run_cli
from prkit.config import parse_profiles
from prkit.errors import ConfigError, ProviderError
from prkit.providers import ProviderRouter, ReviewSession, build_request, parse_provider_payload, error_detail
from prkit.state import StateStore, SCHEMA_SQL


def profiles(adapter="mock", **kw):
    return parse_profiles({"effort": "high", "standard": [
        dict(name="route", model="model", adapter=adapter, api_key_ref="env:PRKIT_TEST", **kw)
    ]})


def test_final_lookup_and_synthesis():
    seen = []

    def handler(route, role, history):
        seen.append(history[-1]["content"])
        if "Tool budget exhausted" in seen[-1]:
            return {"findings": []}
        return {"lookups": [{"file": "foo"}]}

    response, count, *_ = run_agentic_loop(
        router=ProviderRouter(profiles(), mock_handler=handler), role="integration", session_id="lookup",
        messages=[{"role": "user", "content": "start"}], session=None,
        lookup=lambda _: "results", max_turns=2)
    assert response.parsed == {"findings": []} and count == 4
    assert "Remaining lookup rounds: 1" in seen[1]
    assert "Remaining lookup rounds: 0" in seen[2] and "Do NOT" in seen[2]


def test_pages_duplicate_invalidation_and_long_lines():
    session = AgenticSandboxSession(snapshot={"a.py": "hit\n" * 220 + "x" * 20000}, images={})
    call = session.execute_tool_call
    read = {"tool": "read_file", "path": "a.py"}
    assert call(read)["next_start_line"] == 201
    assert call(read)["deduplicated"]
    assert call({**read, "start_line": 221})["next_column"] == 16000
    assert len(call({**read, "start_line": 221, "column": 16000})["lines"][0]) == 4005
    search = {"tool": "search", "query": "hit"}
    assert call({**search, "offset": call(search)["next_offset"]})["hits"][0]["line"] == 101
    call({"tool": "write_file", "path": "a.py", "content": "new"})
    assert call(read)["lines"] == ["1: new"]
    call({"tool": "reset_workspace"})
    assert call(read)["next_start_line"] == 201


def test_paid_semantic_epoch_keeps_prefix_evidence_and_latest_pairs():
    session = AgenticSandboxSession(snapshot={"a.py": ("a" * 1000 + "\n") * 5}, images={})
    prefix = [{"role": "system", "content": "immutable"}, {"role": "user", "content": "index"}]
    histories = []

    def handler(route, role, history):
        assert history[:2] == prefix
        histories.append(history.copy())
        if history[-1]["content"] == SUMMARY_REQUEST:
            return dict(findings=[], investigated_facts=["fact"], files_inspected=["a.py"],
                        candidate_findings=[], open_questions=[])
        turn = len(histories)
        if turn == 6:
            return {"findings": []}
        return {"tool_calls": [{"tool": "read_file", "path": "a.py", "start_line": turn, "end_line": turn}],
                "candidate_findings": ["preserve me"]}

    _, attempts, prompt, *_ = run_agentic_loop(
        router=ProviderRouter(profiles(context_window=1000), mock_handler=handler),
        session_id="summary", role="core", session=session, messages=prefix.copy(), max_turns=6)
    assert attempts == 6 and prompt > 0
    assert "preserve me" in histories[-1][2]["content"]
    assert histories[-1][3:5] == histories[3][-2:]
    assert "1: aaa" in session.execute_tool_call({"tool": "recall", "turn": 1})["content"]


def test_cache_reporting_affinity_and_anthropic(monkeypatch):
    monkeypatch.setenv("PRKIT_TEST", "dummy")
    seen = []

    def post(url, payload, headers, timeout):
        seen.append(payload["provider"])
        return {"provider": "PrimeIntellect", "choices": [
            {"finish_reason": "stop", "message": {"content": '{"findings":[]}'}}],
            "usage": {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 64}}}

    router = ProviderRouter(profiles("openrouter"), http_post=post)
    msgs = [{"role": "system", "content": "guide"}, {"role": "user", "content": "index"}]
    session = ReviewSession()
    for current in [session, session, ReviewSession()]:
        result = router.invoke("core", "key", msgs, external_approved=True, session=current)
        assert result.cached_prompt_tokens == 64
    assert seen[1]["order"] == ["PrimeIntellect"] and "order" not in seen[2]
    cfg = profiles("anthropic")
    route = cfg.profiles["standard"][0]
    _, payload, _ = build_request(route, cfg, "key", msgs, "dummy")
    assert payload["system"][0]["cache_control"]["type"] == "ephemeral"
    response = parse_provider_payload(route, {
        "stop_reason": "end_turn", "content": [{"type": "text", "text": '{"findings":[]}'}],
        "usage": {"input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 70}}, 1)
    assert (response.prompt_tokens, response.cached_prompt_tokens, response.cache_creation_input_tokens) == (100, 70, 20)


def test_migration_and_endpoint_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setenv("PRKIT_TEST", "dummy")
    db = tmp_path / "prkit.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript(SCHEMA_SQL + "\nPRAGMA user_version=2;")
    state = StateStore(db)

    def missing(*args):
        raise ProviderError("Provider HTTP 404", code="http_404")

    cfg = profiles("openrouter", endpoint="missing", reported="Missing")
    with pytest.raises(ProviderError) as exc:
        ProviderRouter(cfg, state=state, http_post=missing).invoke(
            "core", "probe", [], external_approved=True, only_route="route", probe=True)
    assert exc.value.code == "endpoint_not_found"
    assert state.get_cooldown("route") > time.time() + 1700
    _, result = run_cli(["doctor", "--data-dir", str(tmp_path)])
    assert result["endpoint_warnings"][0]["reason"] == "endpoint_not_found"
    assert "private" not in error_detail(ProviderError("HTTP 400 private prompt"))
    with sqlite3.connect(db) as conn:
        for table in ("audit_agent_runs", "role_runs"):
            conn.execute(f"SELECT error_detail, cached_prompt_tokens FROM {table}")


def test_flags_all_commands_and_schedule(tmp_path):
    def visit(parser, path):
        flags = ["--json", "--repo-dir=here", "--data-dir", "there"]
        assert _hoist_global_flags(path + flags + ["--", "--json"]) == flags + path + ["--", "--json"]
        assert "--repo-dir" in parser.format_help()
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    visit(child, path + [name])

    parser = build_parser()
    visit(parser, [])
    assert parser.parse_args(_hoist_global_flags(["audit", "report", "--json"])).as_json
    schedule = plan_audit_schedule(repo_dir=tmp_path / "K's project", schedule_utc="23:09")
    ps = schedule["windows_powershell"]
    assert ps.index("--repo-dir") < ps.index("audit run")
    assert "K''s project" in ps and "T23:09:00Z'" in ps and "$trigger.StartBoundary" in ps
    with pytest.raises(ConfigError):
        plan_audit_schedule(repo_dir=tmp_path, schedule_utc="24:00")

@pytest.mark.parametrize("runtime", [None, "docker"])
def test_no_host_test_execution_without_container_or_image(monkeypatch, runtime):
    from prkit.sandbox import validate_patch_in_sandbox

    for module in ("prkit.agent_loop", "prkit.sandbox"):
        monkeypatch.setattr(module + ".find_docker_binary", lambda: runtime)
    monkeypatch.setattr("subprocess.run", lambda *args, **kw: pytest.fail("unexpected command"))
    files = {"test_x.py": "pass"}
    images = {} if runtime else {"python": "python@sha256:" + "0" * 64}
    session = AgenticSandboxSession(snapshot=files, images=images)
    for action in ({"test_path": "test_x.py"}, {"command": ["python", "-V"]}):
        result = session.execute_tool_call({"tool": "run_test", **action})
        assert not result["ok"] and result["isolation_tier"] == "none"
    assert session.execute_tool_call({"tool": "read_file", "path": "test_x.py"})["ok"]
    assert validate_patch_in_sandbox({}, files, images, enabled=True)["status"] == "unverified"


def test_audit_cache_and_errors_reach_reports(tmp_path, monkeypatch):
    from prkit.audit import AuditEngine

    monkeypatch.setattr("prkit.audit.read_git_snapshot", lambda *a, **kw: ("a" * 40, {"a.py": "pass"}, []))
    monkeypatch.setenv("PRKIT_TEST", "dummy")
    cfg = profiles("openrouter")
    state = StateStore(tmp_path / "prkit.sqlite")

    def post(url, payload, headers, timeout):
        return {"provider": "A", "choices": [{"finish_reason": "stop",
                "message": {"content": json.dumps({"findings": []})}}],
                "usage": {"prompt_tokens": 120, "cached_tokens": 60}}

    router = ProviderRouter(cfg, http_post=post)
    engine = AuditEngine(data_dir=tmp_path, profiles=cfg, state=state, router=router)
    view = engine.run_audit(tmp_path, explicit_agents=["core"], external_approved=True)
    assert view["agents"]["core"]["cache_hit_percent"] == 50
    assert view["usage"]["cached_prompt_tokens"] == 60
    assert "50.00%" in engine.render_report(view["audit_id"])

    def fail(*args):
        raise ConfigError("Provider rejected request parameters (HTTP 400): token counts 1711199, 1048576 private")

    router.http_post = fail
    with pytest.raises(ConfigError):
        engine.run_audit(tmp_path, explicit_agents=["core"], external_approved=True)
    detail = engine.get_audit_view(engine.resolve_audit_id())["agents"]["core"]["error_detail"]
    assert "HTTP 400" in detail and "1711199" in detail and "private" not in detail
