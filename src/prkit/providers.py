"""Model-independent provider adapters, routing, cooldowns, and usage accounting.

Supported adapters:
- openai       : OpenAI Chat Completions API (https://api.openai.com/v1/chat/completions)
- openrouter   : OpenRouter API with explicit provider allowlist and no hidden fallbacks
- anthropic    : Anthropic Messages API (https://api.anthropic.com/v1/messages)
- opencode_go  : OpenCode Go endpoint with thinking/reasoning_effort
- local        : User-configured local OpenAI-compatible endpoint (e.g. Ollama, vLLM)
- mock         : Deterministic offline adapter for demos, CI, and contract tests
"""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from prkit import __version__
from prkit.config import ProfilesConfig, RouteConfig
from prkit.context_window import FALLBACK_WINDOW, MetadataGet, WindowResolver, reported_window
from prkit.errors import (
    ConfigError,
    PolicyError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
)
from prkit.secrets import SecretStore
from prkit.state import StateStore

DEFAULT_URLS = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "anthropic": "https://api.anthropic.com/v1/messages",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
    "opencode_go": "https://opencode.ai/zen/go/v1/chat/completions",
    "local": "http://127.0.0.1:11434/v1/chat/completions",
}

STRICT_PRECISION_QUANTIZATIONS = ["int8", "fp8", "fp16", "bf16", "fp32"]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects on credentialed API calls."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


@dataclass
class ProviderResponse:
    route_label: str
    adapter: str
    provider: str
    model: str
    parsed: dict[str, Any]
    generation_id: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float | None = None
    duration_s: float = 0.0
    cached_prompt_tokens: int = 0
    cache_creation_input_tokens: int = 0
    context_window: int = FALLBACK_WINDOW
    context_source: str = "fallback"
    compact_after: int = 0
    raw_usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class ReviewSession:
    """Owned by one role, never shared across concurrent reviews."""
    route: str = ""
    downstream: str = ""
    cached: int = 0
    created: int = 0
    attempts: int = 0
    prompt: int = 0
    completion: int = 0
    cost: float | None = None

    def record(self, response: ProviderResponse) -> None:
        self.cached += response.cached_prompt_tokens
        self.created += response.cache_creation_input_tokens
        self.prompt += response.prompt_tokens
        self.completion += response.completion_tokens
        if response.cost_usd is not None:
            self.cost = (self.cost or 0) + response.cost_usd


def error_detail(exc: Exception) -> str:
    # Never persist arbitrary exception strings, request bodies or provider echoes.
    message = str(exc)
    safe = re.match(
        r"Provider (?:rejected request parameters|rejected credentials|rate limited) \(HTTP \d{3}\)"
        r"(?:: (?:token counts [\d, ]+|context limit|invalid response_format))?", message)
    if safe:
        return safe.group()[:240]
    codes = re.findall(r"HTTP(?: error)? [1-5]\d\d|endpoint_not_found|empty_response|rate_limit|provider_timeout|cooldown", message)
    if "invalid_json" in message:
        codes.append("invalid_json")
    if "Unexpected OpenRouter provider" in message:
        codes.append("unexpected OpenRouter provider")
    if "Unexpected model returned" in message:
        codes.append("unexpected model")
    return ", ".join(dict.fromkeys(codes))[:240] or getattr(exc, "code", type(exc).__name__)


def _strip_code_fence(text: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())


_ACTION_KEYS = ("findings", "lookups", "tool_calls", "actions")


class ProviderResponseFormatError(ProviderError):
    """Model returned malformed or schema-incomplete JSON (must not cool down healthy route)."""

    code = "invalid_json"
    no_cooldown = True

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_prompt_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
        cost_usd: float | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.cached_prompt_tokens = cached_prompt_tokens
        self.cache_creation_input_tokens = cache_creation_input_tokens
        self.cost_usd = cost_usd


class ProviderTruncationError(ProviderError):
    """Response stopped due to output token cap (must not cool down healthy route)."""

    code = "response_truncated"
    no_cooldown = True


