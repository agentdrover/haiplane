"""Store a successor without reopening or rewriting its predecessor."""

MIGRATIONS = [
    (
        "epic_plan_review_only_successors_2527",
        """CREATE TABLE IF NOT EXISTS epic_plan_review_only_successors (
            version TEXT PRIMARY KEY NOT NULL,
            predecessor_version TEXT NOT NULL UNIQUE
                REFERENCES epic_plan_review_only_approvals(version),
            predecessor_dispatch_id INTEGER NOT NULL UNIQUE
                REFERENCES review_dispatches(id) CHECK(predecessor_dispatch_id = 1606),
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
        "epic_plan_review_only_successor_predecessor_link_2527",
        """CREATE TRIGGER IF NOT EXISTS review_only_successor_predecessor_link
           BEFORE INSERT ON epic_plan_review_only_successors
           WHEN NEW.revoked_at IS NOT NULL OR NEW.started_at IS NOT NULL
             OR NEW.published_at IS NOT NULL OR NEW.dispatch_id IS NOT NULL
             OR NEW.work_id IS NOT NULL OR NOT EXISTS (
               SELECT 1 FROM epic_plan_review_only_approvals a
                WHERE a.version=NEW.predecessor_version
                  AND a.replacement_dispatch_id=NEW.predecessor_dispatch_id
                  AND a.owner_principal_id=NEW.owner_principal_id
                  AND NULLIF(a.revoked_at, '') IS NOT NULL AND a.started_at IS NULL
                  AND a.published_at IS NULL
           )
           BEGIN SELECT RAISE(ABORT, 'successor predecessor does not match'); END""",
    ),
    (
        "epic_plan_review_only_successor_no_replace_2527",
        """CREATE TRIGGER IF NOT EXISTS review_only_successor_no_replace
           BEFORE INSERT ON epic_plan_review_only_successors
           WHEN EXISTS (
               SELECT 1 FROM epic_plan_review_only_successors s
                WHERE s.version=NEW.version OR s.predecessor_version=NEW.predecessor_version
                   OR s.predecessor_dispatch_id=NEW.predecessor_dispatch_id
           )
           BEGIN SELECT RAISE(ABORT, 'successor signed record already exists'); END""",
    ),
    (
        "epic_plan_review_only_successor_signed_columns_2527",
        """CREATE TRIGGER IF NOT EXISTS review_only_successor_signed_columns
           BEFORE UPDATE OF version,predecessor_version,predecessor_dispatch_id,
                            snapshot,owner_principal_id,approved_at
           ON epic_plan_review_only_successors
           BEGIN SELECT RAISE(ABORT, 'successor signed record is immutable'); END""",
    ),
    (
        "epic_plan_review_only_successor_history_2527",
        """CREATE TRIGGER IF NOT EXISTS review_only_successor_history
           BEFORE DELETE ON epic_plan_review_only_successors
           BEGIN SELECT RAISE(ABORT, 'successor signed record must be retained'); END""",
    ),
    (
        "epic_plan_review_only_successor_effect_markers_2527",
        """CREATE TRIGGER IF NOT EXISTS review_only_successor_effect_markers
           BEFORE UPDATE ON epic_plan_review_only_successors
           WHEN (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NOT OLD.revoked_at)
             OR (OLD.started_at IS NOT NULL AND NEW.started_at IS NOT OLD.started_at)
             OR (OLD.published_at IS NOT NULL AND NEW.published_at IS NOT OLD.published_at)
             OR (OLD.dispatch_id IS NOT NULL AND NEW.dispatch_id IS NOT OLD.dispatch_id)
             OR (OLD.work_id IS NOT NULL AND NEW.work_id IS NOT OLD.work_id)
             OR (OLD.revoked_at IS NOT NULL AND (
                 NEW.dispatch_id IS NOT OLD.dispatch_id OR NEW.work_id IS NOT OLD.work_id
                 OR NEW.started_at IS NOT OLD.started_at OR NEW.published_at IS NOT OLD.published_at
             ))
           BEGIN SELECT RAISE(ABORT, 'successor effect markers cannot be overwritten'); END""",
    ),
]
