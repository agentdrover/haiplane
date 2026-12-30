"""Protect the selected review even after revocation or loss of configuration."""

MIGRATIONS = [
    (
        "task_subscription_review_3667",
        """CREATE TABLE IF NOT EXISTS task_subscription_reviews (
            task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
            version TEXT NOT NULL UNIQUE,
            snapshot TEXT NOT NULL,
            approved_by INTEGER NOT NULL,
            approved_until TEXT NOT NULL,
            approved_at TEXT NOT NULL DEFAULT (datetime('now')),
            revoked_at TEXT,
            reservation_id INTEGER UNIQUE,
            dispatch_id INTEGER UNIQUE,
            prompt_digest TEXT,
            archive_digest TEXT,
            input_holder TEXT UNIQUE,
            input_parts INTEGER NOT NULL DEFAULT 0,
            report_id INTEGER UNIQUE,
            started_at TEXT,
            published_at TEXT,
            CHECK ((reservation_id IS NULL) = (dispatch_id IS NULL)),
            CHECK (started_at IS NULL OR (dispatch_id IS NOT NULL AND input_parts=7)),
            CHECK (report_id IS NULL OR published_at IS NOT NULL),
            CHECK (published_at IS NULL OR started_at IS NOT NULL)
        )""",
    ),
]
