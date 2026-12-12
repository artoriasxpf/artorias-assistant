import asyncio
import copy
import json

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks import planner
from artorias_runtime.tasks.models import GroupedPlan, Plan
from artorias_runtime.tasks.repository import TaskRepository
from task_fixtures import PlannerModelStub, plan_item


def test_examples_validate_and_critical_schema_fields_have_descriptions():
    schema = GroupedPlan.model_json_schema()['$defs']
    fields = {
        'StepSpec': ('criteria', 'wait_for', 'local_reviews', 'criterion_refs'),
        'Wait': ('step_key', 'criterion_ref', 'artifact_role'),
        'Criterion': ('verification',),
        'UserReview': ('question',),
        'PlannedTask': ('relation', 'steps', 'initial_requirements', 'task_patch'),
        'PlannedStep': ('depends_on',),
    }
    for model, names in fields.items():
        for name in names:
            assert schema[model]['properties'][name]['description'].strip()
    for example in planner.PLAN_EXAMPLES.values():
        GroupedPlan.model_validate(example, strict=True).compile()


def gate_plan(producer=None, ref='C1'):
    producer = producer or plan_item('produce', '生成报告', criteria=['是否接受？']).model_dump()
    return {'kind': 'tasks', 'items': [producer, {
        'key': 'consume',
        'initial_requirements': {'goal': '处理报告'},
        'step_spec': {'goal': '处理报告', 'wait_for': [{'step_key': 'produce', 'criterion_ref': ref}]},
    }]}


def test_plan_resolves_new_criteria_but_defers_existing_criteria_to_repository():
    Plan.model_validate(gate_plan(), strict=True)
    with pytest.raises(ValidationError) as error:
        Plan.model_validate(gate_plan(ref='C99'), strict=True)
    issue, = error.value.errors()
    assert issue['loc'] == ('items', 1, 'step_spec', 'wait_for', 0, 'criterion_ref')
    assert 'C1' in issue['msg'] and 'depends_on' in issue['msg']

    raw = gate_plan()
    raw['items'][0]['initial_requirements']['criteria'][0]['verification'] = {'method': 'self'}
    with pytest.raises(ValidationError, match='depends_on'):
        Plan.model_validate(raw, strict=True)

    existing = plan_item('produce', '续做报告', relation='continue', task_id='existing')
    Plan.model_validate(gate_plan(existing.model_dump(), ref='C99'), strict=True)


@pytest.mark.parametrize('change,location', [
    (lambda p: p[1].update(depends_on=['missing']), ('items', 1, 'depends_on', 0)),
    (lambda p: p[1]['step_spec']['wait_for'][0].update(step_key='consume'),
     ('items', 1, 'step_spec', 'wait_for', 0, 'step_key')),
    (lambda p: p[0].update(depends_on=['consume']), ('items', 0, 'depends_on')),
    (lambda p: p[0].update(task_id='existing'), ('items', 0, 'task_id')),
    (lambda p: p[0].update(key='consume'), ('items', 1, 'key')),
])
def test_invalid_plan_graph_and_relationships(change, location):
    raw = gate_plan()
    change(raw['items'])
    with pytest.raises(ValidationError) as error:
        Plan.model_validate(raw, strict=True)
    paths = [issue['loc'] for issue in error.value.errors()]
    assert location in paths


def test_repository_reference_retry_rolls_back_and_keeps_provider_output(tmp_path, monkeypatch):
    store = Store(tmp_path / 'plan.sqlite')
    repo = TaskRepository(store)
    session = store.session()
    store.submit(session, '建立报告', 'previous')
    previous = store.claim()
    repo.install(previous, Plan(kind='tasks', items=[
        plan_item('first', '报告', criteria=['确认报告？']),
    ]), [])
    task_id = store.query('SELECT id FROM tasks')[0]['id']
    store.finish(previous, 'completed')

    store.submit(session, '继续准备并等待确认', 'request')
    run = store.claim()
    invalid = {'kind': 'tasks', 'tasks': [{
        'relation': 'continue', 'task_id': task_id, 'steps': [
            {'key': 'produce', 'step_spec': {'goal': '续做报告'}},
            {'key': 'consume', 'step_spec': {'goal': '处理报告', 'wait_for': [
                {'step_key': 'produce', 'criterion_ref': 'C99'},
            ]}},
        ],
    }]}
    corrected = copy.deepcopy(invalid)
    corrected['tasks'][0]['steps'][1]['step_spec']['wait_for'][0]['criterion_ref'] = 'C1'
    raw_invalid = json.dumps(invalid, ensure_ascii=False, indent=2)
    replies = iter([raw_invalid, json.dumps(corrected, ensure_ascii=False)])
    sent = []

    class Model(PlannerModelStub):
        structured_output_mode = 'json_object'

        async def ainvoke(self, messages, **kwargs):
            sent.append(messages)
            assert not store.query('SELECT 1 FROM task_steps WHERE run=?', (run['id'],))
            return AIMessage(content=next(replies))

    monkeypatch.setattr(planner, 'create_model', lambda **_: Model())
    result = asyncio.run(planner.TaskPlanner(store).plan(
        run, [{'id': task_id, 'revision': 0}], install=repo.install,
    ))
    assert len(sent) == 2 and sent[1][-2]['name'] == 'artorias_planner_validation'
    assert 'effective_criterion_ids' in sent[1][-2]['content']
    assert result.items[1].step_spec.wait_for[0].criterion_ref == 'C1'
    assert store.query('SELECT criterion_id FROM task_step_waits WHERE run=?', (run['id'],)) == [{'criterion_id': 'C1'}]
    failure, = store.query('SELECT attempt,stage,raw_output,errors FROM task_plan_failures WHERE run=?', (run['id'],))
    assert (failure['attempt'], failure['stage'], failure['raw_output']) == (1, 'plan_install', raw_invalid)
    details = json.loads(failure['errors'])
    assert details['effective_criterion_ids'] == ['C1']
    assert details['issues'][0]['ids'] == ['C99']


