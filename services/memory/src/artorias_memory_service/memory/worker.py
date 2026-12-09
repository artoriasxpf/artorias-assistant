"""Memory-owned summarization, with a remote source and inference port."""

import asyncio
import json
import logging
import os
from functools import partial

import httpx

from .schemas import Settle, SummaryDraft

log = logging.getLogger(__name__)


class RuntimeSource:
    def __init__(self, url, token, *, transport=None):
        headers = {'Authorization': f'Bearer {token}'}
        if host := os.getenv('ARTORIAS_MEMORY_SOURCE_HOST'):
            headers['Host'] = host
        self.http = httpx.AsyncClient(base_url=url, headers=headers, timeout=5, trust_env=False, transport=transport)

    async def identity(self):
        result = await self.http.get('/internal/memory/source/identity')
        return result.raise_for_status().json()['source']

    async def pairs(self, scope):
        result = await self.http.post('/internal/memory/source/pairs', json=scope)
        return result.raise_for_status().json()['pairs']

    async def infer(self, scope, previous):
        # TODO: Give Memory its own LLM provider adapter and credential configuration.
        # Keep Runtime as the authorized message source, then retire this inference RPC.
        result = await self.http.post('/internal/memory/source/draft', json=dict(scope, previous=previous),
                                      timeout=60)
        return result.raise_for_status().json()


class SessionSummarizer:
    def __init__(self, source, *, keep=None, threshold=None):
        self.source = source
        self.keep = int(os.getenv('ARTORIAS_MEMORY_RECENT_PAIRS', '4')) if keep is None else keep
        self.threshold = int(os.getenv('ARTORIAS_MEMORY_SUMMARY_CHARS', '12000')) if threshold is None else threshold
        if self.keep < 1 or self.threshold < 1:
            raise ValueError('Memory recent pair count and summary threshold must be positive')

    async def update(self, job):
        previous = job['summary']
        cursor = previous['covered_ordinal'] if previous else 0
        upper = job['target'] - self.keep
        if upper <= cursor:
            return None, False
        scope = {key: job[key] for key in ('source', 'owner', 'session')}
        rows = await self.source.pairs(dict(scope, after=cursor, through=upper))
        if not rows or (len(rows) < 33 and sum(
            row['characters'] for row in rows
        ) < self.threshold):
            return None, False
        batch = []
        size = 0
        for row in rows[:32]:
            pair = [dict(id=row[id_key], text=row[text_key], role=role)
                    for id_key, text_key, role in (
                        ('user_id', 'user_text', 'user'), ('assistant_id', 'assistant_text', 'assistant')
                    )]
            cost = len(json.dumps(pair, ensure_ascii=False))
            if batch and size + cost > 24000:
                break
            size += cost
            batch.append((row, pair))
        chosen = [message for _, pair in sorted(batch, key=lambda entry: entry[0]['accepted_order']) for message in pair]
        previous_entries = previous['entries'] if previous else []
        draft = await self.source.infer(dict(scope, after=cursor, through=batch[-1][0]['ordinal']), previous_entries)
        allowed = {msg['id'] for msg in chosen}
        allowed.update(ref for entry in previous_entries for ref in entry['message_ids'])
        entries = []
        for entry in SummaryDraft.model_validate(draft).entries:
            if not set(entry.message_ids) <= allowed:
                raise ValueError('Summary cites a message outside the source batch')
            entries.append(entry.model_dump())
            if len(json.dumps(entries, ensure_ascii=False)) > 5000:
                entries.pop()
                break
        summary = dict(entries=entries, version=previous['version']+1 if previous else 1,
                       covered_ordinal=batch[-1][0]['ordinal'])
        return summary, len(batch) < len(rows)


class SummaryWorker:
    def __init__(self, service, source, summarizer):
        self.service, self.source, self.summarizer = service, source, summarizer

    async def once(self):
        source_id = await self.source.identity()
        job = await _thread(partial(self.service.claim, source_id))
        if not job:
            return False
        lease = {key: job[key] for key in ('source', 'owner', 'session', 'lease', 'target')}
        try:
            async with asyncio.timeout(90):
                summary, more = await self.summarizer.update(job)
            result = Settle(**lease, action='done', summary=summary, more=more)
        except Exception as error:
            log.warning('session summary failed: %s', type(error).__name__)
            result = Settle(**lease, action='retry')
        await _thread(partial(self.service.settle, result))
        return True

    async def run(self):
        while True:
            try:
                if await self.once():
                    continue
            except Exception as error:
                log.warning('memory worker temporarily unavailable: %s', type(error).__name__)
            await asyncio.sleep(1)


async def _thread(function):
    operation = asyncio.create_task(asyncio.to_thread(function))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await asyncio.gather(operation, return_exceptions=True)
        raise
