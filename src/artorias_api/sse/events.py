"""Durable event replay and live SSE polling, independent of worker lifetime."""
import asyncio
import json

async def stream_events(store, session, request, after=0, *, first_page=None):
    cursor = after
    while not await request.is_disconnected():
        if first_page is None:
            rows = await asyncio.to_thread(store.events, session, cursor)
        else:
            rows, first_page = first_page, None
        for row in rows:
            cursor = row['seq']
            row['payload'] = json.loads(row['payload'])
            yield f'id: {cursor}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n'
        if not rows:
            yield ': heartbeat\n\n'
            await asyncio.sleep(.5)
