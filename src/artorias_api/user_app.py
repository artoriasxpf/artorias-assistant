"""Authenticated JSON/SSE surface. Each resource lookup includes the caller."""
import asyncio
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Query, Header
from fastapi.responses import Response, StreamingResponse

from artorias_shared.identity import principal, credential
from artorias_shared.workspace import ConnectorUnavailable
from artorias_shared.reviews import Decision
from artorias_shared.runtime_commands import WorkspaceSelection

from .app import Input, WorkResume
from .sse.events import stream_events


def user_app(commands, identities, lifespan=None):
    async def authenticate(request: Request):
        header = request.headers.get('authorization', '')
        user = identities.identify(header)
        if user is None:
            raise HTTPException(401, 'Unauthorized')
        actor = principal.set(user)
        secret = credential.set(header)
        try:
            yield
        finally:
            credential.reset(secret)
            principal.reset(actor)

    app = FastAPI(lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)
    from fastapi.responses import JSONResponse
    def handler(status):
        def respond(request, exc):
            return JSONResponse({'detail': 'Not found' if status == 404 else str(exc)}, status)
        return respond
    for error, status in [(KeyError,404),(ValueError,409),(ConnectorUnavailable,503),(PermissionError,403)]:
        app.add_exception_handler(error, handler(status))

    api = APIRouter(dependencies=[Depends(authenticate)])
    from artorias_runtime.application.session_memory import Edit

    @api.get('/api/sessions/{sid}/memory')
    def memory(sid: str, offset: int | None = Query(None, ge=0, le=2**31-1),
               limit: int = Query(20, ge=1, le=50)):
        return commands.session_memory(sid, offset=offset, limit=limit)

    @api.get('/api/sessions/{sid}/memory/messages/{mid}')
    def memory_message(sid: str, mid: str):
        return commands.session_memory(sid, mid=mid)

    @api.post('/api/sessions/{sid}/memory/edit')
    def edit_memory(sid: str, change: Edit):
        return commands.session_memory(sid, edit=change.model_dump(exclude_none=True))

    @api.post('/api/sessions/{sid}/memory/rebuild', status_code=202)
    def rebuild_memory(sid: str):
        return commands.session_memory(sid, rebuild=True)

    @api.get('/api/sessions')
    def sessions():
        return commands.sessions()

    @api.post('/api/sessions')
    def create():
        return commands.create_session()

    @api.get('/api/workspaces')
    def workspaces():
        return commands.workspaces()

    @api.post('/api/sessions/{sid}/workspace')
    def select_workspace(sid: str, body: WorkspaceSelection):
        return commands.select_workspace(sid,body.workspace_id)

    @api.get('/api/sessions/{sid}/workspace')
    def workspace(sid: str):
        return commands.workspace(sid)

    @api.get('/api/sessions/{sid}/changes')
    def changes(sid: str):
        return commands.changes(sid)

    @api.post('/api/sessions/{sid}/changes/{cid}/revert')
    def revert(sid: str, cid: str):
        return commands.revert_change(sid,cid)

    @api.get('/api/sessions/{sid}/changes/{cid}/content/{version}')
    def content(sid: str,cid: str,version: str):
        return Response(commands.change_content(sid,cid,version),media_type='application/octet-stream',
                        headers={'X-Content-Type-Options':'nosniff'})

    @api.get('/api/sessions/{sid}/files')
    def files(sid: str):
        return commands.files(sid)

    @api.get('/api/sessions/{sid}/file')
    def file(sid: str, path: str):
        return commands.file(sid, path)

    @api.get('/api/sessions/{sid}/permissions')
    def permissions(sid: str):
        return commands.permissions(sid)

    @api.post('/api/sessions/{sid}/permissions/{gid}/revoke')
    def revoke_permission(sid: str, gid: str):
        return commands.revoke_permission(sid, gid)

    @api.get('/api/sessions/{sid}/reviews/{rid}/evidence')
    def review_evidence(sid: str, rid: str):
        evidence = commands.review_evidence(sid, rid)
        return Response(evidence['content'], media_type=evidence['media_type'],
                        headers={'X-Content-Type-Options': 'nosniff'})

    @api.get('/api/sessions/{sid}/artifacts/{ref}')
    def workspace_artifact(sid: str, ref: str):
        from .app import artifact_response
        return artifact_response(commands.workspace_artifact(sid, ref))

    @api.get('/api/sessions/{sid}/executions/{eid}/artifacts/{aid}')
    def artifact(sid: str, eid: str, aid: str):
        return Response(commands.artifact(sid, eid, aid), media_type='application/octet-stream',
                        headers={'X-Content-Type-Options': 'nosniff', 'Content-Disposition': 'attachment'})

    @api.get('/api/sessions/{sid}/timeline')
    def timeline(sid: str, before: int | None = Query(None, ge=1), limit: int = Query(1, ge=1, le=10)):
        return commands.timeline(sid,before,limit)

    @api.get('/api/sessions/{sid}/timeline/{rid}/events')
    def turn_events(sid: str, rid: str, through: int = Query(ge=0),
                    after: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=500)):
        return commands.turn_events(sid,rid,after,through,limit)

    @api.get('/api/sessions/{sid}/events')
    async def events(sid: str, request: Request, after: int = Query(0, ge=0),
                     last_event_id: int = Header(default=0, ge=0, alias='Last-Event-ID')):
        cursor = max(after, last_event_id)
        rows = await asyncio.to_thread(commands.events, sid, cursor)
        return StreamingResponse(stream_events(commands,sid,request,cursor,first_page=rows),
                                 media_type='text/event-stream',
                                 headers={'Cache-Control':'no-cache', 'X-Accel-Buffering':'no'})

    @api.post('/api/sessions/{sid}/messages')
    def submit(sid: str, body: Input):
        return commands.submit_message(sid,body.text,body.request_key)

    @api.post('/api/runs/{rid}/cancel')
    def cancel(rid: str):
        return commands.cancel_run(rid)

    @api.post('/api/runs/{rid}/decision')
    def decide(rid: str, body: dict):
        return commands.decide(rid,body.get('decisions',body.get('decision')),body.get('request_seq'))

    @api.post('/api/sessions/{sid}/reviews/{rid}/decision')
    def review(sid: str, rid: str, body: Decision):
        return commands.review(sid,rid,body)

    @api.post('/api/sessions/{sid}/execution-steps/{step_id}/resume')
    def resume(sid: str, step_id: str, body: WorkResume):
        return commands.resume_execution(sid,step_id,body.generation,body.additional_calls,body.request_key)
    if hasattr(commands,"automations"):
        from artorias_runtime.automations.http import router
        api.include_router(router(commands.automations,prefix="/api"))
    app.include_router(api)
    return app
