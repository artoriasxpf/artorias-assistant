"""Local composition root: the only package wiring server and device together."""
import asyncio
import logging
import os
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from dotenv import load_dotenv
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.scheduler.ownership import sqlite_scheduler_owner
from artorias_runtime.scheduler.service import Scheduler
from artorias_api.app import create_http_app
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_runtime.workspace.factory import WorkspaceFactory
from artorias_runtime.workspace.routing import WorkspaceService
from artorias_runtime.workspace.connectors import ConnectorRegistry
from artorias_device.storage.journal import SQLiteWorkspaceJournal
from artorias_device.workspace.connector import DeviceWorkspaceConnector
from .managed_workspace import ManagedCloudConnector


def local_workspace_journal(store):
    if journal := getattr(store, 'workspace_journal', None):
        return journal
    if store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_operations'"):
        raise ValueError('Move the local workspace journal with scripts/migrate_cur_context.py --workspace before startup.')
    journal = SQLiteWorkspaceJournal(Path(store.path).with_name('workspace.sqlite'))

    def evidence(session, run, task, step):
        rows = store.query('SELECT count(*) AS count FROM task_steps WHERE run=? AND task=?', (run, task))
        return journal.evidence(session, run, task, step, include_unscoped=rows[0]['count'] == 1)

    store.workspace_journal = journal
    store.workspace_evidence = evidence
    store.legacy_workspace_binding = journal.binding
    return journal


def build_registry(store):
    catalog = WorkspaceCatalog(store)
    journal = local_workspace_journal(store)
    registry = ConnectorRegistry(changes=journal)
    local = DeviceWorkspaceConnector(journal,runner_data=catalog.data/'workspace-runner')
    registry.register('device_fs', catalog.device_id, local)
    registry.register('cloud_storage', 'cloud-default', ManagedCloudConnector(local))
    return registry


def create_workspace(store, session, run=None, task=None, *, registry=None, step_key=None):
    return WorkspaceService(store, session, run, task, step_key=step_key, registry=registry or build_registry(store))


def create_cur_browser(data, store):
    from artorias_device.browser.driver import BrowserDriver
    from artorias_local_app.browser_service import BrowserService

    origins = [item.strip() for item in os.getenv('ARTORIAS_BROWSER_ORIGINS', '').split(',') if item.strip()]
    driver = BrowserDriver(
        Path(data)/'browser', origins,
        mode=os.getenv('ARTORIAS_BROWSER_SECURITY_MODE', 'balanced').strip().lower(),
        headless=os.getenv('ARTORIAS_BROWSER_HEADLESS', '1') != '0',
        executable_path=os.getenv('ARTORIAS_BROWSER_EXECUTABLE') or None,
    )
    return BrowserService(store, driver, database=Path(data)/'cur.sqlite')


def create_engine(data, store, *, desktop_cur=None, cur_browser=None, **kwargs):
    from artorias_runtime.agent.service import DeepAgentRuntime
    kwargs.setdefault('workspace_factory', WorkspaceFactory(store, build_registry(store)))
    if 'tool_factory' not in kwargs and 'execution_service' not in kwargs:
        from artorias_runtime.tools.execution_service import ExecutionService
        from artorias_runtime.workspace.connectors.runner import configured_runners
        service = ExecutionService(data, store, runners=configured_runners())
        from artorias_device.tools.workspace_runner import DeviceRunner
        catalog = WorkspaceCatalog(store)
        def resolve_workspace(job):
            record = catalog.get(job.workspace_id)
            if (record['kind'],record['location_id']) != (job.kind,job.location_id):
                raise ValueError('工作空间绑定位置发生变化')
            if job.kind == 'cloud_storage':
                base = Path(record['location_root']).resolve()
                root = base / record['root']
                if root.resolve() != root or not root.is_relative_to(base):
                    raise ValueError('非法云工作目录')
                root.mkdir(parents=True, exist_ok=True)
                return root
            root = Path(record['root'])
            if root == Path(data).resolve()/'workspaces'/'default':
                root.mkdir(parents=True,exist_ok=True)
            return root
        runner = DeviceRunner(Path(data)/'workspace-runner', resolve_workspace,
                                 external_access=lambda root, access: catalog._safe_root(str(root)))
        service.runners.setdefault(('device_fs',catalog.device_id),runner)
        service.runners.setdefault(('cloud_storage','cloud-default'),runner)
        kwargs['execution_service'] = service
    if os.getenv('ARTORIAS_CUR_ENABLED') == '1' and 'computer_use' not in kwargs:
        from artorias_device.cur.model import ModelConfig, OpenAICompatibleCurModel
        from artorias_device.cur.queue import DeviceQueue
        from artorias_device.cur.surfaces import SurfaceBinding, SurfaceWorker, Surfaces
        from artorias_local_app.cur_service import LocalComputerUse
        from artorias_device.cur.browser import BrowserCurDriver
        from artorias_local_app.cur_browser import BrowserCurAuthorization
        config = ModelConfig.from_env()
        browser = cur_browser if cur_browser is not None else create_cur_browser(data, store)
        factory = kwargs['workspace_factory']
        queue = DeviceQueue(Path(data)/'cur.sqlite')
        adapter = BrowserCurDriver(browser,factory,config.media_enabled,
                                   file_approval=queue.consume_file_approval,
                                   visual_only=os.getenv('ARTORIAS_CUR_VISUAL_ONLY') == '1')
        auth = BrowserCurAuthorization(browser,factory,config,adapter.capabilities)
        surfaces=Surfaces(SurfaceBinding(adapter,auth,auth.live),desktop_cur)
        service = LocalComputerUse(store,queue,WorkspaceCatalog(store).device_id,surfaces.authorize,surfaces.live)
        service.desktop_available = desktop_cur is not None
        adapter.live = service.live
        service.worker = SurfaceWorker(queue,OpenAICompatibleCurModel(config),surfaces,service.live)
        kwargs['computer_use'] = service
    return DeepAgentRuntime(Path(data), store, **kwargs)


