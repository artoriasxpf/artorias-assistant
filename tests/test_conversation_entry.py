import asyncio
import json

import pytest
from langchain_core.messages import AIMessage

from artorias_runtime.agent.service import DeepAgentRuntime
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks import planner
from artorias_runtime.tasks.conversation import ConversationEntry
from artorias_runtime.tasks.errors import PlanInstallError
from artorias_runtime.tasks.executor import TaskRuntime
from artorias_runtime.tasks.models import Plan
from task_fixtures import deliver, drive_scheduler, finish_message, plan_item, structured_reply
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
    prompts = []
    offered = set()

    class ObservedModel(ConversationModel):
        def bind_tools(self, tools, **kwargs):
            offered.update(tool.name for tool in tools)
            return self

        def _generate(self, messages, *args, **kwargs):
            prompts.append([(message.type, message.name, message.content) for message in messages])
            return super()._generate(messages, *args, **kwargs)

    first_model = ObservedModel(disable_streaming=True, messages=iter([AIMessage(content='4')]))

    def no_workspace(_):
        raise AssertionError('The conversation graph must not open a workspace')

    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: first_model, workspace_factory=no_workspace)
    runtime = TaskRuntime(tmp_path, store, engine)
    asyncio.run(drive_scheduler(Scheduler(store, runtime), first))
    assert [(role, name) for role, name, _ in prompts[0]] == [
        ('system', None), ('system', 'artorias_workspace'), ('human', None),
    ]
    assert prompts[0][-1][2] == 'What is 2 + 2?'
    assert 'runtime_location' not in prompts[0][0][2]
    assert '"runtime_location": "local"' in prompts[0][1][2]
    assert runtime.repo.workspaces.current(session)['id'] in prompts[0][1][2]
    assert {'read_interaction', 'read_task', 'plan_task'} <= offered
    assert {'project_read', 'project_list', 'run_python'}.isdisjoint(offered)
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
    original = 'Earlier answer\n' + ('source line\n' * 700) + 'End of the original reply'
    store.finish(prior, 'completed', original)
    source = store.query("SELECT id FROM messages WHERE role='assistant'")[0]['id']
    store.submit(session, 'Prepare a report based on that', 'work')
    run = store.claim()
    first_model = ConversationModel(disable_streaming=True, messages=iter([
        AIMessage(content='', tool_calls=[{
            'id': 'invalid-plan', 'name': 'plan_task',
            'args': {'request': 'Prepare a report', 'source_refs': [{'kind': 'message', 'ref': 'missing'}]},
        }]),
        tool_call('read_interaction', message_ref=source),
        tool_call('plan_task', request='Prepare a report', source_refs=[{'kind': 'message', 'ref': source}]),
    ]))
    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: first_model)
    runtime = TaskRuntime(tmp_path, store, engine)
    entry = ConversationEntry(store, run)
    environment, binding = engine.conversation_environment(runtime.repo.workspaces, session)

    async def submit_before_worker_restart():
        tools = entry.tools(environment=environment, binding=binding)
        return [event async for event in engine.converse(dict(run, workspace_environment=environment), tools)]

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
    workspace = runtime.repo.workspaces.register('Other workspace', 'reports', kind='cloud_storage')
    runtime.repo.workspaces.select(session, workspace['id'])

    draft = {'kind': 'tasks', 'question': '', 'tasks': [{
        'relation': 'new',
        'initial_requirements': {'goal': 'Prepare a report', 'criteria': [], 'constraints': []},
        'steps': [planner._example_step('report', 'Prepare a report')],
    }]}
    invalid = planner.PlanDraft.model_validate(draft).compile()
    invalid.items[0].step_spec.source_message_refs = ['unverified']
    with pytest.raises(PlanInstallError, match='步骤消息引用'):
        runtime.repo.install(dict(run, conversation_handoff=entry.load()[1]), invalid, [])
    calls = []

    class PlannerModel(ConversationModel):
        async def ainvoke(self, messages, **kwargs):
            assert [(item['role'], item.get('name')) for item in messages] == [
                ('system', None), ('system', 'artorias_workspace'), ('user', None),
            ]
            assert 'JSON 示例' in messages[0]['content']
            payload = json.loads(messages[-1]['content'])
            assert 'workspace_environment' not in payload
            calls.append(dict(payload, workspace_environment=json.loads(messages[1]['content'].split('\n', 1)[1])))
            return structured_reply(draft)

    monkeypatch.setattr(planner, 'create_model', lambda **_: PlannerModel(messages=iter([])))
    engine.model_factory = lambda: ConversationModel(disable_streaming=True, messages=iter([
        tool_call('read_interaction', message_ref=source, offset=8000),
        finish_message('Report prepared'),
        AIMessage(content='Report prepared'),
    ]))
    runtime = TaskRuntime(tmp_path, store, engine)
    asyncio.run(drive_scheduler(Scheduler(store, runtime), run))
    assert len(calls) == 1 and calls[0]['input'] == 'Prepare a report based on that'
    assert calls[0]['confirmed_handoff']['sources'][0]['record']['content'] == original[:800]
    assert calls[0]['workspace_environment']['workspace']['id'] == binding['id']
    snapshot = json.loads(store.query('SELECT body FROM context_snapshots WHERE run=?', (run['id'],))[0]['body'])
    carried, = snapshot['source_messages']
    assert carried['message_ref'] == source and carried['content'] == original[:8000]
    assert carried['next_offset'] == 8000
    results = [json.loads(event['payload']) for event in store.events(session, 0) if event['kind'] == 'tool.result']
    page, = [json.loads(result['content']) for result in results
             if result['name'] == 'read_interaction' and result.get('task_id')]
    assert page['content'] == original[8000:] and page['next_offset'] is None
    assert store.query('SELECT run FROM task_plans') == [{'run': run['id']}]
    assert store.query('SELECT status FROM task_steps') == [{'status': 'delivered'}]
    task, = store.query('SELECT id FROM tasks')
    assert runtime.repo.workspaces.task_binding(task['id'], session)['id'] == binding['id']
    assert runtime.repo.workspaces.current(session)['id'] == workspace['id']
    store.submit(session, 'Where was the report prepared?', 'lookup')
    history = ConversationEntry(store, store.claim()).history
    record = history.read_task(task['id'], None, 0, 800, 0)
    assert record['workspace']['id'] == binding['id']
    assert store.query("SELECT content FROM messages WHERE run=? AND role='assistant'", (run['id'],))[0]['content'] == 'Report prepared'


