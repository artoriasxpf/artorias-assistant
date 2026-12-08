"""Single-owner runtime with workspace execution delegated to registered runners."""
import asyncio
import os
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path

from .config import cloud_accounts, data_directory, gateway_runtime_token, registration_enabled, runtime_token, user_identities
from artorias_runtime.agent.service import DeepAgentRuntime
from artorias_runtime.scheduler.ownership import sqlite_scheduler_owner, OwnershipBusy
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.executor import TaskRuntime
from artorias_runtime.tools.execution_service import ExecutionService
from artorias_runtime.tools.registry import build_tools
from artorias_runtime.workspace.connectors.runner import configured_runners
from artorias_runtime.workspace.factory import WorkspaceFactory
from artorias_runtime.workspace.routing import WorkspaceService


def build_runtime(workspace_registry, *, leased=False, multi_user=False):
    data = data_directory()
    dsn = os.getenv('ARTORIAS_POSTGRES_DSN')
    if dsn:
        from artorias_runtime.storage.postgres.store import PostgresStore
        if not leased or not multi_user or os.getenv('ARTORIAS_SEARCH_MODE') == 'embedded':
            raise ValueError('PostgreSQL 运行时需要租约调度、多用户模式及独立 Search')
        store = PostgresStore(dsn, data/'app.sqlite')
    else:
        store = Store(data/'app.sqlite')
    store.bind_identity_mode(multi_user)
    from artorias_device_gateway.app import Mailbox
    from artorias_runtime.workspace.connectors.gateway import GatewayWorkspaceConnector, gateway_registry
    from artorias_runtime.workspace.connectors.runner import GatewayRunnerClient

    runners = configured_runners()
    registration = registration_enabled()
    dynamic_runners = {}
    mailbox = None
    if registration or os.getenv('ARTORIAS_GATEWAY_LOCATIONS'):
        mailbox = Mailbox(store.path, store=store)
    if registration or store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"):
        from artorias_runtime.model_provider.user_credentials import UserModelCredentials

        store.user_model_credentials = UserModelCredentials(store)
    if registration:
        from .devices import DeviceDirectory

        directory = DeviceDirectory(store)

    def dynamic_runner(kind, location):
        if not registration or kind != 'device_fs' or not directory.exists(location):
            return None
        if location not in dynamic_runners:
            base = os.getenv('ARTORIAS_GATEWAY_URL', 'http://127.0.0.1:18769').rstrip('/')
            runner = GatewayRunnerClient(f'{base}/routes/{location}', gateway_runtime_token())
            runner.mailbox, runner.location = mailbox, location
            dynamic_runners[location] = runner
        return dynamic_runners[location]

    def dynamic_connector(kind, location):
        runner = dynamic_runner(kind, location)
        return GatewayWorkspaceConnector(runner, store) if runner else None

    service = ExecutionService(data, store, runners=runners, resolve_runner=dynamic_runner)
    if workspace_registry is None and mailbox is not None:
        import json

        locations = set(json.loads(os.getenv('ARTORIAS_GATEWAY_LOCATIONS', '[]')))
        routes = [(kind, location, runner) for (kind, location), runner in runners.items()
                  if location in locations]
        if {location for _, location, _ in routes} != locations:
            raise ValueError('Gateway 位置缺少 Runner 路由')
        for _, location, runner in routes:
            runner.mailbox, runner.location = mailbox, location
        workspace_registry = gateway_registry(store, routes, resolve=dynamic_connector)
    if not runners and not registration:
        raise ValueError('远程 runtime 需要配置 ARTORIAS_RUNNER_ROUTES')
    from artorias_runtime.agent.checkpoints import SQLiteCheckpointProvider
    if dsn:
        from artorias_runtime.agent.checkpoints import PostgresCheckpointProvider
        checkpoint = PostgresCheckpointProvider(store)
    else:
        checkpoint = SQLiteCheckpointProvider(store.path) if leased else None
    engine = DeepAgentRuntime(data,store,checkpoint_provider=checkpoint,workspace_factory=WorkspaceFactory(store,workspace_registry),
                              tool_factory=partial(build_tools,execution_service=service))
    tasks = TaskRuntime(data,store,engine=engine)
    if multi_user and os.getenv('ARTORIAS_USER_WORKSPACES'):
        import json
        from artorias_runtime.workspace.provisioning import provision
        provision(store,json.loads(Path(os.environ['ARTORIAS_USER_WORKSPACES']).read_text()))
    scheduler = Scheduler(store,tasks,leased=leased)

    index = tasks.repo.search.index

    async def maintain():
        while True:
            try:
                with sqlite_scheduler_owner(store, role="maintenance"):
                    await service.recover(lambda ctx: WorkspaceService(
                        store,ctx['session'],ctx['run'],ctx['task'],registry=workspace_registry,
                        step_key=ctx.get('step')))
                    if getattr(index, 'remote', False):
                        from artorias_runtime.integrations.search.worker import SearchSyncWorker
                        await SearchSyncWorker(tasks.repo.search).run()
                    else:
                        await asyncio.Event().wait()
            except OwnershipBusy:
                await asyncio.sleep(1)

    @asynccontextmanager
    async def lifespan(app):
        with sqlite_scheduler_owner(store, shared=leased):
            async with asyncio.TaskGroup() as group:
                maintenance = group.create_task(maintain())
                scheduler_task = group.create_task(scheduler.loop())
                try:
                    yield
                finally:
                    maintenance.cancel()
                    scheduler_task.cancel()
            await asyncio.gather(*(runner.close() for runner in [*runners.values(), *dynamic_runners.values()]))
            if getattr(index,'remote',False):
                index.client.close()

    from artorias_runtime.application.service import AssistantService
    commands = AssistantService(store, scheduler, tasks.repo.search)
    return data, store, commands, lifespan, workspace_registry


def create_runtime_app(*, workspace_registry=None):
    from artorias_runtime.application.http import command_app
    from dotenv import load_dotenv
    load_dotenv()
    leased = os.environ.get("ARTORIAS_RUNTIME_LEASED", "0") == "1"
    identities = user_identities()
    registration = registration_enabled()
    _, store, commands, lifespan, registry = build_runtime(
        workspace_registry, leased=leased, multi_user=registration or identities is not None,
    )
    before_submit = None
    if registration:
        identities = cloud_accounts(store, identities)

        def before_submit(user_id, session):
            if identities.is_registered(user_id):
                store.user_model_credentials.model(session)

    if identities:
        from artorias_runtime.application.user_sessions import UserCommands
        commands = UserCommands(store, commands, registry=registry, before_submit=before_submit)
    return command_app(commands, runtime_token(), identities=identities, lifespan=lifespan)


def create_app(*, workspace_registry=None):
    import artorias_web
    from artorias_api.app import create_http_app
    from dotenv import load_dotenv
    load_dotenv()
    if registration_enabled() or user_identities():
        raise ValueError("用户身份模式需使用独立 API 和 Runtime 入口")
    data, store, commands, lifespan, workspace_registry = build_runtime(workspace_registry)
    return create_http_app(data,store,commands,workspace_registry=workspace_registry,
                           web_root=Path(artorias_web.__file__).parent,lifespan=lifespan)
