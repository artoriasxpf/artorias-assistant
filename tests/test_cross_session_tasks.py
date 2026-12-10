import asyncio
from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from artorias_runtime.agent.service import DeepAgentRuntime
from artorias_runtime.application.user_sessions import UserCommands
from artorias_runtime.integrations.memory.history_tools import conversation_history_tools
from artorias_runtime.integrations.search.outbox import OutboxTextIndex
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.tasks import planner
from artorias_runtime.tasks.conversation import ConversationEntry
from artorias_runtime.tasks.executor import TaskRuntime
from artorias_runtime.tasks.models import Plan, RequirementOperation
from artorias_runtime.tasks.repository import TaskRepository
from artorias_runtime.tasks.results import result_tool
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_runtime.workspace.routing import WorkspaceService
from artorias_shared.identity import principal
from task_fixtures import deliver, drive_scheduler, finish_message, plan_item, structured_reply
from test_conversation_entry import ConversationModel, tool_call
from test_session_memory import deployment


def owned_session(store, owner):
    token = principal.set(owner)
    try:
        return UserCommands(store, None).create_session()['id']
    finally:
        principal.reset(token)


def submit(store, session, text, key):
    store.submit(session, text, key)
    return store.claim()


def seed_task(store, repo, session):
    run = submit(store, session, 'Prepare the sales report.', 'seed')
    repo.install(run, Plan(kind='tasks', items=[plan_item('report', 'Prepare report')]), [])
    step, = store.query('SELECT * FROM task_steps WHERE run=?', (run['id'],))
    deliver(repo, run, step, 'Original sales report')
    store.finish(run, 'completed', 'Original sales report')
    return run, step


@pytest.mark.parametrize('relation', ['continue', 'followup'])
def test_cross_session_task_through_conversation(deployment, tmp_path, monkeypatch, relation):
    store, client, _ = deployment
    store.bind_identity_mode(True)
    origin, requesting = [owned_session(store, 'owner') for _ in range(2)]
    catalog = WorkspaceCatalog(store)
    original = catalog.current(origin)
    with store.tx() as db:
        db.execute('INSERT INTO workspaces(id,name,location_id,root) VALUES(?,?,?,?)',
                   ('second-workspace', 'Second', original['location_id'], 'separate'))
    catalog.select(requesting, 'second-workspace')

    repo = TaskRepository(store, text_index=OutboxTextIndex(client))
    earlier, step = seed_task(store, repo, origin)
    task_ref = step['task']
    current = submit(store, requesting, 'Continue work from the earlier report.', 'work')
    ref = {'kind': 'step', 'ref': task_ref, 'step': {'run_id': earlier['id'], 'step_key': 'report'}}
    calls = []
    model = ConversationModel(disable_streaming=True, messages=iter([
        tool_call('plan_task', request='Work from the earlier report', source_refs=[ref]),
        finish_message('Delivered in the requesting session'),
    ]))
    engine = DeepAgentRuntime(tmp_path, store, model_factory=lambda: model)

    class PlannerModel(ConversationModel):
        async def ainvoke(self, messages, **kwargs):
            calls.append(json.loads(messages[-1]['content']))
            item = {'relation': relation, 'task_id': task_ref,
                    'steps': [planner._example_step('next', 'Use the original report')]}
            if relation == 'followup':
                item['initial_requirements'] = {'goal': 'Prepare an independent brief', 'constraints': [], 'criteria': []}
            return structured_reply({'kind': 'tasks', 'question': '', 'tasks': [item]})

    monkeypatch.setattr(planner, 'create_model', lambda **_: PlannerModel(messages=iter([])))
    runtime = TaskRuntime(tmp_path, store, engine, text_index=OutboxTextIndex(client))
    asyncio.run(drive_scheduler(Scheduler(store, runtime), current))
    assert calls[0]['candidates'][0]['id'] == task_ref
    later, = store.query('SELECT * FROM task_steps WHERE run=?', (current['id'],))
    assert later['status'] == 'delivered', store.events(requesting, 0)
    scope = runtime._scope(current, later)
    if relation == 'continue':
        assert later['task'] == task_ref
        assert scope['task_context']['history'][0]['content'] == 'Original sales report'
        assert catalog.task_binding(later['task'], origin)['id'] == original['id']
    else:
        assert later['task'] != task_ref
        task, = store.query('SELECT session,source_task FROM tasks WHERE id=?', (later['task'],))
        assert task == {'session': requesting, 'source_task': task_ref}
        assert scope['task_context']['source_results'][0]['content'] == 'Original sales report'
        assert catalog.task_binding(later['task'], requesting)['id'] == 'second-workspace'

    workspace = WorkspaceService(store, requesting, current['id'], later['task'])
    assert workspace.owner == 'owner'
    assert workspace.describe()['id'] == (original['id'] if relation == 'continue' else 'second-workspace')
    details = result_tool(store, requesting, later['task'], current['id'], 'next')
    assert details.invoke({'run_id': earlier['id'], 'step_key': 'report'})['content'] == 'Original sales report'
    assert store.query("SELECT session FROM messages WHERE run=? AND role='assistant'", (current['id'],)) == [
        {'session': requesting},
    ]

    newer = submit(store, origin, 'What happened to the report?', 'later')
    read_interaction, read_task = conversation_history_tools(store, newer, accessible_tasks=True)
    step_read = read_task.invoke({'task_ref': later['task'], 'step_ref': {'run_id': current['id'], 'step_key': 'next'}})
    assert read_interaction.invoke({'message_ref': step_read['message_ref']})['session_id'] == requesting


