from dataclasses import asdict
import json
import subprocess
import sys

from reliant_ai.storage.database import connect_database
from reliant_ai.storage.refunds import list_refunds
from reliant_ai.workflow.worker import inspect_run


def test_portfolio_command_records_real_termination_and_one_persisted_refund(tmp_path):
    output = tmp_path / "Portfolio demo"
    output.mkdir()
    existing = output / "previous-report.txt"
    existing.write_text("Existing evidence.", encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, "-m", "reliant_ai", "demo", "--output-dir", str(output)],
        check=True, capture_output=True, text=True, timeout=40,
    )
    evidence, = output.glob("run-*")
    report = json.loads((evidence / "report.json").read_text(encoding="utf-8"))
    visual = (evidence / "report.html").read_text(encoding="utf-8")
    assert str(evidence / "report.html") in completed.stdout
    assert existing.read_text(encoding="utf-8") == "Existing evidence."

    assert report["provider"] == "scripted"
    assert report["crash"]["boundary"] == "after_commit" and report["crash"]["exit_code"] != 0
    assert report["crash"]["pid"] != report["takeover"]["pid"]
    assert report["at_crash"]["status"] == "running"
    assert report["at_crash"]["phase"] == "tool_planned"
    assert report["takeover"]["started_from_checkpoint"] == report["at_crash"]["checkpoint"]
    assert report["takeover"]["clock_advanced_to_ms"] == report["at_crash"]["lease_until_ms"]
    assert report["takeover"]["blocked_before_expiry"]
    assert report["takeover"]["lease_version"] == report["at_crash"]["lease_version"] + 1

    receipt, = report["final"]["ledger"]
    assert report["at_crash"]["ledger"] == [receipt]
    assert report["final"]["refund_replayed"] and receipt["amount_cents"] == 6500
    assert receipt["id"] in completed.stdout and receipt["id"] in visual
    assert "$65.00" in visual
    assert sum(event["kind"] == "refund.recorded" for event in report["trace"]) == 1
    with connect_database(evidence / "store.sqlite3") as database:
        assert [asdict(refund) for refund in list_refunds(database)] == [receipt]
        run = inspect_run(database, report["run_id"])
        assert (run.status, run.outcome, run.recoveries) == ("completed", "refunded", 1)
