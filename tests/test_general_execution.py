import asyncio
import json

import pytest
from langchain_core.messages import AIMessage
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

from artorias_local_app.bootstrap import create_engine
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.tasks.executor import TaskRuntime
from artorias_runtime.tasks.models import Plan
from task_fixtures import plan_item, finish_message, structured_reply
from artorias_runtime.storage.sqlite import Store


class Model(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def call(name, args, key):
    return AIMessage(content='', tool_calls=[dict(name=name,args=args,id=key,type='tool_call')])


def exercise(path, replies, *, initial=None, expected="completed", model_type=Model):
    store = Store(path/'app.sqlite')
    store.submit(store.session(), '完成工作', 'request')
    model = model_type(disable_streaming=True, messages=iter(replies))
    async def planner(payload):
        item = plan_item(key='a',goal='完成工作')
        if initial:
            item.work_proposal = initial
        return Plan(kind='tasks',items=[item])
    engine = create_engine(path,store,model_factory=lambda:model)
    scheduler = Scheduler(store,TaskRuntime(path,store,engine,planner))
    async def drive():
        for _ in range(8):
            run = store.claim()
            if not run:
                break
            await scheduler.execute(run)
    asyncio.run(drive())
    assert store.query('SELECT status FROM runs')[0]['status']==expected, store.query("SELECT payload FROM events WHERE kind='run.failed'")
    return store


def test_dynamic_units(tmp_path):
    units = [dict(key='risk', goal='核对风险', output='风险清单', depends_on=['price']),
             dict(key='price', goal='核算价格', output='报价')]
    store = exercise(tmp_path, [
        call('propose_work_plan',dict(units=units,combine='汇总'),'p'),
        call('finish_work_unit',dict(result='价格'), 'a'),
        call('finish_work_unit',dict(result='风险'), 'b'),
        finish_message('报告')])
    assert len(store.query("SELECT * FROM execution_units WHERE status='done' AND name!='root'"))==2
    rows = store.query("""SELECT kind, payload FROM events
        WHERE kind IN ('work.plan.created','work.unit.completed') ORDER BY seq""")
    assert [row['kind'] for row in rows] == ['work.plan.created'] + ['work.unit.completed'] * 3
    snapshots = [json.loads(row['payload'])['steps'] for row in rows]
    assert [[step['goal'] for step in version] for version in snapshots] == [
        ['核算价格', '核对风险', '汇总']] * 4
    assert [[step['status'] for step in version] for version in snapshots] == [
        ['completed'] * n + ['pending'] * (3 - n) for n in range(4)]
    assert snapshots[0][1]['output'] == '风险清单'

    # Older records can show persisted state without inventing historical snapshots.
    from artorias_runtime.storage.timeline import page
    session = store.query('SELECT session FROM runs')[0]['session']
    assert not page(store, session, None, 1)['turns'][0]['historical_work']
    with store.tx() as db:
        db.execute("UPDATE events SET payload=json_remove(payload,'$.steps') WHERE kind LIKE 'work.%'")
    (historical,) = page(store, session, None, 1)['turns'][0]['historical_work']
    assert historical['payload']['steps'] == snapshots[-1]


def test_direct_step_continues_across_three_runs(tmp_path,monkeypatch):
    monkeypatch.setenv('ARTORIAS_WORK_ATTEMPT_CALLS','1')
    store = exercise(tmp_path,[call('project_list',{'path':'.'},'a'),
                               call('project_list',{'path':'.'},'b'),finish_message('完成')])
    assert len(store.query('SELECT * FROM execution_units'))==1
    assert len(store.query('SELECT * FROM execution_runs'))==3


def test_initial_proposal(tmp_path):
    from artorias_runtime.work.models import WorkProposal
    proposal = WorkProposal.model_validate(dict(combine='汇总',units=[
        dict(key='first',goal='A',output='A'),
        dict(key='second',goal='B',output='B',depends_on=['first'])]))
    store = exercise(tmp_path,[call('finish_work_unit',dict(result='A'),'a'),
                               call('finish_work_unit',dict(result='B'),'b'),finish_message('完成')],
                     initial=proposal)
    assert len(store.query('SELECT * FROM execution_plans'))==1
    rows = store.query("""SELECT kind,payload FROM events
        WHERE kind IN ('work.plan.created','work.unit.started') ORDER BY seq""")
    assert rows[0]['kind'] == 'work.plan.created'
    assert [unit['status'] for unit in json.loads(rows[0]['payload'])['steps']] == ['pending'] * 3
    assert [unit['status'] for unit in json.loads(rows[1]['payload'])['steps']] == [
        'running', 'pending', 'pending',
    ]


def test_step_budget_parks_without_delivery(tmp_path,monkeypatch):
    monkeypatch.setenv('ARTORIAS_WORK_MODEL_CALLS','1')
    store = exercise(tmp_path,[call('project_list',{'path':'.'},'a')],expected='work_waiting')
    assert store.query('SELECT paused FROM execution_limits')[0]['paused']==1
    assert not store.query("SELECT * FROM task_steps WHERE status='delivered'")


def test_worker_pool_runs_dag_and_waits_for_all_results(tmp_path, monkeypatch):
    from contextlib import suppress
    from artorias_runtime.work import repository as work
    from task_fixtures import submission

    monkeypatch.setenv('ARTORIAS_RUNTIME_WORKERS', '2')
    store = Store(tmp_path/'app.sqlite')
    rid = store.submit(store.session(), '并行核查', 'request')['id']
    seen = []

    async def planner(_):
        return Plan(kind='tasks', items=[plan_item('verify', '并行核查', work_proposal={
            'combine': '汇总',
            'units': [
                {'key': 'a', 'goal': '查 A', 'output': 'A'},
                {'key': 'b', 'goal': '查 B', 'output': 'B'},
                {'key': 'c', 'goal': '核验 A', 'output': 'C', 'depends_on': ['a']},
            ],
        })])

    async def drive():
        b_started = asyncio.Event()
        c_started = asyncio.Event()

        class Engine:
            async def execute(self, run):
                unit = store.query('SELECT name FROM execution_units WHERE id=?', (run['unit_id'],))[0]['name']
                seen.append(unit)
                if unit == 'a':
                    await b_started.wait()
                elif unit == 'b':
                    b_started.set()
                    await c_started.wait()
                elif unit == 'c':
                    assert store.query("SELECT status FROM execution_units WHERE name='a'")[0]['status'] == 'done'
                    assert store.query("SELECT status FROM execution_units WHERE name='b'")[0]['status'] == 'running'
                    c_started.set()
                else:
                    assert len(store.query("SELECT 1 FROM execution_units WHERE status='done'")) == 3
                    yield 'step.submitted', submission('汇总 A、B、C').model_dump()
                    return
                work.save_submission(store, run, 'complete', {'result': f'结论 {unit}'})

        scheduler = Scheduler(store, TaskRuntime(tmp_path, store, Engine(), planner))
        workers = asyncio.create_task(scheduler.loop())
        try:
            async with asyncio.timeout(8):
                while store.query("SELECT status FROM runs WHERE id=?", (rid,))[0]['status'] != 'completed':
                    await asyncio.sleep(.02)
        finally:
            workers.cancel()
            with suppress(asyncio.CancelledError):
                await workers

    asyncio.run(drive())
    assert set(seen[:2]) == {'a', 'b'}
    assert seen[2:] == ['c', 'root']
    assert len(store.query("SELECT 1 FROM events WHERE run=? AND kind='assistant.final'", (rid,))) == 1


def test_parallel_approvals_target_one_unit_and_survive_restart(tmp_path):
    from artorias_runtime.work import repository as work

    store = Store(tmp_path/'app.sqlite')
    sid = store.session()
    rid = store.submit(sid, '核准独立读取', 'request')['id']

    async def planner(_):
        return Plan(kind='tasks', items=[plan_item('verify', '核准独立读取', work_proposal={
            'combine': '汇总',
            'units': [{'key': key, 'goal': key, 'output': key} for key in ('a', 'b')],
        })])

    class Engine:
        async def execute(self, run):
            yield 'approval.requested', {'requests': [{'request_id': run['unit_id']}]}

    runtime = TaskRuntime(tmp_path, store, Engine(), planner)
    scheduler = Scheduler(store, runtime)

    async def drive():
        await scheduler.execute(store.claim())
        a, b = store.claim(), store.claim()
        await asyncio.gather(scheduler.execute(a), scheduler.execute(b))
        assert store.claim() is None
        approval = store.query('SELECT approval_seq FROM unit_jobs WHERE unit_id=?', (b['unit_id'],))[0]['approval_seq']
        store.decide(rid, {b['unit_id']: 'approve'}, approval)
        store.decide(rid, {b['unit_id']: 'approve'}, approval)
        resumed = store.claim()
        assert resumed['unit_id'] == b['unit_id']
        assert resumed['attempt_id'] != b['attempt_id']
        assert resumed['decision'] == {b['unit_id']: 'approve'}
        work.save_submission(store, resumed, 'complete', {'result': 'B'})
        store.recover()
        recovered = store.claim()
        assert recovered['unit_id'] == b['unit_id']
        await scheduler.execute(recovered)
        assert store.claim() is None
        assert store.query('SELECT status FROM execution_units WHERE id=?', (a['unit_id'],))[0]['status'] == 'waiting'
        assert store.query('SELECT result FROM execution_units WHERE id=?', (b['unit_id'],))[0]['result'] == 'B'

    asyncio.run(drive())


def test_finish_step_repair_can_resume_in_its_own_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_WORK_ATTEMPT_CALLS', '1')
    store = exercise(tmp_path, [AIMessage(content='已整理'), structured_reply({'final_text': '已补交', 'step_outcome': 'completed'})])
    assert store.query('SELECT calls FROM execution_runs ORDER BY rowid') == [{'calls': 1}, {'calls': 1}]


@pytest.mark.parametrize('external', [False, True])
@pytest.mark.parametrize('scope_tool, path_arg', [('project_inventory', 'root'), ('project_list', 'path')])
def test_root_plan_review_uses_file_size_once_across_attempts(tmp_path, monkeypatch, external, scope_tool, path_arg):
    monkeypatch.setenv('ARTORIAS_WORK_ATTEMPT_CALLS', '2')
    # Leave room for the model-visible tool schemas while keeping the file above the review threshold.
    monkeypatch.setenv('ARTORIAS_REQUEST_MAX_BYTES', '48000')
    monkeypatch.setenv('ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES', '48000')
    data = tmp_path / 'app'
    data.mkdir()
    root = tmp_path / 'external' if external else data / 'workspaces' / 'default'
    root.mkdir(parents=True)
    (root / 'a.txt').write_text('a' * 97000)
    if external:
        from artorias_runtime.workspace.catalog import WorkspaceCatalog

        WorkspaceCatalog(Store(data / 'app.sqlite')).grant(str(root), 'read')
    path = str(root / 'a.txt') if external else 'a.txt'
    read = ('project_read_many', {'items': [{'path': path, 'limit': 2000}]}) if external else (
        'project_read', {'path': path}
    )
    received = []
    generate = Model._generate

    def capture(self, messages, *args, **kwargs):
        received.append(any('适合拆分时，单独调用 propose_work_plan' in message.text
                            for message in messages if message.type == 'system'))
        return generate(self, messages, *args, **kwargs)

    monkeypatch.setattr(Model, '_generate', capture)
    store = exercise(data, [
        call(scope_tool, {path_arg: str(root) if external else '.'}, 'scope'),
        call(*read, 'read-first'),
        call(*read, 'repeat'),
        finish_message('完成'),
    ])
    assert received == [False, False, True, False]
    assert store.query('SELECT trigger_reason FROM unit_plan_review_state') == [
        {'trigger_reason': 'observed_scope'}
    ]
    assert not store.query('SELECT * FROM execution_plans')


def test_root_plan_review_accumulates_inventory_pages(tmp_path):
    root = tmp_path / 'workspaces' / 'default'
    root.mkdir(parents=True)
    for index in range(30):
        (root / f'{index:02}.txt').write_text('source')

    class PagedModel(Model):
        def _generate(self, messages, *args, **kwargs):
            results = {m.tool_call_id: m for m in messages if m.type == 'tool'}
            if 'inventory-first' in results and 'inventory-next' not in results:
                cursor = json.loads(results['inventory-first'].content)['next_cursor']
                return self._next_page(cursor)
            return super()._generate(messages, *args, **kwargs)

        @staticmethod
        def _next_page(cursor):
            from langchain_core.outputs import ChatGeneration, ChatResult
            return ChatResult(generations=[ChatGeneration(message=call(
                'project_inventory', {'root': '.', 'max_entries': 15, 'cursor': cursor}, 'inventory-next'
            ))])

    store = exercise(tmp_path, [
        call('project_inventory', {'root': '.', 'max_entries': 15}, 'inventory-first'),
        call('project_read', {'path': '00.txt'}, 'read'),
        finish_message('完成'),
    ], model_type=PagedModel)
    assert store.query('SELECT trigger_reason FROM unit_plan_review_state') == [
        {'trigger_reason': 'observed_scope'}
    ]


def test_root_plan_review_counts_distinct_read_rounds(tmp_path):
    root = tmp_path / 'workspaces' / 'default'
    root.mkdir(parents=True)
    (root / 'a.txt').write_text('0123456789')
    store = exercise(tmp_path, [
        call('project_read_many', {'items': [{'path': 'a.txt', 'offset': offset, 'limit': 2}]}, f'read-{index}')
        for index, offset in enumerate([0, 0, 0, 2, 4, 6])
    ] + [finish_message('完成')])
    assert store.query('SELECT trigger_reason FROM unit_plan_review_state') == [
        {'trigger_reason': 'continued_reads'}
    ]
    assert store.query('SELECT last_round_id FROM unit_plan_review_state')[0]['last_round_id'] == 'read-5'
    assert store.query('SELECT calls FROM execution_runs')[0]['calls'] == 7


def test_finish_work_unit_schema_and_handoff(tmp_path):
    submission_tools = set()
    estimate = {
        'result': '预计成本 120 元，税费尚未确认',
        'outcome': 'partial',
        'evidence': [{'kind': 'tool_result', 'ref': 'quote:341', 'note': '供应商报价'}],
        'covered': ['商品成本'],
        'not_covered': ['税费'],
        'assumptions': ['按 1000 件计算'],
        'blockers': ['未取得税率'],
    }
    blocked = {
        'result': '无法确认交期，缺少访问交付记录的权限',
        'outcome': 'blocked',
        'blockers': ['无交付记录权限'],
    }

    class HandoffModel(Model):
        def bind_tools(self, tools, **kwargs):
            for tool in tools:
                if getattr(tool, 'name', None) == 'finish_work_unit':
                    schema = tool.args_schema.model_json_schema()
                    assert schema['required'] == ['result']
                    assert schema['properties']['result']['maxLength'] == 16000
                    assert schema['properties']['outcome']['default'] == 'completed'
            return self

        def _generate(self, messages, *args, **kwargs):
            from re import findall

            system = '\n'.join(message.text for message in messages if message.type == 'system')
            instructions = findall(r'必须单独调用 (finish_\w+)，参数必须按该工具的 Schema 构造', system)
            assert len(instructions) == 1
            submission_tools.add(instructions[0])
            for message in messages:
                if message.type != 'tool':
                    continue
                if message.tool_call_id == 'handoff':
                    details = {key: value for key, value in estimate.items() if key != 'result'}
                    assert json.loads(message.content) == {
                        'key': 'estimate', 'text': estimate['result'], 'next_offset': None, **details,
                    }
                elif message.tool_call_id == 'blocked-handoff':
                    assert json.loads(message.content) == {
                        'key': 'review', 'text': blocked['result'], 'next_offset': None,
                        'outcome': 'blocked', 'blockers': blocked['blockers'],
                    }
            return super()._generate(messages, *args, **kwargs)

    units = [dict(key='estimate', goal='计算成本', output='报价'),
             dict(key='review', goal='确认交期', output='交期结论')]
    store = exercise(tmp_path, [
        call('propose_work_plan', dict(units=units, combine='综合报价和交期'), 'plan'),
        call('finish_work_unit', {}, 'missing'),
        structured_reply(estimate),
        call('finish_work_unit', blocked, 'review'),
        call('read_work_unit_result', {'key': 'estimate'}, 'handoff'),
        call('read_work_unit_result', {'key': 'review'}, 'blocked-handoff'),
        finish_message('汇总完成'),
    ], model_type=HandoffModel)
    assert submission_tools == {'finish_step', 'finish_work_unit'}
    assert len(store.query('SELECT * FROM unit_result_details')) == 2
    completions = store.query("SELECT payload FROM events WHERE kind='work.unit.completed' ORDER BY seq")
    last = json.loads(completions[-1]['payload'])
    assert [step['status'] for step in last['steps']] == ['partial', 'blocked', 'completed']
    assert all(unit['status'] == 'done' for unit in store.query('SELECT status FROM execution_units'))
    repairs = store.query("SELECT payload FROM events WHERE kind='tool.argument_repair'")
    repair, = [json.loads(row['payload']) for row in repairs]
    assert (repair['tool'], repair['call_id'], repair['status']) == ('finish_work_unit', 'missing', 'repaired')


def test_cyclic_work_plan_is_repaired_before_scheduling(tmp_path):
    units = [
        {'key': 'first', 'goal': '检查输入', 'output': '输入清单', 'depends_on': ['second']},
        {'key': 'second', 'goal': '核对输出', 'output': '核对结果', 'depends_on': ['first']},
    ]
    fixed = [dict(units[0], depends_on=[]), units[1]]

    class PlanModel(Model):
        def _generate(self, messages, *args, **kwargs):
            if '工作单元依赖有环' in messages[-1].text:
                assert 'original_arguments' in messages[-1].text
                assert all(message.type != 'tool' for message in messages)
            return super()._generate(messages, *args, **kwargs)

    store = exercise(tmp_path, [
        call('propose_work_plan', {'units': units, 'combine': '综合核对'}, 'cyclic'),
        structured_reply({'units': fixed, 'combine': '综合核对'}),
        call('finish_work_unit', {'result': '输入已检查'}, 'first'),
        call('finish_work_unit', {'result': '输出已核对'}, 'second'),
        finish_message('完成'),
    ], model_type=PlanModel)
    assert len(store.query('SELECT * FROM execution_plans')) == 1
    repairs = store.query("SELECT payload FROM events WHERE kind='tool.argument_repair'")
    assert [json.loads(row['payload'])['call_id'] for row in repairs] == ['cyclic']


def test_malformed_finish_step_is_repaired_after_attempt_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_WORK_ATTEMPT_CALLS', '1')

    class RepairModel(Model):
        def _generate(self, messages, *args, **kwargs):
            response = super()._generate(messages, *args, **kwargs)
            if response.generations[0].message.tool_calls:
                assert '无法解析' in messages[-1].text
                assert 'original_arguments' in messages[-1].text
                assert sum(message.type == 'system' for message in messages) == 1
            return response

    broken = AIMessage(content='', invalid_tool_calls=[{
        'name': 'finish_step', 'args': '{"step_outcome":', 'id': 'malformed',
        'type': 'invalid_tool_call', 'error': 'Invalid JSON',
    }])
    store = exercise(tmp_path, [
        broken,
        structured_reply({'step_outcome': 'partial', 'final_text': '已整理索引，原文仍待核对。'}),
    ], model_type=RepairModel)
    assert store.query('SELECT calls FROM execution_runs ORDER BY rowid') == [{'calls': 1}, {'calls': 1}]
    assert store.query('SELECT result FROM task_steps') == [{'result': '已整理索引，原文仍待核对。'}]
    repairs = store.query("SELECT payload FROM events WHERE kind='tool.argument_repair'")
    assert [json.loads(row['payload'])['call_id'] for row in repairs] == ['malformed']


def test_missing_child_handoff_preserves_previous_reply_across_attempts(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_WORK_ATTEMPT_CALLS', '1')
    units = [dict(key='a', goal='核算成本', output='金额'),
             dict(key='b', goal='报告差额', output='差额', depends_on=['a'])]
    class InspectRepair(Model):
        def _generate(self, messages, *args, **kwargs):
            reply = super()._generate(messages, *args, **kwargs)
            if '错误改写' in str(reply.generations[0].message.tool_calls):
                assert '原始报价 300' in messages[-1].text
                assert 'issues' in messages[-1].text
            return reply
    store = exercise(tmp_path, [
        call('propose_work_plan', dict(units=units, combine='发布总额'), 'plan'),
        AIMessage(content='已核算'),
        structured_reply(dict(result='原始报价 300', outcome='unknown')),
        structured_reply(dict(result='错误改写', outcome='partial')),
        call('finish_work_unit', dict(result='差额 10'), 'finish-b'),
        finish_message('结果已汇总'),
    ], model_type=InspectRepair)
    assert store.query("SELECT result FROM execution_units WHERE name='a'") == [{'result': '原始报价 300'}]
    assert not store.query("SELECT * FROM unit_submission_repair")


def test_finish_step_receives_fresh_persisted_evidence(tmp_path, monkeypatch):
    from langchain_core.messages import ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from task_fixtures import submission

    monkeypatch.setenv('ARTORIAS_CONTEXT_COMPACTION', 'deterministic')
    monkeypatch.setenv('ARTORIAS_CONTEXT_HIGH_WATER', '0.05')
    monkeypatch.setenv('ARTORIAS_CONTEXT_TARGET', '0.025')
    seen = []

    class EvidenceModel(Model):
        def _generate(self, messages, *args, **kwargs):
            system, = [message.text for message in messages if message.name == 'artorias_available_evidence']
            assert system.count('"available_evidence"') == 1
            data, _ = json.JSONDecoder().raw_decode(system[system.index('{"available_evidence"'):])
            items = data['available_evidence']
            seen.append(items)

            if len(seen) == 1:
                return super()._generate(messages, *args, **kwargs)

            write = next(message for message in messages if isinstance(message, ToolMessage)
                         and message.tool_call_id == 'written')
            change_id = json.loads(write.content)['change_id']
            assert {'ref': change_id, 'type': 'change_id', 'path': 'output.txt'} in items
            delivery = submission('已生成文件').model_dump()
            delivery['deliveries'] = [{'artifact_id': change_id, 'role': 'output'}]
            return ChatResult(generations=[ChatGeneration(message=call('finish_step', delivery, 'delivered'))])

    exercise(tmp_path, [call('project_write', {'path': 'output.txt', 'content': 'hello'}, 'written')],
             model_type=EvidenceModel)
    assert seen[0] == [{'ref': 'response', 'type': 'response'}]
    assert len(seen) == 2


@pytest.mark.parametrize('cancel', [True, False])
def test_local_timer_yields_and_recovers(tmp_path, monkeypatch, cancel):
    from artorias_runtime.scheduler import waits
    monkeypatch.setattr(waits, 'now_ms', lambda: 1000)
    store = exercise(tmp_path, [call('wait_for_retry', {'seconds': 5}, 'delay')],
                     expected='timer_waiting')
    assert store.claim() is None
    run = store.query('SELECT * FROM runs')[0]
    other = store.submit(store.session(), 'other work', 'other')
    assert store.claim()['id'] == other['id']
    if cancel:
        store.finish(run, 'cancelled')
    store = Store(tmp_path/'app.sqlite')
    store.recover()
    monkeypatch.setattr(waits, 'now_ms', lambda: 5999)
    assert store.claim() is None
    monkeypatch.setattr(waits, 'now_ms', lambda: 6000)
    if cancel:
        assert store.claim() is None
        assert not store.query('SELECT * FROM unit_timers')
        assert store.query('SELECT status FROM runs WHERE id=?', (run['id'],))[0]['status'] == 'cancelled'
        return
    model = Model(disable_streaming=True, messages=iter([finish_message('已核对')]))
    engine = create_engine(tmp_path, store, model_factory=lambda: model)
    scheduler = Scheduler(store, TaskRuntime(tmp_path, store, engine, None))
    for _ in range(2):
        asyncio.run(scheduler.execute(store.claim()))
    assert store.claim() is None
    assert store.query('SELECT status FROM runs WHERE id=?', (run['id'],))[0]['status'] == 'completed'
    assert len(store.query("SELECT seq FROM events WHERE kind='timer.resumed'")) == 1
    assert not store.query('SELECT * FROM unit_timers')


@pytest.mark.parametrize('seconds', [0, -1, 301, True, '1', 1.5])
def test_timer_rejects_invalid_delays(seconds):
    from artorias_runtime.scheduler.waits import WaitArgs
    with pytest.raises(ValueError):
        WaitArgs(seconds=seconds)


@pytest.mark.parametrize('cancel,restart', [(False,False),(True,False),(False,True),(True,True)])
def test_background_execution_releases_worker(tmp_path, monkeypatch, cancel, restart):
    from artorias_runtime.scheduler import waits
    from artorias_device.tools.workspace_runner import DeviceRunner
    from artorias_shared.execution.workspace import execution_result

    clock = [1000]
    monkeypatch.setattr(waits, 'now_ms', lambda: clock[0])
    started = []
    release = asyncio.Event()

    async def launch(self, job, plan, tmp, *, deadline):
        started.append(job.execution_id)
        await release.wait()
        return dict(execution_result(status='succeeded', phase='execute'),
                    stdout_tail='done', exit_code=0)

    monkeypatch.setattr(DeviceRunner, 'launch', launch)
    store = Store(tmp_path/'app.sqlite')
    first = store.submit(store.session(), 'run code', 'first')['id']
    model = Model(disable_streaming=True, messages=iter([
        call('run_python', {'code': 'print(1)', 'timeout_seconds': 1800}, 'python'),
        finish_message('done'),
    ]))
    async def planner(payload):
        return Plan(kind='tasks', items=[plan_item(key='a', goal='run code')])
    engine = create_engine(tmp_path, store, model_factory=lambda: model)
    scheduler = Scheduler(store, TaskRuntime(tmp_path, store, engine, planner))

    async def drive():
        nonlocal store, scheduler, engine
        await scheduler.execute(store.claim())
        await scheduler.execute(store.claim())
        assert store.query('SELECT status FROM runs WHERE id=?',(first,))[0]['status'] == 'waiting'
        store.decide(first, 'approve')
        await scheduler.execute(store.claim())
        assert store.query('SELECT status FROM runs WHERE id=?',(first,))[0]['status'] == 'timer_waiting'
        assert len(started) == 1
        assert store.query('SELECT status FROM action_journal')[0]['status'] == 'waiting'
        second = store.submit(store.session(), 'other work', 'second')
        assert store.claim()['id'] == second['id']
        if restart:
            # The independently owned runner survives recreation of the Runtime
            # and its SQLite connection. The graph must retain the original ID.
            from artorias_runtime.tools.execution_service import ExecutionService
            runners = engine.execution_service.runners
            store = Store(tmp_path/'app.sqlite')
            service = ExecutionService(tmp_path, store, runners=runners)
            await service.recover(None)
            store.recover()
            engine = create_engine(tmp_path, store, model_factory=lambda:model, execution_service=service)
            scheduler = Scheduler(store, TaskRuntime(tmp_path,store,engine,planner))
        if cancel:
            scheduler.cancel(first)
            await engine.execution_service.reconcile_cancelled()
            assert not store.query('SELECT * FROM wait_conditions')
            assert not store.query('SELECT * FROM resource_leases WHERE holder IS NOT NULL')
            assert store.query('SELECT status FROM runs WHERE id=?',(first,))[0]['status'] == 'cancelled'
        else:
            clock[0] += 1000
            await scheduler.execute(store.claim())
            assert len(started) == 1
            release.set()
            runner = next(r for r in engine.execution_service.runners.values() if started[0] in r.active)
            await runner.active[started[0]]
            clock[0] += 1000
            await scheduler.execute(store.claim())
            await scheduler.execute(store.claim())
            assert store.query('SELECT status FROM runs WHERE id=?',(first,))[0]['status'] == 'completed'
            assert store.query('SELECT status FROM action_journal')[0]['status'] == 'returned'
            assert not store.query('SELECT * FROM resource_leases WHERE holder IS NOT NULL')
        assert len(started) == 1

    asyncio.run(drive())


def test_resource_lease_fences_previous_holder(tmp_path):
    from artorias_runtime.scheduler import resources
    store = Store(tmp_path/'app.sqlite')
    generation = resources.acquire(store, 'desktop:1', 'first', 10000)
    assert resources.valid(store, 'desktop:1', 'first', generation)
    assert resources.acquire(store, 'desktop:1', 'second', 10000) is None
    assert resources.release(store, 'desktop:1', 'first', generation)
    later = resources.acquire(store, 'desktop:1', 'second', 10000)
    assert later > generation
    assert not resources.release(store, 'desktop:1', 'first', generation)
    assert resources.valid(store, 'desktop:1', 'second', later)


def test_tool_budget_pauses_and_resumes(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_UNIT_TOOL_CALLS', '1')
    store = exercise(tmp_path, [
        call('project_list', {'path':'.'}, 'read'),
        finish_message('done'),
    ], expected='work_waiting')
    assert store.query('SELECT paused FROM execution_limits')[0]['paused'] == 1
    assert len(store.query('SELECT * FROM unit_tool_usage')) == 1
    from artorias_runtime.application.service import AssistantService
    step = store.query('SELECT * FROM execution_limits')[0]
    sid = store.query('SELECT session FROM runs')[0]['session']
    AssistantService(store).resume_execution(sid, step['step_id'], step['generation'], 10, 'continue')
    model = Model(disable_streaming=True, messages=iter([]))
    engine = create_engine(tmp_path, store, model_factory=lambda:model)
    scheduler = Scheduler(store, TaskRuntime(tmp_path,store,engine,None))
    async def drive():
        for _ in range(3):
            run=store.claim()
            if not run:
                break
            await scheduler.execute(run)
    asyncio.run(drive())
    assert store.query('SELECT status FROM runs')[0]['status'] == 'completed'


def test_repeated_reads_guard(tmp_path):
    from artorias_runtime.agent.execution_guard import ExecutionGuard
    from langchain_core.messages import ToolMessage
    store = Store(tmp_path/'app.sqlite')
    guard = ExecutionGuard(store, {'unit_id':'u'})
    for i in range(3):
        c = dict(name='project_list',args={'path':'.'},id=str(i))
        guard.before(c)
        guard.after(c,ToolMessage(content='same files',tool_call_id=str(i)))
    with pytest.raises(ValueError, match='连续三次'):
        guard.before(dict(name='project_list',args={'path':'.'},id='4'))
    guard.before(dict(name='project_list',args={'path':'other'},id='5'))


def test_unknown_resource_requires_explicit_reconciliation(tmp_path):
    from artorias_runtime.scheduler import resources
    from artorias_runtime.storage.executions import ExecutionRepository
    store = Store(tmp_path/'app.sqlite')
    sid = store.session()
    rid = store.submit(sid,'run code','first')['id']
    repo=ExecutionRepository(store)
    repo.install(dict(id='e',context=dict(session=sid,run=rid,task=None,call='call'),request_hash='hash'))
    repo.save('e','unknown',{'execution_status':'unknown'})
    resources.acquire(store,'workspace','e',1)
    assert resources.acquire(store,'workspace','other',1000) is None
    with pytest.raises(KeyError):
        resources.acknowledge_unknown(store,store.session(),'e')
    assert resources.acknowledge_unknown(store,sid,'e')['released'] == 1
    assert repo.get('e')['status'] == 'unknown'
    assert resources.acquire(store,'workspace','other',1000) is not None


def test_manual_pause_waiting_unit(tmp_path, monkeypatch):
    from artorias_runtime.scheduler import waits
    from artorias_runtime.application.service import pause_local_step, AssistantService
    monkeypatch.setattr(waits, 'now_ms', lambda: 1000)
    store = exercise(tmp_path, [call('wait_for_retry', {'seconds':1}, 'delay')], expected='timer_waiting')
    step = store.query('SELECT step_id FROM execution_limits')[0]['step_id']
    sid = store.query('SELECT session FROM runs')[0]['session']
    pause_local_step(store,sid,step)
    monkeypatch.setattr(waits, 'now_ms', lambda: 2000)
    assert store.claim() is None
    generation = store.query('SELECT generation FROM execution_limits')[0]['generation']
    AssistantService(store).resume_execution(sid,step,generation,10,'resume')
    assert store.claim()['unit_id']
