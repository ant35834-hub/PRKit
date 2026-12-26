# Model Adapters & Routing

PRKit is model-independent. All model IDs, endpoints, and reasoning settings live in `<PRKIT_HOME>/profiles.toml`.

## Supported Adapters

| Adapter | Endpoint | High-Effort Translation | Notes |
|---|---|---|---|
| `openai` | `https://api.openai.com/v1/chat/completions` | `reasoning_effort` (`max` clamped to `high`) | Supports custom `base_url` and `prompt_cache_key` |
| `openrouter` | `https://openrouter.ai/api/v1/chat/completions` | `reasoning = { effort, exclude = true }` (`max` clamped to `high`) | Uses `allow_fallbacks = false`, `only`, and verifies `reported` provider when `endpoint` is pinned; unpinned routes allow failover |
| `anthropic` | `https://api.anthropic.com/v1/messages` | `thinking = { type = "enabled", budget_tokens = ... }` | Uses `x-api-key`, `anthropic-version: 2023-06-01`, and ephemeral cache control |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent` | `thinkingConfig.thinkingBudget` (when `budget < maxOutputTokens`) | Uses `x-goog-api-key` and `responseMimeType: "application/json"` |
| `opencode_go` | `https://opencode.ai/zen/go/v1/chat/completions` | `reasoning_effort` + optional `thinking` | Supports `service_tier` (defaults to `"fast"` for DeepSeek models); blocked if `strict_precision = true` |
| `openai_compatible` | Operator-supplied `https://` or loopback URL | Optional `reasoning_effort` when `thinking = true` | Supports any OpenAI-compatible HTTPS or loopback endpoint |
| `local` | `http://127.0.0.1:11434/v1/chat/completions` | Local OpenAI-compatible payload | Restricted to loopback addresses unless `allow_remote_private = true`; does not require external approval |
| `mock` | In-process deterministic handler | N/A | Used for `prkit demo`, CI tests, and offline benchmark |

## Safety & Fallback Rules

- **No credentialed redirects:** HTTP redirects are disabled on all provider requests.
- **Auth vs outage classification:** `401`/`403` authentication errors and `400`/`422` invalid configurations fail immediately instead of silently falling back. `429` rate limits record a cooldown in SQLite and fall through to the next route. `404` records a 30-minute `endpoint_not_found` cooldown (visible in `prkit doctor`). `5xx`/network errors fall through with a short circuit-breaker cooldown. Truncation (`length`/`max_tokens`/`MAX_TOKENS`) and malformed JSON do not cool down healthy routes.
- **Per-route overrides:** Routes support `effort`, `context_window`, `compact_at` (default `0.55`, `0` disables), `service_tier`, `aliases`, `allow_remote_private`, `input_cost_per_mtok`, and `output_cost_per_mtok`. Manage routes via `prkit provider add|remove|set-role|set-image|set-defaults`.
- **Timeout billing guard:** If a request times out, PRKit marks the role run `billing_uncertain = 1` and blocks automatic re-billing until the operator reconciles.
- **Distinct model families per role:** You can assign different profiles in `[roles]` (e.g., `security = "anthropic_profile"`, `integration = "openai_profile"`). Note that independent contexts can still share blind spots.
- **Swapping models:** Run `prkit benchmark --mode live --approve-external` on candidate profiles, compare recall, false positives, latency, and spend, then update `profiles.toml` atomically — no repository or CI YAML changes needed.
