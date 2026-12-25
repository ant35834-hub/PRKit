# Model Adapters & Routing

PRKit is model-independent. All model IDs, endpoints, and reasoning settings live in `<PRKIT_HOME>/profiles.toml`.

## Supported Adapters

| Adapter | Endpoint | High-Effort Translation | Notes |
|---|---|---|---|
| `openai` | `https://api.openai.com/v1/chat/completions` | `reasoning_effort = "high"` | Supports custom `base_url` |
| `openrouter` | `https://openrouter.ai/api/v1/chat/completions` | `reasoning = { effort = "high", exclude = true }` | Enforces `allow_fallbacks = false`, explicit `endpoint` allowlist, and verifies `reported` provider |
| `anthropic` | `https://api.anthropic.com/v1/messages` | `thinking = { type = "enabled", budget_tokens = ... }` | Uses `x-api-key` and `anthropic-version: 2023-06-01` |
| `opencode_go` | `https://opencode.ai/zen/go/v1/chat/completions` | `reasoning_effort = "high"` + optional `thinking` | Blocked if `strict_precision = true` (precision undisclosed) |
| `local` | `http://127.0.0.1:11434/v1/chat/completions` | Local OpenAI-compatible payload | Restricted to loopback addresses (`127.0.0.1`, `localhost`, `::1`); does not require external approval |
| `mock` | In-process deterministic handler | N/A | Used for `prkit demo`, CI tests, and offline benchmark |

## Safety & Fallback Rules

- **No credentialed redirects:** HTTP redirects are disabled on all provider requests.
- **Auth vs outage classification:** `401`/`403` authentication errors and `400`/`422` invalid configurations fail immediately instead of silently falling back. `429` rate limits record a cooldown in SQLite and fall through to the next route. `5xx`/network errors fall through to the next route.
- **Timeout billing guard:** If a request times out, PRKit marks the role run `billing_uncertain = 1` and blocks automatic re-billing until the operator reconciles.
- **Distinct model families per role:** You can assign different profiles in `[roles]` (e.g., `security = "anthropic_profile"`, `integration = "openai_profile"`). Note that independent contexts can still share blind spots.
- **Swapping models:** Run `prkit benchmark --mode live --approve-external` on candidate profiles, compare recall, false positives, latency, and spend, then update `profiles.toml` atomically — no repository or CI YAML changes needed.
