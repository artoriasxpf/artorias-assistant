from task_fixtures import drive_scheduler
from task_fixtures import plan_item, finish_message, deliver, structured_reply
from artorias_device.storage.journal import SQLiteWorkspaceJournal
import asyncio
import json
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from artorias_runtime.storage.sqlite import Store
from artorias_local_app.bootstrap import create_engine as DeepAgentRuntime
from artorias_device.workspace.local_workspace import DeviceWorkspaceFiles

class FakeModel(GenericFakeChatModel):
    def bind_tools(self,tools,**kwargs):return self


@pytest.mark.parametrize(('setting', 'enabled'), [(None, False), ('0', False), ('1', True)])
def test_subagent_environment_switch(tmp_path, monkeypatch, setting, enabled):
    if setting is None:
        monkeypatch.delenv('ARTORIAS_ENABLE_SUBAGENTS', raising=False)
    else:
        monkeypatch.setenv('ARTORIAS_ENABLE_SUBAGENTS', setting)
    offered = set()

    class ToolProbe(FakeModel):
        def bind_tools(self, tools, **kwargs):
            offered.update(tool.name for tool in tools)
            return self

    store = Store(tmp_path/'app.sqlite')
    store.submit(store.session(), '检查工具', 'key')
    model = ToolProbe(messages=iter([AIMessage(content='完成')]), disable_streaming=True)
    runtime = DeepAgentRuntime(tmp_path, store, model_factory=lambda: model)

    async def execute():
        return [event async for event in runtime.execute(store.claim())]

    assert asyncio.run(execute())[-1] == ('assistant.final', {'text': '完成'})
    assert 'project_read' in offered
    assert ('task' in offered) is enabled

class StreamingToolModel(FakeModel):
    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        response = self._generate(messages, stop, run_manager, **kwargs).generations[0].message
        if not response.tool_calls:
            yield ChatGenerationChunk(message=AIMessageChunk(content=response.content))
            return
        call = response.tool_calls[0]
        arguments = json.dumps(call['args'])
        for chunk in (
            {'name':call['name'], 'id':call['id'], 'args':'', 'index':0},
            {'name':None, 'id':None, 'args':arguments[:1], 'index':0},
            {'name':None, 'id':None, 'args':arguments[1:], 'index':0},
        ):
            yield ChatGenerationChunk(message=AIMessageChunk(content='',tool_call_chunks=[chunk]))

def test_real_deepagents_tool_loop(tmp_path,monkeypatch):
    import artorias_runtime.agent.service as rt
    model=StreamingToolModel(messages=iter([AIMessage(content='',tool_calls=[{'name':'project_write','args':{'path':'hello.py','content':'print(42)'},'id':'call_1','type':'tool_call'}]),AIMessage(content='文件已生成')]))
    monkeypatch.setattr(rt,'create_model',lambda **_: model)
    db=Store(tmp_path/'app.sqlite');sid=db.session();db.submit(sid,'写代码','k');run=db.claim()
    async def execute():return [e async for e in DeepAgentRuntime(tmp_path,db).execute(run)]
    events=asyncio.run(execute())
    assert events[-1]==('assistant.final',{'text':'文件已生成'})
    tool_events=[(kind,payload['name'],payload['call_id']) for kind,payload in events if kind.startswith('tool.')]
    assert tool_events==[('tool.call','project_write','call_1'),('tool.result','project_write','call_1')]
    assert next(payload['args'] for kind,payload in events if kind=='tool.call')=={'path':'hello.py','content':'print(42)'}
    assert DeviceWorkspaceFiles(tmp_path/'blobs',SQLiteWorkspaceJournal(db.path),sid,run['id']).read('hello.py')=='print(42)'

