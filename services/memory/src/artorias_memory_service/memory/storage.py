"""Independent Memory storage. SQLite serializes writers and PostgreSQL locks job rows."""

from contextlib import contextmanager

from ..storage.database import SearchDatabase
from .preferences import Preferences
from .projects import migrate_projects


class MemoryDatabase:
    def __init__(self, path, dsn=None):
        self.dsn = dsn
        self.sqlite = None if dsn else SearchDatabase(path)
        with self.transaction(write=True) as db:
            if dsn:
                db.execute('SELECT pg_advisory_xact_lock(1902040711, 85)')
                db.execute('CREATE SCHEMA IF NOT EXISTS artorias_memory')
            db.execute('''CREATE TABLE IF NOT EXISTS memory_inbox (
                source TEXT NOT NULL, event_id TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (source,event_id)
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS memory_summary_jobs (
                source TEXT NOT NULL, owner TEXT NOT NULL, session TEXT NOT NULL,
                target BIGINT NOT NULL, settled BIGINT NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0, next_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                lease TEXT, lease_target BIGINT, lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
                PRIMARY KEY (source,owner,session)
            )''')
            db.execute('''CREATE INDEX IF NOT EXISTS memory_summary_jobs_ready
                ON memory_summary_jobs(source,next_at,lease_until) WHERE settled < target''')
            db.execute('''CREATE TABLE IF NOT EXISTS memory_session_summaries (
                source TEXT NOT NULL, owner TEXT NOT NULL, session TEXT NOT NULL,
                covered_ordinal BIGINT NOT NULL, version BIGINT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY (source,owner,session)
            )''')

            from . import topic_store
            topic_store.migrate(db)
            Preferences.migrate(db)
            migrate_projects(db)

    @property
    def lock(self):
        return ' FOR UPDATE' if self.dsn else ''

    @contextmanager
    def transaction(self, *, write=False):
        if self.sqlite:
            with self.sqlite.transaction(write=write) as db:
                yield db
            return
        from psycopg import connect
        from psycopg.rows import dict_row

        with connect(self.dsn, options='-c search_path=artorias_memory', row_factory=dict_row) as conn:
            yield PostgresQueries(conn)


class PostgresQueries:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, values=()):
        return self.connection.execute(statement.replace('?', '%s'), values or None)
