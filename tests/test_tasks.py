from artorias_runtime.tasks.models import GroupedPlan
from task_fixtures import PlannerModelStub
from task_fixtures import plan_item, submission, finish_message
from artorias_device.storage.journal import SQLiteWorkspaceJournal
import asyncio
import json
import pytest
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.service import TaskRepository, ContextBuilder, TaskRuntime, Plan, Item

def setup(tmp_path):
    db=Store(tmp_path/'app.sqlite');sid=db.session();db.submit(sid,'创建框架并写说明','one');return db,db.claim()

def test_validation_atomic(tmp_path):
    db,r=setup(tmp_path);repo=TaskRepository(db)
    for items in [[plan_item(key='a',goal='x',depends_on=['b'])], [plan_item(key='a',goal='x',relation='continue',task_id='foreign')]]:
        with pytest.raises(ValueError):repo.install(r,Plan(kind='tasks',items=items),[])
    assert not db.query('SELECT * FROM task_plans')

def test_invalid_criterion_references_are_logged_after_rollback(tmp_path, caplog):
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.models import LocalReview

    db, run = setup(tmp_path)
    item = plan_item(key='read-docs', goal='读取文档', criteria=['完成目录摘要'])
    plan = Plan(kind='tasks', items=[item])
    item.step_spec.criterion_refs = ['C1', 'C99']
    item.step_spec.local_reviews = [LocalReview(key='C1',text='另一个标准')]

    async def planner(_):
        return plan

    runtime = TaskRuntime(tmp_path, db, engine=object(), planner=planner)
    asyncio.run(Scheduler(db, runtime).execute(run))
    assert not db.query('SELECT * FROM task_plans')
    assert not db.query('SELECT * FROM task_steps')
    assert not db.query('SELECT * FROM tasks')
    event = db.events(run['session'], 0)[-1]
    assert event['kind'] == 'run.failed'
    payload = json.loads(event['payload'])
    assert payload['details'] == {
        'stage': 'plan_install',
        'code': 'invalid_criterion_reference',
        'step_key': 'read-docs',
        'effective_criterion_ids': ['C1'],
        'issues': [
            {'field': 'step_spec.criterion_refs', 'reason': 'unknown_id', 'ids': ['C99']},
            {'field': 'step_spec.local_reviews', 'reason': 'conflicting_criterion_id', 'ids': ['C1']},
        ],
    }
    assert 'read-docs' in payload['error'] and 'C99' in payload['error']
    assert 'task.plan.install_failed' in caplog.text and run['id'] in caplog.text

def test_resume_dependencies_and_original_input(tmp_path):
    db,r=setup(tmp_path);calls=[]
    async def planner(payload):
        return GroupedPlan(kind='tasks', tasks=[{'initial_requirements': {'goal': '创建框架并写说明'}, 'steps': [
            {'key': 'b', 'step_spec': {'goal': '说明'}, 'depends_on': ['a']},
            {'key': 'a', 'step_spec': {'goal': '框架'}},
        ]}])
    class Engine:
        async def execute(self, run):
            calls.append(run)
            if run['thread_id'].endswith(':b') and not run.get('decision'):
                yield 'approval.requested',{'requests':[]};return
            yield 'step.submitted', submission(run['task_context']['execution_scope']['goal']).model_dump()
            yield 'assistant.final', {'text':run['task_context']['execution_scope']['goal']}
    runtime=TaskRuntime(tmp_path,db,Engine(),planner)
    async def collect(run):return [e async for e in runtime.execute(run)]
    first=asyncio.run(collect(r));assert first[-1][0]=='approval.requested'
    assert calls[0]['input']==r['input']
    assert calls[1]['task_context']['dependency_results']==[{'key':'a','preview':'框架','result_ref':{'run_id':r['id'],'step_key':'a'}}]
    db.finish(r,'waiting');db.decide(r['id'],'approve')
    second=asyncio.run(collect(db.claim()))
    assert second[-1][1]['text']=='说明'
    assert len(calls)==3
    assert all(x['status']=='needs_review' for x in db.query('SELECT * FROM tasks'))
    assert len(db.query('SELECT * FROM context_snapshots'))==2

