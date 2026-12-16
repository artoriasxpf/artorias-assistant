from task_fixtures import plan_item, deliver
import json
import sqlite3
import subprocess
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from artorias_memory_service.engine.sqlite_index import SQLiteTextIndex
from artorias_runtime.integrations.search.models import IndexUnavailable, Scope
from artorias_memory_service.api.app import create_app
from artorias_runtime.integrations.search.outbox import OutboxTextIndex
from artorias_runtime.integrations.search.client import SearchClient
from artorias_runtime.integrations.search.client import SearchProtocolError
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.models import Item, Plan
from artorias_runtime.tasks.repository import TaskRepository
from artorias_runtime.integrations.search.tasks.projection import PROJECTION_VERSION
from artorias_runtime.integrations.search.worker import SearchSyncWorker


@pytest.fixture
def remote(tmp_path):
    path = tmp_path / 'search.sqlite'
    index = SQLiteTextIndex()
    app = create_app(path, token='secret', index=index)
    with TestClient(app) as server:
        def dispatch(request):
            response = server.request(request.method, request.url.path, content=request.content, headers=request.headers)
            return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))
        client = SearchClient('http://search', 'secret', transport=httpx.MockTransport(dispatch))
        store = Store(tmp_path / 'app.sqlite')
        repo = TaskRepository(store, text_index=OutboxTextIndex(client))
        worker = SearchSyncWorker(repo.search)
        yield store, repo, worker, client, server, path, index
        client.close()


def add_task(store, repo, session, goal='quartz'):
    store.submit(session, goal, str(len(store.query('SELECT id FROM runs'))))
    run = store.claim()
    repo.install(run, Plan(kind='tasks', items=[plan_item(key='one', goal=goal)]), [])
    return run, store.query('SELECT * FROM task_steps WHERE run=?', (run['id'],))[0]


def hits(client, session, text):
    return client.search(Scope('tasks', session), text, projection_version=PROJECTION_VERSION)


def drain(worker):
    for _ in range(30):
        if not worker.sync_once():
            return
    raise AssertionError('Outbox did not drain')


def test_remote_task_pipeline_and_eventual_consistency(remote):
    store, repo, worker, client, server, path, index = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    assert not store.query("SELECT name FROM sqlite_master WHERE name='text_search_fts'")
    assert repo.candidates(session, 'quartz')[0]['recall_sources'] == ['recent']
    drain(worker)
    assert hits(client, session, 'quartz')[0].id == step['task']
    assert not hits(client, 'other-session', 'quartz')
    deliver(repo,run, step, 'newsummary')
    assert not hits(client, session, 'newsummary')
    drain(worker)
    assert hits(client, session, 'newsummary')[0].id == step['task']
    assert repo.candidates(session, 'newsummary')[0]['recall_sources'] == ['keyword', 'recent']


def test_outage_commit_retry_and_crash_after_remote_commit(remote, monkeypatch):
    store, repo, worker, client, *_ = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    original = client.send

    def lost_ack(event):
        original(event)
        raise IndexUnavailable('response lost')

    monkeypatch.setattr(client, 'send', lost_ack)
    with pytest.raises(IndexUnavailable):
        worker.sync_once()
    assert store.query('SELECT * FROM search_outbox')
    deliver(repo,run, step, 'committedwhileoffline')
    assert 'committedwhileoffline' in store.query('SELECT summary FROM tasks')[0]['summary']
    monkeypatch.setattr(client, 'send', original)
    drain(worker)
    assert hits(client, session, 'committedwhileoffline')
    assert not store.query('SELECT * FROM search_outbox')


def test_business_rollback_removes_event(remote, monkeypatch):
    store, repo, worker, client, *_ = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    drain(worker)
    original = repo.search.index.upsert

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('after enqueue')

    monkeypatch.setattr(repo.search.index, 'upsert', fail)
    with pytest.raises(RuntimeError):
        deliver(repo,run, step, 'rollbackword')
    assert not store.query('SELECT * FROM search_outbox')
    assert 'rollbackword' not in store.query('SELECT summary FROM tasks')[0]['summary']
    assert not hits(client, session, 'rollbackword')


