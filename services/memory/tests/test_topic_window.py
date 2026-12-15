import json
import pytest

from artorias_memory_service.memory import topic_store
from artorias_memory_service.memory.schemas import TopicEdit, Scope
from artorias_memory_service.memory.service import MemoryService, Conflict
from artorias_memory_service.memory.session_summary import merge, project, skeleton_topic
from artorias_memory_service.memory.storage import MemoryDatabase


def initial():
    rows = [dict(ordinal=i, user_id=f'u{i}', assistant_id=f'a{i}',
                 user_created_at=f'2026-01-0{i}T04:00:00Z', assistant_created_at=f'2026-01-0{i}T05:00:00Z')
            for i in (1, 2)]
    draft = {'topics': [
        dict(topic_id=None, title='API', overview='Schema', message_ids=['a2'], items=[
            dict(item_id=None, text='postgres', status='active', kind='decision', message_ids=['u1'])]),
        dict(topic_id=None, title='Database', overview='Column', message_ids=['u1'], items=[])],
        'session_constraints': []}
    return merge(None, draft, {'a2', 'u1'}, 2, pairs=rows)


def test_time_evidence_and_boundary(monkeypatch):
    monkeypatch.setenv('ARTORIAS_MEMORY_TOPIC_ACTIVE_DAYS', '7')
    summary = initial()
    first, second = summary['topics']
    assert first['started_at'] == '2026-01-01T04:00:00+00:00'
    assert first['updated_at'] == '2026-01-02T05:00:00+00:00'
    assert (first['created_ordinal'], first['updated_ordinal']) == (1, 2)
    assert skeleton_topic(first)['message_ids'] == ['a2', 'u1']
    assert project(summary, '', 9000, reference_time='2026-01-09T13:00:00+08:00', for_update=True)['topics'] == [first]
    after = '2026-01-09T05:00:01Z'
    assert not project(summary, 'API', 9000, reference_time=after, for_update=True)['topics']
    assert project(summary, 'postgres', 4600, reference_time=after)['topics'][0] == first
    assert project(summary, '', 4600, reference_time=after)['topics'][0]['items_omitted'] == 1
    assert len(first['items']) == 1
    change = dict(topic_id=second['topic_id'], merge_topic_ids=[first['topic_id']], title=None,
                  overview=None, items=[], message_ids=[])
    draft = dict(topics=[change], session_constraints=[])
    with pytest.raises(ValueError, match='sealed'):
        merge(summary, draft, {'u3'}, 3, visible={second['topic_id']})
    merged, = merge(summary, draft, {'u3'}, 3)['topics']
    assert merged['items'] == first['items']
    assert merged['message_ids'] == ['u1', 'a2']
    assert merged['updated_at'] == first['updated_at']
    assert len(summary['topics']) == 2


def test_long_session_stays_bounded():
    data = initial()
    data['topics'] = [dict(data['topics'][0], topic_id=str(i), updated_ordinal=i+1) for i in range(500)]
    view = project(data, '', 4600, reference_time='2026-02-01T00:00:00Z')
    assert len(json.dumps(view, ensure_ascii=False)) <= 4600
    assert view['topics'][0]['topic_id'] == '499'
    assert all(t['items'] == [] and t['message_ids'] == ['a2', 'u1'] for t in view['topics'])


def test_migrate_edit_and_merge(tmp_path):
    path = tmp_path/'memory.sqlite'
    scope = Scope(source='runtime', owner='user', session='session')
    summary = initial()
    with MemoryDatabase(path).transaction(write=True) as db:
        db.execute('INSERT INTO memory_session_summaries VALUES(?,?,?,?,?,?)',
                   (*scope.key(), 2, 1, json.dumps(summary)))
    service = MemoryService(MemoryDatabase(path))
    first, second = summary['topics']
    with service.database.transaction() as db:
        assert 'topics' not in json.loads(db.execute('SELECT body FROM memory_session_summaries').fetchone()['body'])
        assert db.execute('SELECT count(*) FROM memory_session_topics').fetchone()[0] == 2
        assert not topic_store.read(db, scope.key(), cutoff='2026-02-01')['topics']
    command = TopicEdit(**scope.model_dump(), action='merge_topic', topic_id=second['topic_id'],
                        source_id=first['topic_id'], version=1)
    merged, = service.edit(command)['topics']
    assert merged['items'] == first['items']
    with pytest.raises(Conflict):
        service.edit(command)
    assert len(MemoryService(MemoryDatabase(path)).read(scope)['topics']) == 1


def test_worker_replay_keeps_sealed_rows_outside_write_set(tmp_path):
    import asyncio
    from artorias_memory_service.memory.schemas import Event
    from artorias_memory_service.memory.worker import SummaryWorker, SessionSummarizer

    scope = Scope(source='runtime', owner='user', session='session')
    service = MemoryService(MemoryDatabase(tmp_path/'worker.sqlite'))
    service.accept(Event(**scope.model_dump(), event_id='event', kind='interaction.completed',
                         ref={'run': 'r'}, ordinal=4))

    class Source:
        async def identity(self):
            return 'runtime'

        async def pairs(self, request):
            return [dict(ordinal=i, user_id=f'u{i}', assistant_id=f'a{i}', user_text='work',
                         assistant_text='ok', characters=6, user_created_at=f'2026-01-{day}T02:00:00Z',
                         assistant_created_at=f'2026-01-{day}T03:00:00Z')
                    for i, day in enumerate(('01', '12', '13'), 1) if i > request['after']]

        async def infer(self, request, previous):
            assert not previous.get('topics')
            ref = 'u' + str(request['through'])
            return dict(topics=[dict(topic_id=None, title='API', overview='Review', message_ids=[ref], items=[])],
                        session_constraints=[])

    source = Source()
    worker = SummaryWorker(service, source, SessionSummarizer(source, threshold=1, keep=1))
    assert asyncio.run(worker.once())
    assert asyncio.run(worker.once())
    result = service.read(scope)
    assert result['covered_ordinal'] == 3
    assert [topic['message_ids'] for topic in result['topics']] == [['u1'], ['u3']]
