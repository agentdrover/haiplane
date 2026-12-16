"""Append-only owner decisions for the project's Cursor review route."""

MIGRATIONS = [
    (
        "epic_plan_project_review_policy_2545",
        """
        CREATE TABLE IF NOT EXISTS epic_plan_project_review_policies (
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL REFERENCES projects(id),
            owner_principal_id INTEGER NOT NULL REFERENCES principals(id),
            version TEXT NOT NULL UNIQUE,
            snapshot TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """,
    ),
    (
        "epic_plan_project_review_policy_latest_2545",
        """
        CREATE INDEX IF NOT EXISTS epic_plan_project_review_policy_latest
            ON epic_plan_project_review_policies(project_id, id DESC)
        """,
    ),
    (
        "epic_plan_project_review_policy_immutable_2545",
        """
        CREATE TRIGGER IF NOT EXISTS epic_plan_project_review_policy_immutable
            BEFORE UPDATE ON epic_plan_project_review_policies
            BEGIN SELECT RAISE(ABORT, 'project review policy decisions are immutable'); END
        """,
    ),
    (
        "epic_plan_project_review_policy_retain_2545",
        """
        CREATE TRIGGER IF NOT EXISTS epic_plan_project_review_policy_retain
            BEFORE DELETE ON epic_plan_project_review_policies
            BEGIN SELECT RAISE(ABORT, 'project review policy decisions must be retained'); END
        """,
    ),
]
