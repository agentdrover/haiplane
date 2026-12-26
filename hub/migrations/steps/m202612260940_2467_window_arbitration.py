"""Persistent shadow decisions only. Nothing here is a host lease or credential."""

MIGRATIONS = [
    (
        "window_requests_2467",
        """CREATE TABLE IF NOT EXISTS k8_window_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            principal_id INTEGER NOT NULL,
            session_id INTEGER NOT NULL,
            request_key TEXT NOT NULL,
            duration_s INTEGER NOT NULL CHECK(duration_s BETWEEN 1 AND 3600),
            created_ms INTEGER NOT NULL,
            selected_ms INTEGER,
            lease_version INTEGER,
            cleanup_version INTEGER,
            state TEXT NOT NULL CHECK(state IN
                ('queued','selected','owner_required','finished','timeout','revoked')),
            reason TEXT NOT NULL,
            UNIQUE(session_id,request_key)
        )""",
    ),
    (
        "window_single_selection_2467",
        """CREATE UNIQUE INDEX IF NOT EXISTS k8_window_single
           ON k8_window_requests((1)) WHERE state IN ('selected','owner_required')""",
    ),
    (
        "window_queue_2467",
        """CREATE INDEX IF NOT EXISTS k8_window_queue ON k8_window_requests(state,id)""",
    ),
    (
        "window_observations_2467",
        """CREATE TABLE IF NOT EXISTS k8_window_observations (
            kind TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version>0),
            source_id INTEGER NOT NULL,
            host TEXT NOT NULL,
            observed_ms INTEGER NOT NULL,
            complete INTEGER NOT NULL CHECK(complete IN (0,1)),
            clear INTEGER NOT NULL CHECK(clear IN (0,1)),
            for_request INTEGER,
            PRIMARY KEY(kind,version)
        )""",
    ),
]
