import asyncio
import json

from langchain_core.messages import AIMessage

from artorias_runtime.agent.service import DeepAgentRuntime
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks import planner
from artorias_runtime.tasks.conversation import ConversationEntry
from artorias_runtime.tasks.executor import TaskRuntime
from task_fixtures import drive_scheduler, finish_message, structured_reply
from test_runtime import FakeModel


class ConversationModel(FakeModel):
    structured_output_mode: str = 'json_object'


def tool_call(name, **args):
    return AIMessage(content='', tool_calls=[{'id': name, 'name': name, 'args': args}])


def test_conversation_answers_or_reads_history_without_planning(tmp_path, monkeypatch):
    store = Store(tmp_path/'main.sqlite')
    session = store.session()
    store.submit(session, 'What is 2 + 2?', 'first')
    first = store.claim()

    def unexpected_planner(**_):
        raise AssertionError('Conversation must not call Planner for an answer')

    monkeypatch.setattr(planner, 'create_model', unexpected_planner)
    first_model = ConversationModel(disable_streaming=True, messages=iter([AIMessage(content='4')]))

    def no_workspace(_):
        raise AssertionError('The conversation graph must not open a workspace')

    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: first_model, workspace_factory=no_workspace)
    runtime = TaskRuntime(tmp_path, store, engine)
    asyncio.run(drive_scheduler(Scheduler(store, runtime), first))
    assert [row['content'] for row in store.query("SELECT content FROM messages WHERE role='assistant'")] == ['4']
    assert sum(event['kind'] == 'model.started' for event in store.events(session, 0)) == 1
    assert not store.query('SELECT run FROM task_plans')

    answer_ref = store.query("SELECT id FROM messages WHERE role='assistant'")[0]['id']
    model = ConversationModel(disable_streaming=True, messages=iter([
        tool_call('read_interaction', message_ref=answer_ref), AIMessage(content='I previously answered 4.'),
    ]))
    engine.model_factory = lambda: model
    store.submit(session, 'What did you answer?', 'second')
    second = store.claim()
    asyncio.run(drive_scheduler(Scheduler(store, runtime), second))
    assert not store.query('SELECT run FROM task_plans')
    result = [json.loads(event['payload']) for event in store.events(session, 0) if event['kind'] == 'tool.result']
    assert any(item['name'] == 'read_interaction' and answer_ref in str(item['content']) for item in result)
    assert store.query("SELECT content FROM messages WHERE run=? AND role='assistant'", (second['id'],))[0]['content'] == 'I previously answered 4.'


def test_persisted_handoff_is_resumed_and_installed_once(tmp_path, monkeypatch):
    store = Store(tmp_path/'main.sqlite')
    session = store.session()
    store.submit(session, 'Earlier topic', 'prior')
    prior = store.claim()
    store.finish(prior, 'completed', 'Earlier answer')
    source = store.query("SELECT id FROM messages WHERE role='assistant'")[0]['id']
    store.submit(session, 'Prepare a report based on that', 'work')
    run = store.claim()
    first_model = ConversationModel(disable_streaming=True, messages=iter([
        AIMessage(content='', tool_calls=[{
            'id': 'invalid-plan', 'name': 'plan_task',
            'args': {'request': 'Prepare a report', 'source_refs': [{'kind': 'message', 'ref': 'missing'}]},
        }]),
        tool_call('plan_task', request='Prepare a report', source_refs=[{'kind': 'message', 'ref': source}]),
    ]))
    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: first_model)
    runtime = TaskRuntime(tmp_path, store, engine)
    entry = ConversationEntry(store, run)

    async def submit_before_worker_restart():
        return [event async for event in engine.converse(run, entry.tools())]

    events = asyncio.run(submit_before_worker_restart())
    statuses = [payload['status'] for kind, payload in events
                if kind == 'tool.result' and payload['name'] == 'plan_task']
    assert statuses == ['error', 'success']
    assert not any(kind == 'assistant.final' for kind, _ in events)
    assert entry.load()[0] == 'planning_requested'
    assert not store.query('SELECT run FROM task_plans')
    # Replaying the tool cannot replace the saved request.
    next(tool for tool in entry.tools() if tool.name == 'plan_task').invoke({'request': 'A different request'})
    assert entry.load()[1]['request'] == 'Prepare a report'

    draft = {'kind': 'tasks', 'question': '', 'tasks': [{
        'relation': 'new',
        'initial_requirements': {'goal': 'Prepare a report', 'criteria': [], 'constraints': []},
        'steps': [planner._example_step('report', 'Prepare a report')],
    }]}
    calls = []

    class PlannerModel(ConversationModel):
        async def ainvoke(self, messages, **kwargs):
            calls.append(json.loads(messages[-1]['content']))
            return structured_reply(draft)

    monkeypatch.setattr(planner, 'create_model', lambda **_: PlannerModel(messages=iter([])))
    engine.model_factory = lambda: ConversationModel(disable_streaming=True, messages=iter([finish_message('Report prepared')]))
    runtime = TaskRuntime(tmp_path, store, engine)
    asyncio.run(drive_scheduler(Scheduler(store, runtime), run))
    assert len(calls) == 1 and calls[0]['input'] == 'Prepare a report based on that'
    assert calls[0]['confirmed_handoff']['sources'][0]['record']['content'] == 'Earlier answer'
    assert store.query('SELECT run FROM task_plans') == [{'run': run['id']}]
    assert store.query('SELECT status FROM task_steps') == [{'status': 'delivered'}]
    assert store.query("SELECT content FROM messages WHERE run=? AND role='assistant'", (run['id'],))[0]['content'] == 'Report prepared'


def test_conversation_searches_and_reads_unknown_message_ref(tmp_path, monkeypatch):
    store = Store(tmp_path/'main.sqlite')
    session = store.session()
    store.submit(session, 'What is the disk recovery drill?', 'old')
    old = store.claim()
    store.finish(old, 'completed', 'Use the ORCHID backup for the recovery drill.')
    store.submit(session, 'Find the recovery drill discussion', 'new')
    run = store.claim()
    planner_calls = []

    def unexpected_planner(**kwargs):
        planner_calls.append(kwargs)
        raise AssertionError('History search is a conversation')

    monkeypatch.setattr(planner, 'create_model', unexpected_planner)

    def model_replies():
        yield tool_call('search_interactions', query='recovery drill', role='assistant')
        result = next(json.loads(e['payload']) for e in reversed(store.events(session, 0)) if e['kind'] == 'tool.result')
        hit, = json.loads(result['content'])['hits']
        assert hit['run_id'] == old['id']
        yield tool_call('read_interaction', message_ref=hit['message_ref'])
        yield AIMessage(content='We decided to use the ORCHID backup.')

    model = ConversationModel(disable_streaming=True, messages=model_replies())
    runtime = TaskRuntime(tmp_path, store, DeepAgentRuntime(tmp_path, store, model_factory=lambda: model))
    asyncio.run(drive_scheduler(Scheduler(store, runtime), run))
    assert not planner_calls
    assert not store.query('SELECT run FROM task_plans')
    assert store.query("SELECT content FROM messages WHERE run=? AND role='assistant'", (run['id'],))[0]['content'] == (
        'We decided to use the ORCHID backup.'
    )
