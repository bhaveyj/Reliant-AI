"""Run a loopback-only dashboard demo with isolated data and scripted model replies."""

from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import time_ns

import uvicorn

from reliant_ai.agent.baseline import DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION
from reliant_ai.api.app import OperatorSettings, create_app
from reliant_ai.domain.cases import CaseInput, CaseIntent, RunVersions
from reliant_ai.domain.returns import DAY_MS, DEFAULT_POLICY_VERSION
from reliant_ai.evals.scripted import scripted_client
from reliant_ai.storage.database import connect_database, initialize_database
from reliant_ai.storage.demo import seed_demo_orders
from reliant_ai.storage.intake import submit_case
from reliant_ai.workflow.worker import work_once


DEMO_TOKEN = "reliant-local-demo"
DEMO_OPERATOR = "demo-operator"


def seed(path: Path, sample_cases: bool) -> None:
    initialize_database(path)
    now = time_ns() // 1_000_000
    with connect_database(path) as database, scripted_client() as model:
        seed_demo_orders(database, now_ms=now)
        database.executemany(
            """
            INSERT INTO orders (order_ref, customer_ref, status, delivered_at_ms, returnable, total_cents)
            VALUES (?, 'customer-101', 'delivered', ?, 1, ?)
            """,
            [("order-210", now - 2 * DAY_MS, 14_500), ("order-211", now - 3 * DAY_MS, 18_900)],
        )
        if sample_cases:
            versions = RunVersions(DEFAULT_MODEL_ID, DEFAULT_PROMPT_VERSION, DEFAULT_POLICY_VERSION)
            for order, intent, message in (
                ("order-205", CaseIntent.REFUND_REQUEST, "The accessory does not fit. Could I return it?"),
                ("order-207", CaseIntent.ORDER_INQUIRY, "Has my package shipped yet?"),
                ("order-206", CaseIntent.REFUND_REQUEST, "Can I still return the order from last month?"),
                ("order-211", CaseIntent.REFUND_REQUEST, "I'd like to return this unopened order."),
            ):
                case = submit_case(
                    database, actor_id=DEMO_OPERATOR, idempotency_key=order,
                    payload=CaseInput("customer-101", intent, message, order), versions=versions,
                )
                work_once(database, run_id=case.run_id, client=model)


def drain_queue(path: Path, stop: Event) -> None:
    with connect_database(path) as database, scripted_client() as model:
        while not stop.is_set():
            work_once(database, client=model)
            stop.wait(0.25)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--sample-cases", action="store_true", help="preload four example cases")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="reliant-dashboard-") as directory:
        path = Path(directory) / "demo.sqlite3"
        seed(path, args.sample_cases)
        stop = Event()
        worker = Thread(target=drain_queue, args=(path, stop), daemon=True)
        worker.start()
        try:
            uvicorn.run(create_app(OperatorSettings(path, DEMO_OPERATOR, DEMO_TOKEN)), host="127.0.0.1", port=args.port)
        finally:
            stop.set()
            worker.join()


if __name__ == "__main__":
    main()
