"""Runtime-owned memory sources and transaction-local publication."""

import json
import os
from hashlib import sha256

from artorias_shared.ids import uid


def enabled():
    return os.getenv("ARTORIAS_MEMORY_ENABLED", "0") == "1"


def migrate(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_identity (id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS interaction_commits (
            session TEXT NOT NULL, ordinal BIGINT NOT NULL, run TEXT NOT NULL UNIQUE,
            user_message_id TEXT NOT NULL, final_message_id TEXT NOT NULL,
            accepted_order BIGINT NOT NULL,
            PRIMARY KEY(session, ordinal)
        );
        CREATE TABLE IF NOT EXISTS memory_command_runs (run TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS memory_projects (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, workspace TEXT NOT NULL,
            location TEXT NOT NULL, root TEXT NOT NULL, UNIQUE(owner,location,root)
        );
        CREATE TABLE IF NOT EXISTS memory_project_sources (
            id TEXT PRIMARY KEY, project TEXT NOT NULL, session TEXT NOT NULL, run TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS memory_project_threads (
            thread TEXT PRIMARY KEY, project TEXT NOT NULL, body TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS memory_outbox (
            event_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, retry_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            failed INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS memory_outbox_ready ON memory_outbox(failed, retry_at);
    """)
    if not db.execute("SELECT id FROM memory_identity").fetchone():
        db.execute("INSERT INTO memory_identity(id) VALUES(?)", (uid(),))


class ScopeResolver:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def session(db, session):
        row = db.execute("""
            SELECT i.id AS source, o.principal, m.mode
            FROM sessions s CROSS JOIN memory_identity i
            LEFT JOIN session_owners o ON o.session=s.id
            LEFT JOIN deployment_identity_mode m ON m.id=1
            WHERE s.id=?
        """, (session,)).fetchone()
        if row is None or (row['mode'] == 'users' and not row['principal']):
            raise KeyError(session)
        return {'source': row['source'], 'owner': row['principal'] or ('local-' + row['source']),
                'session': session}

    def resolve(self, session, *, owner=None, run=None, task=None):
        with self.store.snapshot() as db:
            scope = self.session(db, session)
            if owner is not None and scope['owner'] != owner:
                raise KeyError(session)
            if run and not db.execute("SELECT 1 FROM runs WHERE id=? AND session=?", (run, session)).fetchone():
                raise KeyError(run)
            if task and not db.execute("SELECT 1 FROM tasks WHERE id=? AND session=?", (task, session)).fetchone():
                raise KeyError(task)
            return scope


def publish(db, session, kind, run, *, step=None, version=None, ordinal=None):
    if not enabled():
        return
    scope = ScopeResolver.session(db, session)
    ref = {'run': run, 'step': step, 'version': version}
    key = json.dumps([scope['source'], kind, ref], sort_keys=True, separators=(',', ':'))
    event_id = sha256(key.encode()).hexdigest()
    payload = dict(scope, event_id=event_id, kind=kind, ref=ref, ordinal=ordinal)
    db.execute("INSERT OR IGNORE INTO memory_outbox(event_id,payload) VALUES(?,?)",
               (event_id, json.dumps(payload, separators=(',', ':'))))


def complete_interaction(db, session, run, final_message_id):
    if db.execute('SELECT 1 FROM memory_command_runs WHERE run=?', (run,)).fetchone():
        return
    user = db.execute("""
        SELECT id,rowid FROM messages WHERE session=? AND run=? AND role='user'
        ORDER BY rowid LIMIT 1
    """, (session, run)).fetchone()
    if user is None:
        return
    ordinal = db.execute("SELECT coalesce(max(ordinal),0)+1 FROM interaction_commits WHERE session=?",
                         (session,)).fetchone()[0]
    db.execute("""
        INSERT OR IGNORE INTO interaction_commits(session,ordinal,run,user_message_id,final_message_id,accepted_order)
        VALUES(?,?,?,?,?,?)
    """, (session, ordinal, run, user['id'], final_message_id, user['rowid']))
    row = db.execute("SELECT ordinal FROM interaction_commits WHERE session=? AND run=?", (session, run)).fetchone()
    publish(db, session, 'interaction.completed', run, ordinal=row['ordinal'])
