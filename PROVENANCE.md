# Provenance and Dependency License Inventory

## Origin

PRKit is an original, clean-room implementation authored specifically for public
open-source release under the Apache License, Version 2.0.

- All source modules under `src/prkit/`, build tooling under `_build/`, tests
  under `tests/`, synthetic fixtures, prompts, and documentation were authored
  fresh for this repository with zero copied proprietary code, private prompts,
  internal URLs, credentials, or customer data.
- All synthetic demo and benchmark fixtures use fictional application domains.

## Runtime Dependencies

| Package | Version | License | Purpose |
|---|---|---|---|
| Python Standard Library | >= 3.11 | PSF-2.0 | Core CLI, SQLite state, HTTP client, redaction, patching, sandbox wrapper, runner diagnostics |

Zero third-party runtime packages are required for `prkit`, `prkit[sandbox]`,
or `prkit[runners]`.

## Build Dependencies

| Package | Version | License | Purpose |
|---|---|---|---|
| In-tree PEP 517 backend (`_build/backend.py`) | 1.0 | Apache-2.0 | Reproducible pure-Python wheel generation |

## Development / Test Dependencies

| Package | Version | License | Purpose |
|---|---|---|---|
| `pytest` (optional; `unittest` also supported) | >= 7.0 | MIT | Running the automated test suite |

## External Tools (Optional, User-Supplied)

- `git` (GPL-2.0, invoked as subprocess for patch verification and application)
- `docker` (optional, only when sandboxed patch execution is enabled)
- GitHub Actions self-hosted runner (optional, only when the runners module is enabled)
