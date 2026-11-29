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