def _extract_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating prose around fenced JSON or raw objects."""
    cleaned = _strip_code_fence(text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Prefer the last valid fenced JSON block when prose precedes/follows it.
    fenced_blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)```", text)
    fallback_dict: dict[str, Any] | None = None
    for block in reversed(fenced_blocks):
        try:
            parsed = json.loads(block.strip())
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            if any(isinstance(parsed.get(k), list) for k in _ACTION_KEYS):
                return parsed
            if fallback_dict is None:
                fallback_dict = parsed

    # Fall back to scanning `{` offsets with JSONDecoder.raw_decode.
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        start = text.find("{", idx)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            idx = start + 1
            continue
        if isinstance(obj, dict):
            if any(isinstance(obj.get(k), list) for k in _ACTION_KEYS):
                return obj
            if fallback_dict is None:
                fallback_dict = obj
        idx = max(start + 1, end)

    if fallback_dict is not None:
        return fallback_dict
    raise ProviderResponseFormatError("Model returned invalid JSON")


def _estimate_cost(route: RouteConfig, prompt_tokens: int, completion_tokens: int, raw_cost: Any) -> float | None:
    if isinstance(raw_cost, (int, float)) and raw_cost >= 0:
        return float(raw_cost)
    if route.input_cost_per_mtok is not None and route.output_cost_per_mtok is not None:
        return (
            (prompt_tokens / 1_000_000.0) * route.input_cost_per_mtok
            + (completion_tokens / 1_000_000.0) * route.output_cost_per_mtok
        )
    return None


def _http_get_metadata(url: str, headers: dict[str, str], timeout: int) -> dict[str, Any]:
    allowed = {"authorization", "x-api-key", "anthropic-version", "x-goog-api-key", "user-agent"}
    safe_headers = {k: v for k, v in headers.items() if k.lower() in allowed}
    safe_headers.setdefault("User-Agent", f"PRKit/{__version__}")
    request = urllib.request.Request(url, headers=safe_headers)
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        with opener.open(request, timeout=timeout) as response:
            return json.loads(response.read(8 * 1024 * 1024))
    except (http.client.HTTPException, urllib.error.URLError, RecursionError):
        return {}


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(url, json.dumps(payload).encode("utf-8"), headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(4096)
        except OSError:
            pass
        if exc.code in (401, 403):
            raise ProviderAuthError(f"Provider rejected credentials (HTTP {exc.code})") from exc
        if exc.code == 404:
            raise ProviderError("Provider HTTP 404", code="http_404") from exc
        if exc.code == 429 or b"UsageLimitError" in body or b"rate_limit" in body.lower():
            retry_hdr = exc.headers.get("Retry-After", "") if exc.headers else ""
            retry_after = float(retry_hdr) if retry_hdr.isdigit() else None
            raise ProviderRateLimitError(f"Provider rate limited (HTTP {exc.code})", retry_after=retry_after) from exc
        if exc.code in (400, 422):
            detail = ""
            try:
                err_obj = json.loads(body.decode("utf-8", "ignore"))
                if isinstance(err_obj, dict):
                    msg = (err_obj.get("error") or {}).get("message") if isinstance(err_obj.get("error"), dict) else err_obj.get("message")
                    if isinstance(msg, str) and msg.strip():
                        # Extract counts only from known token-limit diagnostics.
                        counts = re.findall(r"\b[\d,]+(?=\s+tokens?\b)", msg, re.I)
                        if counts:
                            detail = ": token counts " + ", ".join(counts[:3])[:100]
                        elif "context" in msg.lower():
                            detail = ": context limit"
                        elif "response_format" in msg:
                            detail = ": invalid response_format"
            except ValueError:
                pass
            raise ConfigError(f"Provider rejected request parameters (HTTP {exc.code}){detail}") from exc
        raise ProviderError(f"Provider HTTP error {exc.code}") from exc
    except TimeoutError as exc:
        raise ProviderError("Provider request timed out", code="provider_timeout") from exc
    except OSError as exc:
        raise ProviderError(f"Provider network error: {type(exc).__name__}") from exc


def build_request(
    route: RouteConfig,
    cfg: ProfilesConfig,
    session_id: str,
    messages: list[dict[str, str]],
    api_key: str,
    *,
    probe: bool = False,
    effort: str | None = None,
) -> tuple[str, dict[str, Any], dict[str, str]]:
    """Build (url, payload, headers) for the configured adapter, translating effort levels."""
    adapter = route.adapter
    effective_effort = (route.effort or effort or cfg.effort or "high").lower()
    max_tokens = 2048 if probe else cfg.max_tokens
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "User-Agent": f"PRKit/{__version__}",
    }

    if adapter == "anthropic":
        url = route.base_url or DEFAULT_URLS["anthropic"]
        system_parts = [m["content"] for m in messages if m["role"] == "system"]
        user_messages = [m for m in messages if m["role"] != "system"]
        payload: dict[str, Any] = {
            "model": route.model,
            "max_tokens": max_tokens,
            "messages": user_messages,
        }
        if system_parts:
            payload["system"] = [{"type": "text", "text": "\n\n".join(system_parts),
                                  "cache_control": {"type": "ephemeral"}}]
            if user_messages and user_messages[0]["role"] == "user":
                payload["messages"] = [{"role": "user", "content": [
                    {"type": "text", "text": user_messages[0]["content"], "cache_control": {"type": "ephemeral"}}
                ]}, *user_messages[1:]]
        budget_map = {
            "low": min(2048, max(1024, max_tokens // 4)),
            "medium": min(6144, max(1024, max_tokens // 3)),
            "high": min(max(1024, max_tokens // 2), 16384),
            "max": min(max(2048, (max_tokens * 3) // 4), 32768),
        }
        budget = budget_map.get(effective_effort, budget_map["high"])
        if budget < max_tokens:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
        return url, payload, headers

    if adapter == "gemini":
        url = (route.base_url or DEFAULT_URLS["gemini"]).format(model=route.model)
        system_parts = [m["content"] for m in messages if m["role"] == "system"]
        contents = [
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": [{"text": m["content"]}],
            }
            for m in messages
            if m["role"] != "system"
        ]
        gen_cfg: dict[str, Any] = {
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        }
        budget_map = {"low": 1024, "medium": 4096, "high": 12288, "max": 24576}
        if not probe and (route.thinking or effective_effort in budget_map):
            gen_cfg["thinkingConfig"] = {"thinkingBudget": budget_map.get(effective_effort, 12288)}
        payload = {"contents": contents, "generationConfig": gen_cfg}
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        headers["x-goog-api-key"] = api_key
        return url, payload, headers

    url = route.base_url or DEFAULT_URLS.get(adapter, "")
    payload = {
        "model": route.model,
        "messages": messages,
        "max_tokens": max_tokens,
    }

    if adapter == "opencode_go":
        if cfg.strict_precision:
            raise PolicyError("strict_precision is enabled; opencode_go precision is undisclosed")
        headers["x-opencode-session"] = session_id
        payload["reasoning_effort"] = effective_effort
        if route.thinking:
            payload["thinking"] = {"type": "enabled"}
        tier = route.service_tier or ("fast" if "deepseek" in route.model.lower() else "")
        if tier:
            payload["service_tier"] = tier
        headers["Authorization"] = f"Bearer {api_key}"
        return url, payload, headers

    if adapter == "openrouter":
        provider_cfg: dict[str, Any] = {
            "allow_fallbacks": not bool(route.endpoint),
            "require_parameters": True,
        }
        if route.endpoint:
            provider_cfg["order"] = [route.endpoint]
            provider_cfg["only"] = [route.endpoint]
        if cfg.strict_precision:
            provider_cfg["quantizations"] = list(STRICT_PRECISION_QUANTIZATIONS)
        or_effort = "high" if effective_effort == "max" else effective_effort
        payload["reasoning"] = {"effort": or_effort, "exclude": True}
        payload["response_format"] = {"type": "json_object"}
        payload["provider"] = provider_cfg
        headers["Authorization"] = f"Bearer {api_key}"
        return url, payload, headers

    if adapter == "openai":
        payload["prompt_cache_key"] = hashlib.sha256(session_id.encode()).hexdigest()
        payload.pop("max_tokens", None)
        payload["max_completion_tokens"] = max_tokens
        oa_effort = "high" if effective_effort == "max" else effective_effort
        payload["reasoning_effort"] = oa_effort
        headers["Authorization"] = f"Bearer {api_key}"
        return url, payload, headers

    if adapter == "openai_compatible":
        if not url or not url.startswith(("https://", "http://127.0.0.1", "http://localhost", "http://[::1]")):
            raise PolicyError("openai_compatible adapter requires an https:// or loopback base_url")
        if route.thinking:
            payload["reasoning_effort"] = effective_effort
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return url, payload, headers

    if adapter == "local":
        is_loopback = url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))
        if not is_loopback and not route.allow_remote_private:
            raise PolicyError("local adapter base_url must point to a loopback address (or set allow_remote_private = true)")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return url, payload, headers

    raise ConfigError(f"Unsupported adapter: {adapter!r}")


def parse_provider_payload(
    route: RouteConfig,
    result: dict[str, Any],
    duration_s: float,
) -> ProviderResponse:
    """Validate provider response, model/provider identity, and JSON schema."""
    adapter = route.adapter
    if adapter == "anthropic":
        reported_model = str(result.get("model", ""))
        if reported_model and reported_model != route.model and reported_model not in route.aliases:
            raise ProviderError(f"Unexpected model returned: {reported_model!r}")
        stop_reason = result.get("stop_reason")
        if stop_reason == "max_tokens":
            raise ProviderTruncationError("Incomplete Anthropic response: 'max_tokens'")
        if stop_reason not in ("end_turn", "stop_sequence"):
            raise ProviderError(f"Incomplete Anthropic response: {stop_reason!r}")
        text_blocks = [
            b.get("text", "")
            for b in result.get("content", [])
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        body = "\n".join(text_blocks).strip()
        usage = result.get("usage") or {}
        pt = int(usage.get("input_tokens", 0))
        ct = int(usage.get("output_tokens", 0))
        gen_id = str(result.get("id", ""))
        provider_name = "anthropic"
        raw_cost = None
    elif adapter == "gemini":
        candidates = result.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ProviderError("Gemini returned empty candidates")
        cand = candidates[0]
        finish = cand.get("finishReason", "")
        if finish == "MAX_TOKENS":
            raise ProviderTruncationError("Incomplete Gemini response: finishReason='MAX_TOKENS'")
        if finish not in ("STOP", ""):
            raise ProviderError(f"Incomplete Gemini response: finishReason={finish!r}")
        parts = (cand.get("content") or {}).get("parts", [])
        text_blocks = [
            p.get("text", "")
            for p in parts
            if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
        ]
        body = "\n".join(text_blocks).strip()
        usage = result.get("usageMetadata") or {}
        pt = int(usage.get("promptTokenCount", 0))
        ct = int(usage.get("candidatesTokenCount", 0))
        reported_model = str(result.get("modelVersion", route.model))
        gen_id = str(result.get("responseId", ""))
        provider_name = "gemini"
        raw_cost = None
    else:
        choices = result.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderError("Provider returned empty choices")
        answer = choices[0]
        reported_model = str(result.get("model", ""))
        if reported_model and reported_model != route.model and reported_model not in route.aliases:
            raise ProviderError(f"Unexpected model returned: {reported_model!r}")
        if adapter == "openrouter" and route.reported:
            actual_provider = str(result.get("provider", "")).lower().replace(" ", "")
            expected_provider = route.reported.lower().replace(" ", "")
            if actual_provider != expected_provider:
                raise ProviderError(f"Unexpected OpenRouter provider: {result.get('provider')!r}")
        if answer.get("finish_reason") == "length":
            raise ProviderTruncationError("Incomplete response: finish_reason='length'")
        if answer.get("finish_reason") != "stop":
            raise ProviderError(f"Incomplete response: finish_reason={answer.get('finish_reason')!r}")
        raw_content = (answer.get("message") or {}).get("content")
        body = raw_content.strip() if isinstance(raw_content, str) else ""
        usage = result.get("usage") or {}
        pt = int(usage.get("prompt_tokens", 0))
        ct = int(usage.get("completion_tokens", 0))
        gen_id = str(result.get("id", ""))
        provider_name = str(result.get("provider") or adapter)
        raw_cost = usage.get("cost")
        if not body:
            cached_empty = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or usage.get("cached_tokens") or 0)
            raise ProviderResponseFormatError(
                "Model returned empty content",
                code="empty_response",
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_prompt_tokens=cached_empty,
                cost_usd=_estimate_cost(route, pt, ct, raw_cost),
            )

    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                 or usage.get("cached_tokens") or usage.get("cache_read_input_tokens")
                 or usage.get("cachedContentTokenCount") or 0)
    created = int(usage.get("cache_creation_input_tokens") or 0)
    if adapter == "anthropic":
        base_pt = pt
        pt += cached + created
        est_cost = None
        if route.input_cost_per_mtok is not None and route.output_cost_per_mtok is not None:
            est_cost = (
                (base_pt / 1_000_000.0) * route.input_cost_per_mtok
                + (cached / 1_000_000.0) * route.input_cost_per_mtok * 0.1
                + (created / 1_000_000.0) * route.input_cost_per_mtok * 1.25
                + (ct / 1_000_000.0) * route.output_cost_per_mtok
            )
    else:
        est_cost = _estimate_cost(route, pt, ct, raw_cost)
    try:
        parsed = _extract_json_object(body)
        has_valid_action = any(isinstance(parsed.get(k), list) for k in _ACTION_KEYS)
        if not isinstance(parsed, dict) or not has_valid_action:
            raise ProviderResponseFormatError("Model JSON missing required 'findings', 'lookups', or 'tool_calls' list")
    except ProviderResponseFormatError as exc:
        raise ProviderResponseFormatError(
            str(exc),
            code=exc.code,
            prompt_tokens=pt,
            completion_tokens=ct,
            cached_prompt_tokens=cached,
            cache_creation_input_tokens=created,
            cost_usd=est_cost,
        ) from exc

    window = route.context_window or reported_window(result) or FALLBACK_WINDOW
    return ProviderResponse(
        route_label=f"{route.name}/{reported_model or route.model}",
        adapter=adapter,
        provider=provider_name,
        model=reported_model or route.model,
        parsed=parsed,
        generation_id=gen_id,
        prompt_tokens=pt,
        completion_tokens=ct,
        cost_usd=est_cost,
        duration_s=duration_s,
        cached_prompt_tokens=cached,
        cache_creation_input_tokens=created,
        context_window=window,
        context_source="configured" if route.context_window else "response" if reported_window(result) else "fallback",
        compact_after=int(window * route.compact_at),
        raw_usage=usage if isinstance(usage, dict) else {},
    )


MockHandler = Callable[[RouteConfig, str, list[dict[str, str]]], dict[str, Any]]


class ProviderRouter:
    """Executes model requests across ordered fallback routes with cooldowns and policy checks."""

    def __init__(
        self,
        cfg: ProfilesConfig,
        *,
        secrets: SecretStore | None = None,
        state: StateStore | None = None,
        http_post: Callable[[str, dict[str, Any], dict[str, str], int], dict[str, Any]] | None = None,
        mock_handler: MockHandler | None = None,
        http_get: MetadataGet | None = None,
    ) -> None:
        self.cfg = cfg
        self.secrets = secrets or SecretStore()
        self.state = state
        self.http_post = http_post or _http_post_json
        self.mock_handler = mock_handler
        # Injected inference transports stay offline unless they also supply a metadata transport.
        self.windows = WindowResolver(http_get or (_http_get_metadata if http_post is None else None))

    def _is_external(self, route: RouteConfig) -> bool:
        return route.adapter not in ("mock", "local")

    def invoke(
        self,
        role: str,
        session_id: str,
        messages: list[dict[str, str]],
        *,
        external_approved: bool = False,
        only_route: str | None = None,
        session: ReviewSession | None = None,
        probe: bool = False,
        profile_override: str | None = None,
        effort_override: str | None = None,
    ) -> ProviderResponse:
        profile_name = profile_override or self.cfg.roles.get(role) or self.cfg.default_profile
        if not profile_name:
            raise ConfigError(f"Role {role!r} is not mapped in profiles.toml")
        routes = self.cfg.profiles.get(profile_name, ())
        if not routes:
            raise ConfigError(f"No routes configured for profile {profile_name!r}")

        errors: list[str] = []
        failure_codes: set[str] = set()
        if session and session.route:
            routes = sorted(routes, key=lambda r: r.name != session.route)
        blocked_external = False
        for route in routes:
            if only_route and route.name != only_route:
                continue
            if self._is_external(route) and not external_approved:
                if only_route:
                    raise PolicyError(
                        f"External model processing via {route.adapter!r} is blocked; "
                        "approve external_processing_approved in operator registry first"
                    )
                blocked_external = True
                continue
            if not only_route and self.state is not None:
                until = self.state.get_cooldown(route.name)
                if until > time.time():
                    errors.append(f"{route.name}:cooldown")
                    continue

            start = time.monotonic()
            try:
                if route.adapter == "mock":
                    parsed = self._run_mock(route, role, messages)
                    return ProviderResponse(
                        route_label=f"{route.name}/{route.model}",
                        adapter="mock",
                        context_window=route.context_window or FALLBACK_WINDOW,
                        context_source="configured" if route.context_window else "fallback",
                        compact_after=int((route.context_window or FALLBACK_WINDOW) * route.compact_at),
                        provider="mock",
                        model=route.model,
                        parsed=parsed,
                        generation_id=f"mock-{session_id}",
                        prompt_tokens=sum(len(m.get("content", "")) // 4 for m in messages),
                        completion_tokens=len(json.dumps(parsed)) // 4,
                        cost_usd=0.0,
                        duration_s=time.monotonic() - start,
                    )

                api_key = self.secrets.resolve(route.api_key_ref) if route.api_key_ref else ""
                if route.adapter not in ("local", "openai_compatible") and not api_key:
                    raise ProviderAuthError(f"Missing api_key_ref on route {route.name!r}")
                url, payload, headers = build_request(
                    route,
                    self.cfg,
                    session_id,
                    messages,
                    api_key,
                    probe=probe,
                    effort=effort_override,
                )
                if (session and session.route == route.name and session.downstream
                        and route.adapter == "openrouter" and not route.endpoint):
                    # Prefer the last successful provider, allowing failover only if unavailable.
                    payload["provider"]["order"] = [session.downstream]
                for attempt in range(2):
                    try:
                        raw_resp = self.http_post(url, payload, headers, self.cfg.timeout)
                        response = parse_provider_payload(route, raw_resp, time.monotonic() - start)
                        response.context_window, response.context_source = self.windows.resolve(
                            route, url, headers, raw_resp, response.provider, self.cfg.timeout)
                        response.compact_after = int(response.context_window * route.compact_at)
                        if session:
                            session.route = route.name
                            session.downstream = str(raw_resp.get("provider") or "")
                        if self.state and (probe or only_route):
                            self.state.set_cooldown(route.name, 0)
                        return response
                    except ProviderResponseFormatError as exc:
                        if session:
                            session.prompt += exc.prompt_tokens
                            session.completion += exc.completion_tokens
                            session.cached += exc.cached_prompt_tokens
                            session.created += exc.cache_creation_input_tokens
                            if exc.cost_usd is not None:
                                session.cost = (session.cost or 0.0) + exc.cost_usd
                            if attempt == 0:
                                session.attempts += 1
                        if attempt == 0:
                            continue
                        raise exc

            except ProviderAuthError:
                raise
            except ConfigError:
                raise
            except PolicyError:
                raise
            except ProviderRateLimitError as exc:
                if self.state is not None:
                    delay = exc.retry_after if exc.retry_after is not None else float(self.cfg.cooldown)
                    self.state.set_cooldown(route.name, time.time() + delay)
                failure_codes.add(exc.code)
                errors.append(f"{route.name}:rate_limit ({error_detail(exc)})")
            except ProviderError as exc:
                failure_codes.add(exc.code)
                if (route.adapter == "openrouter" and route.endpoint) and (
                    exc.code == "http_404" or re.search(r"HTTP(?: error)? 404\b", str(exc))
                ):
                    if self.state:
                        self.state.set_cooldown(route.name, time.time() + 1800, "endpoint_not_found")
                    errors.append(f"{route.name}:endpoint_not_found (HTTP 404 endpoint missing)")
                    continue
                if exc.code == "http_404" or re.search(r"HTTP(?: error)? 404\b", str(exc)):
                    if self.state:
                        self.state.set_cooldown(route.name, time.time() + 1800, "endpoint_not_found")
                    errors.append(f"{route.name}:endpoint_not_found (HTTP 404 model or endpoint missing)")
                    continue
                if (
                    self.state is not None
                    and self.cfg.cooldown > 0
                    and not getattr(exc, "no_cooldown", False)
                ):
                    # Short circuit-breaker cooldown on 5xx / timeout so parallel workers fail over fast
                    backoff = max(30.0, float(self.cfg.cooldown) / 4.0)
                    self.state.set_cooldown(route.name, time.time() + backoff)
                detail = str(exc).splitlines()[0][:80] if str(exc) else ""
                errors.append(f"{route.name}:{exc.code}:{detail}" if detail else f"{route.name}:{exc.code}")

        if only_route and not errors:
            raise ConfigError(f"Route {only_route!r} not found in profile {profile_name!r}")
        if blocked_external and not errors:
            raise PolicyError(
                "External model processing is blocked; "
                "approve external_processing_approved in operator registry first"
            )
        if errors and all("endpoint_not_found" in e for e in errors):
            raise ProviderError(", ".join(errors), code="endpoint_not_found")
        code = "provider_timeout" if "provider_timeout" in failure_codes else None
        raise ProviderError(f"No eligible reviewer response ({', '.join(errors) or 'no routes'})", code=code)

    def _run_mock(self, route: RouteConfig, role: str, messages: list[dict[str, str]]) -> dict[str, Any]:
        if self.mock_handler is not None:
            return self.mock_handler(route, role, messages)
        return {"diagnosis": "", "findings": []}
