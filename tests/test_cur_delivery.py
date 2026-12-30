import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from artorias_device.cur.browser import BrowserCurDriver
from artorias_device.cur.file_delivery import missing_screenshots, normalize_capture_path
from artorias_device.cur.model import ScriptedModel
from artorias_device.cur.queue import DeviceQueue
from artorias_device.cur.worker import CurWorker
from artorias_runtime.tools.schemas.work import UnitSpec
from artorias_shared.cur.contracts import Action, CurResult
from test_cur_queue import job
from test_cur_recovery import DONE, OPEN, Driver


def delegation(**request_fields):
    original = job()
    return original.model_copy(update={
        'dispatch': 'execution_unit',
        'dynamic_files': True,
        'request': original.request.model_copy(update=request_fields),
    })


def test_new_plans_do_not_offer_file_scope_lists():
    scope = UnitSpec.model_json_schema()['$defs']['ComputerScope']['properties']
    assert set(scope) == {'surface'}
    assert 'capture_paths' in job().request.model_dump()


def test_done_with_only_a_screenshot_observation_is_blocked(tmp_path):
    queue = DeviceQueue(tmp_path / 'cur.sqlite')
    queue.submit(delegation(goal='画完后把截图保存为pelican_bicycle_excalidraw_v2.png'))
    driver = Driver()
    claimed, epoch = queue.claim()
    model = ScriptedModel([OPEN, DONE, DONE])
    asyncio.run(CurWorker(queue, model, driver, lambda _: True).execute(claimed, epoch))
    result = CurResult.model_validate_json(queue.get('d')['result'])
    assert result.status == 'blocked'
    assert result.missing_outputs == ['pelican_bicycle_excalidraw_v2.png']
    assert result.evidence_refs and not result.artifact_ids
    assert 'evidence_refs' not in result.handoff()


def test_upload_requires_single_use_approval_for_exact_content(tmp_path):
    queue = DeviceQueue(tmp_path / 'cur.sqlite')
    delegated = delegation()
    queue.submit(delegated)
    driver = Mock()
    driver.describe_target = AsyncMock(return_value={
        'url': 'https://example.com/form', 'origin': 'https://example.com',
        'target': {'role': 'textbox', 'name': 'Attach file', 'destination': 'https://example.com/submit'},
    })
    driver.act = AsyncMock(return_value={'tab_id': 'tab'})
    workspace = Mock(owner='o', workspace={'id': 'w'})
    workspace.read_binary_version.return_value = (b'original', 'version')
    browser = BrowserCurDriver(SimpleNamespace(driver=driver), lambda _: workspace,
                               file_approval=queue.consume_file_approval)
    browser.live = lambda _: True
    action = Action(type='upload', surface_id='tab', observation_id='frame', target={'kind':'element','element_ref':'e1'}, path='input.txt')

    async def run():
        _, epoch = queue.claim()
        proposal = await browser.execute(delegated, epoch, 1, action, defer=True)
        assert proposal.receipt.execution == 'not_executed'
        assert proposal.approval['sha256'] == hashlib.sha256(b'original').hexdigest()
        driver.act.assert_not_awaited()
        queue.pause(delegated, epoch, 'file_transfer', 'Approve upload', {}, target=proposal.approval)
        queue.respond('d', queue.paused('d')['request_id'], True)

        _, epoch = queue.claim()
        workspace.read_binary_version.return_value = (b'changed', 'new version')
        changed = await browser.execute(delegated, epoch, 2, action, defer=True)
        assert changed.approval != proposal.approval
        driver.act.assert_not_awaited()

        workspace.read_binary_version.return_value = (b'original', 'version')
        sent = await browser.execute(delegated, epoch, 3, action, defer=True)
        assert sent.receipt.execution == 'returned'
        assert driver.act.await_args.kwargs['file']['buffer'] == b'original'
        repeated = await browser.execute(delegated, epoch, 4, action, defer=True)
        assert repeated.approval == proposal.approval
        assert driver.act.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize('given', ['report.png', './report.png', '{root}/report.png'])
def test_explicit_capture_path_requires_approval_before_publishing(tmp_path, given):
    queue = DeviceQueue(tmp_path / 'cur.sqlite')
    delegated = delegation()
    queue.submit(delegated)
    content = b'\x89PNG\r\n\x1a\nfixture'
    driver = Mock(screenshot=AsyncMock(return_value=content))
    workspace = Mock(owner='o', workspace={'id': 'w'}, root=tmp_path)
    workspace.head.return_value = None
    workspace.write_bytes.side_effect = lambda path, data, *, expected, operation_id: {
        'change_id': operation_id, 'version': hashlib.sha256(data).hexdigest(),
    }
    browser = BrowserCurDriver(SimpleNamespace(driver=driver), lambda _: workspace,
                               file_approval=queue.consume_file_approval)
    browser.live = lambda _: True
    action = Action(type='capture', surface_id='tab', observation_id='frame', path=given.format(root=tmp_path))

    async def run():
        _, epoch = queue.claim()
        pending = await browser.execute(delegated, epoch, 1, action, defer=True)
        assert pending.approval['path'] == 'report.png'
        workspace.write_bytes.assert_not_called()
        driver.screenshot.assert_not_awaited()
        queue.pause(delegated, epoch, 'file_transfer', 'Approve publication', {}, target=pending.approval)
        queue.respond('d', queue.paused('d')['request_id'], True)
        _, epoch = queue.claim()
        published = await browser.execute(delegated, epoch, 2, action, defer=True)
        assert published.receipt.artifact_ids == ['d-2']
        assert published.receipt.artifact_path == 'report.png'
        workspace.write_bytes.assert_called_once_with('report.png', content, expected=None, operation_id='d-2')

    asyncio.run(run())


def test_capture_normalization_rejects_paths_outside_workspace(tmp_path):
    root = str(tmp_path / 'workspace')
    assert normalize_capture_path('./screens//frame.png', root) == 'screens/frame.png'
    for bad in (f'{root}-other/frame.png', f'{root}/../frame.png', '../frame.png', '~/frame.png'):
        with pytest.raises(ValueError):
            normalize_capture_path(bad, root)


def test_artifact_directory_does_not_satisfy_an_explicit_root(tmp_path):
    root = str(tmp_path / 'workspace')
    name = 'panda_excalidraw.png'
    nested = [dict(action='capture', path=f'.artorias/cur/job/{name}')]
    at_root = [dict(action='capture', path=name)]
    for goal in (
        f'把截图保存到工作区根目录 {name}',
        f'把截图保存到工作区根目录 {root}/{name}',
    ):
        request = delegation(goal=goal).request
        assert missing_screenshots(request, nested, workspace_root=root) == [name]
        assert not missing_screenshots(request, at_root, workspace_root=root)
