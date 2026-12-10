-- Reliant AI v1 design reference. Apply to a new SQLite database.
-- Every application connection must also enable foreign_keys and set a busy timeout.
-- All *_at_ms and *_until_ms values are UTC Unix milliseconds.
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
BEGIN IMMEDIATE;

CREATE TABLE orders (
    order_ref TEXT PRIMARY KEY NOT NULL,
    customer_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('placed', 'shipped', 'delivered', 'cancelled')),
    delivered_at_ms INTEGER,
    returnable INTEGER NOT NULL CHECK (returnable IN (0, 1)),
    total_cents INTEGER NOT NULL CHECK (total_cents > 0),
    CHECK ((status = 'delivered') = (delivered_at_ms IS NOT NULL))
) STRICT;

CREATE TABLE support_cases (
    id TEXT PRIMARY KEY NOT NULL,
    actor_id TEXT NOT NULL,
    intake_key TEXT NOT NULL,
    intake_hash TEXT NOT NULL CHECK (length(intake_hash) = 64),
    customer_ref TEXT NOT NULL,
    order_ref TEXT,
    intent TEXT NOT NULL CHECK (intent IN ('order_inquiry', 'refund_request')),
    message TEXT NOT NULL CHECK (length(trim(message)) BETWEEN 1 AND 4000),
    created_at_ms INTEGER NOT NULL,
    UNIQUE (actor_id, intake_key)
) STRICT;
-- Case order references can be missing or unknown. Tools verify them against orders.
CREATE INDEX cases_created ON support_cases (created_at_ms DESC, id DESC);

CREATE TABLE runs (
    id TEXT PRIMARY KEY NOT NULL,
    case_id TEXT NOT NULL UNIQUE REFERENCES support_cases(id),
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'running', 'awaiting_approval', 'completed', 'escalated', 'failed'
    )),
    outcome TEXT,
    resolution_code TEXT,
    reply TEXT,
    model_id TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    available_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    finished_at_ms INTEGER,
    lease_owner TEXT,
    lease_until_ms INTEGER,
    lease_version INTEGER NOT NULL DEFAULT 0 CHECK (lease_version >= 0),
    recoveries INTEGER NOT NULL DEFAULT 0 CHECK (recoveries >= 0),
    CHECK (
        (status = 'running' AND lease_owner IS NOT NULL AND lease_until_ms IS NOT NULL)
        OR (status <> 'running' AND lease_owner IS NULL AND lease_until_ms IS NULL)
    ),
    CHECK ((status IN ('completed', 'escalated', 'failed')) = (finished_at_ms IS NOT NULL)),
    CHECK ((status IN ('completed', 'escalated', 'failed')) = (resolution_code IS NOT NULL)),
    CHECK (
        (status = 'completed' AND outcome IS NOT NULL AND outcome IN ('order_status', 'refunded'))
        OR (status = 'escalated' AND outcome IS 'referred')
        OR (status = 'failed' AND outcome IS 'system_error')
        OR (status IN ('queued', 'running', 'awaiting_approval') AND outcome IS NULL)
    )
) STRICT;
CREATE INDEX runs_ready ON runs (status, available_at_ms, id);
CREATE INDEX runs_leases ON runs (lease_until_ms) WHERE status = 'running';

CREATE TABLE checkpoints (
    run_id TEXT NOT NULL REFERENCES runs(id),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    phase TEXT NOT NULL CHECK (phase IN ('need_model', 'tool_planned', 'approval_pending', 'done')),
    snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json)),
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY (run_id, sequence)
) STRICT;

CREATE TABLE run_events (
    run_id TEXT NOT NULL REFERENCES runs(id),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    kind TEXT NOT NULL,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('operator', 'worker', 'system')),
    actor_id TEXT,
    details_json TEXT NOT NULL CHECK (json_valid(details_json)),
    occurred_at_ms INTEGER NOT NULL,
    PRIMARY KEY (run_id, sequence)
) STRICT;

CREATE TABLE approvals (
    id TEXT PRIMARY KEY NOT NULL,
    run_id TEXT NOT NULL UNIQUE REFERENCES runs(id),
    order_ref TEXT NOT NULL REFERENCES orders(order_ref),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'denied')),
    requested_at_ms INTEGER NOT NULL,
    decided_at_ms INTEGER,
    decided_by TEXT,
    decision_note TEXT CHECK (decision_note IS NULL OR length(decision_note) <= 1000),
    CHECK (
        (status = 'pending' AND decided_at_ms IS NULL AND decided_by IS NULL AND decision_note IS NULL)
        OR (status IN ('approved', 'denied') AND decided_at_ms IS NOT NULL AND decided_by IS NOT NULL)
    ),
    UNIQUE (id, run_id, order_ref)
) STRICT;

CREATE TABLE refunds (
    id TEXT PRIMARY KEY NOT NULL,
    operation_key TEXT NOT NULL UNIQUE,
    order_ref TEXT NOT NULL UNIQUE REFERENCES orders(order_ref),
    run_id TEXT NOT NULL UNIQUE REFERENCES runs(id),
    approval_id TEXT,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at_ms INTEGER NOT NULL,
    FOREIGN KEY (approval_id, run_id, order_ref) REFERENCES approvals(id, run_id, order_ref)
) STRICT;

PRAGMA user_version = 1;
COMMIT;
