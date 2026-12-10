import json
import subprocess
import sys


def test_demo_intake_and_refund_from_cli(tmp_path):
    database = tmp_path / "Demo store" / "cli.sqlite3"

    def run(command, *args, check=True):
        return subprocess.run(
            [sys.executable, "-m", "reliant_ai", command, "--db", str(database), *args],
            check=check,
            capture_output=True,
            text=True,
            timeout=10,
        )

    run("init-db")
    assert "Inserted 6 synthetic orders." in run("seed-demo").stdout
    assert "Inserted 0 synthetic orders." in run("seed-demo").stdout
    flags = (
        "--idempotency-key", "demo-1",
        "--customer-ref", "customer-101",
        "--order-ref", "order-205",
        "--intent", "refund_request",
    )
    first = json.loads(run("submit-case", *flags, "--message", "Please refund my order.").stdout)
    replay = json.loads(run("submit-case", *flags, "--message", "Please refund my order.").stdout)
    assert first["created"] and first["status"] == "queued"
    assert replay == {**first, "created": False}
    conflict = run("submit-case", *flags, "--message", "Different request.", check=False)
    assert conflict.returncode == 2
    assert "different request" in conflict.stderr

    run_flag = ("--run-id", first["run_id"])
    order = json.loads(run("lookup-order", *run_flag).stdout)
    decision = json.loads(run("check-return-policy", *run_flag).stdout)
    assert order["order_ref"] == "order-205"
    assert decision["code"] == "eligible"
    assert decision["amount_cents"] == order["total_cents"] == 6500

    first_refund = json.loads(run("request-refund", *run_flag).stdout)
    retry_refund = json.loads(run("request-refund", *run_flag).stdout)
    ledger = json.loads(run("refund-ledger").stdout)
    assert first_refund["created"]
    assert retry_refund == {**first_refund, "created": False}
    assert ledger == [first_refund["refund"]]
