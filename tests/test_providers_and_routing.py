"""Model adapter serialization, fallback, cooldown, precision, and provider swap tests."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from prkit.config import parse_profiles
from prkit.errors import PolicyError, ProviderAuthError, ProviderError, ProviderRateLimitError
from prkit.providers import ProviderRouter, build_request, parse_provider_payload
from prkit.state import StateStore


def _sample_profiles(*, strict_precision: bool = False) -> dict:
    return {
        "effort": "high",
        "workers": 2,
        "timeout": 60,
        "cooldown": 300,
        "max_tokens": 4096,
        "strict_precision": strict_precision,
        "roles": {"security": "standard", "integration": "standard", "recovery": "standard"},
        "standard": [
            {"name": "route-a", "adapter": "openai", "model": "gpt-5.4", "api_key_ref": "env:TEST_KEY_A"},
            {
                "name": "route-b",
                "adapter": "openrouter",
                "model": "deepseek/deepseek-r1",
                "endpoint": "provider-one",
                "reported": "ProviderOne",
                "api_key_ref": "env:TEST_KEY_B",
            },
            {"name": "route-c", "adapter": "anthropic", "model": "claude-sonnet-4", "api_key_ref": "env:TEST_KEY_C"},
        ],
    }


def test_high_effort_translation_and_local_loopback_enforcement():
    cfg = parse_profiles(_sample_profiles(strict_precision=True))
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]

    # OpenAI
    url, payload, headers = build_request(cfg.profiles["standard"][0], cfg, "s1", msgs, "k1")
    assert payload["reasoning_effort"] == "high"
    assert headers["Authorization"] == "Bearer k1"

    # OpenRouter with explicit allowlist and strict precision
    url, payload, headers = build_request(cfg.profiles["standard"][1], cfg, "s1", msgs, "k2")
    assert payload["reasoning"]["effort"] == "high"
    assert payload["provider"]["only"] == ["provider-one"]
    assert payload["provider"]["allow_fallbacks"] is False
    assert "quantizations" in payload["provider"]

    # Anthropic
    url, payload, headers = build_request(cfg.profiles["standard"][2], cfg, "s1", msgs, "k3")
    assert payload["thinking"]["type"] == "enabled"
    assert headers["x-api-key"] == "k3"

    # OpenCode Go defaults service_tier="fast" for deepseek models
    go_cfg = parse_profiles(tomllib.loads("""
        effort = "high"
        workers = 1
        timeout = 30
        cooldown = 10
        max_tokens = 2048
        strict_precision = false
        [roles]
        security = "go_prof"
        [[go_prof]]
        name = "go"
        adapter = "opencode_go"
        model = "deepseek-v4.1-flash"
        thinking = true
    """))
    _, go_payload, _ = build_request(go_cfg.profiles["go_prof"][0], go_cfg, "s1", msgs, "k4")
    assert go_payload["service_tier"] == "fast"
    assert go_payload["thinking"] == {"type": "enabled"}

    # Local adapter rejects non-loopback endpoints
    local_cfg = parse_profiles(tomllib.loads("""
        effort = "high"
        workers = 1
        timeout = 30
        cooldown = 10
        max_tokens = 2048
        strict_precision = false
        [roles]
        security = "local_prof"
        [[local_prof]]
        name = "bad-local"
        adapter = "local"
        model = "llama3"
        base_url = "https://remote.example.com/v1/chat/completions"
    """))
    with pytest.raises(PolicyError, match="loopback"):
        build_request(local_cfg.profiles["local_prof"][0], local_cfg, "s1", msgs, "")


def test_external_processing_blocked_without_explicit_approval(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TEST_KEY_A", "dummy-key")
    cfg = parse_profiles(_sample_profiles())
    router = ProviderRouter(cfg, state=StateStore(tmp_path / "s.sqlite"))
    with pytest.raises(PolicyError, match="External model processing"):
        router.invoke("security", "s1", [{"role": "user", "content": "x"}], external_approved=False)


def test_fallback_cooldown_and_provider_family_swap(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TEST_KEY_A", "dummy-a")
    monkeypatch.setenv("TEST_KEY_B", "dummy-b")
    monkeypatch.setenv("TEST_KEY_C", "dummy-c")
    cfg = parse_profiles(_sample_profiles())
    state = StateStore(tmp_path / "s.sqlite")

    calls: list[str] = []

    def fake_post(url: str, payload: dict, headers: dict, timeout: int) -> dict:
        calls.append(payload["model"])
        if payload["model"] == "gpt-5.4":
            raise ProviderRateLimitError("429", retry_after=120)
        if payload["model"] == "deepseek/deepseek-r1":
            raise ProviderError("503 outage")
        return {
            "id": "msg_123",
            "model": "claude-sonnet-4",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": '{"diagnosis":"","findings":[]}'}],
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }

    router = ProviderRouter(cfg, state=state, http_post=fake_post)
    # First call hits A (429 -> cooldown), B (503), then succeeds on C (Anthropic!)
    resp1 = router.invoke("security", "s1", [{"role": "user", "content": "x"}], external_approved=True)
    assert resp1.adapter == "anthropic"
    assert resp1.model == "claude-sonnet-4"

    # Second call skips A (429 cooldown) and B (5xx circuit-breaker cooldown), goes straight to C
    resp2 = router.invoke("security", "s2", [{"role": "user", "content": "x"}], external_approved=True)
    assert resp2.adapter == "anthropic"
    assert calls == ["gpt-5.4", "deepseek/deepseek-r1", "claude-sonnet-4", "claude-sonnet-4"]


def test_auth_error_does_not_silently_fallback_and_unexpected_provider_rejected(monkeypatch):
    monkeypatch.setenv("TEST_KEY_A", "bad-key")
    cfg = parse_profiles(_sample_profiles())

    def auth_fail(url, payload, headers, timeout):
        raise ProviderAuthError("401 unauthorized")

    router = ProviderRouter(cfg, http_post=auth_fail)
    with pytest.raises(ProviderAuthError):
        router.invoke("security", "s1", [{"role": "user", "content": "x"}], external_approved=True)

    # Unexpected OpenRouter downstream provider is rejected
    or_route = cfg.profiles["standard"][1]
    with pytest.raises(ProviderError, match="Unexpected OpenRouter provider"):
        parse_provider_payload(
            or_route,
            {
                "model": "deepseek/deepseek-r1",
                "provider": "UnapprovedSubstitution",
                "choices": [{"finish_reason": "stop", "message": {"content": '{"findings":[]}'}}],
            },
            0.5,
        )


def test_prose_wrapped_json_extraction_and_no_cooldown_on_invalid_json(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TEST_KEY_B", "dummy-b")
    cfg = parse_profiles(_sample_profiles())
    or_route = cfg.profiles["standard"][1]

    body = (
        "I'll start by exploring the assigned scope and key files.\n\n"
        "```json\n"
        '{"tool_calls": [\n'
        '  {"tool": "list_dir", "path": "sample-app/gateway/core"}\n'
        "]}\n"
        "```"
    )
    resp = parse_provider_payload(
        or_route,
        {
            "model": "deepseek/deepseek-r1",
            "provider": "ProviderOne",
            "choices": [{"finish_reason": "stop", "message": {"content": body}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        },
        0.2,
    )
    assert resp.parsed["tool_calls"] == [{"tool": "list_dir", "path": "sample-app/gateway/core"}]

    # Unparseable model JSON must fail with detail and MUST NOT put the route into cooldown.
    state = StateStore(tmp_path / "fmt.sqlite")
    monkeypatch.setenv("TEST_KEY_A", "dummy-a")
    monkeypatch.setenv("TEST_KEY_C", "dummy-c")

    def bad_json_on_a(url, payload, headers, timeout):
        if payload["model"] == "gpt-5.4":
            return {
                "model": "gpt-5.4",
                "choices": [{"finish_reason": "stop", "message": {"content": "not json at all"}}],
            }
        raise ProviderError("HTTP 404 endpoint missing")

    router = ProviderRouter(cfg, state=state, http_post=bad_json_on_a)
    with pytest.raises(ProviderError) as exc_info:
        router.invoke("security", "s-fmt", [{"role": "user", "content": "x"}], external_approved=True)
    msg = str(exc_info.value)
    assert "invalid_json" in msg
    assert "HTTP 404 endpoint missing" in msg
    assert state.get_cooldown("route-a") == 0.0
    assert state.get_cooldown("route-b") > 0.0


def test_openrouter_json_mode_and_retry_on_empty_content(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TEST_KEY_B", "dummy-b")
    cfg = parse_profiles(_sample_profiles())
    or_route = cfg.profiles["standard"][1]
    _, payload, _ = build_request(or_route, cfg, "s-json", [{"role": "user", "content": "hi"}], "k2")
    assert payload["response_format"] == {"type": "json_object"}

    # content: None raises empty_response, retries the same route once, and succeeds without cooldown.
    state = StateStore(tmp_path / "empty.sqlite")
    attempts = {"count": 0}

    def empty_then_ok(url, req_payload, headers, timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return {
                "model": "deepseek/deepseek-r1",
                "provider": "ProviderOne",
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": None}}],
            }
        return {
            "model": "deepseek/deepseek-r1",
            "provider": "ProviderOne",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"findings": []}'}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    router = ProviderRouter(cfg, state=state, http_post=empty_then_ok)
    resp = router.invoke("security", "s-retry", [{"role": "user", "content": "x"}], external_approved=True, only_route="route-b")
    assert attempts["count"] == 2
    assert resp.parsed == {"findings": []}
    assert state.get_cooldown("route-b") == 0.0


