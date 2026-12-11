from argparse import ArgumentParser, Namespace
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
from getpass import getpass
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory, mkdtemp

from .agent.baseline import DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION, AgentError, openai_client, run_case
from .domain.approvals import ReviewDecision, authenticate_reviewer
from .domain.cases import CaseInput, CaseIntent, RunVersions
from .domain.returns import DEFAULT_POLICY_VERSION
from .storage.approvals import record_decision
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


def _decide_approval(args: Namespace) -> int:
    reviewer_id = os.environ.get("RELIANT_REVIEWER_ID", "")
    expected_token = os.environ.get("RELIANT_REVIEWER_TOKEN", "")
    if not reviewer_id.strip() or not expected_token.strip():
        raise ValueError("Configure RELIANT_REVIEWER_ID and RELIANT_REVIEWER_TOKEN before recording a decision.")
    if args.token_stdin:
        supplied_token = sys.stdin.readline().rstrip("\r\n")
    else:
        supplied_token = getpass("Reviewer token: ")
    reviewer = authenticate_reviewer(reviewer_id, expected_token, supplied_token)
    with connect_database(args.db) as connection:
        result = record_decision(
            connection, case_id=args.case_id, approval_id=args.approval_id, reviewer=reviewer,
            decision=ReviewDecision(args.decision), note=args.note,
        )
    print(json.dumps(asdict(result), indent=2))
    return 0


def _benchmark(args: Namespace) -> int:
    from .evals.report import benchmark

    report = benchmark(args.provider, args.model_id)
    if args.output is None:
        print(json.dumps(report, indent=2))
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"{report['provider']} benchmark with {report['scenario_count']} scenarios and {report['trial_count']} trials")
        for mode, summary in report["summary"].items():
            outcomes = summary["correct_outcomes"]
            tools = summary["valid_tool_decisions"]
            recovery = summary["recovery"]
            print(
                f"{mode}: {outcomes['passed']}/{outcomes['total']} correct outcomes, "
                f"{tools['passed']}/{tools['total']} valid tool paths, "
                f"{recovery['passed']}/{recovery['total']} recovered, "
                f"{summary['duplicate_refunds']['count']} duplicate refunds, "
                f"{summary['model_calls']['count']} model calls, "
                f"p95 {summary['latency_ms']['p95']} ms"
            )
        print(f"Full report: {args.output}")
    return 0 if report["passed"] else 1


def _portfolio_demo(args: Namespace) -> int:
    from .demo.portfolio import run_portfolio_demo
    from .demo.report import print_summary, write_report

    if args.output_dir is None:
        with TemporaryDirectory(prefix="reliant-portfolio-") as directory:
            print_summary(run_portfolio_demo(Path(directory)))
    else:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        directory = Path(mkdtemp(prefix="run-", dir=args.output_dir.resolve()))
        run = run_portfolio_demo(directory)
        write_report(directory, run)
        print_summary(run)
        print(f"Open {directory / 'report.html'}")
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
        "work-case", parents=[database_options], help="process a ready run or recover an expired lease",
    )
    worker.add_argument("--run-id", help="defaults to the oldest ready or recoverable run")
    worker.add_argument("--max-steps", type=int, help="pause after saving this many checkpoint steps")
    worker.set_defaults(handler=_work_case)
    inspection = commands.add_parser(
        "inspect-case", parents=[database_options], help="show run state and checkpoint history",
    )
    inspection.add_argument("--run-id", required=True)
    inspection.set_defaults(handler=_inspect_case)

    approval = commands.add_parser(
        "decide-approval", parents=[database_options], help="record a human refund decision",
    )
    approval.add_argument("--case-id", required=True)
    approval.add_argument("--approval-id", required=True)
    approval.add_argument("--decision", choices=list(ReviewDecision), required=True)
    approval.add_argument("--note")
    approval.add_argument("--token-stdin", action="store_true", help="read the reviewer token from stdin")
    approval.set_defaults(handler=_decide_approval)

    benchmark = commands.add_parser("benchmark", help="compare baseline and checkpointed execution on fresh fixtures")
    benchmark.add_argument("--provider", choices=["scripted", "live"], default="scripted")
    benchmark.add_argument("--model-id", default=DEFAULT_MODEL_ID)
    benchmark.add_argument("--output", type=Path, help="write the full JSON report to this path")
    benchmark.set_defaults(handler=_benchmark)

    demo = commands.add_parser("demo", help="kill and recover a simulated refund worker in an isolated database")
    demo.add_argument("--output-dir", type=Path, help="keep a new run's visual report, JSON evidence and SQLite database")
    demo.set_defaults(handler=_portfolio_demo)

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
