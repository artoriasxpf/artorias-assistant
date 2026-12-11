"""Load source-checked session summaries for Runtime context."""
import asyncio
import json
import logging

from .client import Unavailable
from .sources import ScopeResolver

log = logging.getLogger(__name__)


class SessionMemory:
    def __init__(self, store, client):
        self.store, self.client = store, client
        self.scope = ScopeResolver(store)

    async def read(self, run, recent_ids):
        try:
            return await asyncio.to_thread(self._read, run, recent_ids)
        except (*Unavailable, KeyError, ValueError):
            log.warning('session memory read unavailable')
            return None, set()

    async def context(self, run, *, include_current=False):
        """Read the summary and the completed conversation since its coverage boundary."""
        try:
            return await asyncio.to_thread(self._context, run, include_current)
        except (*Unavailable, KeyError, ValueError):
            log.warning('session memory context unavailable')
            return None, []

    def _context(self, run, include_current):
        summary, _ = self._read(run, [])
        if not summary:
            return None, []
        rows = self.store.query("""WITH boundary AS (
                SELECT MAX(accepted_order) AS covered_order
                FROM interaction_commits WHERE session=? AND ordinal<=?
            ), current_turn AS (
                SELECT MIN(rowid) AS first_message FROM messages WHERE session=? AND run=? AND role='user'
            ), turns AS (
                SELECT r.id,r.status,c.ordinal,COALESCE(c.accepted_order, (
                    SELECT MIN(u.rowid) FROM messages u
                    WHERE u.session=r.session AND u.run=r.id AND u.role='user')) AS accepted_order
                FROM runs r LEFT JOIN interaction_commits c ON c.run=r.id WHERE r.session=?
            )
            SELECT m.id,m.run,m.role,m.content FROM messages m
            JOIN turns r ON r.id=m.run
            CROSS JOIN boundary b CROSS JOIN current_turn t
            WHERE m.session=? AND NOT EXISTS (SELECT 1 FROM memory_command_runs mc WHERE mc.run=m.run)
            AND (
                (?=1 AND m.run=?)
                OR (m.run<>? AND r.status='completed' AND r.accepted_order<t.first_message AND m.rowid<t.first_message
                    AND (r.ordinal>? OR (r.ordinal IS NULL AND r.accepted_order>b.covered_order)))
            )
            ORDER BY r.accepted_order,m.rowid""", (
                run['session'], summary['covered_ordinal'], run['session'], run['id'], run['session'],
                run['session'], int(include_current), run['id'], run['id'], summary['covered_ordinal'],
            ))
        return summary, rows

    def _read(self, run, recent_ids):
        scope = self.scope.resolve(run['session'], run=run['id'])
        summary = self.client.read_summary(scope, query=run.get('input', ''))
        if not summary:
            return None, set()
        end = summary['covered_ordinal']
        rows = self.store.query('''SELECT max(c.ordinal) AS last,max(c.accepted_order) AS latest,
                                         min(anchor.rowid) AS current_order
            FROM interaction_commits c
            JOIN messages anchor ON anchor.run=? AND anchor.session=c.session AND anchor.role='user'
            WHERE c.session=? AND c.ordinal<=?''', (run['id'], run['session'], end))
        boundary = rows[0]
        if boundary['last'] != end or boundary['latest'] >= boundary['current_order']:
            return None, set()
        entries = list(summary.get('entries', []))
        entries.extend(summary.get('session_constraints', []))
        for topic in summary.get('topics', []):
            entries.append(topic)
            entries.extend(topic['items'])
        references = {ref for entry in entries for ref in entry['message_ids']}
        candidate_ids = sorted(references.union(recent_ids))
        if not entries or not candidate_ids:
            return None, set()
        placeholders = ','.join('?' for _ in candidate_ids)
        covered = self.store.query(f'''SELECT user_message_id,final_message_id FROM interaction_commits
            WHERE session=? AND ordinal<=? AND (user_message_id IN ({placeholders})
                OR final_message_id IN ({placeholders}))''', (run['session'], end, *candidate_ids, *candidate_ids))
        covered_ids = {row[key] for row in covered for key in ('user_message_id', 'final_message_id')}
        visible = self.store.query(f'''SELECT id FROM messages
            WHERE session=? AND rowid<? AND id IN ({placeholders})''',
            (run['session'], boundary['current_order'], *candidate_ids))
        covered_ids.intersection_update(row['id'] for row in visible)
        if not references <= covered_ids:
            return None, set()
        # Limit the prefix at whole-entry boundaries. Its source messages can be de-duplicated
        # only when the entire summary is included.
        if len(json.dumps(summary, ensure_ascii=False)) > 5000:
            return None, set()
        return summary, covered_ids
