# Develop alpha · local Python applications

Develop builds one Python 3.12 standard-library program named `app.py` that reads standard input and prints one JSON value. It supports owner-supplied examples, an offline daily-readings reference, and testing an existing single file. The live route needs the protected OpenRouter key and an explicitly authorized assignment. Standalone Review retains its own configuration and controls.

**Install from this checkout** — Use Python 3.11 or later with Git and a working Docker installation. Run the following in PowerShell from the repository root. Use a trusted, already installed image with Python 3.12, tar and sh. The digest below identifies the tested image. PRKit never pulls a missing image.

~~~powershell
python scripts/build_release.py
python -m venv .venv
.\.venv\Scripts\python -m pip install --no-index .\dist\prkit-0.2.0a1-py3-none-any.whl
$pk = (Resolve-Path .\.venv\Scripts\prkit.exe).Path
$image = 'python@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76'
docker image inspect $image --format '{{.Id}}'
& $pk demo
& $pk develop new --image $image --cap-cents 0 --deliver .\readings-demo
~~~

**Run a new assignment** — Read [the synthetic stock specification](../examples/stock.json). Each case has a string `stdin` and an `expected` JSON value. Top-level null means reject with exit 2 and empty stdout. The first case must be positive. Supply 1–64 cases. For a private test of an existing file add `--test-file path/to/app.py` with a zero cap, omit the approval and delivery flags, then run the returned ID. The test file cannot be exported through Develop.

~~~powershell
& $pk develop new --spec examples/stock.json --plan-only --image $image --cap-cents 0
& $pk develop new --spec examples/stock.json --approve-deepseek-spec --image $image --attempts 2 --cap-cents 6 --deliver .\stock-demo
~~~

The second command authorizes sending the goal, first example, generated program and diagnostic excerpts (which can include other case data) to OpenRouter for DeepSeek V4.1 Flash 1214 via Relace FP8 or Prime Intellect. Use synthetic or explicitly shareable inputs only. The default PRKit secret store must contain `model_api_key`. To provision a missing key in a private terminal use `.\.venv\Scripts\python -c "import getpass; from prkit.secrets import SecretStore; SecretStore().set('model_api_key',getpass.getpass())"`. This replaces any existing value. Never put a key in a project, command argument or specification.

Each new live submission creates a separate project with a 30-minute mandate and up to three calls per attempt. One cent is held per call. Both amount and count limits apply. The request has provider price limits and bounded input and output. The ledger uses integer billionths of a US dollar. There is no account-wide cap across separate submissions. Avoid duplicate submissions. Never restore an old spending database to recover capacity. Existing Review, audit, GitHub and runner routes do **not** inherit these Develop limits.

**Inspect and recover** — Omit `--deliver` to separate submission from execution. Use the returned ID below. The status response includes the spec, candidate diagnostics, provider receipts and event history. Keep it private. A failed check or negative verdict triggers bounded repair. Acceptance requires all cases and both fresh live judgments. Reference and test runs use deterministic checks alone.

~~~powershell
& $pk develop list
& $pk develop status $id
& $pk develop run $id
& $pk develop monitor $id
& $pk develop pause $id
& $pk develop run $id
& $pk develop export $id .\new-output
~~~

These are individual operations. Open the optional Tk monitor in a second terminal while work runs. Pause prevents further dispatch once observed. Already dispatched jobs may finish. After a crash, pause an abandoned running Action before resuming. Use `develop cancel $id` to retire it. Use `develop stop` for all Develop Actions in the selected data directory. `develop clear-stop` permits manual starts and leaves paused work paused. Neither command controls standalone Review or external processes. A null receipt holds the reservation and prevents restart. Reconcile with provider records before any further paid work. Automated recovery of unknown charges is unsupported.

**Delivery and rollback** — Use only a new destination. If export is interrupted, preserve the partial directory for inspection and retry to a different directory from accepted state. Inspect generated code before using it outside Docker. The tests cover specified inputs and observable results, not every possible effect. To roll back, stop Develop and switch to your previous Review virtual environment. Preserve private data and ledgers separately. Do not downgrade the database. See [the evidence index](develop-evidence.md).
