"""Preserve the proof that a signed executor order accepted exactly one SHA."""

MIGRATIONS = [
    (
        "epic_plan_mark_subscription_orders_2496",
        """ALTER TABLE executor_orders ADD COLUMN signed_subscription INTEGER
           NOT NULL DEFAULT 0 CHECK(signed_subscription IN (0,1))""",
    ),
    (
        "epic_plan_backfill_subscription_orders_2496",
        """UPDATE executor_orders SET signed_subscription=1
           WHERE id IN (SELECT executor_order_id FROM epic_plan_work
             WHERE phase='executor' AND authority_source LIKE 'included-v1:%')""",
    ),
    (
        "epic_plan_submission_receipts_2496",
        """CREATE TABLE IF NOT EXISTS epic_plan_submission_receipts (
            work_id INTEGER PRIMARY KEY REFERENCES epic_plan_work(id) ON DELETE CASCADE,
            sha TEXT NOT NULL CHECK(length(sha)=40),
            session_id INTEGER NOT NULL,
            replay_token_hash TEXT,
            replay_expires_at TEXT,
            accepted_at TEXT NOT NULL DEFAULT (datetime('now'))
        )""",
    ),
]
