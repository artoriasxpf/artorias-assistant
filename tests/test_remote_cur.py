import asyncio

import httpx
import pytest

from artorias_cloud_app.cur import GatewayComputerUse
from artorias_device.channel import Device
from artorias_device.cur.file_delivery import screenshot_path
from artorias_device.cur.model import ModelConfig, ScriptedModel
from artorias_device.cur.remote import RemoteCurDevice
from artorias_device.cur.worker import CurWorker
from artorias_device_gateway.app import Mailbox, gateway_app
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.workspace.connectors.gateway import GatewayChanges
from artorias_shared.cur.dispatch import CurPoll
from test_cur_queue import job
from test_cur_recovery import DONE, OPEN, Driver


def build_device(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_CUR_VISUAL_ONLY', '0')
    root = tmp_path / 'workspace'
    root.mkdir()
    device = Device({
        'data': str(tmp_path / 'device'), 'kind': 'device_fs', 'location_id': 'device',
        'workspaces': {'ws': {'root': str(root), 'access': 'write'}},
    })
    device.cur = RemoteCurDevice(device, ModelConfig('https://example.com/v1', 'model', 'test'))
    return device


def test_remote_device_rejects_rebound_approvals_and_revokes_without_replay(tmp_path, monkeypatch):
    device = build_device(tmp_path, monkeypatch)
    original = job().model_copy(update={
        'device_id': 'device', 'workspace_id': 'ws', 'dispatch': 'execution_unit',
    })
    packet = {'job': original.model_dump(mode='json'), 'access': 'read'}
    prepared = device.cur.execute('cur_prepare', packet)
    approved = dict(packet, approval_ref=prepared['approval_ref'])
    with pytest.raises(PermissionError, match='changed'):
        device.cur.execute('cur_submit', dict(approved, access='write'))
    assert device.cur.execute('cur_submit', approved)['accepted']
    assert device.cur.execute('cur_submit', approved)['accepted']
    delegated, epoch = device.cur.queue.claim()
    assert device.cur.live(delegated)
    device.cur.queue.pause(delegated, epoch, 'budget', 'Continue?', {})
    snapshot = device.cur.snapshot(CurPoll(delegation_id=delegated.delegation_id, live=True))
    reply = dict(delegation_id=delegated.delegation_id, request_id=snapshot['pause']['request_id'], approved=True)
    assert device.cur.execute('cur_respond', reply)['accepted']
    assert device.cur.execute('cur_respond', reply)['accepted']
    with pytest.raises(ValueError, match='changed'):
        device.cur.execute('cur_respond', dict(reply, approved=False))
    final = device.cur.snapshot(CurPoll(delegation_id=delegated.delegation_id, live=False))
    assert final['result']['status'] == 'cancelled'
    assert device.cur.queue.claim() is None


def test_cloud_cur_projects_device_result_after_approval(tmp_path, monkeypatch):
    device = build_device(tmp_path, monkeypatch)
    store = Store(tmp_path / 'app.sqlite')
    GatewayChanges(store)
    monkeypatch.setattr('artorias_cloud_app.cur.owned', lambda db, run: True)
    mailbox = Mailbox(tmp_path / 'gateway.sqlite')
    gateway = gateway_app(mailbox, {'device': {'runtime': 'runtime-token', 'device': 'device-token'}})

    class Route:
        client = None

        def capabilities(self):
            return mailbox.capabilities('device')

        async def cur(self, operation, body):
            response = await self.client.post('/routes/device/' + operation, json=body)
            response.raise_for_status()
            return response.json()

    class Workspace:
        owner = 'user'
        workspace = {'kind': 'device_fs', 'id': 'ws', 'location_id': 'device'}

        def describe(self):
            return {'access': 'write'}

    route = Route()
    cloud = GatewayComputerUse(store, lambda kind, location: route)
    run = {'id': 'r', 'session': 's', 'task_id': 't', 'unit_id': 'u', 'task_step_id': 'step'}
    spec = {'goal': 'Inspect a page and save a screenshot as result.png', 'output': 'Page title and PNG',
            'computer_use': {'surface': {'kind': 'browser', 'url': 'https://example.com/'}}}

    async def roundtrip():
        pending = await cloud.execute_unit(run, Workspace(), spec)
        assert pending['action'] == 'approval'
        request, = pending['payload']['requests']
        assert request['target']['model'] == 'model'
        assert device.cur.queue.claim() is None
        waiting = await cloud.execute_unit(dict(run, decision={request['request_id']: 'approve'}), Workspace(), spec)
        assert waiting['action'] == 'condition_wait'
        class CaptureDriver(Driver):
            capabilities = Driver.capabilities.model_copy(update={'actions': [*Driver.capabilities.actions, 'capture']})

            async def execute(self, delegated, epoch, seq, action):
                outcome = await super().execute(delegated, epoch, seq, action)
                if action.type == 'capture':
                    workspace = device.cur.workspace_for_run({'unit_id': delegated.unit_id})
                    path = screenshot_path(delegated, action, seq)
                    receipt = workspace.write_bytes(path, b'\x89PNG\r\n\x1a\nframe', expected=None,
                                                    operation_id=f'{delegated.delegation_id}-{seq}')
                    outcome.receipt = outcome.receipt.model_copy(update={
                        'artifact_ids': [receipt['change_id']], 'artifact_path': path,
                    })
                return outcome

        def capture(ctx):
            return {'kind': 'act', 'reason': 'Publish screenshot', 'action': {
                'type': 'capture', 'surface_id': 'tab', 'observation_id': ctx.observation.observation_id,
                'filename': 'result.png',
            }}

        driver = CaptureDriver()
        worker = CurWorker(device.cur.queue, ScriptedModel([OPEN, capture, DONE]), driver, device.cur.live)
        await worker.execute(*device.cur.queue.claim())
        assert driver.calls == ['open', 'capture']
        result = await cloud.execute_unit(run, Workspace(), spec)
        assert result['action'] == 'complete' and result['payload']['outcome'] == 'completed'
        artifact, = result['payload']['evidence']
        change, = store.query('SELECT path FROM gateway_file_changes WHERE id=?', (artifact['ref'],))
        assert change['path'].startswith('.artorias/cur/') and change['path'].endswith('/result.png')
        assert await cloud.execute_unit(run, Workspace(), spec) == result

    async def start():
        async with (
            httpx.AsyncClient(base_url='http://gateway', transport=httpx.ASGITransport(app=gateway),
                              headers={'Authorization': 'Bearer runtime-token'}) as client,
            httpx.AsyncClient(base_url='http://gateway', transport=httpx.ASGITransport(app=gateway),
                              headers={'Authorization': 'Bearer device-token'}) as device_client,
        ):
            route.client = client

            async def poll():
                while True:
                    await device.sync(device_client)
                    await asyncio.sleep(.01)

            await device.sync(device_client)
            task = asyncio.create_task(poll())
            try:
                await roundtrip()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(start())
    kinds = [row['kind'] for row in store.query('SELECT kind FROM events ORDER BY seq')]
    assert kinds[:3] == ['cur.accepted', 'cur.waiting', 'cur.started']
    assert 'cur.action.finished' in kinds and kinds.count('cur.result') == 1


def test_gateway_advertises_cur_only_when_device_reports_it(tmp_path):
    mailbox = Mailbox(tmp_path / 'gateway.sqlite')
    mailbox.presence('device', False, False, True)
    assert mailbox.capabilities('device')['cur_surfaces'] == ['browser']
    mailbox.presence('device', False, False)
    assert 'cur_surfaces' not in mailbox.capabilities('device')
