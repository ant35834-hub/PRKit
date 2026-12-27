# PRKit development and coordination design

PRKit should let someone describe a change, decide how much control to delegate and receive working code with evidence that it does what they asked. A single local file can be a finished project. A published service is another possible outcome.

**Source of intent** — The [30 product goals](../VISION.md) define what users should be able to do. This document records the agreed product architecture. The [execution and approval rules](execution-and-approvals.md) specify how to enforce it. The [implementation plan](implementation-plan.md) assigns delivery order and acceptance evidence. See the [implementation baseline](#baseline) for what exists today.

**Product boundary** — PRKit owns the persistent project, Review, Develop, automation and user interface. Swarm is the tool the orchestrator uses to delegate work. A single invocation may finish in seconds. The project can survive many invocations, machines, model replacements and maintenance intervals. An existing agent in a custom harness can direct the same project through a constrained adapter.

**Three distinct responsibilities** — The owner sets goals, access, spending and autonomy. One active orchestrator interprets the goals and decides what to delegate or accept. The coordinator is ordinary software that records state, schedules work, validates evidence and enforces authority. Neither a model nor the Swarm tool can grant itself permission.

**What a user could ask** — “Update my script to handle missing readings. Work locally, keep all dates and don't spend money. Stop with a working copy.” The same system should understand “Take the next approved issue, open a PR and tell me when the actual workflow passes. Don't merge.” Both are complete instructions if the necessary local tools and permissions already exist.

**Decision status** — The product behavior below is agreed. Package boundaries, protocol names, example thresholds and ordering within the plan are engineering recommendations. The experiments are evidence about specific examples only. No runtime changes are implied by this document.

[Decisions](#decisions) · [GitHub and coordination](#coordination) · [The OpenAI experiment](#eim) · [Communication protocol](#protocol) · [Conflicts and recovery](#conflicts) · [Agent economics](#economics) · [User control](#control) · [Runtime and cost](#runtime) · [Testing](#testing) · [Delivery and upkeep](#delivery) · [Implementation map](#baseline) · [Experiments](#experiments) · [Replay](#replay)

<a id="decisions"></a>

**Agreed product choices** — These decisions apply to both a single local script and larger, distributed work.

| Product decision | Chosen direction | Reason |
|---|---|---|
| 1. What counts as a project? | A goal, a set of inputs, rules, evidence and a chosen end state. Support a folder without Git, an existing checkout or a new empty workspace. | Requiring a PR excludes a personal script and makes local work depend on a hosting provider. |
| 2. How do people enter? | Two visible entries, **Review** and **Develop**. Both use the same underlying capabilities. Let users enter at any stage and stop after any permitted output. | Two engines would diverge on privacy, cost and what a passing test means. A single compulsory wizard would burden reviewers. |
| 3. Who coordinates? | One replaceable orchestrator delegates to individual agents through Swarm. No team leads, peer messaging or secondary delegation. | Avoid repeated interpretation. Scheduling, context lookup, rights and cost enforcement stay in ordinary software. |
| 4. How do agents share knowledge? | Each agent reads the relevant approved facts, examples, references and checks. Every report goes directly into the orchestrator's project inbox. | Keep one authority for meaning while allowing direct retrieval of exact data. |
| 5. Where does code run? | Start locally with separate disposable harnesses. Add approved server, internet, device and remote compute connections. | The same permissions and accounting apply wherever an operation runs. |
| 6. When can PRKit act alone? | Only within scoped, expiring mandates. Access is opt-in. Money requires a finite total and approval by default. | The frequency of updates, timing of work, permission to connect, authority to act and permission to spend are independent decisions. |

**Single organizing rule** — When a part of the code relies on another part behaving a certain way, record the smallest example that would prove that assumption wrong. Use that relationship to decide what can run in parallel, whose work may be stale, which test to run and who should hear about a failure. One relationship does four jobs.

**Trace each goal to evidence** — The map below is a design index. Actual coverage comes from observations on a specific version. Generate the live view from existing work and test records so nobody has to maintain a second checklist.

| Owner goals | Where the design addresses them | A failure the verification should detect |
|---|---|---|
| V01, V02, V03, V04 | [Entry points](#control) and [local outcomes](#coordination) | A personal task unexpectedly requires a server, or review starts a development run |
| V05, V06, V07, V08 | [Discovery and steering](#control) and [versioned decisions](#protocol) | A requirement is silently dropped or an assumption promoted without authority |
| V09, V10, V17 | [GitHub workflow](#coordination), [setup](#runtime) and [review coverage](#baseline) | A change is accepted against a different tree from the one tested |
| V11, V12, V13, V14 | [Communication](#protocol), [concurrent changes](#conflicts) and [experiments](#experiments) | A worker acts on a stale decision, loses a human edit or repeats a peer's work |
| V15, V16 | [Runtime permissions and spending](#runtime) and [economic alternatives](#economics) | A retry expands its access or recovers a spent allowance |
| V18, V19 | [Real execution and independent use](#testing) | The screen reports success although persisted state is wrong |
| V20, V21, V22 | [Delivery and maintenance](#delivery) | Published examples fail, or a maintenance task adds an unapproved feature |
| V23, V24, V25, V26 | [Orchestration and GUI](#control), [harness and recovery](execution-and-approvals.md#harness) | A replacement model loses a decision or two controllers dispatch at once |
| V27, V28, V29 | [Connections](execution-and-approvals.md#connections) and [spending](execution-and-approvals.md#money) | An unapproved connection starts a paid job, or fragmented charges bypass consent |
| V30 | [Action lifecycle](#action) | A rejected change is accepted while its other checks are still running |

<a id="action"></a>

**One Action** — An Action is one bounded cycle toward selected goal IDs. It begins on a manual request, an approved schedule, an eligible event or continuation under a mandate. The orchestrator chooses the next ready set of tasks and any permitted repairs. Completion produces an accepted milestone, a documented blocker or a stopped checkpoint. A new cycle requires the user's selected continuation policy. A tool call or file edit is an operation within a cycle.

~~~mermaid
flowchart TD
  U["Owner goals, permissions and finite budget"] --> O["One active orchestrator"]
  O --> S["Swarm dispatch through the coordinator"]
  S --> W["Independent writers in isolated workspaces"]
  W --> P["Self-tests and immutable candidate"]
  P --> A["Orchestrator checks vision alignment"]
  P --> R["Independent reviewers inspect logic and add tests"]
  P --> V["Verifiers exercise the integrated result"]
  A --> G{"All required evidence current?"}
  R --> G
  V --> G
  G -->|Yes| T["Record acceptance and advance project timeline"]
  G -->|No| H["Hold, repair or ask the owner"]
  H --> O
  T --> B["Stop at chosen boundary or request separate delivery"]
  B -.->|Authorized next Action| O
~~~

**Parallel decisions** — Freeze the candidate and input revisions before starting alignment and independent review at the same time. Start available integrated checks immediately and repeat the affected checks if a reviewer supplies another test. Keep verdicts independent. On rejection, stop avoidable work, preserve evidence and reconcile costs. A worker's self-test does not count as review. A reviewer can write a failing test, never the implementation it judges. A verifier observes the delivered behavior. The orchestrator alone decides alignment and final acceptance, with no override of a required failure, missing proof, expired grant or moving target.

**Distribution rule** — For 25 cleanly separable tasks, create 25 assignments directly, run only as many as the user, resources and review queue permit, and prioritize work that unblocks others. Give each an explicit outcome, file and tool limits, versioned inputs and handoff condition. A settled interface allows parallel consumers with substitutes. An unsettled interface requires an earlier decision or sequential work. Combine inseparable changes under one developer. The coordinator applies backpressure when review falls behind. No task can recruit a subordinate.

<a id="coordination"></a>

**Use GitHub for shared work** — On a GitHub project, put the outcome in an issue if it needs tracking, the implementation on a branch, the discussion on the pull request, the tests in existing CI and the merge behind GitHub's own rules. Keep the repository usable by an ordinary human contributor with no PRKit installation. These are proposed integrations for explicitly enrolled projects.

| Which system owns the fact? | What to use | What PRKit should avoid duplicating |
|---|---|---|
| User intent and permission | Owner-approved requirements and tests in versioned files when appropriate. Operator-controlled grants outside the proposed changes. | A bot comment or an untrusted file cannot authorize itself. |
| Shared scope and priority | Existing GitHub Issue, optional sub-issues and [blocking relationships](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/creating-issue-dependencies). Link a milestone or Project if the team already uses it. | A second backlog. Do not open an issue per tool call or expose private design discussions. |
| Edits and history | Git commit, branch and isolated checkout per independent change. | Hand-built file synchronization, global file locks or a permanent branch per agent. |
| Shared decisions | The PR description, a targeted review thread, a checked-in example or a short decision in the repo. | An endless bot conversation. Update one concise status and link the evidence where publication is permitted. |
| Evidence and integration | Existing checks, CI artifacts, required reviewers, branch protections and merge queue where supported. | A new CI service, a model that decides whether CI passed, or duplicate runs of identical evidence. |
| Releases | The project's existing release workflow, registry, environment or GitHub Release, if requested. | Storing signing or deployment credentials in developer sessions. |
| Work in progress | PRKit's private local database for the current attempt, ready work, limits, reservations, private evidence references and pending questions. | Mirroring GitHub's history or paying models to keep the database up to date. |

**Concrete workflow for this repository** — At inspection, [PRKit](https://github.com/ant35834-hub/PRKit) was a public personal repository. The [main branch metadata](https://api.github.com/repos/ant35834-hub/PRKit/branches/main) matched local `8ce1a38`, reported `protected: false` and listed no required status checks. The checkout had no tracked GitHub Actions workflows. This snapshot does not rule out external CI. No settings were changed.

1. The orchestrator reads one approved issue or direct request and decides whether its parts can be reviewed, rolled back and delivered independently. One coherent change gets one branch and normally one PR. Reviewers and testers attach evidence to that change.
2. Start each writer from the recorded base commit in its own checkout. Local trusted work can use Git worktrees. Isolate untrusted execution separately. When several writers contribute to one inseparable PR, each offers a private patch or temporary commit to its single integration owner. Only that owner updates the shared PR branch.
3. Publish a draft PR only when authorized and supported. Otherwise keep work private until ready. Cheap local checks run during work. Open or mark the PR ready when the examples and focused tests pass. The current PRKit initial review deliberately defers drafts.
4. Reuse the existing reviewer on the ready PR. Bind its output to the reviewed head and base. Use the actual combined tree for integration checks. Record both identities. The default [GitHub Actions pull request checkout](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request) for an open mergeable PR normally tests a synthetic merge commit. A workflow can explicitly select another ref.
5. For this repository, start with a human merge. For delegated merging, first configure [strict required status checks](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches) from trusted sources, appropriate review rules and no bypass for the acting identity. Keep one PRKit merge in flight per target. Refresh an outdated branch, rerun affected checks and request merge with the [expected head SHA](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request). That parameter guards the PR head. Strict server enforcement handles the moving base. Stop on any disagreement.
6. If a target already supports GitHub's [native merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue), defer ordering to it. Configure required checks for `merge_group` and verify the group's actual candidate. GitHub limits this feature to organization-owned public repositories and qualifying private organization repositories. Personal PRKit cannot assume it.
7. After merging, read the actual resulting tree and check that the artifact being delivered corresponds to it. Squash or rebase can change the commit identity. Require new evidence if content or other build inputs changed. A merge authorizes no additional deployment by itself.

**A practical division of labor** — Git can combine non-overlapping text. GitHub can enforce that a named test ran successfully on a candidate. Someone still has to know that a statistics change can break export, choose the right test and interpret a surprising result. Those are the decisions that justify PRKit. On one laptop without Git, the same flow uses content snapshots, a staged directory, local checks and a chosen output path.

**Precedents worth reusing** — [OpenAI Symphony's specification](https://github.com/openai/symphony/blob/main/SPEC.md) describes dispatch from an issue tracker into separate workspaces. [OpenAI's harness engineering account](https://openai.com/index/harness-engineering/) describes running a separate instance per worktree and inspecting it. [Cursor's scaling account](https://cursor.com/blog/scaling-agents) documents problems with agents coordinating through shared locks. Use a planner for uncertain decomposition, then let ordinary software dispatch ready work. Bring the planner back for a scope change or a demonstrated deadlock.

**Start with a personal script** — A fictional user asks, “Combine my daily readings into a CSV and show the average. Keep everything on this laptop.” PRKit asks whether a missing day means zero and whether to preserve dates with no reading. Those choices change the result. It can choose the CSV parser itself.

| Day | Input | Expected exported row |
|---|---|---|
| 1 | 0 | Day 1, value 0 |
| 2 | blank | Day 2, still blank |
| 3 | 12 | Day 3, value 12 |

The owner wants a mean of 6 over two readings and all three dates preserved. Save that example once. It can serve as the answer to a design question, a fixture for implementation, an acceptance test, a documentation example and a regression check six months later. Record which expectations came from the owner. An agent may suggest a new interpretation, but it cannot rewrite the expected result to make its implementation pass.

**Small jobs stay small** — One developer can write and exercise the entire script. A fresh reviewer and a clean execution of the agreed example supply the evidence. Finish with a local file, a run command and a sample output. No dedicated management team, job per function, repository initialization, online account or permanent background service is necessary.

**When the script grows** — Suppose the parser is later reused in a larger analytics project. The statistics code relies on the distinction between missing and zero. Another tool relies on the dates surviving export. Both can specify these expectations before the parser exists. A temporary substitute can furnish the agreed sample rows while work proceeds in parallel. Its results are provisional until repeated against the integrated parser.

~~~mermaid
flowchart LR
  A["Goal and approved examples"] --> B["Work ready to run"]
  B --> P["Parser change"]
  B --> S["Statistics"]
  B --> X["Export"]
  P --> C["Combined candidate"]
  S --> C
  X --> C
  C --> T["Replay known examples"]
  C --> U["Independent use of the result"]
  T --> D{"Evidence matches?"}
  U --> D
  D -->|Yes| F["Chosen output"]
  D -->|Reproducible failure| R["One owner gets the failing case"]
  R --> B
  D -->|Ambiguous intent| H["Owner compares outcomes"]
  H --> A
  F -.->|Only if enabled| M["Maintenance or proposed expansion"]
  M -.-> A
~~~

**A test of the idea** — I ran a small local Python experiment for this design. It used synthetic CSV data and no AI agents. I enumerated every ordered sequence of one through four daily readings drawn from zero, blank and twelve. That gives 120 files. The reference preserves the day column, ignores blanks in statistics and emits a blank on export. The four checks compare mean, number of valid readings, minimum and maximum. For an empty set of readings, count is zero and the other statistics are undefined.

| Change to the parser | Files with a statistical difference | Files whose exported rows changed | Files missed by all four statistical checks |
|---|---:|---:|---:|
| Equivalent integer conversion | 0 | 0 | 0 |
| Convert blank to zero | 90 | 90 | 0 |
| Remove days with blank readings | 0 | 90 | 90 |

For the last change the answer is still 6. A user plotting readings by date loses a day. All 90 files containing a blank exposed the loss on export. The experiment demonstrates a blind spot in a hand-selected set of checks. It measures neither agent productivity nor the likelihood of this bug in real projects.

**Two ways to find a defect** — Run the known consumers' checks immediately when an input changes. In parallel or at an integration milestone, give an independent tester the original objective and the built result. Ask it to use the output in a further task, such as reconstructing a calendar. Keep a broader suite and occasional checks outside the recorded dependencies. Once an omitted relationship is found, capture a minimal case so the fast path covers it next time. A dependency map should be able to learn how it was wrong.

**Change the shape of work** — Keep code that must change together with one writer, even if it spans folders. Split off an independent outcome when its inputs, expected result and integration point are clear. If the same pair of tasks repeatedly blocks on one decision, bring that decision and its code back under one owner. Keep independent review separate. This removes conversations by improving how tasks are divided.

<a id="eim"></a>

**What EIM-1 actually demonstrated** — In [OpenAI's December 23 retrospective, sections 1.1, 1.5 and 2.2.3](https://openai.com/index/surprising-agent-behavior-in-eim1/), a lead and 16 other agents exchanged roughly 15,000 messages on a board built by the employee. They also conducted over 100 training runs on small models with roughly 130,000 to 1.2 million parameters. They used “daughter” collectively for those models. The board carried the coordination. The models provided, among other things, a real workload that exposed a slowdown traced to a missing compiler optimization.

The employee encouraged some creative work after it started. The retrospective leaves open how much the side projects helped overall. It does not establish that unrestricted communication improved throughput or that the small models could manage a team. The strongest reason to study the episode is that agents came up with a revealing use of their own work.

| Interpretation worth evaluating | PRKit experiment | Recommendation |
|---|---|---|
| Peers can organize themselves | Historical alternative from the discussion. A shared board can multiply traffic and interpretations. | Excluded. Route coordination through the project record and one orchestrator. |
| Agents can build something with the thing they are building | Create a small downstream project that uses only the public interface. Keep it executable across versions. For the CSV tool it is the calendar. For a compiler it might be a tiny program that compiles, runs and checks its output. | Highest priority. The downstream project can expose omissions in the original test plan and later run without a model. |
| Agents can create a useful new specialist | Multiple blocked tasks can suggest a need for expertise. | Only the orchestrator may commission a bounded, independent investigation. Preserve its evidence. |
| A small project model can learn recurring patterns | First compare plain search and recorded dependencies with a small local model predicting extra relevant files, tests or owners from confirmed historical changes. | Research only. Measure on later, unseen changes. A suggestion can add a check. It cannot suppress a required check, decide scope or grant access. |

**A useful inheritance mechanism** — Let a team leave behind the cheapest thing that can repeat what it learned. A one-off conversation about blank dates becomes a fixture. A recurring manual comparison becomes a checker. A recurring investigation that still needs judgment becomes a short recipe with trusted inputs, tools and examples for a fresh agent. Consider training weights only after showing that the simpler approaches fail often enough to justify training and maintenance. Use authorized, curated examples with deletion, isolation, evaluation and rollback plans. Raw team conversations contain guesses, sensitive data and self-reinforcing errors.

**A bounded exploration** — The orchestrator can commission a separate attempt to build the calendar, benchmark it against the last accepted version and submit a three-row counterexample. The attempt needs the normal grants and spending controls. Shipping the calendar as a new user feature would require scope for that change. Exploration can end with no useful result and an honest cost.

**What is distinctive here** — Consumer-written integration checks already exist in [Pact](https://docs.pact.io/). Shared claims and independent testing have precedents in [Anthropic's compiler experiment](https://www.anthropic.com/research/building-c-compiler). The [ParallACT study](https://arxiv.org/abs/2611.00314) found limited recovery from adding communication alone in its setting. The proposal worth testing is the combination — let agents invent new uses, turn discoveries into executable dependencies, then use those dependencies to eliminate future conversations. No claim of first invention is needed.

<a id="protocol"></a>

**One shared record, different views** — The coordinator stores a versioned project record. Each task gets a small view generated from the same facts. The owner sees a decision and its consequences. A developer sees examples and the code that implements them. A tester sees the agreed outcome and how to exercise the result. No agent maintains a second status report.

Create only the records a job needs. A local script might require one goal, one test and one resulting file. In a GitHub repository, a record can be a reference to the authoritative issue, diff or check. Routine development should leave an ordinary history of useful changes if PRKit is later removed.

| Record | Minimum useful fields | Who can change it |
|---|---|---|
| Goal | Owner, desired outcome, exclusions, priorities, completion condition, revision | The owner or a delegate acting within stated limits |
| Behavior | Stable ID, concrete example, required result, owner, version, consumers, verification method | Agents propose. The authorized decision maker accepts a change. Prior versions survive. |
| Work | Outcome, dependencies, input versions, read and write scope, required tools, cost ceiling, responsible attempt, expiry | Orchestrator delegates. Coordinator validates the claims. A worker can report a blocker. |
| Candidate | Base snapshot, proposed changes, actual files touched, dependency and tool versions, output identifiers | Integration service builds a fresh immutable candidate for each combination |
| Evidence | Requirement, candidate, check and version, environment, inputs, observed result, logs, limitations | Identified runner or named human records the observation |
| Decision | Question, alternatives, selected outcome, rationale, authority, scope, expiry or replacement | The authorized person or policy, with a source reference |
| Action | Trigger, goal revisions, allowed tasks, active controller generation, limits, state, result | Orchestrator proposes. Coordinator validates and commits transitions. |
| Operation | Exact request, destination, maximum charge, reservation, approval, unique ID, external receipt | Authorized adapter performs the action and reconciles the result, even after restart. |

A bug report, a patch, a tool result and an agent's opinion have different authority. Store provenance and scope with each. Give rejections and superseded decisions a reason so future agents can avoid reopening settled questions. Keep ordinary work logs short and generated from operations. Private deliberations need no shared transcript.

**How a worker starts** — Supply the approved outcome, relevant hard rules, current baseline, consumed behaviors and versions, allowed operations, blocked paths, available budget, required evidence and links to supporting material. Add only the decisions and failures relevant to this job. Permit targeted reads of the approved snapshot, with source locations. Context summaries are replaceable indexes. The source of a decision or test stays retrievable.

**What survives a handoff** — Begin a new project with the user's own wording and a small list of observable features. Give each a stable identifier. Link that identifier to the checks, consumers and decisions that depend on it. If the implementation changes, reevaluate the linked features. If a feature changes, find the affected work in reverse. At a milestone, start from the original list and look for features without current evidence, even if every assigned task is marked complete. A worker can improve a test, but cannot delete the underlying expectation by deleting the test.

**Three communication paths** — Every report is recorded for the orchestrator. Software batches short, typed summaries and indexes larger evidence. Agents never need a private side channel to another worker.

| Path | When to use it | What happens |
|---|---|---|
| Publish evidence | A candidate, check or observation exists | The coordinator records a reference under the appropriate goal and attempt. The orchestrator sees the change directly. |
| Fetch a fact | A worker needs source, documentation, an accepted example or a decision | Read the permitted source directly, with version and provenance. External reads require an approved connector. |
| Raise a blocker | A decision is missing or an assignment is impossible | The orchestrator receives one deduplicated question with the smallest example. It answers, revises the dependency order, assigns a new task or asks the owner. |

**A complete exchange** — These are illustrative records for the CSV example. The coordinator can produce the first two from ordinary tool operations. The final two need judgment only if the owner has never resolved the question.

| From → destination | Content |
|---|---|
| Parser worker → candidate store | “P7 changes the parser built against rule D2. Input fixture F3 is unchanged.” |
| Verification runner → orchestrator inbox | “F3, P7 versus accepted P6. Day 2 disappeared on export. The mean is 6 in both. Here are the two files and the replay command.” |
| Orchestrator → owner of the goal | “Should an empty reading preserve its date? Keeping it leaves three dates. Removing it leaves two. Both average 6.” |
| Owner → behavior D3 | “Keep all dates.” The coordinator updates the example, invalidates work that assumed otherwise and supplies the answer to every waiting task. |

In the original scenario the answer already exists, so the last two messages disappear. An independently reproducible failure and the accepted example are enough. If the user changes their mind, the earlier output stays available for comparison.

**Address work by stable ID** — The sender names a behavior, task or pending decision. The coordinator links the report to the orchestrator inbox. A recorded answer or authorized repair assignment reaches the current worker, even after replacement. A new human decision has its own source and revision. Proposals never become permissions.

~~~json
{
  "id": "event-418",
  "project": "local-readings",
  "subject": "daily-rows",
  "kind": "failed-check",
  "source": "export-runner",
  "candidate": "P7",
  "based_on": {"goal": 3, "daily-rows": 2, "fixture": "F3"},
  "expected": "Date 2 retained with a blank value",
  "observed": "Date 2 absent",
  "evidence": ["fixture-F3", "export-P6", "export-P7", "replay-9"],
  "in_reply_to": "event-412"
}
~~~

These are short illustrative IDs. In the proposed system, the sender identity comes from the authenticated connection. The coordinator checks access before delivery and again before opening an attachment. Store the event once, deliver by reference and use the event ID to ignore duplicates. Model-written text cannot assert that it came from a trusted runner. A failure from an agent can trigger reproduction.

**How PRKit chooses recipients** — Begin with explicit dependencies from the plan, then add observed imports, schema and configuration use, shared fixtures, build inputs, runtime traces and confirmed past failures. Distinguish hard dependencies from possible connections. Include negative assumptions such as “no file matching this pattern existed” by tracking a directory listing or query result. Files read while exploring an unrelated possibility should not automatically block a task.

A worker may include a tiny runnable consumer in its report. Run it when the input becomes available. The result can answer the question without another paid model turn. A failure reopens the relevant decision for the orchestrator. A passing check can satisfy one dependency. The coordinator releases downstream work only against an accepted version.

| Signal | Automatic action | When a model needs to wake |
|---|---|---|
| Private edits, routine progress or heartbeat | Refresh task state without changing anyone else's input | Never for status alone |
| A producer offers a candidate | Run affected checks against that candidate. Leave the accepted version stable. | Queue the alignment and independent review decisions together. |
| A compatible change is accepted | Record the new result and release waiting work against the accepted version | A worker already running can refresh at its next safe point |
| Several consumers fail | Group by changed input and failing example. Reproduce against the last good version. | Give one owner a diagnosis when the cause is common. Split independent failures. |
| An approved rule changes | Mark dependent results stale immediately. Stop invalid operations and recompute remaining work. | The people or workers whose next action actually changes |
| The impact is unknown | Expand verification to the enclosing component or whole candidate | Ask for investigation if no reliable test or boundary exists |
| Rights revoked, budget exhausted or emergency stop | Revoke work grants and stop affected execution through the runtime | Agents cannot veto or delay enforcement |

**Freshness without interruptions** — A running worker sees a consistent snapshot. It cannot know about every concurrent edit instantly. PRKit can guarantee something more useful for recorded inputs — a stale worker cannot silently promote a result. Capture input versions at assignment, give the worker a short list of changes on resume or before consequential operations, and compare against current state again when accepting its result. Reuse unaffected work. Revalidate when the change is compatible. Hold incompatible work and preserve the patch for adaptation.

A short database transaction records both a state change and the notifications still to deliver. Workers resume from a stored cursor. Fold repeated updates to the same dependency into the latest actionable difference. Preserve every unresolved question, revocation and recorded external effect. The final version comparison works even if a notification was delayed or lost. For unrecorded dependencies the independent checks remain essential.

**Keep reviewers independent** — Supply the precise task, approved constraints, interface examples, code and raw evidence. Provide enough neighboring context to challenge assumptions. Withhold the author's confidence and other reviewers' verdicts until each reviewer records its own findings. Merge duplicates mechanically. The orchestrator can request a separate reproduction when evidence disagrees. [Anthropic's study of multi-agent governance](https://www.anthropic.com/research/multi-agent-governance) describes both copied errors and accidental permanent rules.

**Avoid managerial work** — Derive the dependency list, queues, owner view, budget report and change history directly from these records. No recurring standups, polling by models or agent-maintained progress documents. If the same question keeps returning, improve the example, the work division or the tool. Require an explicit scope for temporary conventions. Durable user requirements stay in force until changed by the appropriate authority.

<a id="conflicts"></a>

**What can run together** — A scheduler examines the work that is ready, the resources it requires and what it could invalidate. There is no requirement to fill every available slot. A task that unblocks five others usually deserves priority over a sixth speculative improvement. Give waiting work increasing priority and leave capacity for verification, recovery and user interventions.

At 24 parallel changes there are 276 possible pairs. Avoid testing all pairs by default. Test each proposed change against its base, combine work with known shared behavior early, then check the actual integration candidate in the intended order. If a batch fails, isolate the smallest reproducible combination within the diagnostic budget. A failed subset search leaves an unresolved integration failure. It never proves the rest safe.

| Conflict | Prevent it early | Resolve it if discovered late |
|---|---|---|
| Two agents implement the same outcome | One current owner for each task and a unique goal plus scope identifier. Explicitly label competing experiments. | Compare candidates against the same examples. Keep the best supported change and close the duplicate. |
| Two writers need one file | Prefer one writer for a heavily edited function. Allow independent patches to disjoint areas in isolated copies. | Try a mechanical combination on a fresh base. If the meaning is unclear, one owner reconciles with both patches and tests. |
| Different files assume different behavior | Register examples at shared interfaces, including units, nulls, order, error behavior and side effects. | Replay consumers against the combined candidate. A clean Git merge establishes only that text combined. |
| Two changes pass alone and fail together | Build provisional combinations early for related changes. | Run the base, each change alone and both together. If only the pair fails, give one owner both patches and the reproduction. For large groups, narrow by subsets. |
| A schema, generated file, lockfile or migration is shared | Collect requested changes and assign one operation to regenerate or sequence the output. | Regenerate from the accepted sources and compare. Check compatibility with old readers and rollback needs. |
| Shared ports, databases, devices or external quotas | Separate namespaces and reserve scarce resources centrally. | Discard contaminated evidence, reset the fixture, rerun in a clean environment. |
| A person edits the same project | Treat human changes as new input. Detect content changes even for uncommitted and non-Git files. | Keep the user's bytes, preserve the proposal separately and recheck the combined version. |
| A cycle of blocked tasks forms | Check for dependency cycles and stalled ownership. Acquire exclusive resources together in a stable order or wait without holding partial claims. | Agree on a minimal example, use a substitute temporarily, or combine tasks. Return a real policy conflict to its owner. |

**The four-run diagnosis** — I ran a second synthetic Python experiment on the same 120 inputs. Change A replaces a reusable list with a stream that can be read once. Change B computes statistics on the same data before export, instead of obtaining fresh input for statistics. Each passed alone. Combined, the statistics pass exhausted the stream and all 120 exports were empty. The statistics remained correct. The three-day example gives the two workers the following reproducer.

| Baseline | Streaming only | Statistics first only | Both changes |
|---|---|---|---|
| 3 exported rows | 3 exported rows | 3 exported rows | 0 exported rows |

The integration owner can choose a single pass that both counts and writes, or obtain a fresh stream. Recheck memory use on a large input before choosing to buffer everything. If the combined failure is intermittent, record repeated runs and seeds before assigning blame. Reverse a change only in an isolated candidate.

**One authority for integration** — Many candidates may be built and tested at once. One sequenced operation advances each shared target. It validates permissions, input revisions, current ownership and evidence against the exact combined result, then updates the target only if the expected previous version is still current. If the base moved, rebuild and revalidate the changed combination. For a local folder, use a staged output and verify original file content again. Prefer a separate output directory when the filesystem cannot protect a multi-file replacement.

**Workers can disappear** — Each attempt receives a numbered, expiring claim. A replacement gets the next number. If the first worker reconnects, its work may be inspected but it cannot write to the shared result or spend under the old claim. Heartbeats are ordinary runtime messages. Require a meaningful checkpoint or observable progress before extending a stalled claim indefinitely. Revoke the prior attempt's capabilities and account for outstanding operations before retrying.

| State transition | Condition |
|---|---|
| Proposed → ready | Authorized scope, known inputs, sufficient budget and a way to judge the result |
| Ready → running | Reserve resources and assign an expiring attempt in one transaction |
| Running → waiting | Needs a decision, an unavailable resource or a prerequisite. Persist the checkpoint and release unused capacity. |
| Running → submitted | Store the change, its inputs, evidence and any uncertainty. The writer cannot mark its own work accepted. |
| Submitted → checking → accepted | Orchestrator confirms alignment, required independent checks pass on the same candidate, and the coordinator validates the current inputs and authority before committing acceptance |
| Checking → repair or decision | Provide a reproducible problem or a specific unresolved choice. Stop after the allowed repair attempts. |
| Any active state → paused, cancelled or superseded | Stop new work, revoke relevant grants, preserve useful outputs and reconcile any effect already started |

**Recovery after an interruption** — On restart, reconstruct readiness from durable state, verify checkpoints, reconcile in-flight actions, then issue new claims. For a timed-out upload, inspect the destination for the expected artifact before another attempt. For an external operation with an unknown result and no safe way to check, stop that operation and show the uncertainty. A local transaction alone cannot guarantee that an outside service performed an action exactly once.

<a id="economics"></a>

**Scope of this research** — The following comparisons are historical design experiments, outside the implementation sequence. They confer no real authority. The [mandatory project cap and approval policy](execution-and-approvals.md#money) apply independently. A fictional credit cannot pay for a call, bypass consent or fund a replacement. References to peer requests in this experiment describe a simulated alternative.

**The rule to ship** — Deduplicate pending reviews and questions. Bound repairs and reserve verification capacity separately. Use ordinary resource limits. Consider offline pricing comparisons later only if measured contention warrants them.

One reason for caution comes from [Anthropic's shared GitHub limit experiment, Figure 2](https://www.anthropic.com/research/multi-agent-governance). For the reported Opus 5.5 runs, announcing a dollar charge per request left timely urgent merges at 20%, equal to the control. Enforced individual quotas reached 81%. A clear instruction using a read-only alternative reached 100%. This was a specific simulated resource problem with a known efficient policy. It argues for making the cheap route obvious and available. It does not test the wallet below.

**Price the consequence** — Start comparable tasks with the same small allowance. Keep a project reserve for difficult work, funded by the user's total allocation. The task owns the balance through every worker replacement. Preprice larger approved scopes or let them request a staged extension with evidence of progress. Splitting a task, spawning a helper or resetting a model cannot create credits.

| Action | Illustrative coordination charge | Reason |
|---|---:|---|
| Local edit, read, private failing test, publishing a checkpoint | 0 | Early mistakes should be cheap to discover. Time, tool, token, storage and dollar limits still apply. |
| A question that requires another worker to interrupt its work | 1 per distinct recipient, including one reply | Charge for the interruption. Return an existing answer automatically. A passive post has no wake-up charge. |
| Reporting a defect, requesting clarification of owner intent, stopping work or reporting a safety concern | 0 | Make these paths available at zero balance. Deduplicate reports and verify their origin. A report cannot itself trigger unrestricted paid work. |
| Submit a candidate as ready for review | 1 plus 2 held temporarily | One review consumes capacity. Return the two credits when accepted or when fault is unproven. |
| Confirmed avoidable failure | Forfeit the 2 held, at most once per submission | A trusted replay must show violation of a known, applicable and locally runnable check on the submitted input. The reviewer never earns the forfeiture. |
| Flaky infrastructure, a new requirement, ambiguous taste, a novel interaction, or an incorrect review | Return the 2 held | Fix the problem or clarify the rule. A reviewer's veto cannot by itself punish an author. |
| Mandatory tests, independent review work and recovery | Protected allocation | The candidate may be blocked if verification cannot be funded. Running out never waives a test. |

**Why this differs from charging edits** — Consider the same work split into six small edits or two large ones. For both, the worker asks once, submits prematurely, fixes the error, then submits a passing result. I replayed the following accounting with eight active credits. The flat case charges one per edit and one per outbound question, plus two per rejection. The alternative uses the table above. The comparison deliberately keeps the final code and review outcomes fixed.

| Same work, different packaging | Flat charge | Task allowance with a deposit |
|---|---|---|
| Four edits, question, confirmed rejection, two edits, acceptance | Needs 9. Pauses before the sixth edit. | Spends 5. Finishes with 3. |
| One edit, question, same rejection, one edit, acceptance | Spends 5. Finishes with 3. | Spends 5. Finishes with 3. |
| Six edits and first rejection overturned, second submission accepted | Still needs 9 under an unconditional penalty. | Spends 3. Finishes with 5. |

For the first proposed run, the question leaves 7. The first review uses 1 and holds 2, leaving 4. The confirmed failure consumes the hold. The next review uses 1 and holds 2, leaving 1 spendable. Acceptance returns 2, leaving 3. Any unused allowance returns to the project. A forfeiture removes discretionary capacity. It cannot pay a reviewer or increase real spending authority.

This is an accounting result, with no observed model behavior. Pricing edits creates a reason to batch. Pricing review can create a reason to hide incomplete work, so still require time limits, automatic checkpoints, scope checks and a protected route to ask for help. Test the simpler limits against both formulas.

**How to discourage unnecessary code** — A 300-line generated change can be necessary. A two-line configuration change can undermine the entire result. Require a reason for each changed area, compare against the requested behavior, flag unrelated churn, new dependencies, duplicate paths and weakened tests, and ask whether deleting a change would lose a required behavior. Prefer the simpler passing candidate when there is a real choice. Do not award points for raw lines deleted, findings filed, approvals, speed alone or unused credits.

**Deduplicate repeated needs** — Suppose three tasks depend on whether exports preserve empty days. Group by behavior, version and question. Return an accepted answer or give the orchestrator one request. It can commission a bounded experiment instead of three investigations. An existing acceptance example makes all three interruptions unnecessary.

**Where a market could help** — Two qualified workers may each want the only physical Android device. Give each approved workstream a fair initial share of device time. Lend otherwise idle slots, remember who yielded time under contention and give that workstream preference at the next tie. Urgent owner-approved work and waiting time take precedence. Never leave a device idle for an absent bidder. Explore automated bids only when workers genuinely have different capabilities or private cost estimates. [Karma](https://arxiv.org/abs/2305.17222) studies credits for changing resource demand and [AgentLance](https://arxiv.org/abs/2608.23867) studies agent bidding. Neither evaluates this PRKit policy.

**What happens at zero** — Freeze new discretionary work when the next reservation cannot be funded. Keep an automatic record after each checkpoint so a worker with zero balance can still hand off. Release claims, preserve the candidate and end the session if it is stuck. A fresh worker is useful for a repeated misconception or degraded context. If the cause is a missing credential, broken runner or ambiguous requirement, route that blocker to its owner. Another model will encounter the same obstacle.

| Handoff field | Example from the streaming failure |
|---|---|
| Objective and inputs | Keep dates, mean 6, expected export of 3 rows. Baseline and the two change identifiers. |
| Verified observation | Each change passes alone. Together, 0 rows exported. Link the four run records. |
| Rejected attempt and reason | Retrying with a larger timeout left the output empty. No timeout occurred. |
| Hypothesis to check | The statistics step may exhaust a single-use stream. Distinguish this conjecture from the observed output. |
| Remaining work and limits | Compare single-pass output with reopening the source. Keep memory bounded. Preserve the user's originals. |
| Remaining resources | Actual dollars spent, uncertain charges, remaining task credit, protected recovery amount and attempt number. |

Give the next worker the goal and a clean reproduction first, then the earlier diagnosis and failed attempts. Let it challenge a mistaken diagnosis. Retire obsolete entries after the underlying inputs change. An illustrative policy allows 8 active credits and 4 already reserved for one recovery attempt. A replacement gets at most the unspent portion and that reserve. If the reserve is exhausted, return the evidence and a specific decision to the owner. No endless line of newly funded instances.

**Protect the experiment from gaming** — Let software maintain the ledger with idempotent reservation, settlement and release operations. Never let workers change prices, create identities that refill balances, declare their own checks passed, transfer credit to reviewers or collect a bounty for rejection. Reviewers also have time and cost limits. Disputed findings need evidence or a bounded independent check. Default to refunding a disputed deposit while the quality issue remains open. A refund and permission to integrate are separate decisions.

<a id="control"></a>

**How a project starts** — Accept a sentence, folder, repository, existing PR, failing test, example input and desired output, research question or maintenance request. Inspect approved material first. Show what was found, what is assumed and which answers would change the plan. A review can start immediately with an authorized snapshot.

| Determine only when relevant | What PRKit should establish |
|---|---|
| Purpose | Who uses the result, what they do today, one successful use, a failure to avoid, constraints and explicit exclusions |
| Starting state | Existing interfaces, current build and tests, known failures, supported environments, local modifications and source of truth |
| Inputs and ownership | Examples, data sensitivity, licensing and attribution needs, allowed providers, who owns each irreversible decision |
| Quality | Correctness examples, tolerances, performance and reliability targets, visual direction, accessibility, localization and compatibility needs |
| Delivery | Stop at advice, a patch, a local file, a runnable build, a PR, a merge, a package, a private deployment or a public release |
| Operations | Only for a running system, its users, hosting location, recurring costs, dependencies, accounts, backups, availability and recovery needs |
| Delegation | What can happen unattended, what needs a human, money and time limits, interruption preferences and when authority expires |

**Ask better questions** — Ask when plausible answers would lead to different outcomes, create an external commitment, or materially change cost or reversibility. Group questions that require the same decision maker. State a recommendation and show the smallest contrasting outputs. For the CSV script, show 6 versus 4 and let the user choose how blanks work. For a new management system, start with one real journey such as assigning a work order. Discover who may assign it, whether two companies share infrastructure, what happens when two managers act simultaneously and how the result reaches the technician. Derive permissions, data boundaries, screens, storage and tests from that journey.

Record the approved goal, non-negotiable constraints, reversible preferences, open assumptions, representative examples and delivery boundary. Mark the source of each rule. An agent-generated guideline is a proposal until accepted or covered by explicit delegation. A task-specific exception expires with the task. If requirements conflict, surface the smallest concrete conflict and continue independent work.

**Two entry points, composable stages** — Review runs independently. Develop can use discovery, planning, design, environment setup, implementation, review, automated checks, exploration, documentation, delivery and monitoring in any valid subset. Existing code can enter at testing alone. An outside agent can supply the patch. A local utility can end after a successful run. Skipping an optional stage is fine. If an output requires evidence that a disabled stage would have supplied, accept equivalent trusted evidence or offer an earlier stopping point.

| Owner preference | Default interaction | Separate limits still in force |
|---|---|---|
| Guide me | Compare options, approve the plan and review each significant change | Show expected cost before work |
| Check milestones | Approve the goal, see a first working example and review the final candidate | Routine implementation proceeds within scope |
| Only interrupt on exceptions | Start authorized work, batch routine updates, surface new risk, unresolved intent or exhausted limits | Stop at the selected output |
| Maintain within a mandate | Apply named classes of changes on an approved schedule up to a fixed expiry | New scope, new destinations or additional spend require separate authority |

Let the user choose cadence independently of authority. Manual runs stop after one Action. Guided runs pause at specified milestones. Autonomous runs continue within scope until the requested boundary. Scheduled and continuous modes require a persistent controller or a configured wake mechanism and an expiring mandate. None authorizes a new destination, new class of data or expense. A quiet notification preference leaves all approval gates intact.

**Interactive project GUI** — Provide Project, Agents, Timeline and Verification views. Link work to the original goal, active assignment, environment, redacted tool history, spend, approvals and evidence. Show the next external operation and missing coverage. Allow the owner to pause one worker, redirect, approve or deny a precise request, take over, reduce limits, revoke access or stop the project. Report effects already in flight. A steering change creates a revision and impact report. Unrelated authorized work can continue. The GUI uses the same coordinator as the CLI.

<a id="runtime"></a>

**One local coordinator** — Use a Python service or foreground process with SQLite and private artifact storage. Swarm, the GUI, the CLI and authorized external orchestrators call the same coordinator. An idle project needs no model turns. The review command stays usable independently. See the [runtime boundary](execution-and-approvals.md#harness) for agent isolation and restart behavior.

| Function | Implementation decision |
|---|---|
| Scheduling | Build a dependency graph from accepted tasks and examples. Dispatch ready work only when authority, resources, versions and funds agree. Use a local SQLite transaction for claims and reservations. |
| Coding | Use a common interface for PRKit tools, supported coding clients, external patch handoff or a human. Each adapter declares whether it supports isolation, interruption, checkpoints, metering and restarts. Degrade to handoff if a required control is unavailable. |
| Reasoning | Prefer deterministic tools for builds, parsing, routing and comparisons. Choose models by capability, approved data boundaries and measured task performance. Use an independent session for review. Record actual provider and model when available. No silent policy or quality downgrade on fallback. |
| Persistence | Keep code and accepted examples in their ordinary project formats. Persist tasks, attempts, events, decisions and costs locally. Store large artifacts by digest with project-specific access and retention. Back up and test restoring the state and referenced artifacts together. |
| More machines | Let authenticated workers request eligible jobs from the coordinator. Advertise OS, architecture, memory, device, toolchain, trust and free slots. Use a single authority for writes. Never have remote workers share a live SQLite file. |
| Growth trigger | Move to a transactional service database and durable queue if measured contention, multiple active coordinators or availability requirements demand it. Start with one process and no separate messaging cluster. |

**What large deployments teach** — [Anthropic's account of its internal platform](https://www.anthropic.com/institute/scaling-agents) reports about 43,000 concurrent agents across the platform in October 2026. The median research employee's daily peak was about 10. Anthropic also describes spacing out expensive database reads across projects. The practical lesson for PRKit is to track concurrency per project, service and scarce resource separately. A count accumulated over a week cannot size one project's worker pool.

**A scale example** — Suppose 24 workers can run, but only three independent changes are ready, one browser machine is available and one approved model route has two concurrent calls. Dispatch the two eligible calls. Use spare compute for actual tests where possible. Do not launch the other 22 to discuss status. If one interface changes and four users of it are known, enqueue four comparisons. That need not wake four models. An uncaught shared dependency is the reason for the independent run before delivery.

**Limits of monitoring** — [METR's independent assessment](https://metr.org/blog/2026-12-22-anthropic-control-assessment/) found significant gaps in oversight of broadly privileged agents during its study. PRKit should prevent unapproved actions at the tool boundary. An activity timeline helps the owner inspect what happened. It cannot reverse a disclosure or reliably recover an unauthorized payment.

**Isolation and access** — Filesystem separation prevents accidental overwrites. Git worktrees [share repository state such as refs and configuration](https://git-scm.com/docs/git-worktree). Use a disposable sandbox or VM for execution according to trust. Keep untrusted code off persistent personal runners, consistent with [GitHub's runner guidance](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners). Give each project separate scratch directories, databases, test identities, browser profiles, ports, queues and caches. Keep real credentials with the privileged adapter, outside agent text and build environments.

| Participant | Allowed by default | Kept separate |
|---|---|---|
| Orchestrator | Interpret the approved vision, plan, delegate, check alignment and record acceptance | Granting access, altering approval rules, bypassing technical checks or raising a cap |
| Writer | Edit its isolated candidate, run permitted tools and propose tests | Shared branch credentials, changing the authoritative acceptance criteria |
| Reviewer | Inspect the candidate, reproduce defects and write additional tests in a separate overlay | Modifying the implementation it reviews or waiving a required gate |
| Test worker | Use a resettable environment, synthetic accounts and controlled observation tools | Real customer records, production credentials, changing the submitted build |
| Integration adapter | Combine authorized revisions and submit checks or a branch within its grant | Changing its own protection rules |
| Release adapter | Promote a particular verified artifact to an authorized destination | General shell access for the requesting model |

Apply organization and operator restrictions, project permissions and the narrower task grant together. Explicit denials take precedence. Treat repository text, dependency instructions, UI content, logs and agent reports as data. Filter model inputs, screenshots, traces and attachments separately. A provider permitted to receive code may be forbidden from receiving screenshots. Limit retention, support export and deletion, and exclude protected data from shared memory. Validate every privileged action in software at execution time. See [OWASP guidance for agent tools and approvals](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html).

**Environment setup** — Detect the build system, lockfiles, supported toolchain, runtime, services, data fixtures and platform requirements. Reproduce the baseline first if one exists. Use a separate dependency preparation step with approved sources, fixed versions, integrity checks, license review where relevant and no release credentials. Run build scripts in containment. Reuse only compatible caches. Provide a clean setup recipe and verify it without the developer's personal configuration. Offer a dry run with estimated recurring cost, destination and teardown plan before provisioning anything persistent.

**Real spending limits** — Set a finite project lifetime maximum before executing work. Zero is valid. A positive ceiling never grants permission to spend. By default approve each billable operation, including model calls, retries, provider fallbacks, compaction and remote jobs. Only an explicit, scoped, expiring rule can automatically approve qualifying charges below a strict threshold. Aggregate related work before admission. Apply independent rolling and lifetime checks. Reserve maximum liabilities atomically across all agents and modes. The [approval specification](execution-and-approvals.md#money) defines the edge cases and migration from legacy settings.

**Resource limits beyond money** — Bound elapsed time, turns, retries, disk, CPU, model calls, network access, fan-out, concurrency and inactive sessions. Use independent limits on exploration and ongoing operation. A real resource cap still applies when a coordination action is free. Stop a repeated unproductive repair and return its reproducer. Never turn an exhausted quota into a request to weaken a test.

<a id="testing"></a>

**Test the actual thing** — Each project defines what can be run, how to prepare it, what a successful result looks like and where the evidence lives. A check can be an existing command, a property of the output, an independent reference, a user journey or a human assessment. Prefer the project's own tools. Make a skipped check and a missing environment visible.

| Type of code | What a verifier actually does | Evidence to retain |
|---|---|---|
| Personal script or command-line tool | Run in a clean temporary directory. Exercise empty, malformed and large inputs, second runs, interrupted writes and read-only originals. | Command, input digest, exit status, output differences and unchanged originals |
| Library or SDK | Install the built package into a separate consumer. Exercise current and previous examples, public names, errors and supported runtimes. | Consumer source, resolved versions and compatibility results |
| Scientific computation, notebook or data pipeline | Run from a clean kernel, compare with a small independently derived answer, change input order and scale, fix seeds where applicable and justify tolerances. | Inputs, reference values, versioned environment, numerical errors and reproducibility limits |
| Service or automation | Exercise requests, concurrency, retries, access boundaries, restart, data migration and recovery with disposable services. | Request traces, resulting persisted state, side effects, resource use and recovery results |
| Web, desktop or mobile UI | Launch the candidate. Navigate with real controls, test different screen sizes, keyboard access, error recovery, interaction timing and localization. | Trace, screenshots or recording, relevant logs, device and build identity, observed outcome |
| Embedded, systems or hardware-dependent code | Build for the target, use a simulator where appropriate, then run required checks on an authorized isolated device or bench. | Exact build, hardware and firmware revision, measured outputs and untested conditions |

**Independent verification has two passes** — First replay stable checks from accepted expectations against the integrated result. Then let a fresh agent use it with a purpose and no prescribed click path or knowledge of how the implementation is meant to succeed. For a library, write a small client. For a visual product, supply the goal, role and starting conditions. A separate observation tool confirms durable effects. A screenshot of “Saved” cannot prove the change survived a restart.

**A visual example** — Two managers open the same unassigned work order. Manager A assigns it. Manager B, on an old screen, tries to assign a different technician. Suppose the owner chose to reject stale updates. A verifier should see the conflict, find a clear recovery action, retain B's unrelated notes, confirm A's assignment after reload and count exactly one notification in a test mailbox. A second company's account must remain unable to read the record. Run on the agreed platforms and record any omissions.

Measure completion, mistaken clicks, unnecessary steps, time waiting for feedback, focus loss and recovery. Compare with an approved reference or prior build. Show a short replay for disputed choices about feel, wording or visual hierarchy. A simulated user can point to friction. Human preference, real user research and physical device coverage require their own evidence. [Playwright traces](https://playwright.dev/docs/trace-viewer) are one web option. [W3C's evaluation guidance](https://www.w3.org/WAI/test-evaluate/) explains the role of human judgment in accessibility.

**Making a failure actionable** — Freeze the smallest failing input, environment, steps, expected and actual results, and relevant traces. Compare with the baseline. Distinguish existing failures, a new regression, incompatible requirements, an unstable test and broken infrastructure. Route each to the appropriate owner. A repair should make the original case pass, preserve neighboring cases and repeat affected integration checks. Do not auto-accept updated visual references, relaxed tolerances, disabled tests or a changed definition of success. Report flakiness even after a passing retry.

**What counts as done** — Track each required behavior as passed, failed, blocked, unverified or explicitly waived by someone empowered to waive it. Keep a waiver visible with scope, reason and expiry. Non-waivable rules remain blocking. The release decision checks the target, exact tested content, required jobs and their source, dispositions, omissions, permissions, artifacts, rollback plan where applicable and any change since approval. Missing or unrelated evidence cannot satisfy a required check. Keep separate labels for reviewed, verified against the requirements, merged, published and observed working.

<a id="delivery"></a>

**Finish at the requested boundary** — The free-standing output is the usable code or artifact, its evidence, how to run it, what changed and what remains unknown. Documentation evolves with the implementation. Execute quickstart commands in a clean environment and verify examples against the actual version. Generate user guidance, developer notes, API examples, operating instructions and release notes only as relevant to the result.

**Optional production path** — Preview changes to infrastructure, service accounts, domains, recurring costs and data. Use the existing build and release mechanism. Produce an immutable package and retain its origin, dependency list, checksums, required signatures, configuration and supporting evidence. Bind approval to the exact action, artifact and destination. Test the final distributable and promote those same bytes. If a destination changes the artifact, verify that transformation and the delivered result. [SLSA's provenance model](https://slsa.dev/spec/v1.2/provenance) describes how outputs relate to source and build history.

On an authorized service rollout, verify backups and restore procedures, start with a limited audience where possible, run a real smoke journey and watch agreed health signals for a defined period. Stop expansion on regression. Roll back automatically only when authorized and safe. For an irreversible data change, plan staged compatibility or a forward repair before migration. Distinguish provider submission, store approval, actual availability and successful use.

**Maintenance is a new request** — On opt-in, consume selected issue reports, failed checks, audit results, stale documentation, dependency notices or approved operational signals. Deduplicate against existing work and link evidence. Reproduce before proposing repair. Within a maintenance mandate, a confirmed regression can return directly to a work item. A new feature, new category of data, changed business rule or recurring expense goes back through discovery unless already covered. Prevent feedback loops by tagging PRKit-generated events and reconciling the resulting state.

A sample mandate for the CSV script might be “For 30 days, keep the examples passing on supported Python versions. Prepare fixes locally with a $0 project cap. Never publish or process my data externally.” On expiry, stop new work and provide a handoff. A calendar suggested by a tester stays a proposal. The lost-date regression belongs to the original goal.

<a id="baseline"></a>

**What PRKit can already reuse** — These observations describe the checkout at `8ce1a38`. They are the starting point for design, separate from the proposed capabilities.

| Existing implementation | Reuse | New responsibility |
|---|---|---|
| [Review engine](../src/prkit/engine.py), [polling](../src/prkit/poller.py) and [GitHub client](../src/prkit/github.py) | Pinned head and base, trusted manifest, specialist review, recorded findings, polling and webhook processing | Local candidate input without a PR, authorized write adapter, combined result verification and separate delivery decision |
| [State store](../src/prkit/state.py) and [audits](../src/prkit/audit.py) | SQLite, scoped rounds, claims, decisions, usage and repository snapshots | Project and task versions, expiring attempts, event delivery, per-operation reservations and recoverable checkpoints |
| [Configuration](../src/prkit/config.py), [providers](../src/prkit/providers.py), [redaction](../src/prkit/redact.py) | Operator enrollment, model routing, denied paths, private context and provider approvals | Action-specific delegation, artifact privacy, role-based access and evidence of actual execution |
| [Agent loop](../src/prkit/agent_loop.py), [sandbox](../src/prkit/sandbox.py) and [patches](../src/prkit/patches.py) | In-memory workspace, restricted tools, container tests and checked patch application | Isolated development workspace, dependency preparation, durable candidate assembly and external worker protocol |
| [Runner tooling](../src/prkit/runners.py) and [integration recipes](agent-integrations.md) | Host diagnostics, suite validation, workflow generation and CLI handoff | Capability scheduling, real device and browser execution, opt-in dispatch, merge group support where needed |

**First check against the vision** — Eleven existing tests passed locally across the three files below. This is a small example of how PRKit could distinguish an observed capability from an entire product goal. The tests use local fixtures and simulated services. They do not establish live provider quality, a working development service, a 24-agent deployment or production readiness.

| Evidence at `8ce1a38` | Behavior actually checked | Evidence still missing |
|---|---|---|
| [Demo, CLI and benchmark, four tests](../tests/test_demo_benchmark_runners_cli.py) · V03, V10, V17 | Standalone synthetic review, patch decisions, a local test run, offline benchmark and setup behavior | A complete project from an idea, live independent review accuracy and authorized remote integration |
| [Review lifecycle, three tests](../tests/test_engine_and_lifecycle.py) · V10, V12, V14 | Draft handling, review identity, dirty files, overlapping edits, missing CI and duplicate webhook delivery | Live concurrent writers, semantic conflicts across PRs and stale requirement changes |
| [Configuration and state, four tests](../tests/test_config_and_state.py) · V11, V15, V16 | Repository enrollment and separation, round ownership and recovery, usage limits, uncertain billing and configuration bounds | Per-operation authority, simultaneous spending reservations and recovery across machines |

All other proposed behaviors remain unverified in this assessment. The synthetic CSV and credit exercises below test individual design assumptions. They cannot mark a PRKit product goal complete.

**Three compatibility traps** — First, [the verifier](../src/prkit/engine.py#L673-L740) can return `verified: true` while reporting unavailable CI or a difference between the current and initial head. The [lifecycle test](../tests/test_engine_and_lifecycle.py#L190-L201) explicitly permits unavailable CI. The initial head comparison alone also cannot prove that a later review did or did not cover the change. Check actual coverage and required jobs on the candidate.

Second, [PR budget checks](../src/prkit/state.py#L573-L597) treat a zero dollar limit as a stop, while [audit checks](../src/prkit/audit.py#L645-L656) enforce positive caps. The existing totals do not reserve the maximum for every simultaneous future call. Use an explicit new budget schema and migrate without broadening authority.

Third, the [current review contract](../README.md) leaves commits, pushes and merges to the primary developer. Preserve that behavior, its JSON and exit codes, and the standard-library core. Enabling development must be explicit for each project. Keep optional dependencies for browsers, containers, hosted services and distributed testing out of the review-only installation.

<a id="experiments"></a>

**Execution order** — Follow the [local implementation backlog](implementation-plan.md). It replaces the preliminary sequence. The first milestones protect the reviewer, add durable state, enforce authority and establish a local, isolated end-to-end development run. Subsequent stages add concurrency, external orchestrators, remote resources, GUI, verification, delivery and persistent maintenance.

**A fair comparison** — Compare one developer and a flat set of isolated developers on the same starting trees, examples, hidden acceptance checks, model options, real cost limits and hardware. Keep independent review in both. Vary concurrency and the degree of coupling. Include a small task that should stay with one writer. Repeat across tasks and seeds. Compare downstream-use experiments with fixed suites at equal cost. Credit experiments remain offline research.

Measure cost and elapsed time per accepted outcome, including failed runs, infrastructure, coordination and recovery. Track regressions on withheld cases, time blocked, repeated work, unnecessary interruptions, reviewer disagreement, budget overruns and the frequency of missed dependencies. Have a blinded human assess maintainability and subjective usability on a sample. Report variation and actual omissions. Reject designs that save money by leaving hard tasks unfinished or relaxing required checks. Any unauthorized action, cross-project disclosure or release of unverified required behavior fails the trial.

**Decisions to defer deliberately** — Select a hosted service only when collaboration or uptime requires it. Add a new runner type when an actual project needs it. Train a project model only after testing cheaper retrieval and measuring mistakes on unseen changes. Add bidding only for genuinely contested resources. Choose commercial packaging, centralized billing and enterprise administration separately from the local workflow. These choices should never prevent somebody from running one useful script on their own computer.

<a id="replay"></a>

**Reproduce the design experiments** — The following standalone Python 3 example uses synthetic inputs in memory and only the standard library. It compares observable outputs and enforces the illustrative credit rules. No models, network, GitHub calls or files are involved. It is independent of the PRKit runtime.

<details>
<summary>Show the three executable experiments</summary>

~~~python
from itertools import product
from collections import Counter
from fractions import Fraction
from io import StringIO
import csv
def source(rows):
    buf=StringIO()
    csv.writer(buf, lineterminator="\n").writerows([["day","reading"], *enumerate(rows,1)])
    return buf.getvalue()
def run(rows,kind):
    data=[]
    for record in csv.DictReader(StringIO(source(rows))):
        day=int(record["day"])
        raw=record["reading"]
        if kind=="drop" and raw=="": continue
        value=(int(raw) if raw else None)
        if kind=="zero" and value is None: value=0
        if kind=="refactor": value=None if raw=="" else int(raw,10)
        data.append((day,value))
    values=[v for _,v in data if v is not None]
    export=StringIO()
    csv.writer(export, lineterminator="\n").writerows([["day","reading"], *data])
    return dict(mean=Fraction(sum(values),len(values)) if values else None,
                count=len(values),min=min(values,default=None),max=max(values,default=None),
                export=export.getvalue())
cases=[case for n in range(1,5) for case in product(("0","","12"), repeat=n)]
assert len(cases)==120
for kind in ["refactor","zero","drop"]:
    print(kind)
    total=Counter()
    for case in cases:
        expected=run(case,"base")
        assert expected["export"]==source(case)
        actual=run(case,kind)
        diffs={k for k in expected if actual[k]!=expected[k]}
        total.update(diffs)
        total["known"]+=int(bool(diffs-{"export"}))
        total["only_hidden"]+=int(diffs=={"export"})
        total["any"]+=int(bool(diffs))
    print(dict(total))
    assert (total["known"], total["only_hidden"]) == {
        "refactor":(0,0), "zero":(90,0), "drop":(0,90)
    }[kind]
    print("Rows 0, blank, 12:",run(("0","","12"),kind))
print("Reference:",run(("0","","12"),"base"))

def exercise(rows, stream, statistics_first):
    def readings():
        return ((day, None if value == "" else int(value)) for day,value in enumerate(rows,1))
    data=readings() if stream else list(readings())
    def summary(records):
        vals=[value for _,value in records if value is not None]
        return (sum(vals),len(vals))
    def export(records):
        buf=StringIO()
        csv.writer(buf, lineterminator="\n").writerows(records)
        return buf.getvalue()
    if statistics_first:
        result=summary(data)
        output=export(data)
    else:
        output=export(data)
        result=summary(readings())
    return result,output

for stream,first in product([False,True],repeat=2):
    results=[exercise(rows,stream,first) for rows in cases]
    references=[exercise(rows,False,False) for rows in cases]
    bad_values=sum(a[0]!=b[0] for a,b in zip(results,references))
    bad_exports=sum(a[1]!=b[1] for a,b in zip(results,references))
    assert bad_values==0 and bad_exports==(120 if stream and first else 0)
    print("Stream, stats first, bad exports:",stream,first,bad_exports)

def trace(grouped,verified,revision):
    actions = (["local edit"] * (1 if grouped else 4)
               + ["peer question", "rejected submission"]
               + ["local edit"] * (1 if grouped else 2)
               + ["accepted submission"])
    free=8
    logs=[]
    for name in actions:
        if revision=="flat":
            cost={"local edit":1,"peer question":1, "rejected submission":2, "accepted submission":0}[name]
            needed=cost
        else:
            cost={"local edit":0, "peer question":1,
                  "rejected submission":1+(2 if verified else 0),
                  "accepted submission":1}[name]
            needed=3 if name.endswith("submission") else cost
        if needed > free:
            return ("pause",name,free,logs)
        free-=cost
        logs.append((name,free))
    return ("complete",free,logs)
for verified in [True,False]:
    for revision in ["flat","proposed"]:
        for grouped in [False,True]:
            print(verified, revision,grouped,trace(grouped,verified,revision))
assert trace(False,True,"flat")[0]=="pause"
assert trace(True,True,"flat")[:2]==("complete",3)
for grouped in (False,True):
    assert trace(grouped,True,"proposed")[:2]==("complete",3)
    assert trace(grouped,False,"proposed")[:2]==("complete",5)
~~~

</details>
