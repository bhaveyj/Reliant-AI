import sqlite3
from time import time_ns

from reliant_ai.domain.returns import DAY_MS

from .database import write_transaction


def seed_demo_orders(connection: sqlite3.Connection, *, now_ms: int | None = None) -> int:
    if now_ms is None:
        now_ms = time_ns() // 1_000_000

    orders = [
        ("order-204", "customer-101", "delivered", now_ms - 7 * DAY_MS, 1, 12_000),
        ("order-205", "customer-101", "delivered", now_ms - 3 * DAY_MS, 1, 6_500),
        ("order-206", "customer-101", "delivered", now_ms - 45 * DAY_MS, 1, 8_200),
        ("order-207", "customer-101", "shipped", None, 1, 4_000),
        ("order-208", "customer-101", "delivered", now_ms - 2 * DAY_MS, 0, 5_000),
        ("order-209", "customer-102", "delivered", now_ms - 4 * DAY_MS, 1, 7_300),
    ]
    with write_transaction(connection):
        inserted = connection.executemany(
            """
            INSERT INTO orders (
                order_ref, customer_ref, status, delivered_at_ms, returnable, total_cents
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (order_ref) DO NOTHING
            """,
            orders,
        )
    return inserted.rowcount
