"""One permanent authorization link for a finished canary."""

MIGRATIONS = [
    (
        "epic_plan_canary_successors_2493",
        """CREATE TABLE IF NOT EXISTS epic_plan_canary_successors (
            previous_decision_id INTEGER NOT NULL UNIQUE REFERENCES epic_plan_decisions(id),
            previous_order_id INTEGER NOT NULL UNIQUE REFERENCES executor_orders(id),
            successor_decision_id INTEGER PRIMARY KEY REFERENCES epic_plan_decisions(id),
            CHECK (previous_decision_id != successor_decision_id)
        )""",
    ),
]
