"""Session-scoped management. Never accept ownership or evidence from the browser."""
from contextlib import contextmanager
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from artorias_shared.identity import principal
from artorias_runtime.integrations.memory.client import MemoryClient, SearchProtocolError, Unavailable
from artorias_runtime.integrations.memory.sources import ScopeResolver, enabled, publish


class Edit(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    ack_only: bool = False
    version: int = Field(ge=1)
    action: str
    topic_id: str
    source_id: str | None = None
    item_id: str | None = None
    title: str | None = Field(default=None, min_length=1, max_length=180)
    overview: str | None = Field(default=None, min_length=1, max_length=1500)
    text: str | None = Field(default=None, min_length=1, max_length=1500)


def memory_router(store, *, users=False):
    router = APIRouter(prefix='/sessions/{sid}/memory')

    def scope(sid):
        owner = principal.get() if users else None
        if users and not owner:
            raise HTTPException(401)
        if not enabled():
            raise HTTPException(503, '未启用会话记忆')
        return ScopeResolver(store).resolve(sid, owner=owner)

    @contextmanager
    def connection():
        try:
            client = MemoryClient()
            try:
                yield client
            finally:
                client.close()
        except SearchProtocolError as exc:
            raise HTTPException(409, '操作冲突或参数无效，请刷新后重试') from exc
        except (*Unavailable, ValueError) as exc:
            raise HTTPException(503, '记忆服务不可用') from exc

    @router.get('')
    def read(sid: str, offset: int | None = Query(None, ge=0, le=2**31-1),
             limit: int = Query(20, ge=1, le=50)):
        key = scope(sid)
        with connection() as client:
            if offset is not None:
                return client.request('/v2/memory/sessions/page', dict(key, offset=offset, limit=limit))
            return {'summary': client.read_summary(key)}

    @router.post('/edit')
    def edit(sid: str, change: Edit):
        key = scope(sid)
        with connection() as client:
            return client.request('/v2/memory/sessions/edit', {**change.model_dump(exclude_none=True), **key})

    @router.get('/messages/{mid}')
    def message(sid: str, mid: str):
        scope(sid)
        rows = store.query("""SELECT m.id,m.role,m.created_at,m.content FROM messages m
            JOIN interaction_commits c ON c.session=m.session AND c.run=m.run
            WHERE m.session=? AND m.id=? AND m.id IN (c.user_message_id,c.final_message_id)""", (sid, mid))
        if not rows:
            raise HTTPException(404)
        return dict(rows[0])

    @router.post('/rebuild', status_code=202)
    def rebuild(sid: str):
        scope(sid)
        with store.tx() as db:
            row = db.execute('SELECT run,ordinal FROM interaction_commits WHERE session=? ORDER BY ordinal DESC LIMIT 1',
                             (sid,)).fetchone()
            if not row:
                raise HTTPException(409, '暂无已完成的交互')
            publish(db, sid, 'summary.rebuild', row['run'], version=uuid4().hex, ordinal=row['ordinal'])
        return {'queued': True}

    return router