def test_cross_session_refine_conflicts_and_revocation(deployment):
    store, client, _ = deployment
    store.bind_identity_mode(True)
    first, second = [owned_session(store, 'owner') for _ in range(2)]
    foreign = owned_session(store, 'other')
    repo = TaskRepository(store, text_index=OutboxTextIndex(client))
    _, original = seed_task(store, repo, first)
    tid = original['task']
    runs = [submit(store, session, text, 'refine') for session, text in
            ((first, 'Use EUR'), (second, 'Use USD'))]
    candidates = [repo.referenced_candidates(run['session'], [tid], []) for run in runs]

    def revise(index):
        run = runs[index]
        item = plan_item('refine', run['input'], relation='refine', task_id=tid)
        item.task_patch.operations = [
            RequirementOperation(op='add', field='constraints', value=run['input'], evidence=run['input']),
        ]
        request = Plan(kind='tasks', items=[item])
        try:
            repo.install(run, request, candidates[index])
        except ValueError as exc:
            assert 'revision conflict' in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        successes = list(pool.map(revise, range(2)))
    assert sum(successes) == 1
    assert store.query('SELECT session,revision FROM tasks WHERE id=?', (tid,)) == [{'session': first, 'revision': 1}]
    assert len(store.query("SELECT * FROM task_steps WHERE key='refine'")) == 1
    for run in runs:
        store.finish(run, 'completed')

    third = submit(store, second, 'Revisit the original report', 'continue')
    entry = ConversationEntry(store, third)
    next(tool for tool in entry.tools() if tool.name == 'plan_task').invoke({'request': 'Continue report', 'source_refs': [{'kind': 'task', 'ref': tid}]})
    _, handoff = entry.load()
    candidates = repo.referenced_candidates(second, [tid], [])
    item = plan_item('continue', third['input'], relation='continue', task_id=tid)
    item.task_patch.expected_revision = 1
    repo.install(third, Plan(kind='tasks', items=[item]), candidates)

    with store.tx() as db:
        db.execute('UPDATE session_owners SET principal=? WHERE session=?', ('other', first))
    with pytest.raises(ValueError, match='unavailable'):
        entry.refresh_sources(handoff)
    with pytest.raises(KeyError):
        WorkspaceService(store, second, third['id'], tid)
    with pytest.raises(KeyError):
        repo.referenced_candidates(second, [tid], [])
    assert repo.referenced_candidates(foreign, [tid], [])[0]['id'] == tid


def test_task_choices_keep_original_numbers_after_revocation(deployment):
    store, client, _ = deployment
    store.bind_identity_mode(True)
    current, remote = [owned_session(store, 'owner') for _ in range(2)]
    repo = TaskRepository(store, text_index=OutboxTextIndex(client))
    _, one = seed_task(store, repo, current)
    _, two = seed_task(store, repo, remote)
    asking = submit(store, current, 'Which report?', 'choices')
    entry = ConversationEntry(store, asking)
    choice = next(tool for tool in entry.tools() if tool.name == 'ask_task_choice')
    choice.invoke({'task_refs': [two['task'], one['task']]})
    state, reply = entry.load()
    assert state == 'answered'
    assert [option['task_ref'] for option in reply['choices']] == [two['task'], one['task']]
    store.finish(asking, 'completed', reply['text'])
    next_run = submit(store, current, 'The second one', 'choice-response')
    with store.tx() as db:
        db.execute('UPDATE session_owners SET principal=? WHERE session=?', ('other', remote))
    options = ConversationEntry(store, next_run).prior_choices()
    assert [(option['number'], option['task_ref']) for option in options] == [(2, one['task'])]
