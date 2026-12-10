from argparse import ArgumentParser, Namespace
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys

from .agent.baseline import DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION, AgentError, openai_client, run_case
from .domain.cases import CaseInput, CaseIntent, RunVersions
from .domain.returns import DEFAULT_POLICY_VERSION
from .storage.checkpoints import WorkflowError
from .storage.database import UnsupportedSchemaError, connect_database, initialize_database
from .storage.demo import seed_demo_orders
from .storage.intake import submit_case
from .storage.refunds import check_return_policy, list_refunds, lookup_order, request_refund
from .workflow.worker import inspect_run, work_once


def _doctor(_: Namespace) -> int:
    print(f"Python {sys.version.split()[0]}")
    print(f"SQLite {sqlite3.sqlite_version}")

    try:
        with closing(sqlite3.connect(":memory:")) as database:
            database.execute("CREATE TABLE probe (value TEXT NOT NULL) STRICT")
            database.execute("SELECT json_valid('{}')").fetchone()
    except sqlite3.Error as error:
        print(f"Setup check failed. SQLite needs STRICT tables and JSON support. {error}", file=sys.stderr)
        return 1

    print("Setup check passed.")
    return 0


def _init_db(args: Namespace) -> int:
    initialize_database(args.db)
    print(f"SQLite database initialized at {args.db}.")
    return 0


def _seed_demo(args: Namespace) -> int:
    with connect_database(args.db) as connection:
        count = seed_demo_orders(connection)
    print(f"Inserted {count} synthetic orders.")
    return 0


def _submit_case(args: Namespace) -> int:
    with connect_database(args.db) as connection:
        result = submit_case(
            connection,
            actor_id=args.actor_id,
            idempotency_key=args.idempotency_key,
            payload=CaseInput(args.customer_ref, args.intent, args.message, args.order_ref),
            versions=RunVersions(args.model_id, args.prompt_version, args.policy_version),
        )
    print(json.dumps(asdict(result)))
    return 0


def _run_order_tool(args: Namespace) -> int:
    with connect_database(args.db) as connection:
        result = args.tool(connection, args.run_id)
    print(json.dumps(asdict(result) if result is not None else None))
    return 0


def _refund_ledger(args: Namespace) -> int:
    with connect_database(args.db) as connection:
        print(json.dumps([asdict(refund) for refund in list_refunds(connection)]))
    return 0


def _run_case(args: Namespace) -> int:
    with openai_client() as client, connect_database(args.db) as connection:
        result = run_case(connection, args.run_id, client)
    print(json.dumps(asdict(result), indent=2))
    return 0


def _work_case(args: Namespace) -> int:
    with connect_database(args.db) as connection:
        result = work_once(connection, run_id=args.run_id, max_steps=args.max_steps)
    print(json.dumps(asdict(result) if result else {"status": "idle"}, indent=2))
    return 0


def _inspect_case(args: Namespace) -> int:
    with connect_database(args.db) as connection:
        result = inspect_run(connection, args.run_id)
    print(json.dumps(asdict(result), indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = ArgumentParser(prog="python -m reliant_ai")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="check the local Python and SQLite setup").set_defaults(
        handler=_doctor,
    )

    database_options = ArgumentParser(add_help=False)
    database_options.add_argument("--db", type=Path, default=Path("data/reliant.sqlite3"))
    commands.add_parser(
        "init-db", parents=[database_options], help="initialize the SQLite database",
    ).set_defaults(handler=_init_db)
    commands.add_parser(
        "seed-demo", parents=[database_options], help="insert synthetic orders",
    ).set_defaults(handler=_seed_demo)
    intake = commands.add_parser(
        "submit-case", parents=[database_options], help="queue a support case",
    )
    intake.add_argument("--actor-id", default="demo-operator")
    intake.add_argument("--idempotency-key", required=True)
    intake.add_argument("--customer-ref", required=True)
    intake.add_argument("--order-ref")
    intake.add_argument("--intent", choices=list(CaseIntent), required=True)
    intake.add_argument("--message", required=True)
    intake.add_argument("--model-id", default=DEFAULT_MODEL_ID)
    intake.add_argument("--prompt-version", default=DEFAULT_PROMPT_VERSION)
    intake.add_argument("--policy-version", default=DEFAULT_POLICY_VERSION)
    intake.set_defaults(handler=_submit_case)

    for name, help_text, tool in (
        ("lookup-order", "look up the order linked to a run", lookup_order),
        ("check-return-policy", "evaluate return eligibility for a run", check_return_policy),
        ("request-refund", "record an eligible simulated refund", request_refund),
    ):
        command = commands.add_parser(name, parents=[database_options], help=help_text)
        command.add_argument("--run-id", required=True)
        command.set_defaults(handler=_run_order_tool, tool=tool)
    commands.add_parser(
        "refund-ledger", parents=[database_options], help="list simulated refunds",
    ).set_defaults(handler=_refund_ledger)
    baseline = commands.add_parser(
        "run-case", parents=[database_options], help="run the OpenAI tool-calling baseline",
    )
    baseline.add_argument("--run-id", required=True)
    baseline.set_defaults(handler=_run_case)

    worker = commands.add_parser(
        "work-case", parents=[database_options], help="process or resume one queued run",
    )
    worker.add_argument("--run-id", help="defaults to the oldest ready run")
    worker.add_argument("--max-steps", type=int, help="pause after saving this many checkpoint steps")
    worker.set_defaults(handler=_work_case)
    inspection = commands.add_parser(
        "inspect-case", parents=[database_options], help="show run state and checkpoint history",
    )
    inspection.add_argument("--run-id", required=True)
    inspection.set_defaults(handler=_inspect_case)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (AgentError, OSError, sqlite3.Error, UnsupportedSchemaError, WorkflowError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
