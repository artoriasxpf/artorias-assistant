import asyncio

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


def exercise(path, replies, *, initial=None, expected="completed"):
    store = Store(path/'app.sqlite')
    store.submit(store.session(), '完成工作', 'request')
    model = Model(disable_streaming=True, messages=iter(replies))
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
    units = [dict(key=k,goal=k,output=k) for k in ['price','risk']]
    store = exercise(tmp_path, [
        call('propose_work_plan',dict(units=units,combine='汇总'),'p'),
        call('finish_work_unit',dict(result='价格'), 'a'),
        call('finish_work_unit',dict(result='风险'), 'b'),
        finish_message('报告')])
    assert len(store.query("SELECT * FROM execution_units WHERE status='done' AND name!='root'"))==2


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