def test_refine_reuses_goal_and_context_budget(tmp_path):
    db,r=setup(tmp_path);repo=TaskRepository(db)
    repo.install(r,Plan(kind='tasks',items=[plan_item(key='a',goal='设计整个项目')]),[])
    task=db.query('SELECT * FROM tasks')[0]
    db.finish(r,'completed','框架已设计')
    db.submit(r['session'],'细化各模块','two');r2=db.claim()
    repo.install(r2,Plan(kind='tasks',items=[plan_item(key='b',goal='细化模块',relation='refine',task_id=task['id'])]),repo.candidates(r['session'],'细化各模块'))
    step=db.query('SELECT * FROM task_steps WHERE run=?',(r2['id'],))[0]
    body=ContextBuilder(repo).build(r2,step)
    assert body['task']['goal']=='设计整个项目'
    assert body['execution_scope']['goal']=='细化模块'
    assert body['history']
    assert len(db.query('SELECT * FROM tasks'))==1
    assert repo.candidates(db.session(),'项目')==[]

def test_two_tasks_with_actual_deepagents(tmp_path, monkeypatch):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    import artorias_runtime.agent.service as module
    from artorias_device.workspace.local_workspace import DeviceWorkspaceFiles
    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):return self
    model=Model(disable_streaming=True,messages=iter([
        AIMessage(content='',tool_calls=[{'name':'project_write','args':{'path':'a.txt','content':'A'},'id':'a','type':'tool_call'}]),
        finish_message('A written. This step cannot write B.'),
        AIMessage(content='',tool_calls=[{'name':'project_write','args':{'path':'b.txt','content':'B'},'id':'b','type':'tool_call'}]),
        finish_message('B written'),
        AIMessage(content='已写入 a.txt 和 b.txt。')]))
    monkeypatch.setattr(module,'create_model',lambda **_: model)
    db,r=setup(tmp_path)
    async def planner(payload):
        return GroupedPlan(kind='tasks', tasks=[{'initial_requirements': {'goal': '写两个文件'}, 'steps': [
            {'key': 'a', 'step_spec': {'goal': '写 A'}},
            {'key': 'b', 'step_spec': {'goal': '写 B'}, 'depends_on': ['a']},
        ]}])
    from artorias_local_app.bootstrap import create_engine
    runtime=TaskRuntime(tmp_path,db,engine=create_engine(tmp_path,db),planner=planner)
    async def collect():return [event async for event in runtime.execute(r)]
    events=asyncio.run(collect())
    assert events[-1][1]['text']=='已写入 a.txt 和 b.txt。'
    assert [p['text'] for kind, p in events if kind=='task.delivered']==[
        'A written. This step cannot write B.', 'B written',
    ]
    assert [p['stage'] for kind, p in (
        (row['kind'], json.loads(row['payload'])) for row in db.events(r['session'],0)
    ) if kind == 'model.started'][-1] == 'final_reply'
    ws=DeviceWorkspaceFiles(tmp_path/'blobs',SQLiteWorkspaceJournal(db.path),r['session'],r['id'])
    assert ws.read('a.txt')=='A' and ws.read('b.txt')=='B'

def test_essential_budget_fails_without_snapshot(tmp_path):
    db,r=setup(tmp_path);repo=TaskRepository(db)
    repo.install(r,Plan(kind='tasks',items=[plan_item(key='a',goal='goal')]),[])
    step=db.query('SELECT * FROM task_steps')[0]
    with pytest.raises(ValueError):ContextBuilder(repo,budget=10).build(r,step)
    assert not db.query('SELECT * FROM context_snapshots')


