"""One permanent authorization link for a finished canary."""

MIGRATIONS = [
    (
        "epic_plan_canary_successors_2493",
        """CREATE TABLE IF NOT EXISTS epic_plan_canary_successors (
            previous_decision_id INTEGER NOT NULL UNIQUE REFERENCES epic_plan_decisions(id),
            previous_order_id INTEGER NOT NULL UNIQUE,
            successor_decision_id INTEGER PRIMARY KEY REFERENCES epic_plan_decisions(id),
            CHECK (previous_decision_id != successor_decision_id)
        )""",
    ),
    (
        "epic_plan_canary_protect_predecessor_2493",
        """CREATE TRIGGER IF NOT EXISTS epic_plan_canary_protect_predecessor
           BEFORE DELETE ON tasks
           WHEN EXISTS (
               SELECT 1 FROM epic_plan_canary_successors edge
               JOIN epic_plan_decisions previous ON previous.id=edge.previous_decision_id
               JOIN epic_plan_decisions successor ON successor.id=edge.successor_decision_id
               WHERE json_extract(previous.snapshot,'$.nodes[0].task_id')=OLD.id
                 AND successor.terminal_state IS NULL
                 AND julianday(successor.expires_at)>julianday('now')
           )
           BEGIN
               SELECT RAISE(ABORT, 'active_canary_predecessor');
           END""",
    ),
]