def test_handoff_message_is_available_only_to_selected_step(tmp_path):
    from artorias_runtime.integrations.memory.history_tools import interaction_read_tool

    store = Store(tmp_path/'main.sqlite')
    runtime = TaskRuntime(tmp_path, store)
    session = store.session()
    store.submit(session, 'Earlier topic', 'prior')
    store.finish(store.claim(), 'completed', 'Original report')
    source = store.query("SELECT id FROM messages WHERE role='assistant'")[0]['id']
    other = store.submit(session, 'Unrelated interaction', 'unrelated')
    store.finish(store.claim(), 'completed', 'Unrelated reply')
    other_ref = store.query("SELECT id FROM messages WHERE run=? AND role='assistant'", (other['id'],))[0]['id']
    store.submit(session, 'Copy and verify the report', 'work')
    run = store.claim()
    entry = ConversationEntry(store, run)
    next(tool for tool in entry.tools() if tool.name == 'plan_task').invoke({
        'request': 'Copy and verify the report', 'source_refs': [{'kind': 'message', 'ref': source}],
    })
    copy = planner._example_step('copy', 'Copy the original report')
    copy['step_spec']['source_message_refs'] = [source]
    verify = planner._example_step('verify', 'Verify the saved file', depends_on=['copy'])
    verify['step_spec']['source_message_refs'] = []
    plan = planner.PlanDraft.model_validate({'kind': 'tasks', 'question': '', 'tasks': [{
        'relation': 'new',
        'initial_requirements': {'goal': 'Copy and verify the report', 'criteria': [], 'constraints': []},
        'steps': [copy, verify],
    }]}).compile()
    runtime.repo.install(dict(run, conversation_handoff=entry.load()[1]), plan, [])
    steps = store.query('SELECT * FROM task_steps WHERE run=? ORDER BY rowid', (run['id'],))
    contexts = {step['key']: runtime.context.build(run, step, isolated=True) for step in steps}
    assigned = contexts['copy']['source_messages']
    assert assigned[0]['content'] == 'Original report'
    read = interaction_read_tool(store, run, source_messages=assigned)
    reply = read.invoke({'message_ref': source})
    assert read.invoke({'message_ref': reply['message_refs']['user']})['content'] == 'Earlier topic'
    assert read.invoke({'message_ref': other_ref}) == {'status': 'unavailable'}
    assert 'source_messages' not in contexts['verify']


