"""Durable remote review spool identity and fair offer order."""

MIGRATIONS = [
    (
        "cursor_spool_binding_3680",
        """CREATE TABLE IF NOT EXISTS cursor_spool_jobs (
            job TEXT PRIMARY KEY NOT NULL,
            dispatch_id INTEGER NOT NULL UNIQUE CHECK(dispatch_id>0),
            generation INTEGER NOT NULL CHECK(generation>0),
            route TEXT NOT NULL,
            authority_hash TEXT NOT NULL UNIQUE,
            files TEXT NOT NULL,
            holder TEXT CHECK(holder IS NULL OR length(holder)=64),
            started INTEGER NOT NULL DEFAULT 0 CHECK(started IN (0,1) AND (started=0 OR holder IS NOT NULL)),
            offers INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )""",
    ),
]
