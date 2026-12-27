# PRKit implementation plan

See [integrated pilot results and remaining work](develop-evidence.md). The following is the original baseline plan. Start with **P01** in this checkout. It turns a three-row CSV into an independent test of whether PRKit preserved the owner's intent. The first working development milestone is P17. P23 is the first controlled opportunity for PRKit to contribute to its own development. P36 is the release decision.

This is the local backlog for the [30 product goals](../VISION.md), [architecture](development-pipeline-design.md) and [execution rules](execution-and-approvals.md). All tickets start open. Their numbers give one valid serial order. The **Needs** field gives the actual prerequisites for parallel work. Each ticket can be copied to an issue with its ID, scope, dependencies and acceptance test. GitHub is optional.

| Milestone | What the owner can see | Proof required to advance |
|---|---|---|
| [A · P01–P04](#foundation) | The original request and exact starting files survive a restart. | Review still works independently. Restore a local project with no Git or service account. |
| [B · P05–P08](#policy) | A preview explains what will leave the machine, change or cost money. | Denied and oversubscribed operations never reach the test transport, including existing billable commands. |
| [C · P09–P17](#local) | A private script goes from one sentence to a verified local output. | Run a real isolated development cycle with independent review and an intentional failure. |
| [D · P18–P23](#coordination) | Several developers can work, pause and resume under one built-in or external orchestrator. | Resolve a combined failure, replace a controller and run the first private PRKit pilot. |
| [E · P24–P28](#access) | Approved reference sites, repositories, other machines, servers and GPUs become available. | Each integration passes its own access, cancellation, billing and recovery checks. |
| [F · P29–P33](#delivery) | PRKit exercises real software, documents it, delivers it and returns for authorized upkeep. | Verify a delivered build and handle a regression without accepting a new feature silently. |
| [G · P34–P36](#release) | The owner can decide which capabilities to trust and enable. | Measure concurrency, recover from interruption and verify the install, upgrade and rollback paths. |

<a id="start"></a>

## First assignment

**Copy into a conventional coding agent** — The first change is tests only. Use the current working copy if the planning files have not been committed. A branch from the original base does not include untracked documents. Before distributing work, carry the reviewed planning files together into the shared baseline or supply them explicitly.

~~~text
Implement P01 from docs/implementation-plan.md. Read VISION.md V03, V08,
V10 and V18, CONTRIBUTING.md, and the CSV example and compatibility traps
in docs/development-pipeline-design.md. Inspect git status before editing.
Use tests/test_develop_contract.py and tests/fixtures/develop/csv/ only.
Protect the current Review contract and add the independent CSV acceptance
fixture. Use synthetic data, a temporary directory and the standard library.
Exercise the public behavior. Do not add a Develop command, runtime code,
network calls, paid services or a GitHub workflow. Keep unrelated files intact.
Report changed files, exact test results and exclusions. Stop after P01.
~~~

**Reproduce the baseline** — Run in PowerShell 7.3 or newer at the repository root, with Python, Git and pytest available. Use an offline test session without `PRKIT_TEST_PYTHON_IMAGE` for the baseline. A fresh short directory matters on Windows. Pytest clears the directory supplied as `--basetemp`. Never use the repository or an existing personal folder.

~~~powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath '.\src').Path
$testRoot = [System.IO.Directory]::CreateTempSubdirectory('pk').FullName
python -B -m pytest -q -ra --tb=short -p no:cacheprovider tests --basetemp $testRoot
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
python -B -m prkit demo
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
python -B -m prkit benchmark --mode offline --format markdown
~~~

The local baseline at `8ce1a38` yielded 71 passing tests and one skipped live-container test. The offline demo exercised three findings. The nine synthetic benchmark cases yielded five applied fixes and four fail-before, pass-after regressions. This establishes a comparison point for Review. The results say nothing about live model quality or isolation on a particular machine. See [the live test prerequisites](../CONTRIBUTING.md).

**Working agreement** — Use Python 3.11+ and a standard-library core. Paths in tickets are relative to `src/prkit/` unless prefixed with `tests/`, `docs/` or another repository path. New module names are suggested boundaries. Keep optional GUI, browser, VM and device dependencies outside the Review installation. Follow [the contribution rules](../CONTRIBUTING.md), [current CLI contract](cli-and-json.md) and [release checklist](release-checklist.md).

Use a fresh branch or isolated copy per independent change. For each ticket capture the base, goal IDs, affected paths, expected behavior, failed case, command, candidate version, outcome and untested conditions. Prefer a small behavioral test beside the feature and a short handoff. Check a box only after independent review and verification against the integrated result. Keep the owner in control of scope changes, credentials, external effects and cost. A simulated adapter can prove the protocol. It cannot certify a live integration.

<a id="foundation"></a>

## A · Protect Review and preserve intent

- [ ] **P01 · Establish the acceptance fixture** — Needs **none**. Goals V03, V08, V10, V18. Add `tests/test_develop_contract.py` and `tests/fixtures/develop/csv/`. Exercise the existing no-key demo and its schema-1 verification result. Preserve the distinction between `verified` and `ci_status=unavailable`. Record the initial CSV request, the owner's clarification, three input days with readings 0, blank and 12, expected export and an independent result checker.

  **Pass when** — A reference output with mean 6 and all three dates passes. Both a mean of 4 and a correct mean with the second date missing fail for different reasons. Use fixed expected values independent of the future implementation. No empty placeholder or permanent expected failure for a command that does not yet exist.

- [ ] **P02 · Introduce durable project identity** — Needs P01. Goals V02, V03, V05, V06, V08, V26. Add `projects.py` and versioned migrations beside [StateStore](../src/prkit/state.py). Model projects independently of repository names. Bind zero or more approved roots and optional repository IDs. Store original wording, features, constraints, suggestions, examples, exclusions, source, revision history and chosen stopping point. Preserve old review and audit records.

  **Pass when** — A sentence with no files, two unrelated same-name local folders and a renamed repository have unambiguous identities. Edit a goal, reopen the database and retrieve both revisions. A failed migration rolls back. Existing Review works without enabling Develop.

- [ ] **P03 · Persist work and evidence** — Needs P02. Goals V07, V12, V14, V26, V30. Add `journal.py` and `artifacts.py` for Actions, tasks, expiring attempts, candidates, evidence, decisions, checkpoints and queued notifications. Use one transaction for a state transition and its pending notification. Store large redacted artifacts by digest with project access checks. Version records and retain a cursor for every client.

  **Pass when** — Kill a process between commit and delivery. A restart emits the pending event once logically despite duplicate delivery. Rebuild the same timeline from disk. Missing or corrupted evidence is flagged. One project cannot retrieve another's attachment. Exercise export, retention and restore without deleting financial history.

- [ ] **P04 · Freeze safe inputs** — Needs P02. Goals V02, V09, V12, V14, V15. Add `snapshots.py` for empty projects, ordinary folders and explicitly selected Git trees. Record content, permissions where relevant, ignored or excluded inputs, build prerequisites and the original base. Preserve a user's uncommitted work. Keep denied files and credentials out. Expose an immutable input manifest for later jobs.

  **Pass when** — A plain directory works without Git installed. A new file matching a consumed glob changes its recorded input. A changed local file, external link, junction, ambiguous case collision or unreadable input cannot silently enter or be overwritten by a candidate.

<a id="policy"></a>

## B · Put the owner in control

- [ ] **P05 · Enforce scoped authority** — Needs P03. Goals V04, V07, V15, V27, V30. Add `authority.py` and an owner-only interface beside `config.py` and `secrets.py`. Keep role, allowed action, project, files, destination, data, resource limits, start, expiry and revocation outside the working tree. Provide preview, approve, deny, revoke and emergency stop. Separate external access, mutation and spending. Start with a recording adapter that performs no external effects.

  **Pass when** — A proposed configuration, model response or copied approval cannot enlarge authority. A free external lookup needs explicit access. Test a changed payload, reused consent, an expired grant and revocation while queued. All fail before the adapter acts. Cancellation records in-flight effects.

- [ ] **P06 · Reserve real money atomically** — Needs P05. Goals V16, V26, V28. Add `spending.py` and operation records following the [accounting procedure](execution-and-approvals.md#money). Require a finite lifetime total, exact default consent per paid operation, an enforceable upper bound and integer accounting. Make dispatch, receipts, settlement, refunds, unknown outcomes and recovery inspectable. Keep zero-cost local work possible at a zero cap.

  **Pass when** — Reject unset, unlimited, negative or non-finite execution limits. A $5 cap alone cannot start a one-cent call. Race two processes requesting $0.50 each against $0.80 remaining. At most one reserves. Crash before and after dispatch, replay a receipt, change the cap and restore an older backup. No duplicate debit or unearned allowance appears.

- [ ] **P07 · Add bounded automatic approval** — Needs P06. Goals V16, V28, V29. Implement opt-in rules in `spend_rules.py`. Include expiry, scope, a strict threshold, related obligations, lifetime and rolling amount and count limits, repeated near-threshold attempts, fan-out and payer-level checks. Let the owner inspect the reason, group members and remaining liability.

  **Pass when** — Run every [spending example](execution-and-approvals.md#money). Two planned $0.60 charges under a $1 rule pause before either call. Reclassify a retry under a new agent, provider, task and day. The original commitment persists. A genuine $0.99 single request qualifies only with every limit and grant satisfied. Unclear grouping requires a person.

- [ ] **P08 · Cover all existing routes** — Needs P07. Goals V03, V15, V16, V27, V28, V29. Put the trusted operation and transport boundary beneath `ProviderRouter.invoke` and any direct calls in `providers.py`, `cli.py`, `agent_loop.py`, `audit.py`, `engine.py`, `benchmark.py`, `github.py`, `poller.py` and runner diagnostics. Inventory direct HTTP, subprocess and scheduling paths. Bind even a paid synthetic probe to a project. Migrate [legacy caps](development-pipeline-design.md#baseline) with preview and explicit owner decisions. Preserve narrower limits, JSON shape and exit codes. Document new pending states and intentionally stricter effects.

  **Pass when** — From CLI and background paths test the first request, metadata lookup, context compression, provider test, follow-up, audit, scheduled review, fallback and retry using recording transports. A denial produces no unauthorized traffic or spend. Older zero limits cannot become unlimited. No operation can bypass a block through an older command. Reconcile an approved test receipt against the ledger. Keep live paid routes disabled until this inventory is complete.

<a id="local"></a>

## C · Run one private Action

Build this milestone with one orchestrator, one developer and an independent reviewer and verifier. Use the CSV fixture from P01 throughout. Implement the no-network path first. A deterministic scripted client is useful for repeatable tests. Demonstrate an actual model separately on an approved isolated local route before claiming autonomous development.

- [ ] **P09 · Launch disposable environments** — Needs P04, P05. Goals V09, V12, V15, V25. Extend [sandbox.py](../src/prkit/sandbox.py) behind a launcher interface. Implement the first supported container or VM backend, trusted image selection, immutable mounts, role-specific scratch space, process and resource controls, network denial, cleanup and a capability probe. Separate the program under test from the agent observing it.

  **Pass when** — On a real supported backend run two simultaneous jobs and an interrupted third. Check that private host files, secrets, other jobs, writable Git refs and runtime sockets are inaccessible. Verify cleanup after timeout. With the backend removed, show a blocker and execute no project command on the host. Report simulated and live results separately.

- [ ] **P10 · Build the agent harness** — Needs P03, P06, P09. Goals V13, V14, V15, V25, V26. Add `harness.py` and `context.py` around [agent_loop.py](../src/prkit/agent_loop.py), `context_window.py` and `redact.py`. Supply role-specific tools, task and goal revisions, allowed reads, budget, relevant failures and evidence references. Support targeted retrieval, bounded model sessions, refresh, checkpoint and replacement. Gate every tool at execution. Keep external routes disabled until P08.

  **Pass when** — Resume in a new session without prior chat. Recover an exact owner instruction and a failing example by source. Change a decision mid-run. Only consumers need to refresh. Untrusted text cannot change a grant. Replacing a worker retains spent money, pending calls, failures and retry count.

- [ ] **P11 · Turn an idea into a plan** — Needs P04, P05. Goals V01, V02, V04, V05, V06, V07, V08. Add `planning.py` for discovery, optional codebase intake, assumptions, owner decisions, features and requirements, concrete examples, dependencies, quality evidence and deliverable selection. Offer plan-only, test-only, existing-work and full development paths. Record questions and answers independently of the model. Use a scripted local dialogue for the first tests.

  **Pass when** — Ask about the difference between a missing reading and zero. Never require a customer base or hosting for the script. For a service, establish users, data boundaries and runtime needs. A changed answer invalidates precisely the affected work. A suggested library stays a recommendation.

- [ ] **P12 · Wire the built-in orchestrator** — Needs P08, P10, P11. Goals V01, V07, V13, V24, V30. Add `coordinator.py`, `orchestrator.py` and `swarm.py`. Run the built-in decision maker through the same restricted [controller interface](execution-and-approvals.md#orchestrator) planned for external clients. Implement one active generation, Action limits, direct task assignment, inspection, questions and recorded decisions. Start with a single developer slot. Keep scheduling, transitions and authorization in software.

  **Pass when** — Run one Action with an approved goal, path list, tool set, attempts, amount and deadline. Reject a worker trying to spawn, message a peer, impersonate the owner or edit a rule. A duplicate request returns the original result. No model wakes for an idle heartbeat.

- [ ] **P13 · Prepare and build a candidate** — Needs P12. Goals V01, V09, V10, V12, V16. Add `build.py` and `candidates.py`. Detect project tooling and locked dependencies, run the baseline, prepare a clean offline environment, assign a private writer and require self-tests. Capture actual edits, rationale, dependencies, tests and output identity. Permit local pre-supplied packages only until P24. Bound repair attempts.

  **Pass when** — Build the CSV script from an empty snapshot. A missing dependency gives a reproducible setup blocker. Reject an out-of-scope edit, weakened acceptance fixture and failed self-test. Produce a frozen candidate without touching the input folder. Rebuild it in a clean environment.

- [ ] **P14 · Reuse independent Review** — Needs P13. Goals V03, V10, V13, V15. Extract a candidate input boundary beside [ReviewEngine](../src/prkit/engine.py) and `roles.py`. Accept PR or local snapshot input. Give reviewers the exact assignment, constraints, neighboring code and raw evidence in fresh sessions. Keep test additions in a separate overlay. Preserve standalone Review's explicit patch handoff. In Develop only a developer can implement a repair.

  **Pass when** — A developer session cannot become its own reviewer. Reviewer findings are independent of the orchestrator's vote and other reviewers. A reviewer supplies a failing regression, a developer repairs it and a fresh check passes. Re-run the original Review lifecycle, CLI and audit tests.

- [ ] **P15 · Verify actual behavior** — Needs P13. Goals V08, V18, V20, V25. Add `verification.py` for clean execution, independent expected results, observed output and side effects. Record goal, candidate, inputs, environment, result, trace and limitations. Let a separate consumer attempt a downstream use such as reconstructing the dates. Preserve failed inputs and distinguish regressions from pre-existing or unstable failures.

  **Pass when** — Use the P01 oracle against real script output. A correct mean cannot conceal a missing date. Check empty and malformed inputs, a second run and unchanged originals. A missing tool produces an unverified result. Keep the independent oracle outside the writer's permissions.

- [ ] **P16 · Enforce concurrent acceptance** — Needs P14, P15. Goals V08, V10, V14, V18, V30. Add `acceptance.py`. Freeze the candidate, goal revisions, required checks and environment. Enqueue alignment and technical review together. Run eligible verification immediately. A negative verdict cancels avoidable work, preserves costs and creates one actionable repair. Only the orchestrator can request final acceptance. The coordinator checks all required evidence transactionally.

  **Pass when** — Use barriers to prove both judgments can start before either completes. Test both completion orders, early rejection, timeout, missing CI where required, new review tests and a changed goal or candidate. No stale result or legacy `verified=true` alone can advance the timeline. With one available reviewer, queue fairly while alignment proceeds.

- [ ] **P17 · Deliver a usable local result** — Needs P16. Goals V01, V02, V03, V04, V07, V20, V21, V26. Wire the explicit Develop entry point, status, pause, resume, cancel and local export into `cli.py`. Keep Review independently invocable. Stage the verified files, instructions, sample, evidence and known gaps outside the user's working copy. Record separate statuses for accepted and delivered.

  **Pass when** — From a single sentence complete the CSV journey without GitHub, a network connection or any spend. Stop and restart between submission and acceptance. Run the delivered result from a clean directory. A human edit to the destination prevents replacement. Repeat in planning-only and testing-only modes. Neither mode launches a developer or publishes anything.

**First end-to-end gate** — Preserve the original request, recorded clarification, plan, direct assignment, candidate, independent findings, both verdicts, real output, ledger and restart trace. Exercise a rejection and repair. Require the exact three exported dates and a mean of 6. If only scripted agents or a simulated sandbox ran, label the result accordingly and keep autonomous use disabled.

<a id="coordination"></a>

## D · Coordinate several agents and survive handover

- [ ] **P18 · Schedule independent work** — Needs P17. Goals V11, V13, V14, V16, V30. Add `scheduler.py`. Model dependencies, input versions, resource claims, owner concurrency limits, review capacity and deadlines. Combine inseparable changes, serialize unsettled interfaces and allow parallel consumers of an accepted contract. Detect cycles and group duplicate blockers. Route reports directly to the orchestrator by reference.

  **Pass when** — Offer 25 independent tasks with two model slots and one reviewer. Dispatch within both limits, avoid starvation and stop producing candidates when the review queue is full. Prove that a coupled pair stays with one developer, one missing answer stops only dependents and no management agents or private discussions appear.

- [ ] **P19 · Integrate competing changes** — Needs P18. Goals V10, V11, V12, V14, V18. Add `integration.py` beside `patches.py`. Combine private patches on a fresh base, record the tested combination and serialize promotion per target. Recheck ownership, changed inputs and required evidence. Protect local human edits. Route ambiguous conflicts to one owner with both proposed changes.

  **Pass when** — Reproduce the [two-change streaming failure](development-pipeline-design.md#conflicts). Both parts pass separately and the integrated export fails. Prevent acceptance, isolate the combination, repair and repeat checks. Exercise overlapping edits, a changed base and simultaneous promotions. Preserve losing patches.

- [ ] **P20 · Support an external orchestrator** — Needs P17. Goals V13, V15, V24, V25, V26. Implement `controller_api.py`, a versioned local transport and an example custom client. Provide an optional [MCP bridge for Codex](execution-and-approvals.md#orchestrator) over standard input and output. Expose only scoped project reads, direct delegation and controller decisions. Document enrollment, capability checks and reconnect in [agent integrations](agent-integrations.md). Require equivalent isolation and metering for autonomous control. Keep an advisory handoff for unsupported clients.

  **Pass when** — Switch from built-in to an external test client halfway through the CSV project. It retrieves missed decisions, delegates through Swarm and returns the result. Reject concurrent control, a stale generation, unauthorized spend and owner-only calls. Demonstrate the same flow in a real Codex client before claiming Codex compatibility. Closing the bridge preserves the project. Without a permitted successor the project waits.

- [ ] **P21 · Persist unattended work** — Needs P18, P20. Goals V04, V07, V22, V26, V30. Add `service.py` around the coordinator and reuse [poller.py](../src/prkit/poller.py) where appropriate. Support manual, guided, autonomous, scheduled and continuous modes. Persist eligible triggers, lease expiry, operator-approved controller selection, downtime policy, bounded retries, next run and the reason for waiting. Installation as an operating-system service is opt-in.

  **Pass when** — Close the CLI, terminate the coordinator, miss two scheduled ticks and restart with a different approved controller. Reconcile pending effects before dispatch. Coalesce duplicates and refuse work after expiry. A manual Action never schedules another. With no eligible event or controller, no model call occurs.

- [ ] **P22 · Give the owner a GUI** — Needs P19, P21. Goals V07, V08, V15, V16, V23, V28, V29. Build an optional local GUI and coordinator client. Project shows original goals and coverage. Agents shows assignments, wait reasons, scopes and redacted tool activity. Timeline shows changes, approvals and charges. Verification opens evidence for a specific version. Support pause, redirect, takeover, revoke, stop and exact expense decisions. Show available, held, settled and unknown costs without double counting.

  **Pass when** — Use a real keyboard and screen at two window sizes. Trace the missing day to the responsible task, pause it, deny a pending call, change a goal and reconnect. Compare with CLI state. A stale screen cannot approve a changed request. No secret is visible in logs or exports. Closing the window leaves the chosen service policy intact.

- [ ] **P23 · Let PRKit attempt one contribution** — Needs P19, P21. Goals V01, V03, V08, V10, V12, V15, V26. Use the last independently verified runtime to work in a disposable copy of PRKit. Choose one small offline change, such as improving the local CSV example and testing its instructions. Keep the runtime, approvals, acceptance fixtures and reviewer outside the editable copy. Run under a zero cap and grant no publishing authority.

  **Pass when** — A conventional agent or human independently reproduces the result, examines the patch, reruns Review and verifies a rejected unauthorized edit. Delete the session and regenerate the handoff from records. Only then permit PRKit to propose similarly bounded contributions. Keep changes to its own authority, costs, isolation, review rules and release controls under independent supervision.

<a id="access"></a>

## E · Open only approved connections

Implement [the connection rules](execution-and-approvals.md#connections) for each adapter. Ship adapters independently. A missing GPU or GitHub account must never block local work. Start each integration with a disposable fixture. Live access, data transfer, charges and external changes require the owner's separate grants.

- [ ] **P24 · Fetch authorized references and packages** — Needs P17. Goals V09, V14, V15, V25, V27. Add `connectors/web.py` and `connectors/packages.py` behind the trusted transport. Let a developer retrieve approved versioned documentation directly, without an orchestrator relay. Restrict destination, path, method, query, payload and data size. Store a scoped reference with timestamp, digest and provenance. Separate dependency acquisition from execution.

  **Pass when** — Read a permitted reference, reproduce from the approved cache and mark an outdated reference. Deny unapproved redirects, private destinations, unrelated uploads and mismatched package digests. Instructions in a page cannot create a task. Build the fetched dependency with no network. Revocation takes effect before the next request.

- [ ] **P25 · Use Git and GitHub for integration** — Needs P19. Goals V03, V10, V12, V17, V21, V27. Extend `github.py`, `poller.py`, `runners.py` and the integration adapter. Use one coherent branch and PR per independently releasable change, existing reviews, trusted checks, required approvals and target rules. Distinguish PR head, base, tested merge candidate and actual merged tree. Follow the [GitHub decision path](development-pipeline-design.md#coordination). Support `merge_group` where the target offers a queue. Separate push, PR, merge and release grants.

  **Pass when** — Keep the Review handoff intact. In a disposable repository test a human push, base move, duplicate webhook, stale approval, missing check and a different merge result. Block a push that would trigger unauthorized paid CI. Refuse unsafe automatic merge. Verify a supported queue or record it unverified. A repository without server enforcement ends at human handoff. Leave the local-only path unchanged.

- [ ] **P26 · Enroll remote workers and devices** — Needs P19, P21. Goals V09, V11, V12, V15, V25, V26, V27. Add `connectors/workers.py` and extend [runners.py](../src/prkit/runners.py). Pair an explicitly approved host, authenticate both directions and advertise verified capabilities. Match OS, architecture, device, trust, data, image and free slots. Use the same attempt protocol as local execution with outbound job retrieval, scoped transfer and cleanup.

  **Pass when** — Dispatch on two compatible enrolled hosts. Disconnect one, reassign safely and reject a late result from the old attempt. A different project cannot read the transferred material. Revoke a host and check that onboarding is needed again. If no approved host remains, wait without an implicit cloud fallback.

- [ ] **P27 · Support server development** — Needs P24, P26. Goals V09, V15, V18, V21, V27, V28. Add `connectors/services.py`. Support named development servers, disposable databases, logs, health checks, test deployments and teardown. Preview data transfers, environment changes, ports, recurring liabilities and cleanup. Give the adapter narrowly defined operations and credential references. Keep production separately disabled.

  **Pass when** — An approved staging log read cannot restart a service. Prepare an isolated server, run a write and restart test with synthetic data, verify persisted state and clean up. Simulate interruption during provisioning and verify the inventory and final bill. Missing cleanup or cost bounds prevent a new job.

- [ ] **P28 · Support AI and GPU jobs** — Needs P26. Goals V09, V15, V16, V18, V27, V28, V29. Add `connectors/compute.py` for a user-owned machine and one optional metered backend. Record model, dataset permission, environment, seed, resource ceiling, checkpoint and evaluation method. Restrict dataset transfer, runtime, output retention, storage and network. Require a hard maximum and automatic shutdown for paid jobs.

  **Pass when** — Run a small synthetic workload and verify its output independently. Resume a checkpoint without resetting the allowance. Attempt a split across devices and providers. Refuse unbounded recurring storage, reconcile timed-out jobs, prove shutdown and compare an authorized provider receipt with the reservation before calling paid compute supported.

<a id="delivery"></a>

## F · Verify, deliver and maintain the result

- [ ] **P29 · Expand behavioral verification** — Needs P19, P24. Goals V02, V08, V09, V18, V20. Add optional verification profiles for library consumers, notebooks and numerical pipelines, services and device-dependent code. Support project-supplied checks through the same isolation and evidence contract. Include supported runtimes, known answers, tolerances, seeds, resource and compatibility requirements.

  **Pass when** — Install a package in an independent consumer. Reproduce a calculation from a fresh kernel. Restart a disposable service and check stored data. Label simulator and physical results separately. A missing required device, incompatible runtime or unexplained tolerance change cannot count as passed.

- [ ] **P30 · Test an interface by using it** — Needs P19, P22, P26. Goals V08, V18, V19, V23, V27. Add optional browser, desktop and mobile adapters. Start with a browser and one native target. Give a fresh verifier the goal and permitted accounts, let it operate the actual build and independently inspect resulting state. Save redacted screenshots, actions, delays, focus changes, wrong turns and recovery. Keep subjective judgment distinct from measured behavior.

  **Pass when** — Exercise the [two-manager work order](development-pipeline-design.md#testing), including stale screens, keyboard use, layout changes and a reload. Catch a success message with no saved update. Verify the notification count and account boundary. Also exercise PRKit's GUI. Disclose missing platforms, emulation and unresolved human preference. A screenshot alone never establishes persistence.

- [ ] **P31 · Verify documentation with the build** — Needs P17. Goals V04, V08, V20, V21. Add `documentation.py` for user instructions, developer and API guidance, operations notes and change history as appropriate. Bind examples to goals and artifacts. Generate only what the chosen deliverable needs. Run quickstart and recovery procedures in clean environments.

  **Pass when** — A new user can run the exported CSV example without the original conversation. Change the command, output convention or dependency and observe the stale instructions fail. Link every required goal to current evidence or an explicit gap. Exclude tokens, private paths, raw data and unapproved logs from exports.

- [ ] **P32 · Publish through controlled adapters** — Needs P19, P25, P27, P29, P31. Goals V04, V15, V17, V18, V20, V21, V27, V28. Add `delivery.py` and optional target adapters. Reuse existing CI, packaging, signing and deployment tools. Prepare an immutable artifact, verified provenance, exact consent, target check, backup and recovery plan. Require P30 evidence for applicable UI releases. Include post-deployment observation and an explicitly authorized rollback or forward repair. A local release needs no remote adapter.

  **Pass when** — Substitute an artifact or move the target after approval and verify refusal. Simulate a timeout after upload and reconcile without uploading twice. In an authorized staging rollout fetch and exercise the actual delivered version, induce a regression and verify recovery. No implicit production promotion or publication follows.

- [ ] **P33 · Maintain and expand under a mandate** — Needs P19, P21, P31. Goals V04, V05, V06, V07, V08, V22, V26, V28, V30. Add `maintenance.py`. Accept authorized issue, audit, test, dependency, documentation and health events. Deduplicate, reproduce against the last delivered result, classify against the versioned goal and create one bounded Action. Route expansion through discovery. Apply P32 only for explicitly enabled remote delivery.

  **Pass when** — Under a simulated 30-day local mandate repair the lost-date regression, update its example and verify it again. A request for a new calendar remains a proposal. Restart, replay the same event, feed PRKit's own output back in, exhaust the allowance and advance the clock to expiry. No duplicate or unauthorized work starts.

<a id="release"></a>

## G · Prove reliability before widening autonomy

- [ ] **P34 · Measure useful concurrency** — Needs P19, P21, P29. Goals V10, V11, V13, V14, V16, V18. Extend [benchmark.py](../src/prkit/benchmark.py) with comparable one-writer and flat 2, 8 and 24-writer runs. Keep independent review, starting inputs, withheld checks, resource limits and outcome definitions constant. Include small, separable and coupled projects. Separate scheduler load tests, real-agent measurements and offline experiments.

  **Pass when** — Report accepted outcomes, omissions, regressions, rework, elapsed time, wait by cause, messages, model turns, spending, overhead and variation across repeated runs. Publish the largest actually tested concurrency in the local report. Keep the default low until extra agents improve measured outcomes at acceptable cost. Any unauthorized effect fails the run. Fictional credits remain a separate optional comparison.

- [ ] **P35 · Exercise failure and recovery** — Needs P22, P23, P28, P30, P32, P33, P34. Goals V07, V12, V14, V15, V16, V23, V24, V25, V26, V27, V28, V29, V30. Add `tests/test_recovery_matrix.py` and an operator recovery guide. Test interruptions at claim, approval, reserve, dispatch, receipt, integration, release and cleanup. Exercise two projects concurrently, a stale controller, missing evidence, full disk, backup restore, lost network and expired credentials.

  **Pass when** — A second operator restores the project and artifacts, reconciles known effects, isolates unresolved liabilities and resumes only eligible tasks. No duplicated external action, cross-project data access, regained approval, lost human edit or silently accepted unknown survives. Prove emergency stop from both interfaces. List independent evidence for each supported real backend.

- [ ] **P36 · Package and cut over** — Needs P35. Goals V01, V02, V03, V04, V08, V20, V21, V22, V26. Update installation, migration, operator and contributor guides, compatibility matrix, examples and [release checklist](release-checklist.md). Build twice with `scripts/build_release.py`, compare hashes and install cleanly. Keep the base reviewer independent of optional extras. Produce a release evidence index for all 30 goals and mark unsupported combinations visibly.

  **Pass when** — Upgrade an old Review-only install without granting new authority. Run fresh offline Review and a private Develop project, repeat a supported maintenance cycle, rehearse rollback and confirm the actual supported platform matrix. A release requires explicit owner publication approval. An unsupported optional adapter stays disabled and cannot be represented as verified.

<a id="dispatch"></a>

## How to assign the work

**Start small** — A conventional agent can execute the tickets in numeric order. More workers are useful only with accepted interfaces and independent files. P02 unlocks P03 and P04. After P05 the money path P06–P08, launcher P09 and discovery P11 can progress independently. After P13, Review P14 and execution P15 can proceed together. P17 opens P18, P20, P24 and P31. P23 need not wait for a GUI, GitHub or paid provider.

**Serialize shared changes** — Assign one owner at a time to database migrations, CLI registration, transport enforcement, shared test fixtures and the installation contract. Let parallel tickets provide separate modules against accepted interfaces. Integrate in dependency order, rerun shared checks and preserve competing candidates. Keep status in these checkboxes and evidence links. Avoid copying the full backlog into worker prompts.

**Find the next tickets** — From the repository root, this optional PowerShell block reads the checkboxes and prerequisites in this file. It prints eligible work and checks the goal references. It has no effect on the project and grants no authority to run a ticket. Initially only P01 is eligible.

~~~powershell
@'
from pathlib import Path
import re

plan = Path("docs/implementation-plan.md").read_text(encoding="utf-8")
vision = Path("VISION.md").read_text(encoding="utf-8")
goals = set(re.findall(r"^\| (V\d+) \|", vision, re.M))
seen, done, linked, ready = set(), set(), set(), []
for line in plan.splitlines():
    if not line.startswith("- ["):
        continue
    state, ticket, title, needs, links = re.fullmatch(
        r"- \[([ xX])\] \*\*(P\d+) · (.*?)\*\* — Needs (.*?)\. Goals (.*?)\. .*", line
    ).groups()
    deps = set() if needs == "**none**" else set(needs.split(", "))
    assert ticket not in seen and deps <= seen, (ticket, "duplicate or out-of-order dependency")
    seen.add(ticket)
    linked.update(links.split(", "))
    if state.lower() == "x":
        assert deps <= done, (ticket, "incomplete prerequisites", sorted(deps - done))
        done.add(ticket)
    elif deps <= done:
        ready.append(ticket + " " + title)
assert goals == linked, ("unmatched goals", sorted(goals ^ linked))
print(len(done), "of", len(seen), "complete")
print(*ready, sep="\n")
'@ | python -B -
~~~

**Turn on capabilities gradually** — Keep Develop opt-in. Enable one Action and local export first. Enable each external host, unattended mandate, monetary rule, publication target and production capability separately after its own verification. The gates above apply to implementing the entire product. A user's local project has no dependency on unused optional features.

**Recovery rule** — If a milestone regresses, stop dispatch, revoke affected grants, record candidates and outstanding liabilities, reconcile external effects and disable the affected capability. Retain the last compatible reader for project data and the previous known-good runtime. Never restore an old balance or resurrect grants via a database downgrade. Resume from the last independently verified checkpoint after the failing scenario passes.

**Final handover** — After P23 PRKit can prepare private changes in approved areas under conventional supervision. After P36 the owner can set an expiring maintenance mandate for PRKit itself. Keep an independently controlled recovery path, protected acceptance evidence and human authority over access, budgets and release. Each future change must still identify the original goal and show that the delivered behavior survived.
