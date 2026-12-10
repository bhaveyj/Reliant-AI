import json
import sqlite3
from typing import Any


def append_run_event(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    kind: str,
    actor_type: str,
    details: dict[str, Any],
    occurred_at_ms: int,
    actor_id: str | None = None,
) -> None:
    """Append an event inside the caller's write transaction."""
    connection.execute(
        """
        INSERT INTO run_events (run_id, sequence, kind, actor_type, actor_id, details_json, occurred_at_ms)
        SELECT ?, COALESCE(MAX(sequence), 0) + 1, ?, ?, ?, ?, ?
        FROM run_events WHERE run_id = ?
        """,
        (run_id, kind, actor_type, actor_id, json.dumps(details), occurred_at_ms, run_id),
    )
