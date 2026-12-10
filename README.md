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

The doctor command prints the Python and SQLite versions and checks for SQLite support for strict tables and JSON. The smoke tests exercise the installed CLI and apply the reviewed schema to a temporary database.

## Project status

Setup is the first completed milestone. The next feature adds database initialization, synthetic orders, and idempotent support-case intake.

- [Feature roadmap and acceptance criteria](docs/implementation-plan.md)
- [Reviewed SQLite schema](docs/contracts/schema.sql)
- [Reviewed OpenAPI contract](docs/contracts/openapi.yaml)
