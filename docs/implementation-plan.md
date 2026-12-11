# Reliant AI implementation plan

Build one Python agent for a simulated storefront. The portfolio demo ends with a replacement worker completing a case after a forced crash with one refund in the ledger. Start each feature from its predecessor's passing checks so the failure is easy to isolate when behavior changes.

## Repository structure

The tree shows where each feature will live. The setup milestone creates only the files it uses.

```text
reliant-ai/
  pyproject.toml                  Python packaging and Pytest configuration [F00]
  README.md                       Setup and reproducible demo instructions [F00, F10]
  docs/
    implementation-plan.md        Feature order, boundaries, and acceptance checks [F00]
    contracts/
      openapi.yaml                Operator API contract [F00, F07]
  src/reliant_ai/
    __main__.py                   CLI entry point [F00]
    storage/                      SQLite connections, migrations, repositories, fixtures [F01]
    domain/                       Case, order, policy, approval, and refund rules [F01–F05]
    agent/                        Tool schemas, OpenAI adapter, and baseline loop [F03]
    workflow/                     Checkpoints, worker, leases, and restart [F04–F06]
    api/                          FastAPI routes and request/response mapping [F07]
    evals/                        Fixtures, expected outcomes, and benchmark runner [F08]
    demo/                         Portfolio crash runner and evidence report [F10]
  tests/                          Setup, unit, database, subprocess, and API tests
  web/                            React and TypeScript operator UI [F09]
```

The API and CLI call the same application services. The workflow coordinates model calls and tool execution. Domain tools enforce rules and call storage through transactions. The model adapter handles provider input and output. The dashboard reads case, trace, and metrics data through FastAPI.

## Features in build order

| ID | Feature | Depends on | Status |
| --- | --- | --- | --- |
| F00 | Local setup | | Complete |
| F01 | SQLite storage and case intake | F00 | Complete |
| F02 | Order, policy, and refund tools | F01 | Complete |
| F03 | Real tool-calling baseline | F02 | Complete |
| F04 | Checkpointed execution | F03 | Complete |
| F05 | Human review and escalation | F04 | Complete |
| F06 | Crash recovery and replay | F05 | Complete |
| F07 | Operator API, traces, and metrics | F06 | Complete |
| F08 | Evaluation harness and benchmark | F07 | Complete |
| F09 | Operator dashboard | F07 | Complete |
| F10 | Portfolio demo and documentation | F08, F09 | Complete |

### F00 · Local setup

Create a local Git repository, a Python package with a doctor command, a dev extra for Pytest, and setup smoke tests. Import the reviewed design contracts and document the setup for Windows, macOS, and Linux.

**Done when** a clean environment can install the project, run the doctor command, and pass the CLI and SQLite smoke tests without provider credentials.

### F01 · SQLite storage and case intake

Move the reviewed SQL into the Python package as migration 001 and update the schema link and smoke test to use it. Add a connection factory, repeatable initialization, synthetic orders, and case intake through a small CLI or callable service. On new intake, write the case, queued run, initial checkpoint, and audit entry in one transaction. Record configured model, prompt, and policy versions, using fixture values in storage tests. Scope the intake key to the operator and hash normalized input.

**Done when** a file-backed database reopens with its data intact, repeated initialization preserves data, and repeating intake with the same operator, key, and input returns the same case. Changed input with the same key raises a conflict. A forced failure leaves zero partial intake rows.

**Delivered** `init-db` applies the packaged migration, `seed-demo` inserts six synthetic orders, and `submit-case` creates the case, run, first checkpoint, and audit event. The callable intake shares those retry rules with the CLI.

### F02 · Order, policy, and refund tools

Bind tool calls to the customer and order recorded on the case. The policy uses an inclusive 30-day window after delivery, allows one full refund per order, and requires approval at $100.00 or more. Use integer cents and a stable operation key derived from run and order. Write the refund and its audit event together.

**Done when** tests cover order ownership, missing orders, ineligible items, the time and amount boundaries, and two competing refund attempts. A retry returns its original refund record. A tool verifies that approval is required and leaves the ledger empty until the operator decision is wired into the workflow in F05.

**Delivered** `lookup-order`, `check-return-policy`, and `request-refund` use the customer and order on the saved run. `refund-ledger` shows the committed simulated refunds. Approval-required requests return a decision for human review, which will be wired into the workflow in F05.

### F03 · Real tool-calling baseline

Add an OpenAI Responses API adapter and a bounded single-agent loop. Validate tool names and arguments, attach tool results by call ID, and record provider and prompt versions. Use scenario fixtures and a scripted provider for automated tests. Keep the baseline able to restart from intake for F08.

**Done when** one live order inquiry and one eligible simulated refund each exercise actual provider tool calling. Scripted tests also reject invalid arguments and stop at the tool-call limit.

**Delivered** `run-case` uses the OpenAI SDK, sends each tool result with its call ID, and emits a trace. The scripted SDK tests cover an order inquiry, a simulated refund, and a restart after a provider failure. The two hosted smoke cases passed with `gpt-6-luna`. The model called the order lookup for both cases and the policy and refund tools for the refund case. SQLite recorded one $65 receipt.

### F04 · Checkpointed execution