def test_grouped_plan_recall_and_retry_context(tmp_path):
    from artorias_runtime.tasks.context import ContextBuilder

    store = Store(tmp_path / 'grouped.sqlite')
    repo = TaskRepository(store)
    session = store.session()
    store.submit(session, '预检后删除，另写一份指南', 'first')
    run = store.claim()
    raw = {'kind': 'tasks', 'tasks': [
        {'initial_requirements': {'goal': '清理冗余文件'}, 'steps': [
            {'key': 'delete', 'depends_on': ['check'], 'step_spec': {'goal': '删除清单中的文件'}},
            {'key': 'check', 'step_spec': {'goal': '完成只读预检'}},
        ]},
        {'initial_requirements': {'goal': '写指南'}, 'steps': [
            {'key': 'guide', 'step_spec': {'goal': '写指南'}},
        ]},
    ]}
    repo.install(run, GroupedPlan.model_validate(raw).compile(), [])
    repo.install(run, GroupedPlan.model_validate(raw).compile(), [])
    tasks = {r['key']: r['task'] for r in store.query('SELECT key,task FROM task_steps')}
    assert tasks['check'] == tasks['delete'] != tasks['guide']
    with store.tx() as db:
        db.execute("UPDATE task_steps SET status='failed' WHERE key='check'")
    store.emit(session, run['id'], 'work.unit.failed', {'step_key': 'check', 'reason': '无效交付证据'})
    store.finish(run, 'failed')
    store.submit(session, '重试刚才失败的交付', 'second')
    retry = store.claim()

    async def replan(payload):
        candidate = next(c for c in payload['candidates'] if c['id'] == tasks['check'])
        attempt = candidate['previous_attempt']
        assert attempt['run'] == run['id']
        first, second = attempt['steps']
        assert (first['key'], first['status'], first['reason']) == ('check', 'failed', '无效交付证据')
        assert (second['key'], second['status'], second['prerequisites']) == ('delete', 'pending', ['check'])
        return GroupedPlan.model_validate({'kind': 'tasks', 'tasks': [{
            'relation': 'continue', 'task_id': tasks['check'], 'steps': raw['tasks'][0]['steps'],
        }]})

    asyncio.run(planner.TaskPlanner(store, replan).plan(
        retry, repo.candidates(session, retry['input']), install=repo.install,
    ))
    steps = store.query('SELECT * FROM task_steps WHERE run=? ORDER BY rowid', (retry['id'],))
    assert [r['task'] for r in steps] == [tasks['check']] * 2
    assert ContextBuilder(repo).build(retry, steps[0])['previous_attempt']['steps'][0]['status'] == 'failed'


@pytest.mark.parametrize('edge', ['depends_on', 'wait_for'])
def test_grouped_plan_forbids_cross_task_dependencies(edge):
    child = {'key': 'save', 'step_spec': {'goal': '保存'}}
    if edge == 'depends_on':
        child[edge] = ['read']
    else:
        child['step_spec'][edge] = [{'step_key': 'read', 'criterion_ref': 'approved'}]
    plan = GroupedPlan.model_validate({'kind': 'tasks', 'tasks': [
        {'initial_requirements': {'goal': '分析'}, 'steps': [{'key': 'read', 'step_spec': {'goal': '读取'}}]},
        {'initial_requirements': {'goal': '保存'}, 'steps': [child]},
    ]})
    with pytest.raises(ValidationError, match='同一 Task'):
        plan.compile()
