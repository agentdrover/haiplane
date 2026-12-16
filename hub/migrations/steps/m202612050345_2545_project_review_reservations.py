"""A single, durable owner-managed review order per submission."""

MIGRATIONS = [
    (
        "epic_plan_project_review_reservations_2545",
        """
        CREATE TABLE IF NOT EXISTS epic_plan_project_review_reservations (
            id INTEGER PRIMARY KEY,
            task_id INTEGER NOT NULL REFERENCES tasks(id),
            generation INTEGER NOT NULL,
            dispatch_id INTEGER NOT NULL UNIQUE REFERENCES review_dispatches(id),
            reviewer_code_id INTEGER NOT NULL UNIQUE,
            policy_version TEXT NOT NULL
                REFERENCES epic_plan_project_review_policies(version),
            evidence TEXT NOT NULL,
            reserved_at TEXT NOT NULL,
            started_at TEXT,
            start_job TEXT,
            start_nonce_sha256 TEXT,
            UNIQUE(task_id, generation),
            CHECK (
                (started_at IS NULL AND start_job IS NULL AND start_nonce_sha256 IS NULL)
                OR
                (started_at IS NOT NULL AND start_job IS NOT NULL
                 AND start_nonce_sha256 IS NOT NULL AND length(start_nonce_sha256)=64)
            )
        )
        """,
    ),
    (
        "epic_plan_project_review_reservations_immutable_2545",
        """
        CREATE TRIGGER IF NOT EXISTS epic_plan_project_review_reservations_immutable
            BEFORE UPDATE ON epic_plan_project_review_reservations
            WHEN OLD.started_at IS NOT NULL
                 OR NEW.started_at IS NULL
                 OR NEW.id IS NOT OLD.id
                 OR NEW.task_id IS NOT OLD.task_id
                 OR NEW.generation IS NOT OLD.generation
                 OR NEW.dispatch_id IS NOT OLD.dispatch_id
                 OR NEW.reviewer_code_id IS NOT OLD.reviewer_code_id
                 OR NEW.policy_version IS NOT OLD.policy_version
                 OR NEW.evidence IS NOT OLD.evidence
                 OR NEW.reserved_at IS NOT OLD.reserved_at
            BEGIN SELECT RAISE(ABORT, 'project review reservation is immutable'); END
        """,
    ),
    (
        "epic_plan_project_review_reservations_retain_2545",
        """
        CREATE TRIGGER IF NOT EXISTS epic_plan_project_review_reservations_retain
            BEFORE DELETE ON epic_plan_project_review_reservations
            BEGIN SELECT RAISE(ABORT, 'project review reservations must be retained'); END
        """,
    ),
    (
        "epic_plan_project_review_publications_2545",
        """
        CREATE TABLE IF NOT EXISTS epic_plan_project_review_publications (
            reservation_id INTEGER PRIMARY KEY
                REFERENCES epic_plan_project_review_reservations(id),
            published_at TEXT NOT NULL,
            sandbox_receipt TEXT NOT NULL,
            physical_receipt_sha256 TEXT CHECK(
                physical_receipt_sha256 IS NULL OR length(physical_receipt_sha256)=64
            )
        )
        """,
    ),
    (
        "epic_plan_project_review_publications_immutable_2545",
        """
        CREATE TRIGGER IF NOT EXISTS epic_plan_project_review_publications_immutable
            BEFORE UPDATE ON epic_plan_project_review_publications
            BEGIN SELECT RAISE(ABORT, 'project review publications are immutable'); END
        """,
    ),
    (
        "epic_plan_project_review_publications_retain_2545",
        """
        CREATE TRIGGER IF NOT EXISTS epic_plan_project_review_publications_retain
            BEFORE DELETE ON epic_plan_project_review_publications
            BEGIN SELECT RAISE(ABORT, 'project review publications must be retained'); END
        """,
    ),
]
