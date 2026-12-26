"""Model and deployment specific context discovery."""
import pytest

from prkit.config import RouteConfig, SUPPORTED_ADAPTERS, parse_profiles
from prkit.context_window import WindowResolver
from prkit.providers import DEFAULT_URLS, ProviderRouter


CASES = [
    ("anthropic", "", "/v1/models/demo", {"max_input_tokens": 456}),
    ("gemini", "", "/v1beta/models/demo", {"inputTokenLimit": 456}),
    ("openai", "", "/v1/models/demo", {"context_window": 456}),
    ("opencode_go", "", "/inference/go/v1/models", {"data": [{"id": "demo", "limit": {"context": 456}}]}),
    ("openrouter", "", "/v1/models/demo/endpoints", {"data": {"endpoints": [
        {"provider_name": "Other", "context_length": 128}, {"provider_name": "A", "context_length": 456}]}}),
    ("openai_compatible", "https://example.invalid/v1/chat/completions", "/v1/models",
     {"data": [{"id": "other", "max_model_len": 2048}, {"id": "demo", "max_model_len": 456}]}),
    ("local", "", "/api/ps", {"models": [{"name": "demo:latest", "context_length": 456}]}),
    ("local", "http://localhost:1234/v1/chat/completions", "/api/v1/models",
     {"models": [{"key": "demo", "max_context_length": 1234,
                  "loaded_instances": [{"config": {"context_length": 456}}]}]}),
    ("local", "http://localhost:8080/v1/chat/completions", "/props",
     {"default_generation_settings": {"n_ctx": 456}}),
]


@pytest.mark.parametrize("adapter,url,suffix,payload", CASES)
def test_context_sources(adapter, url, suffix, payload):
    route = RouteConfig("test", adapter, "demo")
    calls = []

    def get(target, headers, timeout):
        calls.append(target)
        return payload if target.endswith(suffix) else {}

    resolver = WindowResolver(get)
    url = url or DEFAULT_URLS[adapter].format(model="demo")
    args = (route, url, {}, {}, "A", 30)
    assert resolver.resolve(*args) == (456, "metadata")
    count = len(calls)
    assert resolver.resolve(*args) == (456, "metadata")
    assert len(calls) == count
    assert resolver.resolve(route, url, {}, {"context_window": 2048}, "A", 30) == (2048, "response")


@pytest.mark.parametrize("adapter", sorted(SUPPORTED_ADAPTERS))
def test_missing_context_falls_back_without_using_output_budget(adapter):
    def unavailable(*args):
        raise TimeoutError()

    route = RouteConfig("test", adapter, "demo")
    url = DEFAULT_URLS.get(adapter, "https://example.invalid/v1/chat/completions").format(model="demo")
    assert WindowResolver(unavailable).resolve(route, url, {}, {"max_tokens": 64000}, "A", 10) == (
        1_000_000, "fallback")


def test_serving_endpoint_sets_compaction_and_fallback_is_isolated(monkeypatch):
    monkeypatch.setenv("PRKIT_TEST", "dummy")
    model = "deepseek/deepseek-v4.1-flash-1214"
    cfg = parse_profiles({"effort": "high", "standard": [
        dict(name="or", model=model, adapter="openrouter", api_key_ref="env:PRKIT_TEST")]})
    providers = iter(["PrimeIntellect", "Other", "PrimeIntellect"])

    def post(*args):
        return {"provider": next(providers), "choices": [
            {"finish_reason": "stop", "message": {"content": '{"findings":[]}'}}]}

    def get(url, headers, timeout):
        assert url == f"https://openrouter.ai/api/v1/models/{model}/endpoints"
        return {"data": {"endpoints": [{"provider_name": "PrimeIntellect", "context_length": 1048576},
                                       {"provider_name": "Other", "context_length": 524288}]}}

    router = ProviderRouter(cfg, http_post=post, http_get=get)
    for expected in [1048576, 524288, 1048576]:
        result = router.invoke("core", "s", [], external_approved=True)
        assert result.context_window == expected
        assert result.context_source == "metadata"
        assert result.compact_after == int(expected * 0.55)


def test_override_and_pinned_variant():
    url = DEFAULT_URLS["openrouter"]
    resolver = WindowResolver(lambda *args: {"data": {"endpoints": [
        {"tag": "p/first", "provider_name": "P", "context_length": 1234},
        {"tag": "p/second", "provider_name": "P", "context_length": 5678}]}})
    route = RouteConfig("test", "openrouter", "demo", endpoint="p/second")
    assert resolver.resolve(route, url, {}, {}, "P", 10) == (5678, "metadata")
    manual = RouteConfig("test", "openrouter", "demo", context_window=999)
    assert resolver.resolve(manual, url, {}, {"context_window": 1234}, "P", 10) == (999, "configured")
