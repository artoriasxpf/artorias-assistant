"""Local composition root: the only package wiring server and device together."""
import asyncio
import contextlib
import os
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from functools import partial
from dotenv import load_dotenv
from artorias_server.storage.sqlite import Store
from artorias_server.scheduler.service import Scheduler
from artorias_server.api.app import create_http_app
from artorias_server.workspace.catalog import WorkspaceCatalog
from artorias_server.workspace.factory import WorkspaceFactory
from artorias_server.workspace.routing import WorkspaceService
from artorias_server.workspace.connectors import ConnectorRegistry
from artorias_device.storage.journal import SQLiteWorkspaceJournal
from artorias_device.workspace.connector import LocalFilesystemConnector
from .managed_workspace import ManagedCloudConnector


def build_registry(store):
    catalog = WorkspaceCatalog(store)
    journal = SQLiteWorkspaceJournal(store.path)
    registry = ConnectorRegistry(changes=journal)
    local = LocalFilesystemConnector(journal,runner_data=catalog.data/'workspace-runner')
    registry.register('device_fs', catalog.device_id, local)
    registry.register('cloud_storage', 'cloud-default', ManagedCloudConnector(local))
    return registry


def create_workspace(store, session, run=None, task=None, *, registry=None):
    return WorkspaceService(store, session, run, task, registry=registry or build_registry(store))


def create_engine(data, store, *, cloud_python_backend=None, **kwargs):
    from artorias_server.runtime.service import DeepAgentRuntime
    from artorias_server.tools.registry import build_tools
    kwargs.setdefault('workspace_factory', WorkspaceFactory(store, build_registry(store)))
    if 'tool_factory' not in kwargs:
        from artorias_device.tools.python_backend import DockerPythonBackend
        from artorias_server.tools.execution_service import ExecutionService
        from artorias_device.tools.macos_python import MacOSVenvPythonBackend

        selection = os.getenv('ARTORIAS_PYTHON_BACKEND', 'auto')
        if selection not in ('auto', 'macos-venv', 'docker'):
            raise ValueError('ARTORIAS_PYTHON_BACKEND 必须为 auto、macos-venv 或 docker')
        docker = DockerPythonBackend()
        native = selection == 'macos-venv' or (selection == 'auto' and sys.platform == 'darwin')
        backend = MacOSVenvPythonBackend(Path(data) / 'python-envs') if native else docker
        if cloud_python_backend is None:
            # The desktop development cloud connector stores its volume on this host.
            cloud_python_backend = (MacOSVenvPythonBackend(Path(data)/'python-envs',location='cloud')
                                    if native else DockerPythonBackend(location='cloud'))
        service = ExecutionService(data, store, backend, cloud_backend=cloud_python_backend,
                                   docker_backend=docker)
        from artorias_device.tools.workspace_runner import WorkspaceRunner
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
        runner = WorkspaceRunner(Path(data)/'workspace-runner', resolve_workspace,
                                 external_access=lambda root, access: catalog._safe_root(str(root)))
        service.runners.setdefault(('device_fs',catalog.device_id),runner)
        service.runners.setdefault(('cloud_storage','cloud-default'),runner)
        kwargs['tool_factory']=partial(build_tools,execution_service=service)
    engine=DeepAgentRuntime(Path(data), store, **kwargs)
    engine.execution_service=locals().get('service')
    return engine


def create_app(data=None, runtime_factory=None):
    load_dotenv()
    data = Path(data or os.getenv('ARTORIAS_DATA', 'data')).resolve()
    data.mkdir(parents=True, exist_ok=True)
    store = Store(data/'app.sqlite')
    registry = build_registry(store)
    execution_service = None
    search_sync = None
    search_client = None
    if runtime_factory is None:
        from artorias_server.tasks.executor import TaskRuntime
        engine = create_engine(data, store)
        execution_service = engine.execution_service
        runtime_factory = lambda data, store: TaskRuntime(data, store, engine=engine)
    runtime = runtime_factory(data, store)
    if hasattr(runtime, 'repo') and getattr(runtime.repo.search.index, 'remote', False):
        from artorias_server.integrations.search.worker import SearchSyncWorker
        search_sync = SearchSyncWorker(runtime.repo.search)
        search_client = runtime.repo.search.index.client
    scheduler = Scheduler(store, runtime)
    @asynccontextmanager
    async def lifespan(app):
        if execution_service is not None:
            await execution_service.recover(lambda ctx:create_workspace(store,ctx['session'],ctx['run'],ctx['task'],registry=registry))
        worker = asyncio.create_task(scheduler.loop())
        sync_worker = asyncio.create_task(search_sync.run()) if search_sync else None
        try:
            yield
        finally:
            workers = [worker] + ([sync_worker] if sync_worker else [])
            for task in workers:
                task.cancel()
            for task in workers:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if search_client:
                search_client.close()
            from artorias_device.workspace.lsp import manager as lsp_manager
            await lsp_manager.close_all()
    import artorias_web
    from artorias_device.folder_picker import pick_folder
    return create_http_app(data, store, scheduler, workspace_registry=registry,
        web_root=Path(artorias_web.__file__).parent, lifespan=lifespan,
        folder_picker=pick_folder if sys.platform == 'darwin' else None)
