"""Device repository for browser authorization, receipts, and historical captures."""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from artorias_device.browser.schema import initialize_browser_tables


class BrowserState:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            initialize_browser_tables(db)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def query(self, sql, args=()):
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, args)]

    def active_grants(self, session):
        return self.query("""SELECT id,session_id,task_id AS source_task_id,
            'browser' AS resource_kind,'operate' AS action,origin AS root
            FROM browser_site_grants WHERE session_id=?""", (session,))

    def revoke(self, session, grant_id):
        with self.transaction() as db:
            return bool(db.execute('DELETE FROM browser_site_grants WHERE session_id=? AND id=?',
                                   (session, grant_id)).rowcount)

    def observations(self, session, run, task, step):
        return self.query("""SELECT id,url,title,digest FROM browser_observations
            WHERE session_id=? AND run_id=? AND task_id=? AND step_key=? ORDER BY rowid DESC LIMIT 100""",
                          (session, run, task, step))

    def capture_exists(self, session, ref):
        return bool(self.query('SELECT 1 FROM browser_captures WHERE session_id=? AND id=?', (session, ref)))

    def screenshot(self, session, ref):
        rows = self.query('SELECT png,sha256,run_id,unit_id FROM browser_screenshots WHERE session_id=? AND id=?',
                          (session, ref))
        return rows[0] if rows else None
