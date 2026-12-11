from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Literal
from unittest.mock import patch

from reliant_ai.evals.scripted import scripted_client
from reliant_ai.storage import refunds
from reliant_ai.storage.checkpoints import WorkflowError
from reliant_ai.storage.database import connect_database
from reliant_ai.workflow.worker import work_once


CommitBoundary = Literal["before_commit", "after_commit"]


@dataclass(frozen=True, slots=True)
class WorkerTermination:
    boundary: CommitBoundary
    pid: int
    exit_code: int


def terminate_refund_worker(path: Path, run_id: str, point: CommitBoundary) -> WorkerTermination:
    """Wait for the child to reach the refund boundary, then kill that child."""
    with TemporaryDirectory(prefix="reliant-crash-") as directory:
        marker = Path(directory) / "worker-ready"
        command = [
            sys.executable, "-m", "reliant_ai.demo.crash", str(path), run_id, point, str(marker),
        ]
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        ) as process:
            deadline = monotonic() + 20
            try:
                while not marker.is_file() and process.poll() is None and monotonic() < deadline:
                    sleep(0.025)
                reached_boundary = marker.is_file() and process.poll() is None
            finally:
                if process.poll() is None:
                    process.kill()
                # Keep the stop pipe open until the OS has terminated the worker.
                # Closing it first can let the worker unwind and release its lease.
                process.wait(timeout=10)
                _, errors = process.communicate(timeout=10)
            if not reached_boundary or not process.returncode:
                details = f" {errors.strip()}" if errors else ""
                raise WorkflowError(f"Worker did not stop at the requested {point} boundary.{details}")
            return WorkerTermination(point, process.pid, process.returncode)


def _crash_worker(path: Path, run_id: str, point: str, marker: Path) -> None:
    transaction = refunds.write_transaction

    def wait_for_kill() -> None:
        marker.touch(exist_ok=False)
        sys.stdin.buffer.read(1)
        raise WorkflowError("The parent closed the crash worker pipe without terminating it.")

    @contextmanager
    def interrupt_at_boundary(connection: sqlite3.Connection) -> Iterator[None]:
        with transaction(connection):
            yield
            wrote_refund = connection.execute("SELECT 1 FROM refunds WHERE run_id = ?", (run_id,)).fetchone()
            if wrote_refund is not None and point == "before_commit":
                wait_for_kill()
        if wrote_refund is not None and point == "after_commit":
            wait_for_kill()

    with connect_database(path) as connection, scripted_client() as client, patch.object(
        refunds, "write_transaction", new=interrupt_at_boundary,
    ):
        work_once(connection, run_id=run_id, client=client)
    raise WorkflowError("The worker finished without reaching the refund commit.")


if __name__ == "__main__":
    database_path, target_run, boundary, ready_marker = sys.argv[1:]
    _crash_worker(Path(database_path), target_run, boundary, Path(ready_marker))
