"""Single-owner runtime with workspace execution delegated to registered runners."""
import asyncio
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from .config import cloud_accounts, data_directory, gateway_runtime_token, open_cloud_store, registration_enabled, runtime_token, user_identities
from artorias_runtime.agent.service import DeepAgentRuntime
from artorias_runtime.scheduler.ownership import sqlite_scheduler_owner, OwnershipBusy
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.tasks.executor import TaskRuntime
from artorias_runtime.tools.execution_service import ExecutionService
from artorias_runtime.workspace.connectors.runner import configured_runners
from artorias_runtime.workspace.factory import WorkspaceFactory
from artorias_runtime.workspace.routing import WorkspaceService


def build_runtime(workspace_registry, *, leased=False, multi_user=False):
    data = data_directory()
    dsn = os.getenv('ARTORIAS_POSTGRES_DSN')
    if dsn and (not leased or not multi_user or os.getenv('ARTORIAS_MEMORY_MODE') == 'embedded'):
        raise ValueError('PostgreSQL 运行时需要租约调度、多用户模式及独立 Memory 服务')
    store = open_cloud_store(data/'app.sqlite')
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
    if registration:
        from artorias_runtime.model_provider.user_credentials import UserModelCredentials
        from .devices import DeviceDirectory

        store.user_model_credentials = UserModelCredentials(store)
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
    computer_use = None
    if mailbox is not None:
        from .cur import GatewayComputerUse
        computer_use = GatewayComputerUse(store, service.runner)
    engine = DeepAgentRuntime(data,store,checkpoint_provider=checkpoint,workspace_factory=WorkspaceFactory(store,workspace_registry),
                              execution_service=service, runtime_location='cloud', computer_use=computer_use)
    tasks = TaskRuntime(data,store,engine=engine)
    from artorias_runtime.integrations.memory.worker import wire_memory
    memory = wire_memory(store, tasks)
    scheduler = Scheduler(store,tasks,leased=leased)

    from artorias_runtime.automations.service import Automations
    from artorias_runtime.automations.sources import WorkspaceFileSource
    from artorias_runtime.event_intake.capabilities import deployment_profile
    from artorias_runtime.event_intake.service import EventIntake
    intake = EventIntake(store, deployment_profile("cloud", files=workspace_registry is not None),multi_user=multi_user)
    automations = Automations(store,multi_user=multi_user,intake=intake,
                              file_source=WorkspaceFileSource(workspace_registry) if workspace_registry is not None else None)
    index = tasks.repo.search.index

    async def maintain():
        while True:
            try:
                with sqlite_scheduler_owner(store, role="maintenance"):
                    await service.recover(lambda ctx: WorkspaceService(
                        store,ctx['session'],ctx['run'],ctx['task'],registry=workspace_registry,
                        step_key=ctx.get('step')))
                    async with asyncio.TaskGroup() as group:
                        group.create_task(automations.loop())
                        if computer_use:
                            group.create_task(computer_use.maintain())
                        if memory:
                            group.create_task(memory.relay())
                        if getattr(index, 'remote', False):
                            from artorias_runtime.integrations.search.worker import SearchSyncWorker
                            group.create_task(SearchSyncWorker(tasks.repo.search).run())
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
            if memory:
                memory.client.close()
            if getattr(index,'remote',False):
                index.client.close()

    from artorias_runtime.application.service import AssistantService
    from artorias_runtime.application.workspace import WorkspaceQueries
    commands = AssistantService(store, scheduler, tasks.repo.search, event_intake=automations.intake,
                                workspace_queries=WorkspaceQueries(store, workspace_registry) if workspace_registry else None)
    commands.automations = automations
    return data, store, commands, lifespan, workspace_registry, tasks


def create_runtime_app(*, workspace_registry=None):
    from artorias_runtime.application.http import command_app
    from dotenv import load_dotenv
    load_dotenv()
    leased = os.environ.get("ARTORIAS_RUNTIME_LEASED", "0") == "1"
    registration = registration_enabled()
    identities = None if registration else user_identities()
    _, store, commands, lifespan, registry, tasks = build_runtime(
        workspace_registry, leased=leased, multi_user=registration or identities is not None,
    )
    before_submit = None
    if registration:
        identities = cloud_accounts(store)

        def before_submit(_user_id, session):
            store.user_model_credentials.model(session)

    automations = commands.automations
    if identities:
        from artorias_runtime.application.user_sessions import UserCommands
        commands = UserCommands(store, commands, registry=registry, before_submit=before_submit)
    app = command_app(commands, runtime_token(), identities=identities, lifespan=lifespan, automations=automations)
    from artorias_runtime.integrations.memory.summary_source import mount_source
    mount_source(app, store, tasks)
    return app


def create_app(*, workspace_registry=None):
    import artorias_web
    from artorias_api.app import create_http_app
    from dotenv import load_dotenv
    load_dotenv()
    if registration_enabled() or user_identities():
        raise ValueError("用户身份模式需使用独立 API 和 Runtime 入口")
    data, store, commands, lifespan, workspace_registry, tasks = build_runtime(workspace_registry)
    app = create_http_app(data,store,commands,workspace_registry=workspace_registry,
                           runner_for=tasks.engine.execution_service.runner,
                           web_root=Path(artorias_web.__file__).parent,lifespan=lifespan)
    from artorias_runtime.integrations.memory.summary_source import mount_source
    mount_source(app, store, tasks)
    return app
