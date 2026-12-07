"""Authenticated workspace-owner endpoint. Start behind TLS or an SSH tunnel."""
import hmac
import json
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from artorias_shared.ports.execution import WorkspaceRunnerPort
from artorias_shared.execution.models import DirectoryAccessError
from artorias_shared.execution.workspace import WorkspaceJob


class ExecutionRef(BaseModel):
    execution_id: str = Field(pattern=r'^exec_[a-f0-9]{40}$')


class ApprovedRef(ExecutionRef):
    plan_hash: str = Field(pattern=r'^[a-f0-9]{64}$')


def create_runner_app(runner: WorkspaceRunnerPort, token: str):
    if len(token) < 32:
        raise ValueError('Runner token 至少需要 32 个字符')
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def protect(request: Request, call_next):
        if not hmac.compare_digest(request.headers.get('authorization','').encode(), ('Bearer '+token).encode()):
            return JSONResponse({'detail':'unauthorized'},401)
        try:
            return await call_next(request)
        except DirectoryAccessError as exc:
            return JSONResponse({'detail': exc.details}, 409)
        except KeyError as exc:
            return JSONResponse({'detail':f'execution_not_found: {exc.args[0]}'},409)
        except PermissionError as exc:
            return JSONResponse({'detail':f'execution_permission_denied: {exc}'},409)
        except (ValueError, OSError) as exc:
            return JSONResponse({'detail':str(exc)},409)

    @app.get('/capabilities')
    def capabilities():
        return runner.capabilities()

    @app.get('/executions/{eid}/logs')
    async def logs(eid: str):
        result = await runner.status(eid)
        return PlainTextResponse('STDOUT\n'+result.get('stdout_tail','')+'\nSTDERR\n'+result.get('stderr_tail',''))

    @app.post('/prepare')
    async def prepare(job: WorkspaceJob):
        return await runner.prepare(job)

    @app.post('/start')
    async def start(body: ApprovedRef):
        return await runner.start(body.execution_id, body.plan_hash)

    @app.post('/status')
    async def status(body: ExecutionRef):
        return await runner.status(body.execution_id)

    @app.post('/cancel')
    async def cancel(body: ExecutionRef):
        return await runner.cancel(body.execution_id)

    return app


def create_app():
    with open(os.environ['ARTORIAS_RUNNER_CONFIG']) as handle:
        config = json.load(handle)
    from artorias_device.configured_runner import build_runner
    return create_runner_app(build_runner(config), os.environ[config['token_env']])
