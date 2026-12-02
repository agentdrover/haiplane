"""The spent order #46 authorizes at most one other plan."""

MIGRATIONS = [
    (
        "epic_plan_canary_repair_after_46_2506",
        """CREATE TABLE IF NOT EXISTS epic_plan_canary_control_repair (
           incident_order_id INTEGER PRIMARY KEY CHECK(incident_order_id=46),
           decision_id INTEGER NOT NULL UNIQUE REFERENCES epic_plan_decisions(id)
        )""",
    ),
]
