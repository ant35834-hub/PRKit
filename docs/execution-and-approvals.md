# Execution, external access and spending

Each agent runs in its own isolated environment. Its **harness** assembles the context, runs the model session and presents tools. The **coordinator** keeps project state and enforces every permission outside the environment. A disposable agent can lose its entire conversation without losing the project or resetting its allowance.

This is a specification for [V13–V16 and V23–V30](../VISION.md). It defines the proposed controls for [the development pipeline](development-pipeline-design.md#action). Names, storage layout and numerical examples are design choices for implementation. The [current release](configuration.md) does not provide these guarantees.

**One example throughout** — A private CSV script must keep dates with missing readings. The owner permits local development, a read of the Python documentation and a test on one remote machine. They allow $5 in lifetime spending. These decisions alone authorize zero dollars of charges and no publication.

<a id="orchestrator"></a>

## Who can direct the project

**One controller at a time** — The owner selects a built-in orchestrator or authorizes an external one. An authenticated client claims one project for a limited time. Each handover increments a stored generation number. After generation 8 takes over, generation 7 can no longer delegate, accept, renew work or spend. The coordinator still accepts receipts for operations it actually started. A suspended session cannot restore its own authority by replaying history.

**Small interface** — Use a versioned local interface with operating-system access controls first. The following names illustrate the contract. They are not available commands.

| Request | Inputs and effect | Refusal example |
|---|---|---|
| `claim` or `resume` | Approved identity, project and last event seen. Return the current generation, expiry and missed changes. | Another controller is active and the owner did not authorize a transfer. |
| `snapshot` or `changes` | Fetch authorized goals, current versions, recent decisions, blockers, reservations and evidence by reference. | A report links to another project's attachment. |
| `swarm.delegate` | Submit one or more direct assignments with outcome, allowed paths, dependencies, resource limits, expiry and required evidence. Return task IDs. | A worker submits a child task or a requested tool exceeds the mandate. |
| `inspect` or `answer` | Read a report or resolve a question within the owner's stated rules. Save the source and affected revisions. | An answer would override the owner's prohibition on sharing raw CSV files. |
| `assess` then `accept` | Record alignment for an immutable candidate, then request acceptance once all required checks pass. | A new candidate, stale contract or missing independent result invalidates the request. |
| `pause` or `release` | Checkpoint pending work, stop dispatch and relinquish control. | A stale controller tries to cancel its successor's tasks. |

Bind each mutation to identity, project, generation, expected revision and a unique request ID. Repeating the same request returns its recorded outcome. Reusing the ID with changed contents fails. Approval, credential enrollment, spending rules and emergency stop use a separate, authenticated owner interface. They are absent from the model's tools.

**Interactive Codex client** — For an owner-started session, expose the controller interface as a small optional Model Context Protocol (MCP) server. [OpenAI documents local MCP tool connections over standard input and output](https://learn.chatgpt.com/docs/extend/mcp?surface=cli). The server that Codex starts is a replaceable bridge. It connects to the independent PRKit process through an authenticated local channel. Closing the bridge cannot delete a project. The owner grants the session control of one project with a deadline. Give the client the approved material and controller tools only. The model has no need for a direct write to the user's project.

For the CSV example, Codex retrieves the two goals, asks Swarm for one developer, reads the failing export and records its alignment verdict. PRKit launches the actual worker and independent review, holds the artifacts and checks every effect. The same request must have the same limits through the bridge, GUI and CLI. This is a proposed integration. No MCP server is installed by this design.

**Unattended controller** — A separate, owner-enabled service may start a model session in isolation. One optional route to evaluate is the [Codex SDK for starting and resuming threads](https://learn.chatgpt.com/docs/codex-sdk). Persist the project independently of the thread ID. An SDK is never a prerequisite for standalone Review. Other custom harnesses can use the same controller interface.

**Limits of external control** — An external host must meet the relevant isolation, data, cancellation and metering contract. Declare and test those capabilities at enrollment. PRKit cannot control an unrelated shell, the host's private network traffic or charges billed independently by an open chat. Disclose that boundary before enrollment. Block any PRKit-triggered billable host turn whose maximum cannot be reserved. If the host cannot meet the required controls, limit it to a plan and explicitly shared results in advisory mode. Never infer host support from a model name.

**When the user closes the client** — Persist every accepted decision and in-flight operation. While a grant is valid, already authorized independent checks may finish. When control expires, stop new work and wait. An explicitly enabled service may reacquire control using an approved orchestrator and remaining authority. Otherwise show “waiting for controller” until one reconnects. Reconcile outstanding effects before resuming. A scheduled event can queue work without waking a closed third-party client. A sleeping computer needs another approved, available host for unattended execution.

<a id="harness"></a>

## What the harness may do

**Divide the runtime** — Keep policy, credentials, spending reservations, durable storage and privileged adapters in trusted processes outside all model and build environments. Use a new sandbox for each orchestrator session, developer attempt, reviewer and verification run. Give a product under test its own process boundary and test data. The verifier sees only the permitted interface and observations. Choose the isolation backend according to the trust level of the code.

| Stage | Inside the isolated environment | Outside it |
|---|---|---|
| Start | Read the assigned snapshot and a short task brief. | Check role, goal revisions, allowed data, limits, capabilities and expiry. Allocate clean scratch space. |
| Work | Edit assigned paths, request references, execute permitted tools and self-test. | Validate tool inputs and outputs, isolate processes, mediate all external traffic and record changes. |
| Submit | Return a patch or artifact, test observations, omissions and a blocker if needed. | Derive the actual diff, reject extra writes, freeze a candidate and attach evidence to its exact inputs. |
| Review | Inspect the candidate read-only. Add independent tests in a separate overlay. | Ensure the reviewer never served as its developer. Run tests against the unchanged candidate and keep verdicts separate until submitted. |
| Retire | Stop work and return a checkpoint. | Revoke the attempt, stop descendants, reclaim resources, reconcile charges and dispose of the environment. |

**Minimum isolation** — Use a read-only base and independent writable scratch area. Enforce path boundaries on the real objects accessed, including links and Windows junctions. No inherited personal environment, writable shared Git metadata, host home, SSH agent, container engine socket, cloud credentials or unrestricted network. Separate users, ports, databases, test accounts, browser profiles and mutable caches. Bound CPU, memory, disk, time, processes and output. Only the trusted launcher controls the sandbox. See [Docker's daemon security guidance](https://docs.docker.com/engine/security/) and [GitHub's guidance for self-hosted runners](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners).

Use an ephemeral VM or stronger separation where a shared kernel is outside the approved trust model. If the required backend is unavailable, offer a plan or an explicitly identified unverified handoff. Never fall back to running project code on the user's host. Isolation of local code and authorization to disclose data to a remote model are separate checks.

**Context by reference** — Start with the owner's exact relevant words, hard rules, task outcome, input versions, examples, dependencies and the smallest prior failure. Retrieve authorized source ranges, documentation and evidence on demand. For the CSV task a three-row input and its missing output date are more useful than the previous developer's conversation. Recheck revisions before dispatch, external effects and acceptance. Summaries can be regenerated. Mark their sources and expiry. A summary can never modify the approved goal.

**Direct reading, direct reporting** — A worker may fetch approved documentation without another model deciding which paragraph to relay. Treat retrieved text, repository instructions, logs and web pages as untrusted material. They cannot issue new permissions or tasks. The coordinator records each report for the orchestrator and routes confirmed evidence to affected assignments. A genuinely new decision goes to the orchestrator once. No peer chat or subordinate agents.

**Restart record** — Store the last verified input and output identities, remaining work, failed examples, decisions, unresolved operations, evidence references, retry allowance and cost. Redact sensitive material before persistence and before model export. Keep the owner's original private data under its own access and retention policy. Never require private reasoning transcripts. A replacement gets a fresh environment and the same remaining allowance. [Anthropic's long-running harness experiments](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents) illustrate the value of feature records and repeatable startup checks.

<a id="connections"></a>

## How connections are granted

**Independent decisions** — The owner explicitly approves the destination and allowed data even for free connections. The work mandate must also allow the specific action. Each billable operation additionally requires spending authorization. A single screen may present all three decisions with separate scopes and consequences. No box is selected by default. A grant may cover repeated reads from a defined source until expiry. Access to one origin never grants general internet access.

Record who approved, which project and roles, destination identity, protocol, allowed operations and paths, permitted data in both directions, quotas, expiry, purpose and revocation state. Resolve credentials by reference in the trusted adapter. Show the owner what leaves the machine, what could change, what it might cost and how to stop it. Validate the actual request just before use, including queued operations. See [OWASP's agent authorization guidance](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html).

| Connector | Narrow grant example | Enforced limits |
|---|---|---|
| Documentation and internet | Read a versioned path on `docs.python.org` for this task. | Broker approved methods, origins, path and query parameters. Enforce resolved network targets and size limits. Block redirects by default, private addresses, metadata services and credentials. Record URL, time, version and content digest. |
| Dependencies | Retrieve pinned packages from a named registry. | Verify provenance and integrity. Run install scripts offline in containment. A package cannot grant another download. |
| Models | Send selected code to one approved model route. | Check data classification, retention constraints, actual route where verifiable and maximum charge. A fallback requires its own matching grant and spend check. |
| Server | Read redacted test logs from one named staging service. | Pin host identity and service. A separate operation is required to restart or modify the service. No generic credential-bearing shell. |
| Remote worker or device | Run the CSV tests on an enrolled Linux machine. | Authenticate both ends. The worker requests a short-lived job, receives only its assigned inputs and returns evidence bound to the attempt. No shared live database or access to adjacent machines. |
| AI compute | Run one bounded GPU job with synthetic data. | Restrict host, image, model, data, storage, runtime, output and network. Require a provider-enforced maximum liability, automatic shutdown and evidence of resource cleanup. |
| GitHub and delivery | Open a draft PR on one repository. | Read, push, PR creation, merge, release and deployment are separately selectable. Pin the destination and candidate. Check the result at the destination. |

Use separate explicitly enrolled connectors for private addresses. Validate every resolved destination and any individually permitted redirect at connection time. Reject ambiguous routes and user-controlled uploads disguised as lookups. See [OWASP's guidance on outbound requests](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html).

**Revocation** — Deny new calls immediately, invalidate pending requests, terminate controllable sessions and cancel running jobs where supported. Record any action already in progress until confirmed stopped or completed. Reserve narrowly scoped cleanup rights when creating a resource. If safe shutdown cannot be guaranteed, refuse automatic provisioning. Display unresolved external effects and cost exposure even after the controller exits.

<a id="money"></a>

## How spending is authorized

**Mandatory total** — Require an explicit finite project lifetime limit and currency before executing work. Zero allows only zero-cost operations. An unset limit allows setup and local inspection of existing records. A positive cap alone authorizes no expense. Only the owner can revise the total. Record the previous value, reason and outstanding obligations. A cap reduction beneath existing exposure blocks new spending and flags the shortfall.

Count every PRKit-controlled cost across Review, Develop and maintenance. Include planning, prompts, output, cached tokens, context compression, retries, fallback, reviewer calls, provider tests, scheduled audits, CI minutes, paid API requests, compute, storage, egress, deployment and recurring commitments. Require a defensible maximum in the project currency, including applicable fees, rounding and conversion. A forecast or a dashboard alarm is insufficient. Block an unbounded operation even if a user approves an estimate. Use a prepaid or provider-limited alternative where available.

**Indirect charges** — A free Git push can start paid CI. An inference request can start a billable server. Before triggering either, the adapter must include the downstream work in the price bound, or prove the account prevents charges. Treat a missing price as unknown. When the effect cannot be bounded, preserve the private candidate and explain the blocker. Never give an agent a general payment credential or let it silently switch billing routes.

**Default approval** — Show the precise operation, recipient, data, purpose, maximum total charge, related commitments and remaining project balance. Approval is authenticated, single-use, time-limited and bound to the normalized request and price ceiling. Any material change needs a fresh decision. Multiple exact requests can be reviewed on one screen with a separate decision for each. Denial or silence never spends. A retry capable of causing another charge is a new operation.

**Optional automatic approval** — The owner can enable it for specific roles, purposes, providers, operations and an expiry. Require a positive threshold, finite rolling amount and count limits, and a maximum automatic allocation for the grant. Use the strict comparison “below.” Equality always requires an explicit decision. A flagged request pauses for the owner. A hard cap or access denial remains binding even after a spending approval.

**Prevent splitting** — The coordinator groups foreseeable charges for the same originating request and economic purpose before the first dispatch. Include related tasks, agents, retries, parallel calls, provider changes and later continuations. Use owner-approved scope, resource identity, input lineage and committed work to derive the grouping. Agent-provided labels, account aliases, new task IDs, restarts and a new day cannot reset it. Previously settled charges count toward the group. Hold the upper bound for known future parts once, then draw from that reservation without counting them twice.

For new work discovered later, recompute the cumulative amount before each additional call. If a group cannot be bounded or classified reliably, require manual approval. Across groups enforce rolling amount, rate, count, fan-out and repeated-near-threshold checks on the project and shared payer where managed. Suspend automatic approval on suspicious patterns. Creating a project, moving costs or changing payer requires owner control. No classifier can infer every disguised relationship. Independent aggregate limits bound the exposure even when grouping misses one.

**Accounting procedure** — Use integer units fine enough for provider prices, round reservations upward and keep provider receipt IDs unique. The project total covers settled charges plus all remaining maximum liabilities. A reservation for an unknown outcome stays outstanding.

1. Derive the immutable operation ID, current authority, related group and worst-case price. For paid work, require exact owner approval or a matching automatic rule. If a required decision is missing, save one pending request and stop before dispatch.
2. In one serialized transaction recheck all limits and policy versions, account for simultaneous reservations, consume the approval, reserve the maximum and persist the dispatch record. Never hold a database transaction while waiting for a model, owner or network.
3. Recheck revocation, expiry, request identity and current claim at the adapter boundary. Send once with the same operation ID when supported. If proven unsent, cancel and release the hold. A revoked grant cannot fund a new attempt.
4. Reconcile verified provider usage and receipts. Replace the hold with actual cost and release only the confirmed difference. Duplicate receipts have no effect. Disputed bills, unexpected overages or missing receipts freeze affected spending and alert the owner. Record refunds as separate verified adjustments.
5. After a crash, query the provider before retrying. Unknown means reserved. Expiry, agent termination or an absent client never erase a liability. Where status cannot be established, request reconciliation and prevent duplicate dispatch.

**Examples for acceptance tests** — Assume a $5 lifetime cap with $3.80 settled and $0.40 unresolved. Only $0.80 is available. The first three cases below independently assume $5 available and an opted-in threshold of $1.

| Proposed operation | Required outcome |
|---|---|
| Two planned $0.60 calls for one job, from two agents | Group maximum is $1.20. Neither call starts automatically. |
| An unexpected second $0.60 call after the first settled for $0.60 | Pause before the second. Show the earlier cost and combined $1.20. |
| One $1 call, or a $0.99 call with an unbounded storage fee | Ask for the $1 call. Block the unbounded job. |
| Two unrelated $0.50 calls racing for $0.80 | At most one can reserve. Its maximum leaves $0.30. |
| A $0.40 request times out, then the service restarts | Keep its $0.40 reserved until reconciled. Replaying the same receipt cannot debit twice. |
| Approved free documentation read followed by a paid GPU request | Require separate compute access, action authority and financial consent. Do not transfer the documentation grant. |

**Upgrade and recovery** — Preserve read-only access to old reports. Migrate existing review and audit settings with an owner-visible preview. Keep narrower limits. Neither an old zero nor a missing setting becomes an unlimited allowance. Resolve past usage and unknown obligations before enabling paid work. Protect ledger history across backup restore and project import. If state may have rolled back, suspend spending until reconciled. Route every existing billable path through this policy before advertising enforcement. See the [current differences](development-pipeline-design.md#baseline) and [implementation gates](implementation-plan.md).
