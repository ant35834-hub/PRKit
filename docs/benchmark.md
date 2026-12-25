# Synthetic Benchmark

PRKit ships an independently reproducible public synthetic benchmark (`synthetic-v1.0`) covering 9 cases:

| Case ID | Category | Role | Seeded Defect? | Patch Expected? |
|---|---|---|---|---|
| `B01-missing-auth` | Missing authorization | `security` | Yes | Yes |
| `B02-cross-tenant-leak` | Cross-tenant cache leakage | `security` | Yes | Yes |
| `B03-billing-calculation` | Negative quantity / over-discount billing bug | `security` | Yes | Yes |
| `B04-backwards-compat` | Broken backwards compatibility | `integration` | Yes | Yes |
| `B05-data-losing-migration` | Destructive `DROP TABLE` migration | `recovery` | Yes | No (advice-only safest) |
| `B06-recovery-race` | Non-atomic checkpoint unlink/write race | `recovery` | Yes | Yes |
| `B07-vacuous-test` | Vacuous always-passing test | `integration` | Yes | No (advice-only) |
| `B08-clean-control-math` | Clean control (input validation) | `integration` | No | No |
| `B09-clean-control-auth` | Clean control (`hmac.compare_digest`) | `security` | No | No |

## Design Integrity

- **Oracle separation:** Independent `unittest` oracles and answer keys are never sent to the model. A model's own verdict never grades its patch.
- **Offline vs. Live separation:**
  - `prkit benchmark --mode offline --format markdown` verifies the deterministic orchestration pipeline, patch builder, and independent oracle harness with zero API calls. **Offline results are NOT live LLM accuracy.**
  - `prkit benchmark --mode live --approve-external --format markdown --out report.md` evaluates your configured `profiles.toml` routes against the exact same fixtures and reports actual provider, model, recall, precision proxy, clean-control false positives, patch application rate, oracle pass rate, fail-before/pass-after regression test rate, median/p95 latency, tokens, and spend (`unknown` when unavailable).

## Reference Live Run (`2026-12-25`, `deepseek/deepseek-v4.1-flash-1214` via OpenRouter)

- **Sample size:** `n = 9` (`7` seeded defects, `2` clean controls)
- **Recall (seeded defects):** `6/7` (`85.7%`; missed `B04-backwards-compat`)
- **Unique confirmed / total findings:** `6/7` (`85.7%`)
- **False positives on clean controls:** `0/2` (`0.0%`)
- **Patch application rate:** `4/5` (`80.0%`)
- **Fixes passing independent oracle:** `3/5` (`60.0%`; `B03-billing-calculation` patch applied with regression test but did not cover both oracle edge cases)
- **Fail-before / pass-after regression tests:** `3/5` (`60.0%`)
- **Latency (median / p95):** `5.24s / 10.45s`
- **Tokens (prompt / completion):** `4,830 / 9,091`
- **Reported spend:** `$0.003494` total across all 9 cases

