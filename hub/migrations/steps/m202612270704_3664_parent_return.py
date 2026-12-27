"""Durable single-use fence for parent-preserving delivery (#3664)."""

MIGRATIONS = [
    (
        "parent_return_attempts_3664",
        """CREATE TABLE IF NOT EXISTS parent_return_attempts (
            grant_id TEXT PRIMARY KEY NOT NULL,
            project_id INTEGER NOT NULL,
            task_id INTEGER NOT NULL,
            pr_number INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            head_sha TEXT NOT NULL,
            verdict_revision INTEGER NOT NULL,
            ci_attempt TEXT NOT NULL,
            ci_version INTEGER NOT NULL,
            permit TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','unconfirmed','blocked','verified')),
            merge_sha TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(task_id)
        )""",
    ),
]
