# Contributing to PRKit

Thank you for your interest in contributing to PRKit!

## Principles

- **Zero runtime dependencies in core:** Keep `src/prkit/` pure Python standard library (`>= 3.11`).
- **Behavioral tests only:** Test real boundaries (SQLite transactions, `git apply`, CLI exit codes, HTTP contract serialization). Avoid source-grepping tests or mocked-out units under test.
- **Honest verification:** Never fabricate a passing CI check, sandbox run, or live model benchmark.
- **No private data:** Use synthetic fixtures only. Never commit credentials, tokens, personal paths, or proprietary code.

## Local Development

```bash
# Run the test suite
PYTHONPATH=src pytest tests -v

# Run the no-key golden-path demo
PYTHONPATH=src python -m prkit demo

# Run the offline synthetic benchmark
PYTHONPATH=src python -m prkit benchmark --mode offline --format markdown

# Build a reproducible wheel with SHA-256 checksum
python scripts/build_release.py
```

## License

By submitting a contribution, you agree that your work is licensed under the Apache License, Version 2.0 (see [LICENSE](LICENSE)).

On Windows, if pytest cannot create tmp_path because of stale permissions in the shared temporary directory, use a new disposable directory for each run. Pytest clears the directory supplied to --basetemp.

~~~powershell
python -m pytest -q --basetemp (Join-Path $env:TEMP ("prkit-" + [guid]::NewGuid()))
~~~

The default multi-turn regression uses a simulated container response. To run it with Docker or Podman, set PRKIT_TEST_PYTHON_IMAGE to the full local python@sha256 digest reference and run python -m pytest -q tests/test_audit_and_custom_agents.py::test_multi_turn_agentic_sandbox_write_test_and_verify. The image must contain Python, /bin/sh and tar.

With PRKIT_TEST_PYTHON_IMAGE set, run `python -m pytest -q tests/test_live_sandbox.py` to check effective privileges, network interfaces, read-only root, environment isolation and workspace disposal in two fresh containers. Run the full suite with the same variable set to include both live checks.
