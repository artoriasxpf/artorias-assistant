"""Durable ordered delivery; HTTP never runs while holding a business transaction."""
import asyncio
import json
import logging

from .client import SearchProtocolError
from .conversation import INTERACTIONS, INTERACTION_VERSION, OWNER_TASKS, InteractionSearch
from .tasks.projection import COLLECTION, PROJECTION_VERSION

log = logging.getLogger(__name__)


class SearchSyncWorker:
    def __init__(self, search, *, poll_seconds=1.0, collection=COLLECTION):
        self.search = search
        self.store = search.store
        self.client = search.index.client
        self.poll_seconds = poll_seconds
        self.collection = collection
        self.interactions = InteractionSearch(self.store, search.index) if collection == INTERACTIONS else None
        self.version = INTERACTION_VERSION if self.interactions else PROJECTION_VERSION

    def _prepare(self, *, force=False):
        if self.interactions:
            self.interactions.prepare(force=force)
        else:
            self.search.prepare(force=force, collection=self.collection)

    def sync_once(self):
        if self.collection != COLLECTION:
            self._prepare()
        status = self.client.status(self.collection, self.version)
        state = self.store.query('SELECT * FROM search_sync_state WHERE collection=?', (self.collection,))[0]
        consumer = status['consumer']
        if consumer and consumer['source_id'] != state['source_id']:
            raise SearchProtocolError('Search collection is owned by another source database')
        if consumer and consumer['last_seq'] > state['next_seq']:
            raise SearchProtocolError('Business database is older than search cursor; restore/rebuild service database')
        rows = self.store.query('SELECT seq,payload FROM search_outbox WHERE collection=? ORDER BY seq LIMIT 1',
                                (self.collection,))
        if not status['current'] and (not rows or json.loads(rows[0]['payload'])['operation'] != 'snapshot'):
            self._prepare(force=True)
            rows = self.store.query('SELECT seq,payload FROM search_outbox WHERE collection=? ORDER BY seq LIMIT 1',
                                    (self.collection,))
        if not rows:
            return self.interactions.advance() if self.interactions else False
        event = json.loads(rows[0]['payload'])
        self.client.send(event)
        # A crash here causes a duplicate delivery, which the service acknowledges safely.
        with self.store.tx() as conn:
            conn.execute('DELETE FROM search_outbox WHERE collection=? AND seq<=?', (self.collection, event['seq']))
        return True

    async def run(self):
        async with asyncio.TaskGroup() as group:
            group.create_task(self._run())
            for collection in (OWNER_TASKS, INTERACTIONS):
                worker = SearchSyncWorker(self.search, poll_seconds=self.poll_seconds, collection=collection)
                group.create_task(worker._run())

    async def _run(self):
        delay = self.poll_seconds
        while True:
            try:
                operation = asyncio.create_task(asyncio.to_thread(self.sync_once))
                try:
                    progressed = await asyncio.shield(operation)
                except asyncio.CancelledError:
                    # Finish the bounded HTTP operation before the application closes its client.
                    try:
                        await operation
                    except Exception:
                        pass
                    raise
                delay = self.poll_seconds
                if progressed:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Do not discard poison events or skip ahead. Operators repair configuration/data.
                log.warning('search.sync retry collection=%s error_type=%s delay=%s', self.collection, type(exc).__name__, delay)
                delay = min(max(delay * 2, 1), 60)
            await asyncio.sleep(delay)
