"""Keep the PR creation intent with the submission that won its transition."""

MIGRATIONS = [
    (
        "submission_delivery_pr_pending_2562",
        "ALTER TABLE submissions ADD COLUMN delivery_pr_pending INTEGER NOT NULL DEFAULT 0",
    ),
]