def test_web_job_completion(tmp_path):
    import time
    from fastapi.testclient import TestClient
    from artorias_local_app.main import create_app
    class FakeRuntime:
        def __init__(self,*args):pass
        async def execute(self,run):yield 'assistant.final',{'text':'hello'}
    with TestClient(create_app(tmp_path,FakeRuntime)) as client:
        assert client.get('/api/sessions').status_code==401
        headers={'x-artorias-token':client.get('/bootstrap').json()['token']}
        sid=client.post('/api/sessions',headers=headers).json()['id']
        response=client.post(f'/api/sessions/{sid}/messages',headers=headers,json={'text':'hi','request_key':'one'})
        assert response.status_code==200
        db=Store(tmp_path/'app.sqlite')
        for _ in range(50):
            if db.query('SELECT status FROM runs')[0]['status']=='completed' and db.events(sid,0)[-1]['kind']=='run.completed':break
            time.sleep(.02)
        assert db.query('SELECT status FROM runs')[0]['status']=='completed'
        assert db.events(sid,0)[-1]['kind']=='run.completed'

def test_followup_saves_previous_delivery_without_reopening_files(tmp_path, monkeypatch):
    from artorias_local_app.bootstrap import create_workspace
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.tasks.models import Item, Plan
    from artorias_runtime.tasks.repository import TaskRepository

    monkeypatch.setenv('ARTORIAS_WORKSPACE','')
    store=Store(tmp_path/'app.sqlite')
    sid=store.session()
    store.submit(sid,'扫描原目录','scan')
    scan=store.claim()
    repo=TaskRepository(store)
    repo.install(scan,Plan(kind='tasks',items=[plan_item(key='scan',goal='扫描原目录')]),[])
    source=store.query('SELECT * FROM task_steps')[0]
    summary='原始报告：只保留这份已经交付的摘要。'
    deliver(repo,scan,source,summary)
    store.finish(scan,'completed',summary)
    store.submit(sid,'把上面的摘要保存到原目录','save')
    save=store.claim()

    class FollowupModel(FakeModel):
        def _generate(self, messages, *args, **kwargs):
            assert any(summary in str(message.content) and 'source_results' in str(message.content) for message in messages)
            return super()._generate(messages,*args,**kwargs)

    model=FollowupModel(disable_streaming=True,messages=iter([
        AIMessage(content='',tool_calls=[{'name':'project_write','args':{'path':'summary.md','content':summary},'id':'write'}]),
        finish_message('已保存摘要'),
    ]))
    async def planner(_):
        return Plan(kind='tasks',items=[plan_item(key='save',goal='保存已有摘要',relation='followup',task_id=source['task'])])

    runtime=TaskRuntime(tmp_path,store,engine=DeepAgentRuntime(tmp_path,store,model_factory=lambda:model),planner=planner)
    asyncio.run(drive_scheduler(Scheduler(store,runtime), save))
    calls=[json.loads(event['payload'])['name'] for event in store.events(sid,0) if event['kind']=='tool.call']
    assert calls==['project_write','finish_step']
    assert create_workspace(store,sid,save['id']).read('summary.md')==summary


