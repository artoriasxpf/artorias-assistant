"""Private HTTP transport for RuntimeCommands."""
import secrets

from fastapi import Depends, FastAPI, Header, Query
from fastapi.responses import JSONResponse
from fastapi.exceptions import HTTPException
from pydantic import BaseModel, Field

from artorias_shared.reviews import Decision
from artorias_shared.device_channel import pack
from artorias_shared.runtime_commands import WorkspaceSelection
from artorias_shared.runtime_commands import RuntimeCommands
from artorias_shared.workspace import ConnectorUnavailable


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=30000)
    request_key: str = Field(min_length=1, max_length=100)


class Approval(BaseModel):
    decision: str | dict
    request_seq: int | None = None


class Resume(BaseModel):
    request_key: str = Field(min_length=1, max_length=100)
    generation: int = Field(ge=1)
    additional_calls: int = Field(ge=0, le=1000)


def command_app(commands: RuntimeCommands, token: str, *, lifespan=None, identities=None, automations=None):
    async def authenticate(authorization: str = Header(default=''), x_artorias_user_authorization: str = Header(default='')):
        if not secrets.compare_digest(authorization.encode(), ('Bearer ' + token).encode()):
            raise HTTPException(401, 'Invalid service credential')

        if identities is None:
            if x_artorias_user_authorization:
                raise HTTPException(403, 'Runtime identity configuration mismatch')
            yield
            return
        from artorias_shared.identity import principal
        user = identities.identify(x_artorias_user_authorization)
        if user is None:
            raise HTTPException(401, 'Invalid user credential')
        marker = principal.set(user)
        try:
            yield
        finally:
            principal.reset(marker)

    app = FastAPI(dependencies=[Depends(authenticate)], lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    def error_response(status):
        def handler(request, error):
            return JSONResponse({'detail': str(error)}, status_code=status)
        return handler

    for error, status in [(KeyError, 404), (FileNotFoundError, 404), (PermissionError, 403), (ValueError, 409),
                          (ConnectorUnavailable, 503)]:
        app.add_exception_handler(error, error_response(status))

    if identities is not None:
        from .session_memory import memory_router
        if hasattr(commands, 'store'):
            app.include_router(memory_router(commands.store, users=True))
        app.get('/sessions')(commands.sessions)

        @app.get('/workspaces')
        def workspaces():
            return commands.workspaces()

        @app.post('/sessions/{sid}/workspace')
        def select_workspace(sid: str, body: WorkspaceSelection):
            return commands.select_workspace(sid,body.workspace_id)

        @app.get('/sessions/{sid}/workspace')
        def workspace(sid: str):
            return commands.workspace(sid)

        @app.get('/sessions/{sid}/changes')
        def changes(sid: str):
            return commands.changes(sid)

        @app.post('/sessions/{sid}/changes/{cid}/revert')
        def revert(sid: str, cid: str):
            return commands.revert_change(sid,cid)

        @app.get('/sessions/{sid}/changes/{cid}/content/{version}')
        def content(sid: str,cid: str,version: str):
            return pack(commands.change_content(sid,cid,version))

        @app.get('/sessions/{sid}/files')
        def files(sid: str):
            return commands.files(sid)

        @app.get('/sessions/{sid}/file')
        def file(sid: str, path: str):
            return commands.file(sid, path)

        @app.get('/sessions/{sid}/permissions')
        def permissions(sid: str):
            return commands.permissions(sid)

        @app.post('/sessions/{sid}/permissions/{gid}/revoke')
        def revoke_permission(sid: str, gid: str):
            return commands.revoke_permission(sid, gid)

        @app.get('/sessions/{sid}/reviews/{rid}/evidence')
        def review_evidence(sid: str, rid: str):
            return pack(commands.review_evidence(sid, rid))

        @app.get('/sessions/{sid}/artifacts/{ref}')
        def workspace_artifact(sid: str, ref: str):
            return pack(commands.workspace_artifact(sid, ref))

        @app.get('/sessions/{sid}/executions/{eid}/artifacts/{aid}')
        def artifact(sid: str, eid: str, aid: str):
            return pack(commands.artifact(sid, eid, aid))

        @app.get('/sessions/{sid}/timeline')
        def timeline(sid: str, before: int | None = Query(None,ge=1), limit: int = Query(1,ge=1,le=10)):
            return commands.timeline(sid, before, limit)

        @app.get('/sessions/{sid}/timeline/{rid}/events')
        def turn_events(sid: str, rid: str, through: int = Query(ge=0),
                        after: int = Query(0,ge=0), limit: int = Query(200,ge=1,le=500)):
            return commands.turn_events(sid, rid, after, through, limit)

        @app.get('/sessions/{sid}/events')
        def events(sid: str, after: int = Query(0,ge=0)):
            return commands.events(sid, after)

    @app.post('/sessions')
    def create_session():
        return commands.create_session()

    @app.post('/sessions/{sid}/messages')
    def submit(sid: str, body: Message):
        return commands.submit_message(sid, body.text, body.request_key)

    @app.post('/runs/{rid}/cancel')
    def cancel(rid: str):
        return commands.cancel_run(rid)

    @app.post('/runs/{rid}/decision')
    def decide(rid: str, body: Approval):
        return commands.decide(rid, body.decision, body.request_seq)

    @app.post('/sessions/{sid}/reviews/{rid}')
    def review(sid: str, rid: str, body: Decision):
        return commands.review(sid, rid, body)

    @app.post('/sessions/{sid}/steps/{step_id}/resume')
    def resume(sid: str, step_id: str, body: Resume):
        return commands.resume_execution(sid, step_id, body.generation, body.additional_calls, body.request_key)

    if automations is not None:
        from artorias_runtime.automations.http import router
        app.include_router(router(automations))
    return app
