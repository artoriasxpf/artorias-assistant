from cur_fixtures import tool_response
"""Exercise the real CUR loop and gesture dispatch with a recording browser page."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from artorias_device.browser.driver import BrowserDriver, Tab, Session
from artorias_device.cur.queue import DeviceQueue
from artorias_device.cur.worker import CurWorker
from artorias_local_app.cur_browser import BrowserCurDriver
from artorias_shared.cur.contracts import Action, decision_schema
from artorias_shared.cur.model import ScriptedModel
from test_cur_queue import job
from test_browser_use import browser, website


def point(x, y):
    return dict(kind='point', x=x, y=y)


@pytest.mark.parametrize('params', [
    dict(type='move', target=point(1001, 0)),
    dict(type='drag', target=point(0, 0)),
    dict(type='click', target=point(0, 0), count=4),
    dict(type='zoom', top_left=point(3, 3), bottom_right=point(1, 1)),
    dict(type='keypress', keys=['a', 'b']),
    dict(type='scroll', delta_x=0, delta_y=0),
    dict(type='type', text='', owner='spoof'),
])
def test_invalid_inputs(params):
    with pytest.raises(ValidationError):
        Action(surface_id='t', observation_id='o', **params)


def test_capability_projection():
    with pytest.raises(ValueError):
        BrowserCurDriver(Mock(), None, False, visual_only=True)
    adapter = BrowserCurDriver(Mock(), None, True, visual_only=True)
    actions = adapter.capabilities.actions
    assert not set(actions).intersection({'type_text', 'select', 'download', 'upload'})
    schema = decision_schema(actions, ['visual'], points=True)
    defs = schema['$defs']
    assert defs['Click']['properties']['target']['$ref'].endswith('PointTarget')
    assert 'amount' not in defs['Scroll']['properties']
    assert 'value' not in defs['Wait']['properties']
    assert 'move' not in BrowserCurDriver(Mock(), None, True).capabilities.actions


def setup_browser(tmp_path):
    d = job()
    url = d.request.surface.url
    driver = BrowserDriver(tmp_path, [url])
    adapter = BrowserCurDriver(SimpleNamespace(driver=driver, observation=Mock()), None, True, visual_only=True)
    adapter.live = lambda _: True
    page = Mock(url=url, mouse=AsyncMock(), keyboard=AsyncMock())
    page.is_closed.return_value = False
    page.evaluate = AsyncMock(side_effect=lambda js, *args: [800,600,0,0] if 'innerWidth' in js else 'ok')
    page.screenshot = AsyncMock(return_value=b'frame')
    page.wait_for_timeout = AsyncMock()
    tab = Tab(page, ref='tab')
    session = Session(Mock(), tmp_path, tabs={'tab':tab})
    driver.sessions[adapter.scope(d)] = session
    driver._session = AsyncMock(return_value=session)
    driver._snapshot = AsyncMock(return_value=('stamp', [], [], 'hidden title','hidden body',False,False))
    driver.resume_cur = AsyncMock(return_value=None)
    driver.initial_cur = AsyncMock(return_value=(dict(tab_id='blank',url='about:blank',title='',text='',elements=[],observation_id='initial'),(b'blank',)))
    driver.navigation_approval = AsyncMock(return_value=None)

    async def opened(*args, **kwargs):
        return await driver._observe(tab)

    driver.open = opened
    driver.park_cur = AsyncMock()
    driver.close_scope = AsyncMock()
    return d, adapter, tab


def step(op, **kwargs):
    def decide(ctx):
        obs = ctx.observation
        assert obs.media_refs and not (obs.elements or obs.title or obs.text)
        action = dict(type=op, surface_id=obs.surface_id, **kwargs)
        if op not in ('wait','screenshot'):
            action['observation_id'] = obs.observation_id
        result = dict(kind='act', reason='fixture', action=action)
        if ctx.pending_action_id and op not in ('wait','screenshot','zoom'):
            result['assessment'] = dict(status='achieved', conclusion='checked')
        return result
    return decide


def execute(tmp_path, actions):
    d, adapter, tab = setup_browser(tmp_path)
    model = ScriptedModel([dict(kind='act', reason='open', action=dict(type='open',url=d.request.surface.url)),
                           *actions, dict(kind='done',reason='verified',assessment=dict(status='achieved', conclusion='ok'))])
    queue = DeviceQueue(tmp_path/'cur.sqlite')
    queue.submit(d)
    asyncio.run(CurWorker(queue, model, adapter, adapter.live).execute(*queue.claim()))
    result = json.loads(queue.get('d')['result'])
    assert result['status']=='candidate_done', (result, queue.snapshot('d',0))
    assert result['actions']==len(actions)+1
    return model.observations, tab


def test_loop_fresh_frames_and_pending_effect(tmp_path):
    observations, tab = execute(tmp_path, [
        step('move',target=point(100,200)), step('mouse_down'),
        step('move',target=point(500,500)), step('mouse_up'),
        step('click',target=point(500,500),count=2),
        step('screenshot'), step('zoom',top_left=point(100,100),bottom_right=point(300,300)),
        step('wait', duration_ms=100), step('type',text='hello'),
        step('keypress',keys=['Control','a']), step('key_down',key='Shift'),
        step('key_up',key='Shift'), step('scroll',delta_x=5,delta_y=30),
        step('drag',start=point(0,0),via=[point(100,300)],target=point(500,600))])
    assert observations[3][0].observation.pressed_buttons == ['left']
    assert observations[4][0].observation.cursor == (500,500)
    assert observations[5][0].observation.pressed_buttons == []
    assert observations[8][1] == 2
    assert {ctx.pending_action_id for ctx,_ in observations[6:10]} == {'d-6'}
    assert observations[12][0].observation.pressed_keys == ['Shift']
    assert len({ctx.observation.observation_id for ctx,_ in observations[1:]}) == 15
    tab.page.mouse.click.assert_awaited_once_with(400,300,button='left',click_count=2)
    tab.page.keyboard.insert_text.assert_awaited_once_with('hello')
    tab.page.keyboard.press.assert_awaited_once_with('Control+a')
    tab.page.mouse.wheel.assert_awaited_once_with(5,30)
    assert not tab.inputs.held


def test_cleanup_on_exit(tmp_path):
    _, tab = execute(tmp_path, [step('move',target=point(10,10)),step('key_down',key='Shift'),step('mouse_down')])
    tab.page.keyboard.up.assert_awaited_once_with('Shift')
    tab.page.mouse.up.assert_awaited_once_with(button='left')
    assert not tab.inputs.held


def test_sensitive_focus_and_stale_frame_rejected_before_input(tmp_path):
    d, adapter, tab = setup_browser(tmp_path)

    async def check():
        opened = await adapter.execute(d, 1, 1, Action(type='open', url=d.request.surface.url))
        obs = opened.receipt.observation
        params = dict(type='type', surface_id=tab.ref, text='private')
        stale = await adapter.execute(d, 1, 2, Action(**params, observation_id='old'))
        assert stale.receipt.execution == 'not_executed'
        tab.page.evaluate.side_effect = lambda js, *args: [800,600,0,0] if 'innerWidth' in js else 'sensitive'
        result = await adapter.execute(d, 1, 3, Action(**params, observation_id=obs.observation_id))
        assert result.receipt.execution == 'not_executed'
        assert result.receipt.detail.startswith('sensitive_element')
        tab.page.keyboard.insert_text.assert_not_awaited()

    asyncio.run(check())


def test_interrupted_drag_cleanup(tmp_path):
    d, adapter, tab = setup_browser(tmp_path)

    async def check():
        opened = await adapter.execute(d, 1, 1, Action(type='open', url=d.request.surface.url))
        tab.page.mouse.move.side_effect = [None, asyncio.CancelledError()]
        with pytest.raises(asyncio.CancelledError):
            await adapter.execute(d, 1, 2, Action(type='drag', surface_id=tab.ref,
                observation_id=opened.receipt.observation.observation_id, start=point(10,10), target=point(40,40)))
        await adapter.release(d, retain=True)
        tab.page.mouse.up.assert_awaited_once_with(button='left')
        assert not tab.inputs.held

    asyncio.run(check())


def test_provider_visual_schema_tracks_frame_availability():
    import httpx
    from artorias_shared.cur.contracts import Observation
    from artorias_shared.cur.model import DecisionContext, ModelConfig, OpenAICompatibleCurModel

    payloads = []
    def handler(request):
        payloads.append(json.loads(request.content))
        return tool_response(('finish',dict(kind='done',reason='ready')),usage=dict(prompt_tokens=15,completion_tokens=8,total_tokens=23))

    adapter = BrowserCurDriver(Mock(),None,True,visual_only=True)
    model = OpenAICompatibleCurModel(ModelConfig('https://example.com','test','test',True),
                                    transport=httpx.MockTransport(handler))
    starting = DecisionContext(job().request, adapter.capabilities)
    ctx = DecisionContext(job().request, adapter.capabilities,
                          Observation(surface_id='tab',observation_id='o',url='',epoch=1,media_refs=['frame']))
    asyncio.run(model.decide(starting))
    asyncio.run(model.decide(ctx))
    asyncio.run(model.decide(ctx,(b'\x89PNG\r\n\x1a\nfixture',)))
    expected_actions = [
        {'type': 'open', 'url': starting.request.surface.url},
        {'type': 'screenshot', 'surface_id': 'tab'},
        None,
    ]
    for i, payload in enumerate(payloads):
        prompt, task, message = payload['messages']
        data = json.loads(message['content'][0]['text'])
        assert data['capabilities']['coordinate_click'] is True
        assert 'move' in data['capabilities']['actions']
        assert data['point_ready'] == (i == 2)
        assert data['startup_action'] == expected_actions[i]
        assert ('move' in data['available_actions']) == (i == 2)
        assert 'screenshot' in data['available_actions']
        tools={t['function']['name']:t['function'] for t in payload['tools']}
        assert ('click' in tools) == (i == 2)
        assert 'ElementTarget' not in json.dumps(tools)
        assert 'duration_ms' in tools['wait']['parameters']['required']
def test_model_recovers_from_premature_block_and_opens_browser(tmp_path):
    job_spec, adapter, tab = setup_browser(tmp_path)
    queue = DeviceQueue(tmp_path/'startup.sqlite')
    queue.submit(job_spec)

    def initial_decision(ctx):
        assert ctx.observation.url=='about:blank'
        tab.page.screenshot.assert_not_called()
        return {'kind': 'blocked', 'reason': 'No screenshot yet'}

    def open_after_feedback(ctx):
        assert 'startup_action (open)' in ctx.correction
        tab.page.screenshot.assert_not_called()
        return {'kind': 'act', 'reason': 'Open approved page', 'action': ctx.startup_action(())}

    model = ScriptedModel([
        initial_decision,
        open_after_feedback,
        step('click', target=point(500,500)),
        dict(kind='done', reason='Verified', assessment=dict(status='achieved', conclusion='Checked')),
    ])
    asyncio.run(CurWorker(queue, model, adapter, adapter.live).execute(*queue.claim()))

    result = json.loads(queue.get('d')['result'])
    assert (result['status'], result['actions'], result['decisions']) == ('candidate_done', 2, 4)
    _, events = queue.snapshot('d', 0)
    assert any(json.loads(event['payload']).get('error_type') == 'PrematureStartupBlock'
               for event in events)
    tab.page.mouse.click.assert_awaited_once()



def test_chromium_visual_roundtrip(tmp_path, website):
    url, _, _ = website
    driver = browser(tmp_path, url)
    adapter = BrowserCurDriver(SimpleNamespace(driver=driver, observation=Mock()), None, True, visual_only=True)
    adapter.live = lambda _: True
    d = job()
    d.request.surface.url = url

    async def run():
        try:
            result = await adapter.execute(d,1,1,Action(type='open',url=url))
            obs = result.receipt.observation
            assert result.images and not (obs.text or obs.elements)
            page = driver.sessions[adapter.scope(d)].tabs[obs.surface_id].page
            box = await page.locator('button').first.bounding_box()
            size = page.viewport_size
            target = point(*(round((box[k]+box[axis]/2)*1000/size[axis])
                             for k,axis in [('x','width'),('y','height')]))
            clicked = await adapter.execute(d,1,2,Action(type='click',surface_id=obs.surface_id,
                    observation_id=obs.observation_id,target=target))
            assert clicked.receipt.execution == 'returned' and clicked.images != result.images
            assert await page.locator('#state').inner_text() == 'changed'
        finally:
            await driver.close()
    asyncio.run(run())
