from html import escape
from importlib.resources import files
import json
from pathlib import Path
from string import Template

from .portfolio import PortfolioRun


def _amount(cents: int) -> str:
    return f"${cents // 100}.{cents % 100:02d}"


def print_summary(run: PortfolioRun) -> None:
    crash, saved, taken, final = run.crash, run.at_crash, run.takeover, run.final
    receipt = final.ledger[0]
    print("Reliant AI | crash recovery demo")
    print(f"Case {run.case_id} | {run.order_ref} | simulated refund {_amount(receipt.amount_cents)}")
    print(f"1. Crashed worker PID {crash.pid} immediately after refund commit (exit {crash.exit_code}).")
    print(f"   Checkpoint {saved.checkpoint} retained {saved.phase}/{saved.planned_tool}; ledger entries: {len(saved.ledger)}.")
    print("2. Takeover was blocked before expiry. Advanced the demo clock to lease expiry.")
    print(
        f"   Replacement PID {taken.pid} resumed checkpoint {taken.started_from_checkpoint}; "
        f"lease {saved.lease_version} -> {taken.lease_version}."
    )
    print(f"3. Case {final.status} with outcome {final.outcome}; ledger entries: {len(final.ledger)}.")
    print(f"   Original receipt {receipt.id} was reused.")


def write_report(directory: Path, run: PortfolioRun) -> None:
    (directory / "report.json").write_text(json.dumps(run.report(), indent=2) + "\n", encoding="utf-8")
    template = Template(files(__package__).joinpath("report.html").read_text(encoding="utf-8"))
    saved, taken, final = run.at_crash, run.takeover, run.final
    receipt = final.ledger[0]
    audited = [
        (event["sequence"], event["kind"], detail)
        for event in run.trace
        if (detail := _audit_label(event))
    ]
    audit_rows = "\n".join(
        f'<li><span class="seq">#{sequence}</span><code>{escape(kind)}</code><span>{escape(detail)}</span></li>'
        for sequence, kind, detail in audited
    )
    fields = {
        "case_id": run.case_id, "run_id": run.run_id, "order_ref": run.order_ref,
        "crashed_pid": run.crash.pid, "exit_code": run.crash.exit_code, "crash_checkpoint": saved.checkpoint,
        "tool": saved.planned_tool, "phase": saved.phase, "crash_count": len(saved.ledger),
        "recovery_pid": taken.pid, "resumed_from": taken.started_from_checkpoint,
        "old_lease": saved.lease_version, "new_lease": taken.lease_version, "recoveries": taken.recoveries,
        "final_checkpoint": final.checkpoint, "final_count": len(final.ledger), "status": final.status.title(),
        "outcome": final.outcome.title(), "amount": _amount(receipt.amount_cents), "receipt": receipt.id,
    }
    html = template.substitute(audit_rows=audit_rows, **{key: escape(str(value)) for key, value in fields.items()})
    (directory / "report.html").write_text(html, encoding="utf-8")


def _audit_label(event: dict) -> str | None:
    kind = event["kind"]
    if kind == "tool.completed" and event["details"].get("refund_replayed"):
        return "Reused the original receipt"
    return {
        "refund.recorded": "Committed the ledger entry",
        "run.recovered": "Replacement acquired the expired lease",
        "run.finished": "Saved the terminal outcome",
    }.get(kind)