def test_saving_chat_reply_exposes_prior_task_chain_to_planner(tmp_path, monkeypatch):
    store = Store(tmp_path/'main.sqlite')
    session = store.session()
    runtime = TaskRuntime(tmp_path, store)

    def task_delivery(key, text, parent=None):
        store.submit(session, text, key)
        run = store.claim()
        candidates = runtime.repo.referenced_candidates(session, [parent], []) if parent else []
        item = plan_item(key, text, relation='followup', task_id=parent) if parent else plan_item(key, text)
        runtime.repo.install(run, Plan(kind='tasks', items=[item]), candidates)
        step, = store.query('SELECT * FROM task_steps WHERE run=?', (run['id'],))
        deliver(runtime.repo, run, step, text)
        store.finish(run, 'completed', text)
        return run, step['task']

    analysis, base = task_delivery('analysis', 'Analyze the agent loop')
    diagram, derived = task_delivery('diagram', 'Draw the loop diagram', base)
    store.submit(session, 'Please render the diagram as Mermaid', 'chat')
    chat = store.claim()
    store.finish(chat, 'completed', 'graph TD; A --> B')
    refs = [store.query("SELECT id FROM messages WHERE run=? AND role='assistant'", (run['id'],))[0]['id']
            for run in (chat, diagram, analysis)]
    store.submit(session, 'Save that exact reply', 'save')
    run = store.claim()
    entry = ConversationEntry(store, run)
    next(tool for tool in entry.tools() if tool.name == 'plan_task').invoke({
        'request': 'Save the Mermaid reply',
        'source_refs': [{'kind': 'message', 'ref': ref} for ref in refs],
    })

    class PlannerModel(ConversationModel):
        async def ainvoke(self, messages, **kwargs):
            payload = json.loads(messages[-1]['content'])
            linked = {item['id']: item['handoff_evidence']
                      for item in payload['candidates'] if 'handoff_evidence' in item}
            assert set(linked) == {base, derived}
            assert linked[derived]['source_chain'] == [base]
            assert linked[derived]['references'] == [{'kind': 'message', 'ref': refs[1]}]
            assert linked[derived]['latest_delivery']['step_key'] == 'diagram'
            step = planner._example_step('save', 'Save the exact Mermaid reply')
            step['step_spec']['source_message_refs'] = [refs[0]]
            return structured_reply({'kind': 'tasks', 'question': '', 'tasks': [{
                'relation': 'followup', 'task_id': derived, 'steps': [step],
                'initial_requirements': {'goal': 'Save the Mermaid reply', 'criteria': [], 'constraints': []},
            }]})

    monkeypatch.setattr(planner, 'create_model', lambda **_: PlannerModel(messages=iter([])))
    runtime.engine.model_factory = lambda: ConversationModel(
        disable_streaming=True, messages=iter([finish_message('Saved the diagram')]))
    asyncio.run(drive_scheduler(Scheduler(store, runtime), run))
    step, = store.query('SELECT * FROM task_steps WHERE run=?', (run['id'],))
    assert store.query('SELECT source_task FROM tasks WHERE id=?', (step['task'],)) == [{'source_task': derived}]
    context = runtime.context.build(run, step)
    assert [source['message_ref'] for source in context['source_messages']] == [refs[0]]
    assert context['source_messages'][0]['content'] == 'graph TD; A --> B'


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
