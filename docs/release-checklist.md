# Pre-Publication Release Checklist

Before publishing any PRKit release or making a private development repository public:

1. **Clean history & ownership audit**
   - Confirm `LICENSE` (Apache-2.0), `NOTICE`, and `PROVENANCE.md` match all tracked files and dependencies.
   - Verify no proprietary code, internal prompts, real PRs, private URLs, machine paths, credentials, tokens, or customer data appear in tracked files, git history, tests, or generated docs.
2. **Name conflict check**
   - Verify package name availability on PyPI and repository name availability on GitHub before reserving or publishing.
3. **Reproducible wheel & clean-environment install**
   - Run `python scripts/build_release.py` twice and confirm identical `SHA256SUMS.txt` output.
   - Install the wheel into a fresh isolated `venv` with no Docker, WSL, or private credentials.
   - Run `prkit --version`, `prkit demo`, `prkit benchmark --mode offline`, and `pytest tests -v`.
4. **Honest documentation check**
   - Confirm all optional and unsupported features (`sandbox`, `runners`, example-only agent integrations, offline vs live benchmarks) are labeled accurately.
5. **Owner approval**
   - Obtain explicit owner approval before creating a public repository, uploading packages, or announcing the release.
