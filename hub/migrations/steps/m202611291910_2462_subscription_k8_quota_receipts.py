"""Keep quota receipts for each authorized effect on the original order."""

MIGRATIONS = [
    (
        "epic_subscription_k8_quota_receipts_2462",
        """CREATE TABLE IF NOT EXISTS epic_plan_k8_quota_receipts (
            work_id INTEGER NOT NULL REFERENCES epic_plan_work(id),
            effect TEXT NOT NULL CHECK(effect IN ('exec','resume')),
            thread_fingerprint TEXT,
            recovered_at TEXT,
            PRIMARY KEY(work_id,effect)
        )""",
    ),
]
