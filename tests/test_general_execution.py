import asyncio
import json

from langchain_core.messages import AIMessage
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

from artorias_local_app.bootstrap import create_engine
from artorias_server.scheduler.service import Scheduler
from artorias_server.tasks.executor import TaskRuntime
from artorias_server.tasks.models import Plan
from task_fixtures import plan_item, finish_message
from artorias_server.storage.sqlite import Store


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
    from artorias_server.sse.timeline import page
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
    from artorias_server.work.models import WorkProposal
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
    from artorias_server.work import repository as work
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
    from artorias_server.work import repository as work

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
    store = exercise(tmp_path, [AIMessage(content='已整理'), finish_message('已补交')])
    assert store.query('SELECT calls FROM execution_runs ORDER BY rowid') == [{'calls': 1}, {'calls': 1}]


def test_root_plan_review_uses_text_size_once_across_attempts(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_WORK_ATTEMPT_CALLS', '2')
    monkeypatch.setenv('ARTORIAS_REQUEST_MAX_BYTES', '32000')
    root = tmp_path / 'workspaces' / 'default'
    root.mkdir(parents=True)
    (root / 'a.txt').write_text('a' * 65000)
    received = []
    generate = Model._generate

    def capture(self, messages, *args, **kwargs):
        received.append(any('适合拆分时，单独调用 propose_work_plan' in message.text
                            for message in messages if message.type == 'system'))
        return generate(self, messages, *args, **kwargs)

    monkeypatch.setattr(Model, '_generate', capture)
    store = exercise(tmp_path, [
        call('project_inventory', {'root': '.'}, 'inventory'),
        call('project_read', {'path': 'a.txt'}, 'read-first'),
        call('project_read', {'path': 'a.txt'}, 'repeat'),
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