def test_version_upgrade_and_missing_service_index_recover(remote):
    store, repo, worker, client, server, path, index = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    drain(worker)
    deliver(repo,run, step, 'latestsummary')
    index.tokenizer.version = 'new-tokenizer'
    drain(worker)
    assert hits(client, session, 'latestsummary')
    with sqlite3.connect(path) as conn:
        conn.execute('DROP TABLE text_search_fts')
    drain(worker)
    assert hits(client, session, 'latestsummary')


def test_snapshot_supersedes_pending_events_without_resetting_sequence(remote):
    store, repo, worker, client, *_ = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    drain(worker)
    deliver(repo,run, step, 'snapshotword')
    before = store.query('SELECT next_seq FROM search_sync_state')[0]['next_seq']
    repo.rebuild_search()
    rows = store.query('SELECT * FROM search_outbox')
    assert len(rows) == 1 and rows[0]['seq'] > before
    drain(worker)
    assert hits(client, session, 'snapshotword')


def test_authorization_source_ownership_order_and_delete(remote):
    store, repo, worker, client, server, *_ = remote
    assert server.post('/v1/status', json={'collection':'tasks', 'projection_version':'v'}).status_code == 401
    with pytest.raises(SearchProtocolError, match='403'):
        client.status('private', 'v')
    session = store.session()
    run, step = add_task(store, repo, session)
    pending = [json.loads(row['payload']) for row in store.query('SELECT payload FROM search_outbox ORDER BY seq')]
    with pytest.raises(SearchProtocolError, match='sequence_gap'):
        client.send(pending[-1])
    drain(worker)
    old = dict(pending[0], source_id='foreign', seq=100)
    with pytest.raises(SearchProtocolError, match='source_conflict'):
        client.send(old)
    client.send(pending[0])  # Old snapshot cannot erase newer task content.
    assert hits(client, session, 'quartz')
    with store.tx() as conn:
        repo.search.index.delete(conn, Scope('tasks', session), [step['task']])
    drain(worker)
    assert not hits(client, session, 'quartz')