def create_app(data=None, runtime_factory=None):
    load_dotenv()
    data = Path(data or os.getenv('ARTORIAS_DATA', 'data')).resolve()
    data.mkdir(parents=True, exist_ok=True)
    store = Store(data/'app.sqlite')
    if (data/'cur.sqlite').is_file():
        from .browser_service import bind_browser_state
        bind_browser_state(store, data/'cur.sqlite')
    store.bind_identity_mode(False)
    registry = build_registry(store)
    execution_service = None
    browser_service = None
    cur_service = None
    search_sync = None
    search_client = None
    if runtime_factory is None:
        from artorias_runtime.tasks.executor import TaskRuntime
        if os.getenv('ARTORIAS_CUR_ENABLED') == '1':
            browser_service = create_cur_browser(data, store)
        engine = create_engine(data, store, cur_browser=browser_service)
        execution_service = engine.execution_service
        cur_service = engine.computer_use
        runtime_factory = lambda data, store: TaskRuntime(data, store, engine=engine)
    runtime = runtime_factory(data, store)
    if hasattr(runtime, 'repo') and getattr(runtime.repo.search.index, 'remote', False):
        from artorias_runtime.integrations.search.worker import SearchSyncWorker
        search_sync = SearchSyncWorker(runtime.repo.search)
        search_client = runtime.repo.search.index.client
    from artorias_runtime.integrations.memory.worker import wire_memory
    memory = wire_memory(store, runtime) if hasattr(runtime, 'task_planner') else None
    scheduler = Scheduler(store, runtime)
    from .automations import LocalAutomationService, router as automation_router
    automations = LocalAutomationService(store)
    from artorias_device.folder_picker import pick_folder
    from .cloud_account import cloud_account_router
    from .cloud_device import CloudDevice

    folder_picker = pick_folder if sys.platform == 'darwin' else None
    cloud_device = CloudDevice(data)

    @asynccontextmanager
    async def lifespan(app):
        with sqlite_scheduler_owner(store):
            if execution_service is not None:
                await execution_service.recover(lambda ctx:create_workspace(store,ctx['session'],ctx['run'],ctx['task'],registry=registry,step_key=ctx.get('step')))
            worker = asyncio.create_task(scheduler.loop())
            automation_worker = asyncio.create_task(automations.loop())
            process_worker = asyncio.create_task(execution_service.supervise()) if execution_service else None
            browser_worker = asyncio.create_task(browser_service.supervise()) if browser_service else None
            cur_bridge = asyncio.create_task(cur_service.loop()) if cur_service else None
            cur_worker = asyncio.create_task(cur_service.worker.loop()) if cur_service else None
            sync_worker = asyncio.create_task(search_sync.run()) if search_sync else None
            memory_relay = asyncio.create_task(memory.relay()) if memory else None
            named = {'scheduler': worker, 'automations': automation_worker,
                     'processes': process_worker, 'browser': browser_worker,
                     'search': sync_worker, 'memory': memory_relay, 'cur_bridge': cur_bridge, 'cur_device': cur_worker}
            app.state.resident_workers = {name: task for name, task in named.items() if task is not None}
            try:
                cloud_device.restore()
                yield
            finally:
                await cloud_device.close()
                workers = [task for task in (worker, automation_worker, memory_relay, sync_worker, process_worker, browser_worker, cur_bridge, cur_worker) if task]
                for task in workers:
                    task.cancel()
                results = await asyncio.gather(*workers, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        logging.getLogger(__name__).error('Local worker exited: %s', type(result).__name__)
                if cur_service and hasattr(cur_service.worker.model, "aclose"):
                    await cur_service.worker.model.aclose()
                if browser_service:
                    await browser_service.close()
                if memory:
                    memory.client.close()
                if search_client:
                    search_client.close()
    import artorias_web
    from artorias_runtime.application.service import AssistantService
    commands = AssistantService(store, scheduler, getattr(getattr(runtime, 'repo', None), 'search', None),
                                event_intake=automations.intake)
    app = create_http_app(data, store, commands, workspace_registry=registry,
        web_root=Path(artorias_web.__file__).parent, lifespan=lifespan,
        runner_for=execution_service.runner if execution_service else None,
        folder_picker=folder_picker)
    app.include_router(cloud_account_router(cloud_device))
    app.include_router(automation_router(automations))
    from artorias_runtime.automations.http import router as common_automation_router
    app.include_router(common_automation_router(automations,prefix='/api'))
    from fastapi.responses import FileResponse, JSONResponse
    @app.get('/api/local/health')
    def health():
        workers = getattr(app.state,'resident_workers',{})
        failed = [name for name,task in workers.items() if task.done()]
        healthy = bool(workers) and not failed
        return JSONResponse({'healthy':healthy,'failed':failed,'workers':list(workers)},
                            status_code=200 if healthy else 503)

    @app.get('/automations')
    def automation_page():
        return FileResponse(Path(artorias_web.__file__).parent/'automations.html')

    from artorias_runtime.integrations.memory.summary_source import mount_source
    if memory:
        mount_source(app, store, runtime)
    return app
