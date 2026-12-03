"""One signed recovery of review for an already submitted task."""

MIGRATIONS = [
    (
        "epic_plan_review_only_approvals_2522",
        """CREATE TABLE IF NOT EXISTS epic_plan_review_only_approvals (
            version TEXT PRIMARY KEY NOT NULL,
            task_id INTEGER NOT NULL,
            submission_generation INTEGER NOT NULL,
            submission_sha TEXT NOT NULL,
            original_dispatch_id INTEGER NOT NULL UNIQUE,
            snapshot TEXT NOT NULL,
            owner_principal_id INTEGER NOT NULL,
            approved_at TEXT NOT NULL,
            revoked_at TEXT,
            replacement_dispatch_id INTEGER UNIQUE,
            work_id INTEGER UNIQUE,
            started_at TEXT,
            published_at TEXT,
            UNIQUE(task_id, submission_generation, submission_sha),
            CHECK((work_id IS NULL) = (replacement_dispatch_id IS NULL)),
            CHECK(started_at IS NULL OR replacement_dispatch_id IS NOT NULL),
            CHECK(published_at IS NULL OR started_at IS NOT NULL)
        )""",
    ),
]
