import asyncio
import os
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from artorias_device.channel import Device
from artorias_device_gateway.app import Mailbox, Receipt
from artorias_runtime.agent.checkpoints import SQLiteCheckpointProvider
from artorias_runtime.agent.service import DeepAgentRuntime
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.workspace.connectors.runner import GatewayRunnerClient
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_runtime.workspace.connectors.gateway import gateway_registry
from artorias_runtime.workspace.factory import WorkspaceFactory
from test_runtime import FakeModel


@pytest.mark.parametrize('backend', ['sqlite', 'postgres'])
@pytest.mark.parametrize('unit', [False, True])
def test_device_receipt_resumes_same_graph_on_another_runtime(tmp_path, backend, unit, monkeypatch):
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.tasks.models import Plan
    from task_fixtures import finish_message, plan_item

    monkeypatch.setenv('ARTORIAS_MEMORY_MODE', 'remote')
    monkeypatch.setenv('ARTORIAS_MEMORY_TOKEN', 'test')
    monkeypatch.setenv('ARTORIAS_MEMORY_URL', 'http://127.0.0.1:1')

    async def planner(payload):
        return Plan(kind='tasks', items=[plan_item(key='note', goal='save a note')])

    if backend == 'postgres':
        dsn = os.getenv('ARTORIAS_TEST_POSTGRES_DSN')
        if not dsn:
            pytest.skip('ARTORIAS_TEST_POSTGRES_DSN not configured')
        import psycopg
        from psycopg import sql
        from artorias_runtime.agent.checkpoints import PostgresCheckpointProvider
        from artorias_runtime.storage.postgres.store import PostgresStore

        schema = 'test_device_' + uuid4().hex
        def store_at(directory):
            return PostgresStore(dsn, directory/'app.sqlite', schema=schema)
        checkpoint = PostgresCheckpointProvider
    else:
        def store_at(directory):
            return Store(tmp_path/'app.sqlite')
        checkpoint = lambda store: SQLiteCheckpointProvider(store.path)

    try:
        first = store_at(tmp_path/'node-a')
        second = store_at(tmp_path/'node-b')
        catalog = WorkspaceCatalog(first)
        sid = first.session()
        workspace = catalog.register('remote', 'project', 'cloud_storage')
        catalog.select(sid, workspace['id'])
        location = workspace['location_id']
        root = tmp_path/'project'
        root.mkdir()
        device = Device(dict(location_id=location, kind='cloud_storage', data=str(tmp_path/'runner'),
                             workspaces={workspace['id']:str(root)}))

        def scheduler(store, messages):
            route = GatewayRunnerClient('http://127.0.0.1:1', 'secret')
            route.location = location
            route.mailbox = Mailbox(store.path, store=store)
            registry = gateway_registry(store, [('cloud_storage',location,route)])

            def tools(ws, emit):
                @tool
                def write_note(text: str) -> str:
                    """Write text to the note in the workspace."""
                    ws.write('note.txt', text)
                    return 'saved'
                return [write_note]

            engine = DeepAgentRuntime(tmp_path, store, workspace_factory=WorkspaceFactory(store, registry),
                                      checkpoint_provider=checkpoint(store), tool_factory=tools,
                                      model_factory=lambda: FakeModel(disable_streaming=True, messages=iter(messages)))
            runtime = TaskRuntime(tmp_path, store, engine, planner) if unit else engine
            return Scheduler(store, runtime, leased=True), route.mailbox

        run = first.submit(sid, 'save a note', 'note')
        a, mailbox = scheduler(first, [AIMessage(content='', tool_calls=[
            dict(name='write_note', args={'text':'hello'}, id='note-call')])])
        asyncio.run(a._leased_execute(first.claim(a.owner)))
        if unit:
            asyncio.run(a._leased_execute(first.claim(a.owner)))
        assert first.query('SELECT status FROM runs WHERE id=?',(run['id'],))[0]['status'] == 'device_waiting'
        assert not (root/'note.txt').exists()
        assert second.claim('idle') is None

        command = mailbox.poll(location)
        receipt = Receipt.model_validate(asyncio.run(device.receive(command)))
        mailbox.confirm(location, command['id'], receipt)
        mailbox.confirm(location, command['id'], receipt)
        b, _ = scheduler(second, [finish_message('note saved') if unit else AIMessage(content='note saved')])
        claimed = second.claim(b.owner)
        assert claimed.get('unit_id') if unit else claimed['device_resume']
        asyncio.run(b._leased_execute(claimed))
        if unit:
            asyncio.run(b._leased_execute(second.claim(b.owner)))
        assert (root/'note.txt').read_text() == 'hello'
        assert second.query('SELECT status FROM runs WHERE id=?',(run['id'],))[0]['status'] == 'completed'
        kinds = [event['kind'] for event in second.events(sid, 0)]
        assert kinds.count('device.waiting') == kinds.count('device.resumed') == 1
        assert second.claim('idle') is None
        if backend == 'postgres':
            from artorias_runtime.scheduler.leases import current

            async def stale_save():
                token = current.set(claimed['lease_token'])
                try:
                    async with checkpoint(second).open() as saver:
                        with pytest.raises(psycopg.errors.RaiseException, match='lease expired or was revoked'):
                            await saver.conn.execute('UPDATE checkpoints SET checkpoint=checkpoint')
                finally:
                    current.reset(token)

            asyncio.run(stale_save())
    finally:
        if backend == 'postgres':
            with psycopg.connect(dsn, autocommit=True) as connection:
                connection.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))


def test_cancelled_job_cannot_dispatch_queued_device_write(tmp_path):
    from artorias_runtime.scheduler.device_wait import park

    store = Store(tmp_path/'app.sqlite')
    run_id = store.submit(store.session(), 'write', 'write')['id']
    mailbox = Mailbox(store.path, store=store)
    run = store.claim('worker')
    request_id = str(uuid4())
    mailbox.deferred('device', request_id, 'workspace', {'write':'note'}, run_id=run_id)
    with store.tx() as db:
        park(db, run, {'location':'device', 'request_id':request_id})
        db.execute("UPDATE runs SET status='device_waiting' WHERE id=?", (run_id,))
    store.finish(run, 'cancelled')
    assert mailbox.poll('device') is None
    assert store.claim('next-worker') is None
    assert store.query('SELECT status FROM runs WHERE id=?', (run_id,))[0]['status'] == 'cancelled'
