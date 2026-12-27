# PRKit project vision

PRKit should take a person's idea for any kind of code, help them decide what they actually want, build and verify it, deliver it where they choose, and maintain or expand it within the authority they give.

**The owner's words** — These excerpts record the direction given during the design discussion. The later clarification about scope applies throughout.

> “I want the entire software development process from a single idea down to the final product, quality testing, everything to be entirely sort of automated.”

> “I want this to be for any system of code, even non-commercial ones for purely personal use for example”

> “a complete pipeline for project buildign and maintaing and expansion under user guidance and in a way that keeps the user in loop (to the level they desire)”

> “I don't want to spend too much agent power on bureaucracy”

> “just use what's already at hand”

> “just to identify the most notable features and write it down what the user said. And to keep checking the app's features and quality testing it against these notable features.”

> “the swarm tool should be how the king can delegate work, (including allowing a custom agent in a custom harness, like codex we are in here, be the king)”

> “we should still build the rest of the architechture for full autonomous development and continious maintenance with persistance”

> “all spending should require user approval by default”

**How to use this file** — These 30 goals describe the desired product. V01–V22 retain their original identities. V23–V30 record the decisions on autonomy, access and control. The last column proposes demonstrations, not completion claims. See the [architecture](docs/development-pipeline-design.md), [execution and approval rules](docs/execution-and-approvals.md), [ordered build plan](docs/implementation-plan.md) and [present capabilities](README.md). The term *orchestrator* below means the owner's “king.”

**What people can ask for** — The management app was an example. A developer working on a compiler, a researcher running a notebook and someone automating a personal task all belong in scope.

| ID | Owner's goal | Proposed demonstration |
|---|---|---|
| V01 | Start with an idea and get working code through one coherent process. | Begin with one sentence, observe clarification and implementation, then use the delivered result in a clean environment. |
| V02 | Work on any system of code, including personal, local and non-commercial work. | Run contrasting projects such as a local script, library, data workflow, service and interactive program. No customer, GUI, server or publication requirement for the script. |
| V03 | Support different starting points and levels of handholding. Preserve the usefulness of standalone automatic code review. | Review an existing PR without starting a development project. Take over an existing codebase at testing, or start a new one from an idea. |
| V04 | Let the user choose which parts of the process run and where they stop. | Request planning only, testing only, a local result, or an authorized release. Each run stops at the chosen boundary and identifies any missing checks. |

**How an idea becomes a plan** — The owner wants PRKit to discover what is relevant to the particular project and keep the person involved to their preferred degree.

| ID | Owner's goal | Proposed demonstration |
|---|---|---|
| V05 | Help flesh out the idea, including features, prerequisites, purpose, intended users, infrastructure and constraints where relevant. | For a management system, surface who may change a work order and whether it needs a server. For a private script, ask what its inputs and outputs mean. |
| V06 | Ask for the user's guidelines and hard rules, infer additional guidance from their requirements and distinguish requirements from suggestions. | Record “never send my data off this machine” as binding. Show a suggested parser choice separately and let the user change it. |
| V07 | Keep the user in the loop at the level they desire. Let them redirect work as their understanding evolves. | Run the same project with close guidance and with interruptions only for exceptions. Change one requirement in progress and show which work remains valid. |
| V08 | Preserve the original vision in the user's own words and keep checking the result against its most important features. | Follow a feature from an original statement to a check on the delivered build. Remove the feature while keeping unrelated tests green. PRKit must surface the loss. |

**How the work gets done** — Automation should reduce the human work of coordinating contributors. The owner explicitly wants the simplest effective use of existing tools such as GitHub.

| ID | Owner's goal | Proposed demonstration |
|---|---|---|
| V09 | Automate implementation, environment setup and dependency handling. | Build from a clean starting environment. Identify unavailable prerequisites rather than relying silently on one developer's machine. |
| V10 | Automate independent review, correction and integration. Every developer tests their work. Reviewers remain separate from developers. | A reviewer adds a regression test in an isolated copy. A developer fixes the defect. The reviewer cannot implement or approve its own fix. Recheck the combined result. |
| V11 | Coordinate a small job economically and potentially dozens of concurrent agents on a large one. Keep management overhead proportionate. | Compare one worker with larger runs up to at least two dozen where independent work exists. Measure completed outcomes, errors, coordination cost and waiting time. |
| V12 | Give each agent an appropriate working environment and prevent writers from damaging one another's or the user's work. | Run writers concurrently. Exercise conflicting edits, a human edit and separate changes that pass alone but fail together. Preserve all recoverable work. |
| V13 | Minimize reinterpretation. One orchestrator delegates directly, with no team leads, recursive workers or peer chat. | A tester's reproduction reaches the responsible writer through PRKit. Unrelated tasks continue. A shared question receives one recorded answer. |
| V14 | Give agents the right current information at the right time. | Change a shared assumption mid-run. Check that a dependent worker receives the update and its outdated result cannot be silently accepted. |
| V15 | Give each agent only the access its role and task require. | A reviewer can inspect the change but cannot publish it. A worker cannot obtain another project's private data. Revoking permission stops subsequent use. |
| V16 | Give users spending limits and prevent waste, excess work and unnecessary code. | Race several paid requests against one remaining allowance. Inspect reservations, actual cost, retried work and the reasons for unrelated additions. |
| V17 | Reuse GitHub and established engineering practice where they solve the problem. Avoid duplicate management systems. | A human can inspect and continue a GitHub project through ordinary branches, PRs, reviews and checks. PRKit still delivers a private local result when appropriate. |