def test_approval_reject_resume(tmp_path,monkeypatch):
    import artorias_runtime.agent.service as rt
    replies=iter([AIMessage(content='',tool_calls=[{'name':'run_python','args':{'path':'x.py'},'id':'code1','type':'tool_call'}]),AIMessage(content='已取消运行')])
    requests = []

    class ResumeProbe(FakeModel):
        def _generate(self, messages, *args, **kwargs):
            requests.append(messages)
            return super()._generate(messages, *args, **kwargs)

    model = ResumeProbe(disable_streaming=True, messages=replies)
    monkeypatch.setattr(rt,'create_model',lambda **_: model)
    db = Store(tmp_path / 'app.sqlite')
    sid = db.session()
    db.submit(sid, 'earlier question', 'prior')
    db.finish(db.claim(), 'completed', 'earlier answer')
    db.submit(sid, '运行', 'k')
    run = db.claim()
    from functools import partial
    from artorias_local_app.bootstrap import create_workspace
    from artorias_runtime.tools.execution_service import ExecutionService
    from artorias_runtime.tools.registry import build_tools
    from task_fixtures import InPlaceRunner

    ws = create_workspace(db, sid, run['id'])
    ws.write('x.py','print(42)',expected=None)
    runner = InPlaceRunner(tmp_path)
    execution = ExecutionService(tmp_path, db, runners={('device_fs', ws.catalog.device_id): runner})
    engine = DeepAgentRuntime(tmp_path, db, tool_factory=partial(build_tools, execution_service=execution))
    async def collect(r):return [e async for e in engine.execute(r)]
    first=asyncio.run(collect(run));assert first[-1][0]=='approval.requested'
    request=first[-1][1]['requests'][0]
    assert request['request_id'] and request['key']=='code_execution'
    db.finish(run,'waiting',approval={**first[-1][1],'task_id':'task-123'})
    seq=db.events(sid,0)[-1]['seq']
    with __import__('pytest').raises(ValueError):db.decide(run['id'],'reject',seq-1)
    db.decide(run['id'],'reject',seq)
    decision=db.events(sid,0)[-1]
    assert decision['kind']=='approval.decided'
    assert json.loads(decision['payload'])=={
        'decision':'reject','task_id':'task-123','request_seq':seq,
        'requests':[{'request_id':request['request_id'],'key':'code_execution','kind':'code_execution'}],
    }
    with __import__('pytest').raises(ValueError):db.decide(run['id'],'approve')
    resumed=db.claim();assert resumed['id']==run['id']
    engine = DeepAgentRuntime(tmp_path, db, tool_factory=partial(build_tools, execution_service=execution))
    second=asyncio.run(collect(resumed));assert second[-1][0]=='assistant.final'
    assert not any(kind=='tool.call' for kind,_ in second)
    original, resumed_request = requests
    for messages in (original, resumed_request):
        assert [m.name for m in messages].count('artorias_workspace') == 1
        assert [m.name for m in messages].count('artorias_file_guidance') == 1
        assert all(m.name != 'artorias_task_snapshot' for m in messages)
        humans = [m.content for m in messages if m.type == 'human']
        assert len(humans) == 2 and humans[0].endswith('earlier question') and humans[1] == '运行'
        assert sum(m.type == 'ai' and m.text.endswith('earlier answer') for m in messages) == 1
    assert [m.tool_call_id for m in resumed_request if m.type == 'tool'] == ['code1']


def test_invalid_finish_step_repairs_without_reexecuting_tools(tmp_path):
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.tasks.models import Criterion, Plan

    initial = finish_message("草稿")
    del initial.tool_calls[0]["args"]["final_text"]
    final = structured_reply({
        "final_text": "最终正文",
        "step_outcome": "partial",
        "criterion_claims": [{"id": "C1", "claim": "met", "reason": "正文已交付"}],
    })

    class RepairModel(FakeModel):
        def _generate(self, messages, *args, **kwargs):
            response = super()._generate(messages, *args, **kwargs)
            if response.generations[0].message is final:
                assert "final_text" in messages[-1].content
                assert any("生成报告" in message.text for message in messages)
                assert any(message.type == "tool" and message.tool_call_id == "write-report" for message in messages)
                assert [message.type for message in messages].count("system") == 1
                assert messages[0].type == "system"
            return response

    write = AIMessage(content="", tool_calls=[{
        "name": "project_write", "args": {"path": "report.md", "content": "草稿"}, "id": "write-report",
    }])
    model = RepairModel(disable_streaming=True, messages=iter([write, initial, final]))

    async def planner(_):
        item = plan_item("a", "生成报告")
        item.initial_requirements.criteria = [Criterion(text="提供正文")]
        return Plan(kind="tasks", items=[item])

    store = Store(tmp_path / "app.sqlite")
    session = store.session()
    store.submit(session, "生成报告", "run")
    run = store.claim()
    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: model)
    asyncio.run(drive_scheduler(Scheduler(store, TaskRuntime(tmp_path, store, engine, planner)), run))
    assert store.query("SELECT status FROM runs")[0]["status"] == "completed"
    step = store.query("SELECT status,result,result_json FROM task_steps")[0]
    assert step["status"] == "delivered" and step["result"] == "最终正文"
    assert json.loads(step["result_json"])["submitted"]["step_outcome"] == "completed"
    task = store.query("SELECT status,progress,execution_count FROM tasks")[0]
    assert task["execution_count"] == 1
    assert task["status"] == "needs_review"
    assert json.loads(task["progress"])["assessment_heads"]["C1"]["claim"] == "met"
    calls = [json.loads(event["payload"]) for event in store.events(session, 0) if event["kind"] == "tool.call"]
    assert sum(call["name"] == "project_write" for call in calls) == 1
    repairs = store.query("SELECT payload FROM events WHERE kind='tool.argument_repair'")
    repaired, = [json.loads(event["payload"]) for event in repairs]
    assert repaired["status"] == "repaired"
    assert repaired["call_id"] == initial.tool_calls[0]["id"]


