import asyncio, contextlib, hashlib, os, secrets
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, Query, Request, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse, PlainTextResponse, Response
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from artorias_shared.reviews import Decision
from artorias_shared.runtime_commands import RuntimeCommands
from artorias_runtime.workspace.routing import WorkspaceService
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_shared.workspace import ConnectorUnavailable

def artifact_response(item):
    from urllib.parse import quote
    name = quote(Path(item['path']).name, safe='')
    content = item['content']
    media = 'image/png' if content.startswith(b'\x89PNG\r\n\x1a\n') else 'application/octet-stream'
    return Response(content, media_type=media, headers={
        'Cache-Control':'private, no-store', 'X-Content-Type-Options':'nosniff',
        'Content-Disposition':"attachment; filename*=UTF-8''"+name, 'ETag':'"'+item['sha256']+'"'})


class Input(BaseModel):
    text:str=Field(min_length=1,max_length=30000)
    request_key:str=Field(min_length=1,max_length=100)

class WorkResume(BaseModel):
    request_key: str = Field(min_length=1, max_length=100)
    generation: int = Field(ge=1)
    additional_calls: int = Field(default=0, ge=0, le=1000)


def web_revision(web_root):
    """Deterministic signature over the served frontend files, for live reload."""
    root = Path(web_root)
    entries = []
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
        for name in files:
            if name.startswith('.'):
                continue
            path = Path(directory) / name
            try:
                entries.append((path.relative_to(root).as_posix(), path.stat().st_mtime_ns))
            except OSError:
                continue
    return hashlib.sha1(repr(sorted(entries)).encode('utf-8')).hexdigest()