Add a worker that claims queued runs with a lease and persists model inputs and outputs, tool plans and results, retry counts, and terminal outcomes. Save the tool plan before executing it. Keep provider calls outside SQLite write transactions. F06 adds expired-lease takeover and stale-worker checks.

**Done when** the worker can load each checkpoint phase from a reopened database, continue at the expected step, and skip a completed case.

**Delivered** `work-case` claims a ready run, saves each model or tool step, and can pause after a chosen number of steps. A new worker starts at the saved checkpoint. `inspect-case` shows the phase history. Model retries persist their attempt count and next eligible time. Approval-required outcomes are recorded as referrals until F05 adds reviewer decisions.

### F05 · Human review and escalation

Persist a proposal with its fixed order and amount when policy requires review. Record authenticated operator decisions and their audit entries. An approval requeues the same run and triggers a policy check when the tool executes. A denial routes the case to a human. Route missing information, unclear requests, and policy exceptions to escalation.

**Done when** repeated identical decisions return the stored state, conflicting decisions fail, a proposal for another case cannot be approved, and the refund ledger remains empty until a valid decision allows the action.

**Delivered** Eligible refunds requiring review save a fixed proposal and an `approval_pending` checkpoint. `decide-approval` records the authenticated local reviewer decision. Approval resumes the original run and links the simulated refund to its proposal after policy revalidation. Denial records an escalated outcome and audit event. `inspect-case` includes the review decision.

### F06 · Crash recovery and replay

Reclaim expired leases, increment the lease version on takeover, and check it on every worker write. Enforce persisted retry budgets and add subprocess fault tests. Commit the refund and its audit entry together. Save the terminal checkpoint and status in a subsequent transaction. Reconcile a refund already recorded for a run before reporting terminal failure.

**Done when** stopping the process before the refund transaction commits leaves no refund, and stopping it after commit leaves one. A replacement worker finishes both cases with one refund each, and the stale worker's lease version cannot authorize another write.

**Delivered** `work-case` claims expired leases and logs the takeover with the old and new lease versions. Refund writes and checkpoint updates verify the current lease inside their transactions. Subprocess tests cover both commit boundaries, approved refunds, and competing replacements. Before saving a terminal failure, the worker checks the committed ledger for a receipt.

### F07 · Operator API, traces, and metrics

Implement the six operations in the OpenAPI contract for intake, queue, case detail, decisions, traces, and metrics. Use a configured bearer credential mapped to an operator ID. Expose redacted, ordered events and label end-to-end latency as including approval wait.

**Done when** integration tests verify the contract, authentication, pagination, retry behavior, and approval conflicts. A case trace shows the order lookup, policy decision, approval or escalation, refund outcome, and recovery events that occurred.

**Delivered** FastAPI serves the six operator routes and interactive docs at `/docs`. Case intake and review reuse the SQLite services. The API returns paginated queues and traces, and computes status counts, recovered runs, and nearest-rank p95 duration from the selected case cohort.

### F08 · Evaluation harness and benchmark

Use the same tools, policy, fixtures, and model settings for the baseline and checkpointed runs. The baseline restarts the logical case from intake after interruption. The checkpointed run continues from the saved phase. Both use the same refund protections. Reset data per scenario and inject matching failures. Record scripted fault tests and live model evaluations separately.

**Done when** one command produces a report with at least 42 scenarios, case IDs, run modes, and denominators. Report correct outcomes, valid tool decisions, recovery success, duplicate refunds, model calls, and latency. Verify that the checks detect a deliberate regression, such as permitting an ineligible refund.

**Delivered** `benchmark` runs 42 scripted scenarios in each mode, including 12 matched refund interruptions. It checks the outcome, tool decisions, ledger, and recovery path, reports per-trial evidence and aggregate metrics, and exits nonzero on regressions. CI runs the full scripted suite. A separate live-provider command evaluates the 30 scenarios without injected faults.

### F09 · Operator dashboard

Build a React and TypeScript case queue, case detail and approval controls, trace timeline, and metrics view. Use the FastAPI contract for loading, errors, empty states, and status updates.

**Done when** an operator can submit a case, approve or deny a proposal, inspect a terminal outcome, and review the resulting trace and metrics from the UI.

**Delivered** The React dashboard calls the six FastAPI operations for intake, the queue, case detail, refund decisions, traces, and metrics. It shows recorded receipts and escalations, supports status filters and paginated data, and refreshes active workflow state. Chromium CI exercises both refund decisions and intake replay against the real API, SQLite, and the worker with scripted model replies.

### F10 · Portfolio demo and documentation

Document setup, a one-command local demo, and benchmark reproduction. Record the forced crash and show the single ledger entry and recovered case. Include architecture trade-offs and observed benchmark results in the README.

**Done when** another developer can reproduce the demo from a fresh checkout, obtain a benchmark report, and verify every metric cited in the README or resume.

**Delivered** `demo` kills a real worker subprocess after the refund commit, verifies that a replacement resumes the saved checkpoint, and checks that the receipt and ledger count stay the same. `--output-dir` keeps the HTML walkthrough, JSON evidence, and SQLite database. README documents the setup, benchmark commands, measured scripted results, and architecture trade-offs. CI runs both the demo and benchmark on Linux and Windows.
