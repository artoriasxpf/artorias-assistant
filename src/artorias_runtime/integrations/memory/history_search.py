"""Read-only search for the conversation graph, with live Runtime authorization."""

import re

from artorias_runtime.integrations.search.client import SearchProtocolError
from artorias_runtime.integrations.search.conversation import (
    INTERACTIONS, INTERACTION_VERSION, OWNER_TASKS, TERMINAL, InteractionSearch,
    interaction_partition, owner_partition,
)
from artorias_runtime.integrations.search.models import IndexUnavailable, Scope
from artorias_runtime.integrations.search.tasks.projection import COLLECTION, PROJECTION_VERSION

from .history import ConversationHistory
from .sources import ScopeResolver

_HIT_LIMIT = 100


def excerpt(text, query):
    terms = re.findall(r'\w+', query.casefold())
    position = min((position for term in terms if (position := text.casefold().find(term)) >= 0), default=0)
    start = max(0, position - 40)
    end = start + 220
    return ('…' if start else '') + text[start:end] + ('…' if end < len(text) else '')


class HistorySearch:
    def __init__(self, task_search, run):
        self.search = task_search
        self.index = task_search.index
        self.history = ConversationHistory(task_search.store, run)
        self.interactions = InteractionSearch(task_search.store, self.index)

    def _lookup(self, collection, scope, version, query):
        if getattr(self.index, 'remote', False):
            return self.index.search(None, scope, query, projection_version=version, limit=_HIT_LIMIT)
        if collection == INTERACTIONS:
            self.interactions.prepare()
            for _ in range(4):
                if not self.interactions.advance():
                    break
        elif collection == OWNER_TASKS:
            self.search.prepare(collection=collection)
        with self.search.store.snapshot() as db:
            return self.index.search(db, scope, query, projection_version=version, limit=_HIT_LIMIT)

    def tasks(self, task_ref, query, scope, limit):
        accessible = scope == 'accessible_sessions'
        try:
            with self.history.snapshot() as (db, _):
                identity = ScopeResolver.session(db, self.history.session)
            collection = OWNER_TASKS if accessible else COLLECTION
            partition = owner_partition(identity) if accessible else self.history.session
            ids = [task_ref] if task_ref else [
                hit.id for hit in self._lookup(collection, Scope(collection, partition), PROJECTION_VERSION, query)
            ]
            matches = []
            with self.history.snapshot() as (db, anchor):
                for identifier in ids:
                    row = self.history.task_summary(db, identifier, anchor, accessible=accessible)
                    if row is not None:
                        matches.append({
                            'task_ref': row['id'], 'session_id': row['session'], 'goal': row['goal'][:220],
                            'status': row['status'], 'revision': row['revision'], 'updated_at': row['updated_at'],
                            'snippet': excerpt(row['summary'] or row['goal'], query or ''),
                            'match': 'exact' if task_ref else 'keyword',
                        })
                        if len(matches) == limit:
                            break
        except (KeyError, IndexUnavailable, SearchProtocolError):
            return {'status': 'unavailable', 'hits': []}
        return {'status': ('unavailable' if task_ref and not matches else 'ok'), 'hits': matches}

    def messages(self, query, role, date_from, date_to, cursor, limit):
        try:
            with self.history.snapshot() as (db, _):
                identity = ScopeResolver.session(db, self.history.session)
            scope = Scope(INTERACTIONS, interaction_partition(identity))
            ids = [hit.id for hit in self._lookup(INTERACTIONS, scope, INTERACTION_VERSION, query)]
            positions = {identifier: i for i, identifier in enumerate(ids)}
            marks = ','.join('?' for _ in ids)
            with self.history.snapshot() as (db, anchor):
                incomplete = self._index_pending(db, anchor) or len(ids) == _HIT_LIMIT
                if not ids:
                    return self._message_page([], cursor, limit, incomplete=incomplete)
                rows = db.execute(f"""
                    SELECT m.id,m.run,m.role,m.content,m.created_at
                    FROM messages m JOIN runs r ON r.id=m.run AND r.session=m.session
                    WHERE m.id IN ({marks}) AND m.session=? AND m.rowid<?
                      AND m.role IN ('user','assistant') AND r.status IN {TERMINAL}
                      AND NOT EXISTS (SELECT 1 FROM memory_command_runs c WHERE c.run=m.run)
                      AND (?='' OR m.role=?)
                      AND (?='' OR substr(CAST(m.created_at AS TEXT),1,10)>=?)
                      AND (?='' OR substr(CAST(m.created_at AS TEXT),1,10)<=?)
                """, (*ids, self.history.session, anchor, role, role,
                      date_from, date_from, date_to, date_to)).fetchall()
                matches = {}
                for row in sorted(rows, key=lambda row: positions[row['id']]):
                    matches.setdefault(row['run'], {
                        'message_ref': row['id'], 'run_id': row['run'], 'role': row['role'],
                        'created_at': row['created_at'], 'snippet': excerpt(row['content'], query),
                    })
        except (KeyError, IndexUnavailable, SearchProtocolError):
            return {'status': 'unavailable', 'hits': [], 'next_cursor': None}
        return self._message_page(list(matches.values()), cursor, limit, incomplete=incomplete)

    def _index_pending(self, db, anchor):
        if getattr(self.index, 'remote', False) and db.execute(
            'SELECT 1 FROM search_outbox WHERE collection=? LIMIT 1', (INTERACTIONS,),
        ).fetchone():
            return True
        return db.execute(f"""
            SELECT 1 FROM messages m JOIN runs r ON r.id=m.run AND r.session=m.session
            WHERE m.session=? AND m.rowid<? AND r.status IN {TERMINAL}
              AND NOT EXISTS (SELECT 1 FROM memory_command_runs c WHERE c.run=m.run)
              AND (m.rowid>(SELECT position FROM interaction_search_cursor WHERE id=1)
                   OR EXISTS (SELECT 1 FROM interaction_search_pending p WHERE p.run=m.run))
            LIMIT 1
        """, (self.history.session, anchor)).fetchone() is not None

    @staticmethod
    def _message_page(matches, cursor, limit, *, incomplete):
        end = cursor + limit
        return {'status': 'ok', 'hits': matches[cursor:end], 'incomplete': incomplete,
                'next_cursor': end if end < len(matches) else None}