def create_http_app(data,store,commands: RuntimeCommands, *, workspace_registry=None, web_root=None, lifespan=None, folder_picker=None):
    from artorias_runtime.workspace.connectors import ConnectorRegistry
    registry = workspace_registry if workspace_registry is not None else ConnectorRegistry()
    token=secrets.token_urlsafe(32)
    catalog=WorkspaceCatalog(store)
    app=FastAPI(title='Artorias Assistant',lifespan=lifespan)
    from artorias_api.catalog_api import catalog_management_router, catalog_router
    app.include_router(catalog_router(store))
    from artorias_runtime.application.session_memory import memory_router
    app.include_router(memory_router(store), prefix='/api')
    app.include_router(catalog_management_router(store))
    if web_root is not None:
        app.mount('/static', StaticFiles(directory=web_root), name='static')
        @app.get('/dev/web-revision')
        def web_revision_endpoint():
            return JSONResponse({'revision': web_revision(web_root)}, headers={'Cache-Control': 'no-store'})
    app.add_middleware(TrustedHostMiddleware,allowed_hosts=['localhost','127.0.0.1','testserver'])
    @app.middleware('http')
    async def protect(request,call_next):
        if request.url.path.startswith('/api/'):
            if request.headers.get('x-artorias-token')!=token:return JSONResponse({'detail':'Unauthorized'},401)
            origin=request.headers.get('origin')
            if origin and origin!=str(request.base_url).rstrip('/'):return JSONResponse({'detail':'Origin rejected'},403)
        try:return await call_next(request)
        except PermissionError as e:return JSONResponse({'detail':str(e)},403)
        except ConnectorUnavailable as e:return JSONResponse({'detail':str(e)},503)
        except FileNotFoundError:return JSONResponse({'detail':'File not found'},404)
        except KeyError:return JSONResponse({'detail':'Not found'},404)
        except ValueError as e:return JSONResponse({'detail':str(e)},409)
    if web_root is not None:
        @app.get('/')
        def index():return FileResponse(Path(web_root)/'index.html')
    @app.get('/bootstrap')
    def bootstrap():
        return JSONResponse({'token':token,'native_folder_picker':folder_picker is not None},
                            headers={'Cache-Control':'no-store'})
    @app.get('/api/sessions')
    def sessions():
        return store.query("""
            SELECT s.*, (SELECT substr(m.content, 1, 80) FROM messages m
                          WHERE m.session=s.id AND m.role='user' ORDER BY m.rowid LIMIT 1) AS title
            FROM sessions s ORDER BY s.rowid DESC
        """)
    @app.post('/api/sessions')
    def new_session():
        result=commands.create_session();catalog.current(result['id']);return result
    @app.post('/api/sessions/{sid}/messages')
    def submit(sid:str,body:Input):
        return commands.submit_message(sid,body.text,body.request_key)
    @app.get('/api/sessions/{sid}/execution-steps/paused')
    def paused_execution_steps(sid: str):
        store.require(sid)
        return store.query("""SELECT s.id,s.origin_run,s.step_key,l.generation,l.call_limit
            FROM execution_steps s JOIN execution_limits l ON l.step_id=s.id
            JOIN runs r ON r.id=s.origin_run WHERE r.session=? AND r.status IN ('work_waiting','work_active','waiting','timer_waiting')
            AND l.paused=1""",(sid,))

    @app.post('/api/sessions/{sid}/execution-steps/{step_id}/pause')
    def pause_execution(sid: str, step_id: str):
        from artorias_runtime.application.service import pause_local_step
        return pause_local_step(store, sid, step_id)

    @app.get('/api/sessions/{sid}/artifacts/{ref}')
    def workspace_artifact(sid: str, ref: str):
        from artorias_runtime.workspace.artifacts import read
        store.require(sid)
        return artifact_response(read(store,registry,sid,ref))

    @app.get('/api/sessions/{sid}/browser-screenshots/{ref}')
    def browser_screenshot(sid: str, ref: str):
        store.require(sid)
        if not getattr(store, 'local_timers', False):
            raise KeyError(ref)
        if store.query("SELECT 1 FROM sqlite_master WHERE name='browser_captures'") and store.query(
                'SELECT 1 FROM browser_captures WHERE session_id=? AND id=?',(sid,ref)):
            return workspace_artifact(sid,ref)
        exists = store.query("SELECT 1 FROM sqlite_master WHERE name='browser_screenshots'")
        rows = store.query('SELECT png FROM browser_screenshots WHERE session_id=? AND id=?',(sid,ref)) if exists else []
        if not rows:
            raise KeyError(ref)
        return Response(rows[0]['png'], media_type='image/png', headers={'Cache-Control':'no-store'})

    @app.get('/api/sessions/{sid}/actions')
    def actions(sid: str, limit: int = Query(default=100, ge=1, le=500)):
        store.require(sid)
        if not getattr(store, 'local_timers', False):
            raise ValueError('本地动作日志不可用')
        return store.query("""SELECT a.* FROM action_journal a JOIN runs r ON r.id=a.run_id
            WHERE r.session=? ORDER BY a.updated_ms DESC LIMIT ?""", (sid,limit))

    @app.post('/api/sessions/{sid}/execution-steps/{step_id}/resume')
    def resume_execution(sid: str, step_id: str, body: WorkResume):
        return commands.resume_execution(sid, step_id, body.generation, body.additional_calls, body.request_key)

    @app.get('/api/sessions/{sid}/timeline')
    def timeline(sid: str, before: int | None = Query(default=None, ge=1),
                 limit: int = Query(default=1, ge=1, le=10)):
        from artorias_runtime.storage.timeline import page
        return page(store, sid, before, limit)

    @app.get('/api/sessions/{sid}/timeline/{rid}/events')
    def turn_events(sid: str, rid: str, through: int = Query(ge=0),
                    after: int = Query(default=0, ge=0), limit: int = Query(default=200, ge=1, le=500)):
        from artorias_runtime.storage.timeline import process_page
        return process_page(store, sid, rid, after, through, limit)

    @app.get('/api/sessions/{sid}/events')
    async def events(sid:str,request:Request,after:int=0):
        store.require(sid)
        from artorias_api.sse.events import stream_events
        return StreamingResponse(stream_events(store,sid,request,after),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})
    @app.post('/api/runs/{rid}/cancel')
    def cancel(rid:str):return commands.cancel_run(rid)
    @app.post('/api/runs/{rid}/decision')
    def decision(rid:str,body:dict):
        value=body.get('decisions', body.get('decision'))
        return commands.decide(rid,value,body.get('request_seq'))
    @app.get('/api/sessions/{sid}/reviews')
    def reviews(sid:str):
        store.require(sid)
        with store.tx() as c:
            rows=c.execute("""SELECT r.id,r.run,r.question,a.criterion_version,a.evidence_version,a.evidence_ref,
                substr(s.result,1,2000) AS preview FROM task_review_requests r
                JOIN task_criterion_assessments a ON a.id=r.assessment_id
                JOIN task_steps s ON s.run=r.run AND s.key=r.step_key
                WHERE r.session=? AND r.state='pending' ORDER BY r.rowid""",(sid,))
            return {'items':[dict(row) for row in rows],
                    'cursor':c.execute('SELECT coalesce(max(seq),0) FROM events WHERE session=?',(sid,)).fetchone()[0]}

    @app.get('/api/sessions/{sid}/reviews/{rid}/evidence')
    def review_evidence(sid:str,rid:str):
        from artorias_runtime.application.review_evidence import review_delivery
        row, evidence = review_delivery(store, sid, rid)
        aid=row['evidence_ref']
        if aid=='response':
            from fastapi.responses import PlainTextResponse
            return PlainTextResponse(row['result'],headers={'X-Content-Type-Options':'nosniff'})
        if evidence.get('change_id') and evidence.get('workspace_id'):
            from artorias_runtime.workspace.artifacts import read
            return artifact_response(read(store,registry,sid,evidence['change_id'],
                                          expected=row['evidence_version'],workspace_id=evidence['workspace_id']))
        if evidence.get('execution_id'):
            return artifact(sid,evidence['execution_id'],aid)
        changes=store.query("""SELECT r.blob_root FROM resource_changes r JOIN changes c ON c.id=r.change_id
            WHERE c.session=? AND c.id=? AND c.after_hash=?""",(sid,aid,row['evidence_version']))
        if not changes:
            raise KeyError(aid)
        return FileResponse(Path(changes[0]['blob_root'])/row['evidence_version'],
                            filename=Path(evidence['path']).name,headers={'X-Content-Type-Options':'nosniff'})

    @app.post('/api/sessions/{sid}/reviews/{rid}/decision')
    def review_decision(sid:str,rid:str,body:Decision):
        return commands.review(sid, rid, body)

    @app.get('/api/sessions/{sid}/workspace')
    def workspace(sid:str):
        store.require(sid)
        return WorkspaceService(store,sid,registry=registry).describe()
    @app.get('/api/sessions/{sid}/files')
    def files(sid:str):
        store.require(sid);ws=WorkspaceService(store,sid,registry=registry)
        result=[]
        for p in ws.files():
            try:version=ws.head(p)
            except ValueError:version=None
            result.append({'path':p,'version':version})
        return result
    @app.get('/api/sessions/{sid}/file')
    def file(sid:str,path:str):
        store.require(sid);return {'content':WorkspaceService(store,sid,registry=registry).read(path)}
    @app.get('/api/sessions/{sid}/changes')
    def changes(sid:str):store.require(sid);return registry.list_changes(sid)
    @app.post('/api/sessions/{sid}/changes/{cid}/revert')
    def revert(sid:str,cid:str):
        store.require(sid);return {'id':WorkspaceService(store,sid,registry=registry).revert(cid)}
    @app.post('/api/sessions/{sid}/executions/{eid}/acknowledge-unknown')
    def acknowledge_unknown(sid: str, eid: str, body: dict):
        store.require(sid)
        if not getattr(store, 'local_timers', False) or body.get('confirmed_process_stopped') is not True:
            raise ValueError('请先确认原进程已停止且核对实际产物')
        from artorias_runtime.application.service import acknowledge_unknown_execution
        return acknowledge_unknown_execution(store, sid, eid)

    @app.get('/api/sessions/{sid}/executions/{eid}')
    async def execution(sid:str,eid:str):
        from artorias_runtime.storage.executions import ExecutionRepository
        store.require(sid)
        row=ExecutionRepository(store).get(eid)
        if not row or row['session_id']!=sid:raise KeyError(eid)
        if row['status']=='running' and 'runner' in row['plan']:
            from artorias_runtime.workspace.connectors.runner import configured_runners
            import httpx
            plan = row['plan']
            client = configured_runners().get((plan['kind'],plan['location_id']))
            if client:
                try:
                    result = await client.status(eid)
                except (httpx.HTTPError,KeyError,PermissionError,ValueError):
                    return {'id':eid,'status':'unknown','result':{'error':'暂时无法联系执行器'}}
                finally:
                    await client.close()
                if result['execution_status'] not in ('running','prepared','unknown'):
                    ExecutionRepository(store).save(eid,'completed',result)
                    return {'id':eid,'status':'completed','result':result}
                return {'id':eid,'status':result['execution_status'],'result':result}
        return {'id':eid,'status':row['status'],'result':row['result']}

    def runner_file(row, resource):
        from artorias_runtime.workspace.connectors.runner import configured_runners
        plan = row['plan']
        runner = configured_runners().get((plan['kind'],plan['location_id']))
        if not runner:
            raise ConnectorUnavailable('执行器未连接')
        return runner.fetch(row['id'],resource)

    @app.get('/api/sessions/{sid}/executions/{eid}/logs')
    def execution_logs(sid:str,eid:str):
        from artorias_runtime.storage.executions import ExecutionRepository
        store.require(sid)
        row=ExecutionRepository(store).get(eid)
        if not row or row['session_id']!=sid:raise KeyError(eid)
        if 'runner' in row['plan']:
            result = row['result'] or {}
            return PlainTextResponse('STDOUT\n'+result.get('stdout_tail','')+'\nSTDERR\n'+result.get('stderr_tail',''))
        path=Path(data)/'executions'/row['id']/'logs.txt'
        if not path.is_file():raise FileNotFoundError(eid)
        return FileResponse(path,filename='python-logs.txt',media_type='text/plain',headers={'X-Content-Type-Options':'nosniff'})

    @app.get('/api/sessions/{sid}/executions/{eid}/artifacts/{aid}')
    def artifact(sid:str,eid:str,aid:str):
        from artorias_runtime.storage.executions import ExecutionRepository
        store.require(sid)
        row=ExecutionRepository(store).get(eid)
        if not row or row['session_id']!=sid:raise KeyError(eid)
        items=(row['result'] or {}).get('artifacts',[])
        item=next((x for x in items if x['id']==aid and x['action']=='write'),None)
        if item is None:raise KeyError(aid)
        if any(p['artifact_id']==aid for p in row['result'].get('published', [])):
            from artorias_runtime.workspace.artifacts import read
            return artifact_response(read(store,registry,sid,aid,expected=item['sha256']))
        if 'runner' in row['plan']:
            content = runner_file(row, 'artifacts/'+item['id'])
            if hashlib.sha256(content).hexdigest() != item['sha256']:
                raise ValueError('远程产物校验失败')
            return Response(content,media_type='application/octet-stream',
                            headers={'X-Content-Type-Options':'nosniff','Content-Disposition':'attachment'})
        path=Path(data)/'executions'/row['id']/'artifacts'/item['id']
        return FileResponse(path,filename=Path(item['path']).name,media_type='application/octet-stream',headers={'X-Content-Type-Options':'nosniff'})

    @app.get('/api/workspaces')
    def list_workspaces():
        return store.query('SELECT w.*,l.kind FROM workspaces w JOIN workspace_locations l ON l.id=w.location_id')
    if folder_picker is not None:
        @app.post('/api/workspaces/pick-folder')
        def pick_workspace_folder():
            return {'root': folder_picker()}
    @app.post('/api/workspaces')
    def register_workspace(body:dict):
        # This authenticated local UI action is the owner's persistent grant.
        return catalog.register(body['name'],body['root'],body.get('kind','device_fs'),
                                persistent=body.get('persistent', True) is True)
    @app.post('/api/sessions/{sid}/workspace')
    def select_workspace(sid:str,body:dict):
        return catalog.select(sid,body['workspace_id'],body.get('access'))
    from artorias_runtime.permissions import Permissions
    permissions = Permissions(store)

    @app.post('/api/sessions/{sid}/permissions/workspace')
    def allow_session_workspace(sid: str, body: dict):
        from artorias_shared.ids import uid

        store.require(sid)
        workspace = catalog.get(body['workspace_id'])
        access = body['access']
        if access not in ('read', 'write'):
            raise ValueError('access 必须为 read 或 write')
        with store.tx() as db:
            existing = db.execute(
                """SELECT id FROM permission_grants WHERE session_id=? AND workspace_id=?
                   AND resource_kind='directory' AND root=? AND action=? AND revoked_at IS NULL""",
                (sid, workspace['id'], workspace['root'], access),
            ).fetchone()
            if existing:
                return {'id': existing['id']}
            grant_id = uid()
            db.execute(
                """INSERT INTO permission_grants
                   (id,session_id,workspace_id,location_id,action,resource_kind,root)
                   VALUES (?,?,?,?,?,'directory',?)""",
                (grant_id, sid, workspace['id'], workspace['location_id'], access, workspace['root']),
            )
        return {'id': grant_id}

    @app.get('/api/sessions/{sid}/permissions')
    def session_permissions(sid: str):
        store.require(sid)
        return permissions.active_grants(sid)

    @app.post('/api/sessions/{sid}/permissions/{gid}/revoke')
    def revoke_session_permission(sid: str, gid: str):
        store.require(sid)
        return permissions.revoke(sid, gid)

    @app.get('/api/workspace-grants')
    def grants():return store.query('SELECT * FROM workspace_grants')
    @app.post('/api/workspace-grants/{gid}/revoke')
    def revoke(gid:str):
        with store.tx() as c:c.execute('DELETE FROM workspace_grants WHERE id=?',(gid,))
        return {'revoked':True}
    if hasattr(commands,'automations'):
        from artorias_runtime.automations.http import router
        app.include_router(router(commands.automations,prefix='/api'))
        if web_root is not None:
            @app.get('/automations')
            def automation_page():
                return FileResponse(Path(web_root)/'automations.html')
    return app
