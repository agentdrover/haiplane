"""Bind handoff writes to the authenticated agent on new acquisitions."""

MIGRATIONS = [
    ("handoff_env_actor_1505", "ALTER TABLE tasks ADD COLUMN handoff_env_actor TEXT"),
    ("handoff_capture_1505", "ALTER TABLE tasks ADD COLUMN handoff_capture TEXT"),
    (
        "handoff_principal_1505",
        "ALTER TABLE tasks ADD COLUMN handoff_principal_id INTEGER",
    ),
]
