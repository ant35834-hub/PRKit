# Troubleshooting

- **`Repository '...' is not enrolled (unknown projects default to disabled)`**
  Add an explicit `[[repos]]` entry in `<PRKIT_HOME>/registry.toml` with `enabled = true` and matching `host`, `installation_id`, `repo_id`, and `full_name`.
- **`External model processing via '...' is blocked`**
  Set `external_processing_approved = true` on the repository's `[[repos]]` entry in `registry.toml` (or pass `--approve-external` on `provider test` / `benchmark --mode live`).
- **`Stale patch` or `Target files have uncommitted local changes` on `--apply`**
  Check out the exact reviewed PR branch and commit/stash local edits, or inspect the diff with `prkit review show --pr N --finding ID` and integrate manually using `modify` + `resolve`.
- **`has N role run(s) with uncertain timeout billing`**
  A prior model call timed out after transmission. Check your provider's usage dashboard before resetting or resuming so you don't double-bill unexpectedly.
- **`ci_status: "unavailable"` on `prkit review verify`**
  No GitHub check runs were found for the current head SHA. PRKit never fabricates a passing CI check; run your local test suite and confirm before merging.
- **`validation: "unverified"` on a finding patch**
  Either the optional Docker sandbox is disabled, Docker is unavailable, the runtime image is not pinned by `@sha256:`, or the test language is unsupported by the sandbox. Inspect and run the test locally or via your existing CI.