def test_remote_index_failure_rolls_back_cursor_and_snapshot(remote, monkeypatch):
    store, repo, worker, client, server, path, index = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    drain(worker)
    before = client.status('tasks', PROJECTION_VERSION)['consumer']['last_seq']
    deliver(repo,run, step, 'mustrollback')
    repo.rebuild_search()
    original = index._upsert

    def broken(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('disk failure')

    monkeypatch.setattr(index, '_upsert', broken)
    with pytest.raises(RuntimeError, match='disk failure'):
        worker.sync_once()
    assert client.status('tasks', PROJECTION_VERSION)['consumer']['last_seq'] == before
    assert hits(client, session, 'quartz')
    assert not hits(client, session, 'mustrollback')
    monkeypatch.setattr(index, '_upsert', original)
    drain(worker)
    assert hits(client, session, 'mustrollback')


def test_network_outside_business_transaction_and_default_remote(remote, monkeypatch):
    store, repo, worker, client, *_ = remote
    monkeypatch.setenv('ARTORIAS_MEMORY_MODE', 'remote')
    monkeypatch.setenv('ARTORIAS_MEMORY_TOKEN', 'secret')
    default_repo = TaskRepository(store)
    assert default_repo.search.index.remote
    default_repo.search.index.client.close()
    session = store.session()
    add_task(store, repo, session)
    drain(worker)
    original = client.search

    def unlocked(*args, **kwargs):
        with sqlite3.connect(store.path, timeout=0) as conn:
            conn.execute('BEGIN IMMEDIATE')
        return original(*args, **kwargs)

    monkeypatch.setattr(client, 'search', unlocked)
    assert repo.candidates(session, 'quartz')


def test_client_import_does_not_load_tokenizer():
    result = subprocess.run([sys.executable, '-c',
        "import sys; import artorias_runtime.integrations.search.client; assert 'artorias_memory_service' not in sys.modules and 'jieba' not in sys.modules"], capture_output=True)
    assert result.returncode == 0, result.stderr


def test_actual_transport_failure_and_auth_failure_are_distinct(remote, monkeypatch):
    store, repo, worker, client, *_ = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    original = client.http.post

    def offline(*args, **kwargs):
        raise httpx.ConnectError('offline')

    monkeypatch.setattr(client.http, 'post', offline)
    deliver(repo,run, step, 'savedoffline')
    assert repo.candidates(session, 'savedoffline')[0]['recall_sources'] == ['recent']
    with pytest.raises(IndexUnavailable):
        worker.sync_once()
    monkeypatch.setattr(client.http, 'post', original)
    drain(worker)
    client.http.headers['Authorization'] = 'Bearer wrong'
    with pytest.raises(SearchProtocolError, match='401'):
        repo.candidates(session, 'savedoffline')


def test_update_during_snapshot_delivery_is_not_lost(remote, monkeypatch):
    store, repo, worker, client, *_ = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    repo.rebuild_search()
    original = client.send

    def concurrent_update(event):
        deliver(repo,run, step, 'concurrentword')
        original(event)

    monkeypatch.setattr(client, 'send', concurrent_update)
    worker.sync_once()
    monkeypatch.setattr(client, 'send', original)
    assert len(store.query('SELECT * FROM search_outbox')) == 1
    drain(worker)
    assert hits(client, session, 'concurrentword')


def test_restart_reuses_source_and_pending_events(remote):
    store, repo, worker, client, *_ = remote
    session = store.session()
    run, step = add_task(store, repo, session)
    before = store.query('SELECT * FROM search_sync_state')
    restarted = TaskRepository(Store(store.path), text_index=OutboxTextIndex(client))
    assert store.query('SELECT * FROM search_sync_state') == before
    drain(SearchSyncWorker(restarted.search))
    assert hits(client, session, 'quartz')


def test_conversation_projections_hydrate_and_scope_remote_hits(remote):
    from artorias_runtime.integrations.memory.history_search_tools import conversation_search_tools
    from artorias_runtime.integrations.memory.history_tools import conversation_history_tools
    from artorias_runtime.integrations.search.conversation import INTERACTIONS, OWNER_TASKS

    store, repo, worker, client, *_ = remote
    active, same_owner, foreign = [store.session() for _ in range(3)]
    current_task_run, current_step = add_task(store, repo, active, '季度销售报告')
    store.finish(current_task_run, 'completed', '销售报告已经完成')
    other_task_run, other_step = add_task(store, repo, same_owner, '季度销售报告')
    store.finish(other_task_run, 'completed', '另一份销售报告')
    foreign_task_run, foreign_step = add_task(store, repo, foreign, '季度销售报告')
    store.finish(foreign_task_run, 'completed', '外部销售报告')
    store.submit(active, '设备离线时如何恢复', 'discussion')
    discussion = store.claim()
    store.finish(discussion, 'completed', '我们讨论了设备离线恢复策略')
    store.submit(active, '设备离线秘密指令', 'memory-command')
    command = store.claim()
    with store.tx() as db:
        db.execute('INSERT INTO memory_command_runs(run) VALUES(?)', (command['id'],))
    store.finish(command, 'completed', '指令完成')
    store.submit(active, '我想找回历史', 'question')
    current = store.claim()

    with store.tx() as db:
        db.executemany('INSERT INTO session_owners(session,principal) VALUES(?,?)',
                       [(active, 'a'), (same_owner, 'a'), (foreign, 'b')])
    store.bind_identity_mode(True)

    search_tasks, search_interactions = conversation_search_tools(repo.search, current)
    read_interaction, read_task = conversation_history_tools(store, current, accessible_tasks=True)
    assert search_tasks.invoke({'task_ref': other_step['task'], 'scope': 'accessible_sessions'})['status'] == 'ok'
    assert search_interactions.invoke({'query': '设备离线'})['status'] == 'unavailable'
    for sync in (worker, SearchSyncWorker(repo.search, collection=OWNER_TASKS),
                 SearchSyncWorker(repo.search, collection=INTERACTIONS)):
        drain(sync)

    assert [hit['task_ref'] for hit in search_tasks.invoke({'query': '销售报告', 'scope': 'current_session'})['hits']] == [current_step['task']]
    across = search_tasks.invoke({'query': '销售报告', 'scope': 'accessible_sessions'})
    assert {hit['task_ref'] for hit in across['hits']} == {current_step['task'], other_step['task']}
    assert read_task.invoke({'task_ref': other_step['task']})['session_id'] == same_owner
    assert read_task.invoke({'task_ref': foreign_step['task']}) == {'status': 'unavailable'}
    assert search_tasks.invoke({'task_ref': foreign_step['task'], 'scope': 'accessible_sessions'}) == {
        'status': 'unavailable', 'hits': [],
    }
    found = search_interactions.invoke({'query': '设备离线', 'role': 'assistant', 'date_from': '2000-01-01'})
    assert [hit['run_id'] for hit in found['hits']] == [discussion['id']]
    assert '恢复策略' in read_interaction.invoke({'message_ref': found['hits'][0]['message_ref']})['content']
    assert search_interactions.invoke({'query': '设备离线', 'date_to': '2000-01-01'})['hits'] == []
    assert [hit['run_id'] for hit in search_interactions.invoke({'query': '设备离线'})['hits']] == [discussion['id']]

    # Remote search may still hold a document after the authoritative message disappears.
    with store.tx() as db:
        db.execute('DELETE FROM messages WHERE run=?', (discussion['id'],))
    assert search_interactions.invoke({'query': '设备离线'})['hits'] == []


def test_new_session_defaults_to_recent_same_owner_tasks(remote):
    from artorias_runtime.application.user_sessions import UserCommands
    from artorias_runtime.integrations.search.conversation import OWNER_TASKS
    from artorias_shared.identity import principal
    from artorias_runtime.tasks.conversation import ConversationEntry

    store, repo, _, client, *_ = remote
    store.bind_identity_mode(True)

    def owned_session(owner):
        token = principal.set(owner)
        try:
            return UserCommands(store, None).create_session()['id']
        finally:
            principal.reset(token)

    history, fresh, foreign = [owned_session(owner) for owner in ('owner', 'owner', 'other')]

    def previous_task(session, goal):
        run, step = add_task(store, repo, session, goal)
        store.finish(run, 'completed', 'Done')
        return step['task']

    old = previous_task(history, 'Sales report')
    recent = previous_task(history, 'Sales report')
    named = previous_task(history, 'Legacy freight reconciliation')
    weak = previous_task(history, 'Freight tracking')
    previous_task(foreign, 'Sales report')
    old_date = '2001-01-01T00:00:00Z'
    with store.tx() as db:
        db.execute('UPDATE tasks SET updated_at=? WHERE id IN (?,?)', (old_date, old, named))
        db.execute('UPDATE task_steps SET updated_at=? WHERE task IN (?,?)', (old_date, old, named))
    store.submit(fresh, 'Find our previous reports', 'fresh-search')
    run = store.claim()
    search = next(tool for tool in ConversationEntry(store, run).tools(repo.search)
                  if tool.name == 'search_tasks')

    assert search.invoke({'query': 'sales report'}) == {
        'status': 'unavailable', 'reason': 'task_index_unavailable', 'hits': [],
    }
    assert search.invoke({'task_ref': old})['hits'][0]['session_id'] == history

    drain(SearchSyncWorker(repo.search, collection=OWNER_TASKS))
    assert search.invoke({'query': 'sales report', 'limit': 1})['hits'][0]['task_ref'] == recent
    assert [hit['task_ref'] for hit in search.invoke({'query': 'sales report'})['hits']] == [recent, old]
    assert not search.invoke({'query': 'unmatched'})['hits']
    assert search.invoke({'query': 'legacy freight reconciliation', 'limit': 1})['hits'][0]['task_ref'] == named
    assert search.invoke({'task_ref': weak, 'scope': 'current_session'})['status'] == 'unavailable'

    # A step's activity can change without a write to the task row or search index.
    from datetime import datetime, timedelta, timezone

    later = datetime.now(timezone.utc) + timedelta(seconds=1)
    with store.tx() as db:
        db.execute('UPDATE task_steps SET updated_at=? WHERE task=?', (later.isoformat(), old))
    revived = search.invoke({'query': 'sales report', 'limit': 1})['hits'][0]
    assert revived['task_ref'] == old
    assert revived['last_activity_at'] == later.isoformat()
    assert revived['updated_at'] == old_date