def test_planner_retries_null_patch_with_field_feedback(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage
    from artorias_runtime.tasks import planner as module

    db,run=setup(tmp_path)
    calls=[]
    replies=iter([
        '{"kind":"tasks","tasks":[{"initial_requirements":{"goal":"example"},"steps":[{"key":"a","step_spec":{"goal":"example"}}],"task_patch":null}]}',
        '{"kind":"tasks","tasks":[{"initial_requirements":{"goal":"example"},"steps":[{"key":"a","step_spec":{"goal":"example"}}],"task_patch":{"operations":[]}}]}',
    ])

    class Model(PlannerModelStub):
        structured_output_mode = "json_object"

        async def ainvoke(self, messages, **kwargs):
            calls.append(messages)
            return AIMessage(content=next(replies))

    monkeypatch.setattr(module,'create_model',lambda **_: Model())
    plan=asyncio.run(module.TaskPlanner(db).plan(run,[]))
    assert plan.items[0].task_patch.operations==[]
    assert len(calls)==2
    assert calls[0][1]==calls[1][1]
    assert 'tasks[0].task_patch' in calls[1][0]['content']
    assert [event['kind'] for event in db.events(run['session'],0)][-4:]==[
        'model.started','model.finished','model.started','model.finished',
    ]


def test_planner_stops_after_two_invalid_outputs(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks import planner as module

    db,run=setup(tmp_path)
    calls=[]
    replies=iter([
        'not-json',
        '{"kind":"tasks","tasks":[{"initial_requirements":{"goal":"example"},"steps":[{"key":"a","step_spec":{"goal":"example"}}],'
        '"task_patch":{"expected_revision":"1","unexpected":true}}]}',
    ])

    class Model(PlannerModelStub):
        structured_output_mode = "json_object"

        async def ainvoke(self, messages, **kwargs):
            calls.append(messages)
            return AIMessage(content=next(replies))

    monkeypatch.setattr(module,'create_model',lambda **_: Model())
    asyncio.run(Scheduler(db,TaskRuntime(tmp_path,db,engine=object())).execute(run))
    assert len(calls)==2
    assert '必须返回有效的 JSON 对象' in calls[1][0]['content']
    assert not db.query('SELECT * FROM task_plans')
    assert not db.query('SELECT * FROM task_steps')
    event=db.events(run['session'],0)[-1]
    assert event['kind']=='run.failed'
    error=json.loads(event['payload'])['error']
    assert 'tasks[0].task_patch.expected_revision' in error
    assert 'tasks[0].task_patch.unexpected' in error
    failures = db.query('SELECT stage,raw_output,errors FROM task_plan_failures WHERE run=? ORDER BY id', (run['id'],))
    assert [failure['stage'] for failure in failures] == ['structured_output', 'plan_validation']
    assert failures[0]['raw_output'] == 'not-json'
    assert json.loads(failures[0]['errors'])['code'] == 'invalid_structured_json'
    assert 'unexpected' in failures[1]['raw_output']


def test_deepseek_planner_requests_json_and_retries_blank_content(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage
    from artorias_runtime.model_provider.deepseek import DeepSeekChatModel
    from artorias_runtime.model_provider.factory import create_model
    from artorias_runtime.model_provider.settings import ModelSettings
    from artorias_runtime.tasks import planner as module

    db, run = setup(tmp_path)
    model = create_model(ModelSettings('deepseek', 'deepseek-flash', 'test-key',
                                       'https://api.deepseek.com'), store=db)
    replies = iter([
        AIMessage(content='   ', response_metadata={'finish_reason': 'stop'}),
        AIMessage(content='{"kind":"clarify","question":"要处理哪个目录？"}'),
    ])
    calls = []

    async def invoke(self, messages, config=None, **kwargs):
        calls.append((messages, kwargs))
        return next(replies)

    monkeypatch.setattr(DeepSeekChatModel, 'ainvoke', invoke)
    monkeypatch.setattr(module, 'create_model', lambda **_: model)
    assert asyncio.run(module.TaskPlanner(db).plan(run, [])).kind == 'clarify'
    assert [kwargs['response_format'] for _, kwargs in calls] == [{'type': 'json_object'}] * 2
    assert '模型返回的正文为空' in calls[1][0][0]['content']


def test_planner_accepts_single_fenced_json_and_reports_truncation(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage
    from artorias_runtime.tasks import planner as module

    db, run = setup(tmp_path)
    calls = []
    replies = iter([
        AIMessage(content='{"kind":"tasks",', response_metadata={'finish_reason': 'length'}),
        AIMessage(content='规划如下\n```json\n{"kind":"chat"}\n```\n'),
    ])

    class Model(PlannerModelStub):
        structured_output_mode = "json_object"

        async def ainvoke(self, messages, **kwargs):
            calls.append(messages)
            return next(replies)

    monkeypatch.setattr(module, 'create_model', lambda **_: Model())
    assert asyncio.run(module.TaskPlanner(db).plan(run, [])).kind == 'chat'
    assert '模型输出达到长度上限' in calls[1][0]['content']
    assert len(calls) == 2


def test_single_step_internal_references_are_composed_for_user(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    import artorias_runtime.agent.service as module

    draft = '## 设计目标（C1）\nR1：避免重复执行。根据 K3 完成读取。'

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    model = Model(disable_streaming=True, messages=iter([
        finish_message(draft),
        AIMessage(content='方案按回合保存执行状态，恢复时可避免重复执行。'),
    ]))
    monkeypatch.setattr(module, 'create_model', lambda **_: model)
    db, run = setup(tmp_path)

    async def planner(_):
        return Plan(kind='tasks', items=[plan_item(key='explain', goal='解释设计')])

    runtime = TaskRuntime(tmp_path, db, planner=planner)

    async def collect():
        return [item async for item in runtime.execute(run)]

    events = asyncio.run(collect())
    assert events[-1] == ('assistant.final', {'text': '方案按回合保存执行状态，恢复时可避免重复执行。'})
    assert db.query('SELECT result FROM task_steps')[0]['result'] == draft
