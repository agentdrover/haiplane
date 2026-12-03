"""Keep the one follow-up to the spent independent control separate from #44."""

MIGRATIONS = [
    (
        "epic_plan_canary_control_followup_2502",
        """CREATE TABLE IF NOT EXISTS epic_plan_canary_control_followup (
           incident_order_id INTEGER PRIMARY KEY CHECK(incident_order_id=45),
           decision_id INTEGER NOT NULL UNIQUE REFERENCES epic_plan_decisions(id)
        )""",
    ),
]
