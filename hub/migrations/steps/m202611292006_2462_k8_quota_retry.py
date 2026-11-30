"""Bind one fresh admission to a recovered, explicitly rejected effect."""

MIGRATIONS = [
    (
        "epic_subscription_quota_may_retry_2462",
        """ALTER TABLE epic_plan_k8_quota_receipts
           ADD COLUMN may_retry INTEGER NOT NULL DEFAULT 0 CHECK (may_retry IN (0,1))""",
    ),
    (
        "epic_subscription_quota_retry_started_2462",
        "ALTER TABLE epic_plan_k8_quota_receipts ADD COLUMN retry_started_at TEXT",
    ),
]
