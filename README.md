# Reliant AI

Reliant AI is a portfolio project for a crash-resilient customer-support agent. The simulated storefront workflow will look up an order, apply the return policy, and record a refund or send the case to an operator. The main demo will interrupt a worker immediately after a refund commits and show the case completing after restart with one refund in the ledger.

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

## Project status

Local setup, SQLite storage, case intake, and the order and refund tools are complete. The next feature connects the single-agent loop to the OpenAI Responses API.

- [Feature roadmap and acceptance criteria](docs/implementation-plan.md)
- [Initial SQLite migration](src/reliant_ai/storage/migrations/001_initial.sql)
- [Reviewed OpenAPI contract](docs/contracts/openapi.yaml)
