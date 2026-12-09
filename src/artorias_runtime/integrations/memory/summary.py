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

    def _read(self, run, recent_ids):
        scope = self.scope.resolve(run['session'], run=run['id'])
        summary = self.client.read_summary(scope)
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
        entries = summary['entries']
        references = {ref for entry in entries for ref in entry['message_ids']}
        candidate_ids = sorted(references.union(recent_ids))
        if not entries or not candidate_ids:
            return None, set()
        placeholders = ','.join('?' for _ in candidate_ids)
        covered = self.store.query(f'''SELECT user_message_id,final_message_id FROM interaction_commits
            WHERE session=? AND ordinal<=? AND (user_message_id IN ({placeholders})
                OR final_message_id IN ({placeholders}))''', (run['session'], end, *candidate_ids, *candidate_ids))
        covered_ids = {row[key] for row in covered for key in ('user_message_id', 'final_message_id')}
        if not references <= covered_ids:
            return None, set()
        # Limit the prefix at whole-entry boundaries. Its source messages can be de-duplicated
        # only when the entire summary is included.
        if len(json.dumps(entries, ensure_ascii=False)) > 5000:
            return None, set()
        return dict(covered_ordinal=summary['covered_ordinal'], entries=entries), covered_ids
