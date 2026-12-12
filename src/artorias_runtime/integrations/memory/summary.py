"""Load source-checked session summaries for Runtime context."""
import asyncio
import json
import logging
from dataclasses import dataclass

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

    async def context(self, run):
        """Read the validated summary and turns it does not cover."""
        try:
            return await asyncio.to_thread(self._context, run)
        except (*Unavailable, KeyError, ValueError):
            log.warning('session memory context unavailable')
            return None, []

    def _context(self, run):
        summary, _ = self._read(run, [])
        if not summary:
            return None, []
        return summary, _history(store=self.store, run=run, covered_ordinal=summary['covered_ordinal'])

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


@dataclass(frozen=True)
class SessionHistory:
    current_request: str
    summary: dict | None
    recent: list[dict]


async def session_history(store, memory, run, *, fallback_turns):
    summary, recent = await memory.context(run) if memory else (None, [])
    if not summary:
        recent = fallback_history(store, run, max_turns=fallback_turns)
    return SessionHistory(run['input'], summary, recent)


def fallback_history(store, run, *, max_turns):
    return _history(store, run, max_turns=max_turns)


def _history(store, run, *, covered_ordinal=None, max_turns=None):
    ceiling = 'LIMIT ?' if max_turns is not None else ''
    params = (run['session'], run['id'], run['session'], run['id'], covered_ordinal or 0)
    if max_turns is not None:
        params += (max_turns,)
    # Coverage is a commit ordinal. A terminal run without a commit is still
    # raw history, even when it was submitted before the summary boundary.
    return store.query(f"""WITH anchor AS (
        SELECT MIN(rowid) AS first_message FROM messages WHERE session=? AND run=? AND role='user'
    ), prior_turns AS (
        SELECT r.id, MIN(u.rowid) AS first_message
        FROM runs r JOIN messages u ON u.run=r.id AND u.session=r.session AND u.role='user'
        LEFT JOIN interaction_commits c ON c.run=r.id AND c.session=r.session
        CROSS JOIN anchor a
        WHERE r.session=? AND r.id<>? AND u.rowid<a.first_message
          AND r.status IN ('completed','failed','interrupted','cancelled')
          AND NOT EXISTS (SELECT 1 FROM memory_command_runs mc WHERE mc.run=r.id)
          AND (c.ordinal IS NULL OR c.ordinal > ?)
        GROUP BY r.id ORDER BY first_message DESC {ceiling}
    )
    SELECT m.id,m.run,m.role,m.content FROM messages m
    JOIN prior_turns t ON t.id=m.run CROSS JOIN anchor a
    WHERE m.role IN ('user','assistant') AND m.rowid<a.first_message
    ORDER BY t.first_message,m.rowid""", params)


def task_history_users(store, run):
    """Legacy task-memory scope: preceding completed user requests in the same session."""
    return store.query("""
        SELECT m.* FROM messages m JOIN runs r ON r.id=m.run AND r.session=m.session
        WHERE m.role='user' AND m.session=? AND r.status='completed' AND m.run<>?
          AND m.rowid < (SELECT MIN(rowid) FROM messages WHERE run=? AND session=? AND role='user')
          AND NOT EXISTS (SELECT 1 FROM memory_command_runs c WHERE c.run=m.run)
        ORDER BY m.rowid DESC LIMIT 6
    """, (run['session'], run['id'], run['id'], run['session']))
