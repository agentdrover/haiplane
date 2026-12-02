"""Keep the one-time independent control approval separate from successor links."""

MIGRATIONS: list[tuple[str, str]] = [
    (
        "epic_plan_canary_control_2498",
        """CREATE TABLE IF NOT EXISTS epic_plan_canary_control (
           incident_order_id INTEGER PRIMARY KEY CHECK(incident_order_id=44),
           decision_id INTEGER NOT NULL UNIQUE REFERENCES epic_plan_decisions(id)
        )""",
    ),
]
