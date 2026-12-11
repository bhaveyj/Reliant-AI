# Reliant AI

Reliant AI is a crash-resilient customer-support agent for a simulated storefront. It looks up orders, applies return policy, and records a refund or escalates the case to a human. FastAPI and a React dashboard expose the case, approval, audit trace, and workflow metrics.

## Run the portfolio demo

After [local setup](#local-setup), run one command from the checkout with the virtual environment active. The demo uses synthetic data and scripted model replies.

```sh
python -m reliant_ai demo --output-dir data/portfolio-demo
```

![Recorded Reliant AI run showing the worker crash after refund commit, takeover at checkpoint 6, and one $65 receipt reused in the final ledger.](docs/media/crash-recovery.png)

1. The command seeds a fresh database and starts a worker subprocess. It kills that process immediately after the $65 refund commits, while checkpoint 6 still holds the planned refund tool.
2. An attempted takeover just before expiry is blocked. The command advances the demo clock to the saved lease expiry, then runs a replacement worker from checkpoint 6.
3. The replacement reuses the original receipt and completes the case. The command checks that the ledger contains the same single receipt and the audit trail contains one refund commit.

Open the printed `report.html` path for the visual walkthrough. The same run directory contains `report.json` with the process IDs, exit code, lease and checkpoint evidence, and ordered audit events. It also contains `store.sqlite3`.

Use the `run_id` in the report and the printed run directory to inspect the SQLite evidence independently.

```sh
python -m reliant_ai inspect-case --db "data/portfolio-demo/run-<suffix>/store.sqlite3" --run-id "<run_id>"
python -m reliant_ai refund-ledger --db "data/portfolio-demo/run-<suffix>/store.sqlite3"
```

Each invocation creates a new run directory. Run `python -m reliant_ai demo` for the terminal walkthrough with temporary storage. GitHub Actions runs the portfolio demo on Linux and Windows.

## Local setup

Run from this directory with Python 3.12 or newer. Setup and its tests run without an OpenAI API key.

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m reliant_ai doctor
.\.venv\Scripts\python.exe -m pytest
```

**macOS and Linux**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m reliant_ai doctor
.venv/bin/python -m pytest
```

The doctor command prints the Python and SQLite versions and checks for SQLite support for strict tables and JSON. The test suite uses temporary databases.

## Try case intake

With the virtual environment active, run these commands from the project directory.

```sh
python -m reliant_ai init-db
python -m reliant_ai seed-demo
python -m reliant_ai submit-case --idempotency-key demo-1 --customer-ref customer-101 --order-ref order-205 --intent refund_request --message "Please refund my order."
```

The CLI creates a database at `data/reliant.sqlite3`. Add `--db PATH` after a command to use a different file. Initialization and seeding can run again against the same database. The seeded delivery dates are set when the orders are first inserted.

Submission returns a case ID, a run ID, and status `queued`. Repeat the same command to get the same IDs with `"created": false`. Reusing that key for different input returns a conflict. Keys are scoped to the supplied operator, which defaults to `demo-operator` in the local CLI.

## Try return eligibility and the refund ledger

After initializing and seeding a fresh database, run the following in PowerShell with the virtual environment active.

```powershell
$eligible = python -m reliant_ai submit-case --idempotency-key demo-1 --customer-ref customer-101 --order-ref order-205 --intent refund_request --message "Please refund my order." | ConvertFrom-Json
python -m reliant_ai lookup-order --run-id $eligible.run_id
python -m reliant_ai check-return-policy --run-id $eligible.run_id
python -m reliant_ai request-refund --run-id $eligible.run_id
python -m reliant_ai request-refund --run-id $eligible.run_id

$review = python -m reliant_ai submit-case --idempotency-key demo-review --customer-ref customer-101 --order-ref order-204 --intent refund_request --message "Please check my return." | ConvertFrom-Json
python -m reliant_ai check-return-policy --run-id $review.run_id
python -m reliant_ai request-refund --run-id $review.run_id
python -m reliant_ai refund-ledger
```

The $65.00 order is eligible. Both refund requests return the same refund ID, and `created` is true on the first call. The $120.00 order requires approval, so the ledger contains one entry. These CLI commands operate on synthetic orders and a local SQLite ledger.

## Try OpenAI tool calling

Install the project with the setup commands above and set `OPENAI_API_KEY` locally for live requests. New cases default to `gpt-6-luna`. Use `--model-id` at intake to select a different Responses API model with function calling. [OpenAI developer quickstart](https://developers.openai.com/api/docs/quickstart) · [GPT-6 Luna model](https://developers.openai.com/api/docs/models/gpt-6-luna)

Run the two scenarios in PowerShell with a new synthetic database.

```powershell
$db = "data/f03-demo.sqlite3"
python -m reliant_ai init-db --db $db
python -m reliant_ai seed-demo --db $db

$inquiry = python -m reliant_ai submit-case --db $db --idempotency-key agent-inquiry --customer-ref customer-101 --order-ref order-207 --intent order_inquiry --message "Has my order shipped?" | ConvertFrom-Json
python -m reliant_ai run-case --db $db --run-id $inquiry.run_id

$refund = python -m reliant_ai submit-case --db $db --idempotency-key agent-refund --customer-ref customer-101 --order-ref order-205 --intent refund_request --message "Please refund this order." | ConvertFrom-Json
python -m reliant_ai run-case --db $db --run-id $refund.run_id
python -m reliant_ai refund-ledger --db $db
```

`run-case` prints the configured model, model returned by the API, prompt version, and a trace with each function name, call ID, and tool result. The agent uses case-scoped tools and reports refund success from the committed SQLite record. The baseline starts from the saved case each time. Retrying after a refund commit reuses the original ledger row when the model calls the refund tool again.

The hosted smoke run with `gpt-6-luna` looked up the shipped order, then completed the separate refund case through order lookup, return policy, and refund creation. The simulated ledger contained one $65.00 receipt. Run `python -m pytest tests/test_agent.py` to exercise the SDK integration with scripted API responses and the real tools and SQLite ledger without credentials. [OpenAI function calling guide](https://developers.openai.com/api/docs/guides/function-calling)

## Try checkpoint pause and resume

With `OPENAI_API_KEY` set and the virtual environment active, run the following in PowerShell.

```powershell
$db = "data/f04-demo.sqlite3"
python -m reliant_ai init-db --db $db
python -m reliant_ai seed-demo --db $db
$case = python -m reliant_ai submit-case --db $db --idempotency-key checkpoint-refund --customer-ref customer-101 --order-ref order-205 --intent refund_request --message "Please refund my order." | ConvertFrom-Json

python -m reliant_ai work-case --db $db --run-id $case.run_id --max-steps 1
python -m reliant_ai inspect-case --db $db --run-id $case.run_id
python -m reliant_ai work-case --db $db --run-id $case.run_id
python -m reliant_ai inspect-case --db $db --run-id $case.run_id
python -m reliant_ai refund-ledger --db $db
```

The first worker saves one step and releases the run. When that step is a model tool selection, the checkpoint is `tool_planned`. A new worker loads the saved call, executes it, and adds its result under the original call ID. Inspection shows checkpoint phases and tool names while provider transcripts stay in SQLite.

Run `python -m pytest tests/test_worker.py` for the same storage and resume checks with scripted responses. A controlled pause releases the lease immediately. The `run-case` command runs the restart-from-intake baseline.

## Try human refund review

A simulated refund of $100.00 or more waits for a reviewer. To run the example with a live model, set `OPENAI_API_KEY`. Configure `RELIANT_REVIEWER_ID` and a locally chosen `RELIANT_REVIEWER_TOKEN` in the same environment. The decision command prompts for the token without echoing it.

```powershell
$db = "data/f05-review.sqlite3"
python -m reliant_ai init-db --db $db
python -m reliant_ai seed-demo --db $db
$case = python -m reliant_ai submit-case --db $db --idempotency-key review-demo --customer-ref customer-101 --order-ref order-204 --intent refund_request --message "Please refund my order." | ConvertFrom-Json

$waiting = python -m reliant_ai work-case --db $db --run-id $case.run_id | ConvertFrom-Json
python -m reliant_ai refund-ledger --db $db
python -m reliant_ai decide-approval --db $db --case-id $case.case_id --approval-id $waiting.progress.approval.id --decision approve
python -m reliant_ai work-case --db $db --run-id $case.run_id
python -m reliant_ai inspect-case --db $db --run-id $case.run_id
python -m reliant_ai refund-ledger --db $db
```

Approval queues the same run. The worker validates the current order against the approved proposal before recording the simulated refund. Repeat the example with a fresh database and change the decision to `deny` to see the case escalate with an empty ledger. The reviewer command and the approved refund step run without model calls. Run `python -m pytest tests/test_approvals.py` to verify both paths with scripted model replies and no API key.

## Verify crash recovery

```sh
python -m pytest tests/test_recovery.py -v
```

The tests kill a worker subprocess immediately before and immediately after the simulated refund transaction commits. They advance a test clock to the original lease expiry and have a replacement worker resume from the saved tool plan. Both scenarios finish with one refund. The after-commit scenario also verifies that the refund ID stays the same. Model replies are scripted, so the crash tests run without an API key.

During a local run, the worker renews its two-minute lease as it saves steps. After an abrupt exit, another `work-case` invocation can take over once the lease expires. `inspect-case` shows the lease version, expiration, recovery count, and checkpoint history. An expired worker cannot update the run or record a refund. The ledger and refund audit event commit together, and the next checkpoint can replay the original receipt from the ledger.

## Inspect cases in the FastAPI docs

Set `RELIANT_OPERATOR_ID` and `RELIANT_OPERATOR_TOKEN` to a local operator identity and a private bearer token in the API server's environment. Set `RELIANT_DB_PATH` to the SQLite file you initialized and ran the worker against. It defaults to `data/reliant.sqlite3`.

```sh
python -m uvicorn reliant_ai.api.app:create_app --factory --host 127.0.0.1 --port 8000
```

Open the [local Swagger UI](http://127.0.0.1:8000/docs), select **Authorize**, and enter the operator token. Expand an operation, select **Try it out**, enter its parameters, and select **Execute**.

1. Run `GET /v1/cases` to find a case ID. Run `GET /v1/cases/{case_id}` with that ID to inspect its current status, outcome, approval, and refund.
2. Run `GET /v1/cases/{case_id}/trace` with the same ID. Use `next_after` as the next `after` value to page through the audit events.
3. Run `GET /v1/metrics` for the last seven days, or pass a timezone-aware `since` timestamp. The p95 is the end-to-end elapsed time for terminal cases in that cohort and includes approval wait.

The API queues work for the checkpointed worker. Use `work-case` to advance a queued case. The API can read cases, traces, and metrics without contacting OpenAI. Swagger UI loads its assets from its default CDN.

## Run the evaluation benchmark

```sh
python -m reliant_ai benchmark --output data/benchmark-scripted.json
```

The default suite runs 42 synthetic scenarios in both modes, for 84 trials without an API key. Each trial starts with a fresh temporary SQLite database. The baseline restarts the same logical case from intake after an injected interruption. The checkpointed worker takes over after simulated lease expiry and resumes its saved tool plan. Both use the production tools and refund protections. Twelve scenarios interrupt execution at a refund transaction boundary, six before commit and six after commit. Approval cases end at the operator handoff in both modes.

The JSON report includes scenario, case and run IDs, expected and actual outcomes, tool decisions per attempt, checkpoint and receipt evidence for fault trials, and aggregate metrics with denominators. Model-call counts include both attempts and count calls to the provider adapter. Latency measures local elapsed time from execution through recovery with lease waiting skipped. The scripted timings include the local SDK mock and SQLite work. The command exits with code 1 if any trial fails and still writes the report.

### Reproduced scripted results

| Metric | Baseline | Checkpointed |
| --- | ---: | ---: |
| Correct outcomes | 42/42 | 42/42 |
| Valid tool paths | 42/42 | 42/42 |
| Recovery success | 12/12 | 12/12 |
| Duplicate refunds | 0 in 42 trials | 0 in 42 trials |
| Model calls | 172 across 42 trials | 132 across 42 trials |

The checkpointed mode used 40 fewer model calls, a 23.3% reduction in this scripted suite. Verify the table in `summary.baseline` and `summary.checkpointed` in the generated JSON. For per-attempt proof, find the two `refund-standard-after-commit` trials and compare `attempts`, `refund_ids_at_interrupt`, and `ledger`. The report also contains p50 and p95 latency measured on the machine running it.

To evaluate actual model tool behavior, configure `OPENAI_API_KEY` and choose a model your account can use. This sends the 30 synthetic scenarios without injected faults to OpenAI in both modes and writes a separate report.

```sh
python -m reliant_ai benchmark --provider live --output data/benchmark-live.json
```

The eval scores structured decisions and persisted results. It checks the tool path and policy codes, verifies ledger writes and replay identity, and compares the run outcome with the fixture's expectation. GitHub Actions runs the scripted benchmark and the regression test that deliberately allows an expired refund and checks that the report flags it.

## Try the operator dashboard

With the Python environment active, start the loopback demo from the repository root. It creates a temporary SQLite database and uses scripted model replies.

```sh
python web/demo.py --sample-cases
```

In a second terminal, use Node.js 22.12+ (or 20.19+) and install the locked frontend dependencies.

```sh
cd web
npm ci
npm run dev
```

1. Open [the operator dashboard](http://127.0.0.1:5173) and connect with the local demo token `reliant-local-demo`.
2. Choose **New case** and submit a refund request for `customer-101` and `order-204`. The demo worker prepares the $120.00 proposal. Approve it and check the receipt in **Refund ledger**.
3. Submit a second refund request for `customer-101` and `order-210`. Deny the $145.00 proposal and check that the case escalates with an empty ledger.
4. Expand an event in **Execution trace** to see its audit details. Use **Workflow metrics** to inspect counts and p95 case time for the selected window.

To connect to an existing storefront database, run the normal [FastAPI server](#inspect-cases-in-the-fastapi-docs), enter its configured operator token, and run `work-case` to process queued work. The dashboard sends requests through Vite's same-origin proxy to port 8000 by default. Set `RELIANT_API_URL` before starting Vite to use a different API address. The dashboard keeps the operator token in memory until disconnect or reload.

From `web`, run `npm run build` and `npx playwright install chromium`, then `npm test` with the Python environment active. Playwright starts the isolated demo and dashboard on separate test ports.

## Architecture trade-offs

- **Checkpoints and replay.** Persisting a planned tool and its result adds SQLite writes and storage for provider context. A replacement can resume at the saved step. The baseline starts from intake and may repeat model calls.
- **Refund consistency.** SQLite commits the simulated receipt and its audit event together. A stable operation key recovers the same receipt on replay, and unique run and order constraints prevent a second ledger entry. SQLite serializes writes, and an external payment provider would need its own idempotency guarantee.
- **Worker ownership.** A versioned lease fences stale workers. The lease window reserves time for the current worker and delays takeover after a crash. The portfolio demo accelerates that window with a test clock.

## Project status

The portfolio demo and scripted benchmark run without API credentials.

- [Feature roadmap and acceptance criteria](docs/implementation-plan.md)
- [Initial SQLite migration](src/reliant_ai/storage/migrations/001_initial.sql)
- [Reviewed OpenAPI contract](docs/contracts/openapi.yaml)