def test_exhausted_finish_repairs_preserve_pending_and_summary(tmp_path):
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.tasks.models import Criterion, Plan

    model = FakeModel(disable_streaming=True, messages=iter([
        AIMessage(content="仅回复了正文，没有调用工具"),
        structured_reply({"final_text": "有正文，缺自评", "step_outcome": "completed"}),
        structured_reply({"final_text": "依然缺自评", "step_outcome": "completed"}),
    ]))
    store = Store(tmp_path / "app.sqlite")
    session = store.session()
    store.submit(session, "生成报告", "run")
    run = store.claim()
    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: model)
    runtime = TaskRuntime(tmp_path, store, engine)
    item = plan_item("a", "生成报告")
    item.initial_requirements.criteria = [Criterion(text="提供正文")]
    runtime.repo.install(run, Plan(kind="tasks", items=[item]), [])
    query = "SELECT status,progress,summary,execution_count FROM tasks"
    baseline = store.query(query)
    assert json.loads(baseline[0]["progress"])["assessment_heads"]["C1"]["verdict"] == "pending"

    asyncio.run(drive_scheduler(Scheduler(store, runtime), run))

    assert store.query("SELECT status FROM runs")[0]["status"] == "failed"
    step = store.query("SELECT status,result_json FROM task_steps")[0]
    assert step["status"] == "failed"
    assert not step["result_json"]
    assert not store.query("SELECT id FROM task_criterion_assessments")
    assert store.query(query) == baseline
    repairs = [
        json.loads(event["payload"]) for event in store.events(session, 0)
        if event["kind"] == "model.started"
    ]
    assert sum(request["stage"] == "step_repair" for request in repairs) == 2


def test_finish_step_logs_each_failed_json_repair(tmp_path):
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.tasks.models import Plan

    class FakeJSONModel(FakeModel):
        structured_output_mode: str = "json_object"

    malformed = '{"final_text": "' + 'a' * 2000
    model = FakeJSONModel(disable_streaming=True, messages=iter([
        AIMessage(content="仅回复了正文"),
        AIMessage(content=malformed),
        AIMessage(content='["不是对象"]'),
    ]))
    store = Store(tmp_path / "app.sqlite")
    session = store.session()
    store.submit(session, "生成报告", "run")
    run = store.claim()
    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: model)
    runtime = TaskRuntime(tmp_path, store, engine)
    runtime.repo.install(run, Plan(kind="tasks", items=[plan_item("a", "生成报告")]), [])

    asyncio.run(drive_scheduler(Scheduler(store, runtime), run))

    events = store.events(session, 0)
    failures = [json.loads(event["payload"]) for event in events
                if event["kind"] == "task.submission_repair.failed"]
    first, second = failures
    assert store.query("SELECT status FROM runs")[0]["status"] == "failed"
    assert [event["attempt"] for event in failures] == [1, 2]
    assert [event["error_code"] for event in failures] == ["invalid_structured_json", "invalid_structured_output"]
    assert all(event["mode"] == "json_object" and event["failure_stage"] == "decode" for event in failures)
    assert first["output_chars"] == len(malformed)
    assert len(first["output_head"]) == len(first["output_tail"]) == 600
    assert first["json_error"]["line"] == 1
    assert second["output_preview"] == '["不是对象"]'
    requests = [json.loads(event["payload"]) for event in events if event["kind"] == "model.started"]
    assert [event["request_id"] for event in failures] == [
        request["request_id"] for request in requests if request["stage"] == "step_repair"
    ]