**How the result proves itself** — “Physical quality testing” means actually using the built result. What counts as use depends on the project.

| ID | Owner's goal | Proposed demonstration |
|---|---|---|
| V18 | Run the software and verify behavior, business or computational logic, error handling and bugs. | Give a script inputs with a known answer. Inspect its real output and side effects. For a service, check persisted state after restart. |
| V19 | When a UI exists, have an AI agent operate it and evaluate appearance, feel and usability as well as logic. | Launch the build, attempt a real task, record confusion, layout and timing, then verify the underlying effect. Distinguish simulated, emulated, physical-device and human evidence. |
| V20 | Maintain extensive, accurate documentation appropriate to the project. | Verify setup instructions and examples on the delivered version. Change a public behavior and catch stale instructions. |
| V21 | Handle integration, deployment and publication when requested. Private completion is equally valid. | Deliver a usable local output without publishing. In a separate authorized case, verify the actual published version from its destination and test recovery. |
| V22 | Keep reviewing, maintaining and improving existing work. Let ideas feed back into planning within user-defined scope. | Resolve an allowed regression after delivery. Route an unrelated enhancement back to the user as a proposal. Confirm that disabled or expired maintenance stays off. |

**Who directs the work** — The project outlives its running agents. Swarm handles delegation inside a larger product that can plan, build, operate and maintain the result.

| ID | Owner's goal | Proposed demonstration |
|---|---|---|
| V23 | Provide an interactive GUI for observing and steering the project and individual agents. | Inspect the task behind a live worker, its goal, tool activity, evidence and cost. Pause it, redirect the project and verify the recorded change after reopening. |
| V24 | Allow one built-in or external orchestrator per project. A custom agent in its own harness, such as Codex, can use Swarm to delegate directly. | Switch from the built-in orchestrator to an external client without losing decisions. Prove that a second controller and the old session cannot dispatch concurrently. |
| V25 | Manage context and tool execution in isolated harnesses. Developers can look up authorized documentation directly. | Start a fresh agent with no chat history. Retrieve an approved version of a reference, recover a decision, run a tool and verify that private paths, credentials and unrelated workspaces stay inaccessible. |
| V26 | Persist projects, replace agents and continue autonomous development and maintenance across sessions. | Stop the controller mid-run. Resume from recorded state on another model, reconcile in-flight work and service a later maintenance event without resending a completed action. |
| V27 | Connect to the internet, private servers and other machines, including AI compute, only with explicit user approval. | Authorize reading one documentation site, then a separate job on one GPU host. The first grant cannot launch the job. Neither permits production deployment. Revoke access and check enforcement. |
| V28 | Require a finite project-wide spending cap and explicit approval for every paid operation by default. | At zero budget run locally for free. With a positive cap, block even the first paid planning call until approved. An approved expense still cannot exceed the remaining total. |
| V29 | Offer optional automatic approval strictly below a user-set threshold, protected against splitting, retries and related abuses. | Submit two related $0.60 charges against a $1 threshold across different agents. Require approval for the aggregate. Check the same limit through a restart, another provider and simultaneous requests. |
| V30 | Let users choose when Actions run. Check vision alignment and independent code quality concurrently before acceptance. | Complete a single Action and stop. Exercise scheduled and continuous runs under expiring permission. An alignment failure or missing technical evidence prevents acceptance even if the other check passes. |

**Which ideas are settled** — Review and Develop share one engine. Direct delegation, isolated workers, saved handoffs and checks against the vision belong in the product. Independent agents using the output as downstream consumers are part of verification. Unrestricted peer collaboration and recursive delegation are excluded.

**What remains experimental** — Equal wallets, refundable deposits, task bidding and training a small project model remain research ideas. Compare them offline only after a simpler design exists. The mistake ledger records observations and remaining work regardless of any experiment. Fictional credits never authorize a real expense.

**How to keep the goals alive** — This is a proposed working practice for PRKit and for projects it helps create. Keep the user's words, the interpreted behavior and the evidence separate so that future contributors can challenge an interpretation without losing the original request.

1. **At planning** — Link each important change to the few goal IDs it serves. Add a concrete example of success and one failure the user would care about. For new projects, use their own goals and examples.
2. **During work** — Give each worker the relevant goals, global hard rules and versioned examples. Ask for a decision when two goals genuinely conflict. Do not make every worker read or maintain the entire plan.
3. **During verification** — Derive coverage from the actual test, run, file, trace or human observation. Record what was tested, on which version, what happened and what was missed. A passing test unrelated to a goal gives that goal no coverage.
4. **At delivery and later** — Recheck changed behavior and critical journeys on the integrated result. Look for goals with no evidence, including ones that silently disappeared from the task list. Report failures and unknowns. Keep visual or subjective judgments distinct from deterministic checks.
5. **When the owner changes direction** — Preserve the earlier wording and link its replacement. Reconsider affected code, tests and documentation. An implementation or reviewer cannot silently change the product goal to match a result.

**A concrete example of V08** — Suppose a personal script must keep every date, including days without readings. An agent improves the parser and the average stays correct, but an empty day vanishes from the exported file. A check tied to “keep every date” catches what the statistics missed. The [worked experiments](docs/development-pipeline-design.md#coordination) show how this becomes a reusable test and how its failure reaches the right worker.
