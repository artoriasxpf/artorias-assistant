"""Relay committed source references and process claimed summary jobs."""

import asyncio
import json
import logging
from functools import partial
from time import time

from .client import MemoryClient, Unavailable
from .preferences import UserPreferences
from .sources import enabled
from .summary import SessionMemory, SessionSummarizer

log = logging.getLogger(__name__)


class MemoryWorker:
    def __init__(self, store, client, summarizer):
        self.store, self.client, self.summarizer = store, client, summarizer
        self.source = store.query('SELECT id FROM memory_identity')[0]['id']

    def relay_once(self):
        rows = self.store.query('''SELECT event_id,payload,attempts FROM memory_outbox
            WHERE failed=0 AND retry_at<=? ORDER BY rowid LIMIT 1''', (time(),))
        if not rows:
            return False
        row = rows[0]
        try:
            self.client.publish(json.loads(row['payload']))
        except Unavailable as error:
            log.warning('memory relay failed: %s', type(error).__name__)
            attempts = row['attempts'] + 1
            with self.store.tx() as db:
                db.execute('''UPDATE memory_outbox SET attempts=?,retry_at=?,failed=?
                    WHERE event_id=? AND attempts=?''',
                           (attempts, time()+min(60, 2**attempts), attempts >= 8,
                            row['event_id'], row['attempts']))
        else:
            with self.store.tx() as db:
                db.execute("DELETE FROM memory_outbox WHERE event_id=?", (row['event_id'],))
        return True

    async def summarize_once(self):
        job = await _thread(partial(self.client.claim_summary, self.source))
        if not job:
            return False
        try:
            async with asyncio.timeout(90):
                summary, more = await self.summarizer.update(job)
        except Exception as error:
            log.warning('session summary failed: %s', type(error).__name__)
            await _thread(partial(self.client.settle_summary, job, action='retry'))
        else:
            await _thread(partial(self.client.settle_summary, job, summary=summary, more=more))
        return True

    async def relay(self):
        while True:
            if not await _thread(self.relay_once):
                await asyncio.sleep(1)

    async def summarize(self):
        while True:
            try:
                if await self.summarize_once():
                    continue
            except Unavailable as error:
                log.warning('memory job service unavailable: %s', type(error).__name__)
            await asyncio.sleep(1)


async def _thread(function):
    operation = asyncio.create_task(asyncio.to_thread(function))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await asyncio.gather(operation, return_exceptions=True)
        raise


def wire_memory(store, runtime):
    if not enabled():
        return None
    client = MemoryClient()
    try:
        summarizer = SessionSummarizer(store, runtime.engine.session_model)
        memory = SessionMemory(store, client)
        runtime.task_planner.session_memory = runtime.engine.session_memory = memory
        preferences = UserPreferences(store, client)
        runtime.user_preferences = preferences
        runtime.task_planner.user_preferences = runtime.engine.user_preferences = preferences
        return MemoryWorker(store, client, summarizer)
    except BaseException:
        client.close()
        raise
