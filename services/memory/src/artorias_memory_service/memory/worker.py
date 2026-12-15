"""Memory-owned summarization, with a remote source and inference port."""

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from functools import partial

import httpx

from .schemas import Settle, SummaryDraft
from .session_summary import merge, project, outside_window, instant, window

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
        result = await self.http.post('/internal/memory/source/draft', json=dict(
            scope, previous=previous, output_schema=SummaryDraft.model_json_schema()),
                                      timeout=60)
        return result.raise_for_status().json()


class SessionSummarizer:
    def __init__(self, source, *, keep=None, threshold=None):
        self.source = source
        self.keep = int(os.getenv('ARTORIAS_MEMORY_RECENT_PAIRS', '4')) if keep is None else keep
        self.threshold = int(os.getenv('ARTORIAS_MEMORY_SUMMARY_CHARS', '12000')) if threshold is None else threshold
        if self.keep < 1 or self.threshold < 1:
            raise ValueError('Memory recent pair count and summary threshold must be positive')

    async def update(self, job, *, load_active=None):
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
        batch_chars = 12000 >> min(2, max(0, job.get('attempt', 1) - 1))
        for row in rows[:32]:
            pair = [dict(id=row[id_key], text=row[text_key], role=role)
                    for id_key, text_key, role in (
                        ('user_id', 'user_text', 'user'), ('assistant_id', 'assistant_text', 'assistant')
                    )]
            if batch and outside_window(batch[0][0], row):
                break
            cost = len(json.dumps(pair, ensure_ascii=False))
            if batch and size + cost > batch_chars:
                break
            size += cost
            batch.append((row, pair))
        chosen = [message for _, pair in batch for message in pair]
        if previous and previous.get('schema_version') != 2:
            raise ValueError('Legacy summary requires a rebuild')
        reference = instant(batch[-1][0].get('assistant_created_at')) or datetime.now(timezone.utc)
        if previous and load_active:
            previous = await _thread(partial(load_active, job, (reference - window()).isoformat()))
            if not previous or previous['version'] != job['summary']['version']:
                raise ValueError('Summary changed after claim')
            job['summary'] = previous
        prior = project(previous, ' '.join(msg['text'] for msg in chosen), 9000, for_update=True,
                        reference_time=reference) if previous else {}
        end = batch[-1][0]['ordinal']
        draft = await self.source.infer(dict(scope, after=cursor, through=end), prior)
        summary = merge(previous, draft, {msg['id'] for msg in chosen}, end,
                        pairs=[row for row, _ in batch], visible={t['topic_id'] for t in prior.get('topics', [])})
        return summary, len(batch) < len(rows)


class SummaryWorker:
    def __init__(self, service, source, summarizer):
        self.service, self.source, self.summarizer = service, source, summarizer

    async def once(self):
        source_id = await self.source.identity()
        job = await _thread(partial(self.service.claim, source_id, head_only=True))
        if not job:
            return False
        lease = {key: job[key] for key in ('source', 'owner', 'session', 'lease', 'target')}
        try:
            async with asyncio.timeout(90):
                summary, more = await self.summarizer.update(job, load_active=self.service.active_summary)
            result = Settle(**lease, action='done', summary=summary, more=more)
        except Exception as error:
            log.warning('session summary failed: %s', type(error).__name__)
            result = Settle(**lease, action='retry')
        await _thread(partial(self.service.settle, result, baseline=job['summary']))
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
