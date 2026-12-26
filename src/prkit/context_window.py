"""Discover input limits without sending conversation data or changing inference policy."""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from prkit.config import RouteConfig

FALLBACK_WINDOW = 1_000_000
MetadataGet = Callable[[str, dict[str, str], int], dict[str, Any]]


def _window(obj: Any) -> int | None:
    if not isinstance(obj, dict):
        return None
    for key in ("loaded_context_length", "context_length", "context_window", "max_model_len", "inputTokenLimit",
                "max_input_tokens", "max_context_length", "context_window_size", "max_position_embeddings"):
        value = obj.get(key)
        if type(value) is int and value > 0:
            return value
    limit = obj.get("limit")
    if isinstance(limit, dict):
        value = limit.get("context")
        if type(value) is int and value > 0:
            return value
    return None


def reported_window(result: dict) -> int | None:
    return next((n for obj in (result, result.get("model_info"), result.get("usage"),
                               result.get("usageMetadata"), result.get("metadata"))
                 if (n := _window(obj))), None)


def _rows(value: Any) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _catalog(result: dict, model: str) -> int | None:
    for row in _rows(result.get("data")) + _rows(result.get("models")):
        if model in (row.get("id"), row.get("name"), row.get("model"), row.get("key"),
                     row.get("canonical_slug"), row.get("identifier")):
            active = [_window(instance.get("config")) for instance in _rows(row.get("loaded_instances"))]
            return min((v for v in active if v), default=None) or _window(row) or _window(row.get("model_info")) or _window(row.get("top_provider"))
    return None


def _endpoint(data: dict, route: RouteConfig, provider: str) -> int | None:
    rows = _rows(data.get("endpoints"))
    pinned = [row for row in rows if route.endpoint and row.get("tag") == route.endpoint]
    served = [row for row in rows if provider and
              str(row.get("provider_name", "")).casefold() == provider.casefold()]
    # Multiple quantizations may share a provider name. Use the smallest advertised limit.
    return min((n for row in (pinned or served) if (n := _window(row))), default=None) or _window(data)


class WindowResolver:
    """Per-router model metadata cache. Only immutable numeric limits survive a lookup."""

    def __init__(self, get: MetadataGet | None):
        self.get = get
        self.cache: dict[tuple, tuple[float, int, str]] = {}
        self.locks: dict[tuple, threading.Lock] = {}
        self.guard = threading.Lock()

    def resolve(self, route: RouteConfig, url: str, headers: dict[str, str], result: dict,
                provider: str, timeout: int) -> tuple[int, str]:
        if route.context_window:
            return route.context_window, "configured"
        key = (route.name, route.adapter, url, route.model, route.endpoint, provider)
        with self.guard:
            lock = self.locks.setdefault(key, threading.Lock())
        with lock:
            now = time.monotonic()
            value = reported_window(result)
            source = "response"
            if not value:
                cached = self.cache.get(key)
                if cached and cached[0] > now:
                    return cached[1], cached[2]
                value = self._discover(route, url, headers, provider, min(timeout, 10))
                source = "metadata" if value else "fallback"
            ttl = 900 if value else 60
            self.cache[key] = (now + ttl, value or FALLBACK_WINDOW, source)
            return value or FALLBACK_WINDOW, source

    def _discover(self, route: RouteConfig, url: str, headers: dict[str, str],
                  provider: str, timeout: int) -> int | None:
        if not self.get or route.adapter == "mock":
            return None
        parts = urlsplit(url)
        path = parts.path.rstrip("/")
        model = route.model
        if any(segment in ("", ".", "..") for segment in model.split("/")):
            return None
        slug = quote(model, safe="/:")
        deadline = time.monotonic() + timeout

        def fetch(path: str) -> dict:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {}
            target = parts._replace(path=path, query="", fragment="").geturl()
            try:
                data = self.get(target, headers, math.ceil(remaining))
                return data if isinstance(data, dict) else {}
            except (OSError, ValueError, OverflowError):
                return {}

        if route.adapter == "gemini":
            return _window(fetch(path.removesuffix(":generateContent")))
        if route.adapter == "anthropic":
            return _window(fetch(path.removesuffix("/messages") + "/models/" + slug))
        if not path.endswith("/chat/completions"):
            return None
        base = path.removesuffix("/chat/completions")
        catalog = base + "/models"
        if route.adapter == "openrouter":
            data = fetch(catalog + "/" + slug + "/endpoints").get("data")
            if isinstance(data, dict) and (limit := _endpoint(data, route, provider)):
                return limit
        elif route.adapter == "opencode_go":
            if parts.hostname == "opencode.ai" and base == "/zen/go/v1":
                catalog = "/inference/go/v1/models"
        elif route.adapter == "openai":
            return _window(fetch(catalog + "/" + slug))
        else:
            if parts.hostname in ("localhost", "127.0.0.1", "::1"):
                if parts.port == 11434:
                    running = fetch("/api/ps")
                    if limit := _catalog(running, model) or _catalog(running, model + ":latest"):
                        return limit
                if parts.port == 1234:
                    if limit := _catalog(fetch("/api/v1/models"), model):
                        return limit
            if limit := _catalog(fetch(catalog), model):
                return limit
            if limit := _window(fetch(catalog + "/" + slug)):
                return limit
            if parts.hostname in ("localhost", "127.0.0.1", "::1") and base == "/v1":
                props = fetch("/props")
                settings = props.get("default_generation_settings")
                if isinstance(settings, dict):
                    n_ctx = settings.get("n_ctx")
                    if type(n_ctx) is int and n_ctx > 0:
                        return n_ctx
            return None
        return _catalog(fetch(catalog), model)
