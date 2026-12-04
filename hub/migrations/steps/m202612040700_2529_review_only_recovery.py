"""Retain the closed successor and store its strictly bounded recovery separately."""

MIGRATIONS = [
    (
        "epic_plan_review_only_recoveries_2529",
        """CREATE TABLE IF NOT EXISTS epic_plan_review_only_recoveries (
            version TEXT PRIMARY KEY NOT NULL,
            predecessor_version TEXT NOT NULL UNIQUE
                REFERENCES epic_plan_review_only_successors(version),
            predecessor_dispatch_id INTEGER NOT NULL UNIQUE
                REFERENCES review_dispatches(id) CHECK(predecessor_dispatch_id = 1612),
            snapshot TEXT NOT NULL,
            owner_principal_id INTEGER NOT NULL,
            approved_at TEXT NOT NULL,
            revoked_at TEXT,
            dispatch_id INTEGER UNIQUE REFERENCES review_dispatches(id),
            work_id INTEGER UNIQUE REFERENCES epic_plan_work(id),
            started_at TEXT,
            published_at TEXT,
            CHECK((work_id IS NULL) = (dispatch_id IS NULL)),
            CHECK(started_at IS NULL OR dispatch_id IS NOT NULL),
            CHECK(published_at IS NULL OR started_at IS NOT NULL)
        )""",
    ),
    (
        "review_only_recovery_predecessor_2529",
        """CREATE TRIGGER IF NOT EXISTS review_only_recovery_predecessor
           BEFORE INSERT ON epic_plan_review_only_recoveries
           WHEN NEW.revoked_at IS NOT NULL OR NEW.started_at IS NOT NULL
             OR NEW.published_at IS NOT NULL OR NEW.dispatch_id IS NOT NULL
             OR NEW.work_id IS NOT NULL OR NOT EXISTS (
               SELECT 1 FROM epic_plan_review_only_successors s
               JOIN review_dispatches r ON r.id=s.dispatch_id
               JOIN epic_plan_work w ON w.id=s.work_id AND w.review_dispatch_id=r.id
                WHERE s.version=NEW.predecessor_version
                  AND s.dispatch_id=NEW.predecessor_dispatch_id
                  AND s.owner_principal_id=NEW.owner_principal_id
                  AND NULLIF(s.revoked_at, '') IS NOT NULL AND s.started_at IS NULL
                  AND s.published_at IS NULL AND w.review_send_started_at IS NULL
                  AND r.status='failed' AND w.attempt=3 AND w.ceiling_cents=0
                  AND NOT EXISTS (
                    SELECT 1 FROM machine_reviews m
                    WHERE m.task_id=r.task_id AND m.submission_generation=r.submission_generation
                  )
           ) OR EXISTS (
               SELECT 1 FROM epic_plan_review_only_recoveries s
                WHERE s.version=NEW.version OR s.predecessor_version=NEW.predecessor_version
                   OR s.predecessor_dispatch_id=NEW.predecessor_dispatch_id
           )
           BEGIN SELECT RAISE(ABORT, 'recovery predecessor or signed record does not match'); END""",
    ),
    (
        "review_only_recovery_history_2529",
        """CREATE TRIGGER IF NOT EXISTS review_only_recovery_history
           BEFORE DELETE ON epic_plan_review_only_recoveries
           BEGIN SELECT RAISE(ABORT, 'recovery signed record must be retained'); END""",
    ),
    (
        "review_only_recovery_immutable_2529",
        """CREATE TRIGGER IF NOT EXISTS review_only_recovery_immutable
           BEFORE UPDATE ON epic_plan_review_only_recoveries
           WHEN NEW.version IS NOT OLD.version
             OR NEW.predecessor_version IS NOT OLD.predecessor_version
             OR NEW.predecessor_dispatch_id IS NOT OLD.predecessor_dispatch_id
             OR NEW.snapshot IS NOT OLD.snapshot
             OR NEW.owner_principal_id IS NOT OLD.owner_principal_id
             OR NEW.approved_at IS NOT OLD.approved_at
             OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NOT OLD.revoked_at)
             OR (OLD.started_at IS NOT NULL AND NEW.started_at IS NOT OLD.started_at)
             OR (OLD.published_at IS NOT NULL AND NEW.published_at IS NOT OLD.published_at)
             OR (OLD.dispatch_id IS NOT NULL AND NEW.dispatch_id IS NOT OLD.dispatch_id)
             OR (OLD.work_id IS NOT NULL AND NEW.work_id IS NOT OLD.work_id)
             OR (OLD.revoked_at IS NOT NULL AND (
                 NEW.dispatch_id IS NOT OLD.dispatch_id OR NEW.work_id IS NOT OLD.work_id
                 OR NEW.started_at IS NOT OLD.started_at OR NEW.published_at IS NOT OLD.published_at
             ))
           BEGIN SELECT RAISE(ABORT, 'recovery signed record and effects are immutable'); END""",
    ),
    (
        "epic_plan_review_only_successor_history_2529",
        """CREATE VIEW IF NOT EXISTS epic_plan_review_only_successor_history AS
            SELECT version, predecessor_version, predecessor_dispatch_id, snapshot,
                   owner_principal_id, approved_at, revoked_at, dispatch_id, work_id,
                   started_at, published_at
              FROM epic_plan_review_only_successors
            UNION ALL
            SELECT version, predecessor_version, predecessor_dispatch_id, snapshot,
                   owner_principal_id, approved_at, revoked_at, dispatch_id, work_id,
                   started_at, published_at
              FROM epic_plan_review_only_recoveries""",
    ),
]
