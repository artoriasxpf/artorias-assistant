"""Relay committed source references to the Memory service."""

import asyncio
import json
import logging
from functools import partial
from time import time

from .client import MemoryClient, Unavailable
from .preferences import UserPreferences
from .projects import ProjectMemory
from .sources import enabled
from .summary import SessionMemory

log = logging.getLogger(__name__)


class MemoryRelay:
    def __init__(self, store, client):
        self.store, self.client = store, client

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

    async def relay(self):
        while True:
            if not await _thread(self.relay_once):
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
        memory = SessionMemory(store, client)
        runtime.task_planner.session_memory = runtime.engine.session_memory = memory
        preferences = UserPreferences(store, client)
        runtime.user_preferences = preferences
        runtime.task_planner.user_preferences = runtime.engine.user_preferences = preferences
        runtime.project_memory = runtime.engine.project_memory = ProjectMemory(
            store, client, runtime.engine.workspace_factory,
        )
        return MemoryRelay(store, client)
    except BaseException:
        client.close()
        raise
