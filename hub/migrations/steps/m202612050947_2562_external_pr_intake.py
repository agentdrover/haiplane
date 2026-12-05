"""Attest the first submission of an externally merged pull request."""

MIGRATIONS: list[tuple[str, str]] = [
    (
        "create_external_pr_intakes",
        """CREATE TABLE IF NOT EXISTS external_pr_intakes (
            task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            generation INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            confirmed_by INTEGER NOT NULL REFERENCES principals(id),
            confirmed_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (task_id, generation)
        )""",
    ),
]
