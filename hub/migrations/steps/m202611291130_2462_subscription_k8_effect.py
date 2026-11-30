"""Fence each model effect by subscription order, across worker restarts."""

MIGRATIONS = [
    (
        "epic_subscription_k8_effect_2462",
        """CREATE TABLE IF NOT EXISTS epic_plan_k8_effects (
            work_id INTEGER NOT NULL REFERENCES epic_plan_work(id),
            action TEXT NOT NULL CHECK(action IN ('exec','completed','resume')),
            thread_fingerprint TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY(work_id,action)
        )""",
    ),
]
