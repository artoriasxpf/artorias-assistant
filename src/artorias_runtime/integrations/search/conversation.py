"""Scoped conversation projections and search over authoritative message references."""

import json

from artorias_runtime.integrations.memory.sources import ScopeResolver

from .models import Document, Scope

INTERACTIONS = 'interactions'
INTERACTION_VERSION = 'interaction-text-v1'
OWNER_TASKS = 'owner_tasks'
TERMINAL = "('completed','failed','cancelled','interrupted')"


def owner_partition(scope):
    return json.dumps([scope['source'], scope['owner']], separators=(',', ':'))


def interaction_partition(scope):
    return json.dumps([scope['source'], scope['owner'], scope['session']], separators=(',', ':'))


class InteractionSearch:
    def __init__(self, store, index):
        self.store, self.index = store, index

    def prepare(self, *, force=False):
        with self.store.tx() as db:
            self.index.initialize(db)
            if force or not self.index.is_current(db, INTERACTIONS, INTERACTION_VERSION):
                self.index.rebuild(db, INTERACTIONS, [], projection_version=INTERACTION_VERSION)
                db.execute('UPDATE interaction_search_cursor SET position=0 WHERE id=1')

    def advance(self):
        """Index one historical page and consume a bounded page of newly finished runs."""
        with self.store.tx() as db:
            cursor = db.execute('SELECT position FROM interaction_search_cursor WHERE id=1').fetchone()[0]
            rows = db.execute("""
                SELECT rowid AS position,id,session,run,role,content FROM messages
                WHERE rowid>? ORDER BY rowid LIMIT 100
            """, (cursor,)).fetchall()
            pending = db.execute('SELECT run FROM interaction_search_pending ORDER BY run LIMIT 30').fetchall()
            grouped = {}
            pending_runs = {row['run'] for row in pending}
            historical_runs = {row['run'] for row in rows} - pending_runs
            if historical_runs:
                marks = ','.join('?' for _ in historical_runs)
                eligible = {row['id'] for row in db.execute(
                    f'SELECT id FROM runs WHERE id IN ({marks}) AND status IN {TERMINAL}',
                    tuple(historical_runs),
                ).fetchall()}
                for row in rows:
                    if row['run'] in eligible:
                        self._add(db, grouped, row)
            for run_id in pending_runs:
                for row in db.execute('SELECT id,session,run,role,content FROM messages WHERE run=?',
                                      (run_id,)).fetchall():
                    self._add(db, grouped, row)
                db.execute('DELETE FROM interaction_search_pending WHERE run=?', (run_id,))
            for partition, docs in grouped.items():
                self.index.upsert(db, Scope(INTERACTIONS, partition), docs, projection_version=INTERACTION_VERSION)
            if rows:
                db.execute('UPDATE interaction_search_cursor SET position=? WHERE id=1', (rows[-1]['position'],))
            return bool(rows or pending)

    @staticmethod
    def _add(db, grouped, row):
        if row['role'] not in ('user', 'assistant') or db.execute(
            'SELECT 1 FROM memory_command_runs WHERE run=?', (row['run'],)
        ).fetchone():
            return
        try:
            scope = ScopeResolver.session(db, row['session'])
        except KeyError:
            return
        grouped.setdefault(interaction_partition(scope), []).append(
            Document(row['id'], body=row['content'][:30000]),
        )
