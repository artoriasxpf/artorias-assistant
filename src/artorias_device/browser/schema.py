"""SQLite schema for browser state stored on the execution device."""

TABLES = {
    "browser_site_grants": """
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, task_id TEXT NOT NULL,
        origin TEXT NOT NULL,
        {timestamps}, UNIQUE(session_id,task_id,origin)
    """,
    "browser_approval_intents": """
        unit_id TEXT NOT NULL, call_id TEXT NOT NULL, intent_hash TEXT NOT NULL,
        {timestamps}, PRIMARY KEY(unit_id,call_id)
    """,
    "browser_download_jobs": """
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
        unit_id TEXT NOT NULL, call_id TEXT NOT NULL, intent_hash TEXT NOT NULL,
        status TEXT NOT NULL, result TEXT,
        {timestamps}, UNIQUE(unit_id,call_id)
    """,
    "browser_observations": """
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
        unit_id TEXT NOT NULL, task_id TEXT NOT NULL, step_key TEXT NOT NULL,
        url TEXT NOT NULL, title TEXT NOT NULL, digest TEXT NOT NULL, {timestamps}
    """,
    "browser_captures": """
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
        unit_id TEXT NOT NULL, observation_id TEXT NOT NULL, sha256 TEXT NOT NULL,
        path TEXT NOT NULL, workspace_id TEXT NOT NULL, {timestamps}
    """,
    "browser_screenshots": """
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
        unit_id TEXT NOT NULL, observation_id TEXT, sha256 TEXT NOT NULL,
        png BLOB NOT NULL, {timestamps}
    """,
}

NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


def initialize_browser_tables(db):
    timestamps = f"created_at TEXT NOT NULL DEFAULT ({NOW}), updated_at TEXT NOT NULL DEFAULT ({NOW})"
    for table, definition in TABLES.items():
        db.execute(f"CREATE TABLE IF NOT EXISTS main.{table} ({definition.format(timestamps=timestamps)})")
    db.execute("""CREATE INDEX IF NOT EXISTS main.browser_observation_scope
                  ON browser_observations(run_id,step_key)""")
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS main.browser_download_jobs_touch
                   AFTER UPDATE OF status, result ON browser_download_jobs
                   BEGIN UPDATE browser_download_jobs SET updated_at={NOW}
                   WHERE id=NEW.id; END""")