def test_invalid_finish_step_gets_one_repair_and_no_missing_submission_fallback(tmp_path):
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.tasks.models import Criterion, Plan

    model = FakeModel(disable_streaming=True, messages=iter([
        AIMessage(content="", tool_calls=[{
            "name": "finish_step", "args": {"step_outcome": "partial"}, "id": "incomplete",
        }]),
        structured_reply({"step_outcome": "partial", "final_text": "有正文，缺自评"}),
    ]))
    store = Store(tmp_path / "app.sqlite")
    session = store.session()
    store.submit(session, "生成报告", "run")
    run = store.claim()
    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: model)

    async def planner(_):
        item = plan_item("a", "生成报告")
        item.initial_requirements.criteria = [Criterion(text="提供正文")]
        return Plan(kind="tasks", items=[item])

    runtime = TaskRuntime(tmp_path, store, engine, planner)
    runtime.repo.install(run, asyncio.run(planner({})), [])
    summary = store.query("SELECT summary FROM tasks")[0]["summary"]
    asyncio.run(drive_scheduler(Scheduler(store, runtime), run))
    assert store.query("SELECT status FROM runs") == [{"status": "failed"}]
    assert not store.query("SELECT * FROM task_criterion_assessments")
    task, = store.query("SELECT progress,summary,execution_count FROM tasks")
    assert task["summary"] == summary
    assert task["execution_count"] == 0
    assert json.loads(task["progress"])["assessment_heads"]["C1"]["verdict"] == "pending"
    stages = [json.loads(event["payload"])["stage"] for event in store.events(session, 0)
              if event["kind"] == "model.started"]
    assert stages == ["agent", "tool_argument_repair"]


def test_missing_step_second_candidate_preserves_final_text_and_valid_claim(tmp_path):
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.tasks.models import Plan

    first_claim = dict(id="C1", claim="met", reason="检查了原始清单")
    first = dict(final_text="现有清单已核对，报价尚未交付。", step_outcome="partial",
                 criterion_claims=[first_claim])
    second = dict(final_text="意外重写的正文", step_outcome="completed", criterion_claims=[
        dict(id="C2", claim="unmet", reason="尚无报价"), dict(first_claim, reason="意外改写")])
    model = FakeModel(disable_streaming=True, messages=iter([
        AIMessage(content="已有阶段性结论"), structured_reply(first), structured_reply(second)]))
    store = Store(tmp_path / "app.sqlite")
    store.submit(store.session(), "核对清单并报价", "run")
    run = store.claim()
    runtime = TaskRuntime(tmp_path, store, DeepAgentRuntime(tmp_path, store, model_factory=lambda: model))
    item = plan_item("a", "核对清单并报价", criteria=["核对", "报价"])
    runtime.repo.install(run, Plan(kind="tasks", items=[item]), [])
    asyncio.run(drive_scheduler(Scheduler(store, runtime), run))
    row, = store.query("SELECT result,result_json FROM task_steps")
    assert row["result"] == first["final_text"]
    submitted = json.loads(row["result_json"])["submitted"]
    assert submitted["step_outcome"] == "partial"
    assert {claim["id"]: claim["reason"] for claim in submitted["criterion_claims"]} == {
        "C1": first_claim["reason"], "C2": "尚无报价",
    }
