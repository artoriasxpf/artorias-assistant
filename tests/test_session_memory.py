import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from artorias_runtime.integrations.memory.client import MemoryClient
from artorias_runtime.integrations.memory.sources import ScopeResolver
from artorias_runtime.integrations.memory.summary import SessionMemory
from artorias_runtime.integrations.memory.summary_source import SummarySource, source_router
from artorias_runtime.integrations.memory.worker import MemoryRelay
from artorias_memory_service.memory.worker import RuntimeSource, SessionSummarizer, SummaryWorker
from artorias_runtime.integrations.search.client import SearchProtocolError
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.models import Plan
from artorias_runtime.tasks.planner import TaskPlanner
from artorias_memory_service.api.app import create_app


@pytest.fixture(params=['sqlite', 'postgres'])
def deployment(request, tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_MEMORY_ENABLED', '1')
    monkeypatch.setenv('ARTORIAS_MEMORY_TOKEN', 'memory-token')
    monkeypatch.delenv('ARTORIAS_MEMORY_SOURCE_URL', raising=False)
    monkeypatch.delenv('ARTORIAS_MEMORY_SOURCE_TOKEN', raising=False)
    dsn = None
    cleanup = None
    if request.param == 'postgres':
        dsn = os.getenv('ARTORIAS_TEST_POSTGRES_DSN')
        if not dsn:
            pytest.skip('ARTORIAS_TEST_POSTGRES_DSN not configured')
        from uuid import uuid4
        import psycopg
        from psycopg.sql import SQL, Identifier
        from artorias_runtime.storage.postgres.store import PostgresStore

        schema = 'memory_test_' + uuid4().hex
        # The embedded FTS5 index is SQLite-only. PostgreSQL uses the outbox.
        monkeypatch.setenv('ARTORIAS_MEMORY_MODE', 'remote')
        store = PostgresStore(dsn, tmp_path/'app.sqlite', schema=schema)

        def cleanup():
            with psycopg.connect(dsn) as connection:
                connection.execute(SQL('DROP SCHEMA {} CASCADE').format(Identifier(schema)))
    else:
        store = Store(tmp_path/'app.sqlite')
    memory_dsn = (os.getenv('ARTORIAS_TEST_MEMORY_POSTGRES_DSN') or dsn) if dsn else None
    try:
        with TestClient(create_app(tmp_path/'search.sqlite', memory_dsn=memory_dsn)) as http:
            def dispatch(request):
                reply = http.request(request.method, request.url.path, content=request.content, headers=request.headers)
                return httpx.Response(reply.status_code, content=reply.content, headers=reply.headers)

            client = MemoryClient('http://memory', 'memory-token', transport=httpx.MockTransport(dispatch))
            try:
                yield store, client, http
            finally:
                client.close()
    finally:
        if cleanup:
            with psycopg.connect(memory_dsn) as connection:
                source = store.query('SELECT id FROM memory_identity')[0]['id']
                for table in ('memory_inbox', 'memory_summary_jobs', 'memory_session_summaries',
                              'memory_preferences', 'memory_preference_requests', 'memory_project_facts'):
                    connection.execute(SQL('DELETE FROM artorias_memory.{} WHERE source=%s').format(Identifier(table)),
                                       (source,))
            cleanup()


def submit(store, session, key):
    return dict(store.submit(session, f'question {key}', key), session=session)


def complete(store, run):
    store.finish(run, 'completed', f"answer {run['id']}")


async def run_worker(deployment, monkeypatch, *, invalid=False, model=None):
    from fastapi import FastAPI

    store, _, memory = deployment
    app = FastAPI()
    token = 'test-source-token'.ljust(32, '-')
    app.include_router(source_router(store, model, token))
    if model is None:
        async def fake_draft(self, scope, previous, output_schema):
            rows = await asyncio.to_thread(self.pairs, **scope)
            ref = 'foreign-id' if invalid else min(rows, key=lambda row: row['accepted_order'])['user_id']
            return {'topics': [{
                'topic_id': None, 'title': 'Earlier topic', 'overview': 'Earlier context', 'message_ids': [ref],
                'items': [{'item_id': None, 'kind': 'decision', 'status': 'active',
                           'text': 'Earlier decision', 'message_ids': [ref]}],
            }], 'session_constraints': []}

        monkeypatch.setattr(SummarySource, 'infer', fake_draft)
    source = RuntimeSource('http://runtime', token, transport=httpx.ASGITransport(app=app))
    async with source.http:
        return await SummaryWorker(memory.app.state.memory_service, source,
                                   SessionSummarizer(source, keep=1, threshold=1)).once()


def test_out_of_order_runs_and_lease_takeover(deployment, monkeypatch):
    store, client, _ = deployment
    session = store.session()
    older, newer, recent = [submit(store, session, key) for key in ('old', 'new', 'recent')]
    complete(store, newer)
    complete(store, older)
    complete(store, recent)
    complete(store, recent)
    assert len(store.query('SELECT id FROM messages WHERE role=?', ('assistant',))) == 3
    commits = store.query('SELECT run,ordinal FROM interaction_commits ORDER BY ordinal')
    assert [row['run'] for row in commits] == [newer['id'], older['id'], recent['id']]
    assert [row['ordinal'] for row in commits] == [1, 2, 3]
    outbox = store.query('SELECT payload FROM memory_outbox ORDER BY rowid')
    # Deliver latest first. The committed earlier interactions are available by ordinal already.
    for row in [*reversed(outbox), outbox[0]]:
        client.publish(json.loads(row['payload']))
    scope = ScopeResolver(store).resolve(session)
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(client.claim_summary, [scope['source']]*2))
    [abandoned] = [claim for claim in claims if claim]
    from artorias_memory_service.memory import service
    with monkeypatch.context() as clock:
        clock.setattr(service.MemoryService, '_now', lambda self, db: 10**10)
        assert asyncio.run(run_worker(deployment, monkeypatch))
        with pytest.raises(SearchProtocolError, match='stale_lease'):
            client.settle_summary(abandoned)
    assert client.read_summary(scope)['covered_ordinal'] == 2
    assert client.read_summary(dict(scope, owner='another-user')) is None

    memory = SessionMemory(store, client)
    recent_ids = [row['id'] for row in store.query('SELECT id FROM messages WHERE session=?', (session,))]
    assert asyncio.run(memory.read(older, recent_ids)) == (None, set())
    next_run = submit(store, session, 'next')
    summary, covered = asyncio.run(memory.read(next_run, recent_ids))
    assert summary['topics'][0]['items'][0]['text'] == 'Earlier decision'
    assert len(covered) == 4
    assert not store.query('SELECT 1 FROM memory_outbox WHERE failed<>0')


def test_transactional_publication_scope_and_planner(deployment, monkeypatch):
    store, client, server = deployment
    session = store.session()
    failed = submit(store, session, 'failed before summary coverage')
    store.finish(failed, 'failed')
    first, paused = [submit(store, session, key) for key in ('completed', 'paused')]
    complete(store, first)
    store.finish(paused, 'waiting')
    second = submit(store, session, 'second')
    complete(store, second)
    assert len(store.query('SELECT ordinal FROM interaction_commits')) == 2
    outbox = store.query('SELECT payload FROM memory_outbox ORDER BY rowid')
    with pytest.raises(KeyError):
        ScopeResolver(store).resolve(session, owner='foreign')
    with pytest.raises(KeyError):
        ScopeResolver(store).resolve(store.session(), run=first['id'])
    event = json.loads(outbox[0]['payload'])
    assert server.post('/v2/memory/events', json=event, headers={'Authorization':'Bearer wrong-token'}).status_code == 401
    with pytest.raises(SearchProtocolError, match='event_conflict'):
        client.publish(event)
        client.publish(dict(event, ordinal=10))
    relay = MemoryRelay(store, client)
    while relay.relay_once():
        pass
    assert not store.query('SELECT event_id FROM memory_outbox')
    assert asyncio.run(run_worker(deployment, monkeypatch))
    for index in range(5):
        complete(store, submit(store, session, f'later-{index}'))
    sent = []

    async def planner(payload):
        sent.append(payload)
        return Plan(kind='chat')

    next_run = dict(submit(store, session, 'next'), input='question next')
    planner = TaskPlanner(store, planner)
    asyncio.run(planner.plan(next_run, []))
    planner.session_memory = SessionMemory(store, client)
    asyncio.run(planner.plan(next_run, []))
    assert 'session_summary' not in sent[0]
    assert sent[1]['session_summary']['covered_ordinal'] == 1
    assert 'question completed' not in [row['content'] for row in sent[1]['recent']]
    assert 'question second' in [row['content'] for row in sent[1]['recent']]
    assert 'question second' not in [row['content'] for row in sent[0]['recent']]
    assert 'question paused' not in [row['content'] for row in sent[1]['recent']]
    raw = [(row['role'], row['content']) for row in sent[1]['recent']]
    assert raw.count(('user', 'question failed before summary coverage')) == 1
    assert ('user', 'question next') not in raw
    assert raw[:2] == [('user', 'question failed before summary coverage'), ('user', 'question second')]
    second_ref, = [row for row in sent[1]['recent'] if row['content'] == 'question second']
    assert second_ref['message_ref'] and second_ref['run_id']


def test_rebuild_event_invalidates_old_lease_and_replays_summary(deployment, monkeypatch):
    store, client, _ = deployment
    session = store.session()
    complete(store, submit(store, session, 'first'))
    complete(store, submit(store, session, 'second'))
    relay = MemoryRelay(store, client)
    while relay.relay_once():
        pass
    assert asyncio.run(run_worker(deployment, monkeypatch))
    scope = ScopeResolver(store).resolve(session)
    assert client.read_summary(scope)['version'] == 1

    from artorias_runtime.integrations.memory.sources import publish

    tail = submit(store, session, 'tail')
    complete(store, tail)
    assert relay.relay_once()
    old_lease = client.claim_summary(scope['source'])
    with store.tx() as db:
        publish(db, session, 'summary.rebuild', tail['id'], version='test-rebuild', ordinal=3)
    assert relay.relay_once()
    assert client.read_summary(scope) is None
    with pytest.raises(SearchProtocolError, match='stale_lease'):
        client.settle_summary(old_lease)
    assert asyncio.run(run_worker(deployment, monkeypatch))
    rebuilt = client.read_summary(scope)
    assert rebuilt['schema_version'] == 2 and rebuilt['covered_ordinal'] == 2 and rebuilt['version'] == 1


def test_source_validation_leaves_job_pending(deployment, monkeypatch):
    store, client, _ = deployment
    session = store.session()
    for key in ('source', 'tail'):
        complete(store, submit(store, session, key))

    relay = MemoryRelay(store, client)
    while relay.relay_once():
        pass
    assert asyncio.run(run_worker(deployment, monkeypatch, invalid=True))
    assert client.read_summary(ScopeResolver(store).resolve(session)) is None
    assert client.claim_summary(ScopeResolver(store).resolve(session)['source']) is None


def test_chat_injects_summary_but_scoped_execution_does_not(deployment, tmp_path, monkeypatch):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from artorias_local_app.bootstrap import create_engine
    from artorias_runtime.agent.checkpoints import SQLiteCheckpointProvider
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.integrations.search.outbox import OutboxTextIndex
    from task_fixtures import finish_message, plan_item

    store, client, _ = deployment
    session = store.session()
    for key in ('past', 'tail'):
        complete(store, submit(store, session, key))
    relay = MemoryRelay(store, client)
    while relay.relay_once():
        pass
    assert asyncio.run(run_worker(deployment, monkeypatch))
    for index in range(16):
        complete(store, submit(store, session, f'later-{index}'))
    requests = []
    tool_bindings = []

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            tool_bindings.append({tool.name for tool in tools})
            return self

        def _generate(self, messages, *args, **kwargs):
            requests.append(messages)
            return super()._generate(messages, *args, **kwargs)

    model = Model(disable_streaming=True, messages=iter([
        AIMessage(content='chat delivered'), finish_message('scoped result'),
    ]))
    engine = create_engine(tmp_path, store, model_factory=lambda: model,
                           checkpoint_provider=SQLiteCheckpointProvider(tmp_path/'chat-checkpoints.sqlite'))
    engine.session_memory = SessionMemory(store, client)
    chat = dict(submit(store, session, 'chat'), input='question chat')

    async def execute_chat():
        return [event async for event in engine.execute(chat)]

    assert asyncio.run(execute_chat())[-1][1]['text'] == 'chat delivered'
    assert any('Earlier decision' in str(message.content) for message in requests[0])
    assert not any(message.content == 'question past' for message in requests[0])
    assert any(str(message.content).endswith('\nquestion tail') for message in requests[0])
    assert sum(message.content == 'question chat' for message in requests[0]) == 1

    task = dict(submit(store, session, 'scoped'), input='question scoped')
    runtime = TaskRuntime(tmp_path, store, engine=engine, text_index=OutboxTextIndex(client))
    runtime.repo.install(task, Plan(kind='tasks', items=[plan_item('only', 'scoped goal')]), [])
    step = store.query('SELECT * FROM task_steps WHERE run=?', (task['id'],))[0]

    async def execute_step():
        return [event async for event in engine.execute(runtime._scope(task, step))]

    assert any(kind == 'step.submitted' for kind, _ in asyncio.run(execute_step()))
    execution = requests[1]
    assert not any('Earlier decision' in str(message.content) for message in execution)
    snapshot_index, = [i for i, message in enumerate(execution) if message.name == 'artorias_task_snapshot']
    snapshot = execution[snapshot_index]
    expected = json.loads(store.query('SELECT body FROM context_snapshots WHERE run=?', (task['id'],))[0]['body'])
    assert snapshot.type == 'system'
    assert json.loads(snapshot.content.split('\n', 1)[1]) == expected
    assert execution[snapshot_index + 1].name == 'artorias_available_evidence'
    assert [m.content for m in execution if m.type == 'human'] == ['question scoped']
    assert {'project_read', 'finish_step'} <= set.union(*tool_bindings)


def test_explicit_preferences_across_sessions(deployment, tmp_path):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from artorias_runtime.agent.service import DeepAgentRuntime
    from artorias_runtime.application.user_sessions import UserCommands
    from artorias_shared.identity import principal
    from artorias_runtime.agent.checkpoints import SQLiteCheckpointProvider
    from artorias_runtime.integrations.memory.preferences import UserPreferences
    from artorias_runtime.integrations.search.outbox import OutboxTextIndex
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime

    store, client, _ = deployment
    store.bind_identity_mode(True)
    users = UserCommands(store, None)

    def create_session(owner):
        token = principal.set(owner)
        try:
            return users.create_session()['id']
        finally:
            principal.reset(token)

    first, second, foreign = (create_session(owner) for owner in ('owner', 'owner', 'other'))
    requests, plan_requests = [], []

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            requests.append(messages)
            return super()._generate(messages, *args, **kwargs)

    model = Model(disable_streaming=True, messages=iter([AIMessage(content='收到') for _ in range(4)]))
    class Workspace:
        def describe(self):
            return {}

    engine = DeepAgentRuntime(
        tmp_path, store, model_factory=lambda: model,
        checkpoint_provider=SQLiteCheckpointProvider(tmp_path/'pref-checkpoints.sqlite'),
        workspace_factory=lambda _: Workspace(), tool_factory=lambda *_: [],
    )

    async def plan(payload):
        plan_requests.append(payload)
        return Plan(kind='chat')

    runtime = TaskRuntime(tmp_path, store, engine=engine, planner=plan, text_index=OutboxTextIndex(client))
    prefs = UserPreferences(store, client)
    runtime.user_preferences = runtime.task_planner.user_preferences = engine.user_preferences = prefs
    runtime.repo.candidates = lambda *_: []
    scheduler = Scheduler(store, runtime)

    def send(session, text, key):
        store.submit(session, text, key)
        run = store.claim()
        assert run['session'] == session
        asyncio.run(scheduler.execute(run))
        replies = store.query("SELECT content FROM messages WHERE run=? AND role='assistant'", (run['id'],))
        return run, replies[0]['content']

    remembered, reply = send(first, '以后用中文', 'remember')
    assert reply == '已更新偏好。'
    assert not plan_requests and not requests
    assert not store.query('SELECT * FROM interaction_commits WHERE run=?', (remembered['id'],))
    send(second, '这次用英文', 'override')
    assert plan_requests[-1]['user_preferences'] == {'language': '中文'}
    assert plan_requests[-1]['input'] == '这次用英文'
    assert '中文' in next(message.content for message in requests[-1] if message.name == 'artorias_user_preferences')
    send(foreign, '你好', 'foreign')
    assert 'user_preferences' not in plan_requests[-1]
    assert all(message.name != 'artorias_user_preferences' for message in requests[-1])
    send(second, '纠正：语言=英文', 'correct')
    send(first, '请继续', 'followup')
    assert plan_requests[-1]['user_preferences'] == {'language': '英文'}
    assert not any('以后用中文' in str(message.content) for message in requests[-1])
    forgotten, reply = send(first, '忘记：语言', 'forget')
    assert reply == '已忘记这项偏好。'
    assert '随后' in asyncio.run(prefs.apply(remembered))
    store.finish(forgotten, 'completed', '已忘记这项偏好。')
    assert len(store.query("SELECT id FROM messages WHERE run=? AND role='assistant'", (forgotten['id'],))) == 1
    send(second, '请回答', 'verify-revoked')
    assert 'user_preferences' not in plan_requests[-1]
    assert all(message.name != 'artorias_user_preferences' and '纠正：语言=英文' not in str(message.content)
               for message in requests[-1])


def test_preference_conflicts_and_delayed_source(deployment):
    store, client, server = deployment
    search_scope = ScopeResolver(store).resolve(store.session())
    scope = dict(search_scope)
    scope.pop('session')
    first = dict(scope, name='tone', action='remember', value='formal', source_order=2,
                 expected_version=0, request_id='first')
    assert client.command_preference(first)['version'] == 1
    body = dict(search_scope, query='tone FORMAL', kinds=['preference'])
    headers = {'Authorization': 'Bearer memory-token'}
    result = server.post('/v2/memory/search', json=body, headers=headers)
    assert result.json()['hits'] == [{'kind': 'preference', 'field': 'tone', 'text': 'formal', 'version': 1}]
    with pytest.raises(SearchProtocolError, match='request_conflict'):
        client.command_preference(dict(first, value='casual'))
    forgotten = dict(first, action='forget', value=None, source_order=4,
                     expected_version=1, request_id='forget')
    assert client.command_preference(forgotten)['version'] == 2
    assert client.command_preference(first)['superseded']
    with pytest.raises(SearchProtocolError, match='stale_source'):
        client.command_preference(dict(first, source_order=3, expected_version=2, request_id='late'))
    with pytest.raises(SearchProtocolError, match='stale_version'):
        client.command_preference(dict(first, source_order=5, request_id='stale'))
    assert client.read_preferences(scope) == [{'name': 'tone', 'version': 2, 'value': None}]
    assert server.post('/v2/memory/search', json=body, headers=headers).json()['hits'] == []


@pytest.mark.skipif(os.getenv('ARTORIAS_TEST_REAL_MEMORY') != '1', reason='configured provider opt-in required')
def test_real_model_summarizes_new_session(deployment, monkeypatch):
    from artorias_runtime.model_provider.factory import create_model
    from artorias_runtime.model_provider.tokens import count_input_tokens

    catalog_path = Path(os.getenv('ARTORIAS_DATA') or './data') / 'app.sqlite'
    assert catalog_path.is_file(), 'Configure a provider in local Model Settings before running this test'
    model = create_model(store=Store(catalog_path))
    store, client, _ = deployment
    session = store.session()
    fact = 'WILLOW-1729'
    covered = store.submit(
        session,
        f'会议已确认交付编号为 {fact}。'
        + '以下是已归档的会议记录，重复说明仅用于归档。' * 60,
        'accepted',
    )
    store.finish(dict(covered, session=session), 'completed', f'记录已确认的交付编号 {fact}。')
    other = store.submit(session, '最后一轮保留原文，专用标记 TAIL-2029。', 'tail')
    store.finish(dict(other, session=session), 'completed', '留作原文。')
    relay = MemoryRelay(store, client)
    while relay.relay_once():
        pass
    assert asyncio.run(run_worker(deployment, monkeypatch, model=lambda session: model))
    run = submit(store, session, 'continue')
    messages = store.query('SELECT id,role,content FROM messages WHERE session=? AND run=?',
                           (session, covered['id']))
    refs = {message['id'] for message in messages}
    summary, covered_refs = asyncio.run(SessionMemory(store, client).read(run, list(refs)))
    assert summary, 'Provider did not produce a usable persisted summary'
    assert summary['covered_ordinal'] == 1 and covered_refs == refs
    assert any(fact in topic['overview'] or any(fact in item['text'] for item in topic['items'])
               for topic in summary['topics'])
    assert 'TAIL-2029' not in json.dumps(summary)
    raw_tokens = count_input_tokens([{'role': row['role'], 'content': row['content']} for row in messages]).tokens
    summary_tokens = count_input_tokens([{'role': 'system', 'content': json.dumps(summary, ensure_ascii=False)}]).tokens
    assert summary_tokens < raw_tokens
    print(f'Finished new-session summary evaluation: raw={raw_tokens} tokens, summary={summary_tokens} tokens.')


def test_memory_service_lifespan_recovers_from_offline_source(tmp_path, monkeypatch):
    from threading import Event
    from time import monotonic, sleep

    from fastapi import FastAPI
    from artorias_memory_service.memory import worker

    token = 'test-source-token'.ljust(32, '-')
    monkeypatch.setenv('ARTORIAS_MEMORY_ENABLED', '1')
    monkeypatch.setenv('ARTORIAS_MEMORY_SOURCE_URL', 'http://runtime')
    monkeypatch.setenv('ARTORIAS_MEMORY_SOURCE_TOKEN', token)
    monkeypatch.setenv('ARTORIAS_MEMORY_RECENT_PAIRS', '1')
    monkeypatch.setenv('ARTORIAS_MEMORY_SUMMARY_CHARS', '1')
    store = Store(tmp_path/'app.sqlite')
    session = store.session()
    complete(store, submit(store, session, 'first'))
    complete(store, submit(store, session, 'tail'))

    runtime = FastAPI()
    runtime.include_router(source_router(store, None, token))
    scope = ScopeResolver(store).resolve(session)

    async def draft(self, scope, previous, output_schema):
        rows = await asyncio.to_thread(self.pairs, **scope)
        return {'topics': [{'topic_id': None, 'title': 'Runtime test', 'overview': 'Draft from Runtime',
                            'message_ids': [rows[0]['user_id']], 'items': []}], 'session_constraints': []}

    monkeypatch.setattr(SummarySource, 'infer', draft)
    available = Event()
    offline = Event()

    class Transport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            if not available.is_set():
                offline.set()
                raise httpx.ConnectError('Runtime unavailable', request=request)
            return await super().handle_async_request(request)

    monkeypatch.setattr(worker, 'RuntimeSource',
                        lambda url, token: RuntimeSource(url, token, transport=Transport(app=runtime)))
    with TestClient(runtime) as api:
        body = dict(scope, after=0, through=1)
        assert api.post('/internal/memory/source/pairs', json=body).status_code == 401
        headers = {'Authorization': f'Bearer {token}'}
        assert api.post('/internal/memory/source/pairs', json=dict(body, owner='other'),
                        headers=headers).status_code == 404
        assert api.post('/internal/memory/source/pairs', json=dict(body, source='other'),
                        headers=headers).status_code == 404
        assert api.post('/internal/memory/source/pairs', json=body, headers=headers).is_success

    with TestClient(create_app(tmp_path/'search.sqlite', token='search-token')) as memory:
        headers = {'Authorization': 'Bearer search-token'}
        assert offline.wait(2)
        for row in store.query('SELECT payload FROM memory_outbox'):
            assert memory.post('/v2/memory/events', json=json.loads(row['payload']), headers=headers).is_success
        endpoint = '/v2/memory/sessions/read'
        assert memory.post(endpoint, json=scope, headers=headers).json()['summary'] is None
        available.set()
        until = monotonic() + 5
        while monotonic() < until:
            state = memory.post(endpoint, json=scope, headers=headers).json()['summary']
            if state:
                break
            sleep(.05)
        assert state and state['covered_ordinal'] == 1
        body = dict(scope, query='ＲＵＮＴＩＭＥ', kinds=['summary'], limit=1)
        results = memory.post('/v2/memory/search', json=body, headers=headers).json()['hits']
        assert results[0]['text'] == 'Draft from Runtime'
        assert results[0]['message_ids'] == state['topics'][0]['message_ids']
        for filtered in (dict(body, owner='other'), dict(body, session='other'), dict(body, source='other'),
                         dict(body, kinds=['preference'])):
            assert memory.post('/v2/memory/search', json=filtered, headers=headers).json()['hits'] == []
        assert memory.post('/v2/memory/search', json=body).status_code == 401


def test_project_registration_recall_handles_and_revocation(deployment, tmp_path):
    from artorias_local_app.bootstrap import create_engine
    from artorias_runtime.integrations.memory.projects import ProjectMemory
    from artorias_runtime.integrations.memory.tools import project_memory_tools

    store, client, _ = deployment
    engine = create_engine(tmp_path, store)
    projects = ProjectMemory(store, client, engine.workspace_factory)
    first, second = store.session(), store.session()
    for name in ('reports', 'other'):
        (tmp_path/'workspaces'/'default'/name).mkdir(parents=True)

    def command(session, text):
        run = dict(store.submit(session, text, text), session=session, input=text)
        reply = asyncio.run(projects.apply(run))
        store.finish(run, 'completed', reply)
        return run, reply

    assert '已登记' in command(first, '/project register .')[1]
    assert '已登记' in command(first, '/project register reports')[1]
    _, remembered = command(first, '/project remember reports :: Render the project report as Markdown.')
    ref = remembered.split()[-1].rstrip('。')
    assert 'Render the project report' in command(second, '/project list reports')[1]
    assert '尚无' in command(second, '/project list other')[1]

    run = submit(store, second, 'report')
    run['interaction_locations'] = [{'intent': 'reports'}]
    worker = projects.execution(run, engine.workspace_factory(run), 'unit:report', 'render report')
    sibling = projects.execution(run, engine.workspace_factory(run), 'unit:sibling', 'unrelated')
    assert worker.current()[0]['id'] == ref
    assert not sibling.current()
    search, read = project_memory_tools(worker)
    found = asyncio.run(search.ainvoke({'query': 'report', 'limit': 1}))
    assert found['hits'] == [{'id': ref, 'version': 1}]
    assert asyncio.run(project_memory_tools(sibling)[1].ainvoke({'ref': ref, 'version': 1}))['status'] == 'unavailable'
    receipt = asyncio.run(read.ainvoke({'ref': ref, 'version': 1, 'limit': 10}))
    assert receipt['status'] == 'queued_for_context' and receipt['has_more']
    chosen = worker.current()
    assert chosen[0]['mode'] == 'active' and chosen[0]['text'] == 'Render the'
    worker.record(chosen)
    row = store.query('SELECT body FROM memory_project_threads WHERE thread=?', ('unit:report',))[0]
    assert json.loads(row['body'])['injected'][0]['id'] == ref
    assert 'Render the' not in row['body']

    unauthorized = dict(run, interaction_locations=[{'intent': 'other'}])
    assert not projects.execution(unauthorized, engine.workspace_factory(unauthorized),
                                  'unit:report', 'report').current()

    assert '已撤销' in command(second, f'/project forget reports :: {ref}')[1]
    restored = projects.execution(run, engine.workspace_factory(run), 'unit:report', 'report')
    assert not restored.current() and restored.read(ref, 1, 0, 10)['status'] == 'unavailable'
    assert '已被撤销' in command(first, '/project remember reports :: Render the project report as Markdown.')[1]


def test_project_notes_are_request_only(deployment, tmp_path):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from artorias_local_app.bootstrap import create_engine
    from artorias_runtime.integrations.memory.projects import ProjectMemory

    store, client, _ = deployment
    session = store.session()
    requests = []

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            requests.append(messages)
            return super()._generate(messages, *args, **kwargs)

    model = Model(disable_streaming=True, messages=iter([]))
    engine = create_engine(tmp_path, store, model_factory=lambda: model)
    projects = engine.project_memory = ProjectMemory(store, client, engine.workspace_factory)
    (tmp_path/'workspaces'/'default').mkdir(parents=True)

    async def command(text):
        run = dict(store.submit(session, text, text), session=session, input=text)
        return await projects.apply(run)

    async def execute(run):
        return [event async for event in engine.execute(run)]

    asyncio.run(command('/project register .'))
    remembered = asyncio.run(command('/project remember . :: Report marker ORCHID-218.'))
    ref = remembered.split()[-1].rstrip('。')
    model.messages = iter([
        AIMessage(content='', tool_calls=[{'name': 'search_memory', 'args': {'query': 'ORCHID'},
                                         'id': 'search-1', 'type': 'tool_call'}]),
        AIMessage(content='', tool_calls=[{'name': 'read_memory', 'args': {'ref': ref, 'version': 1},
                                         'id': 'read-1', 'type': 'tool_call'}]),
        AIMessage(content='done'), AIMessage(content='done'),
    ])
    run = dict(submit(store, session, 'project-request'), input='Make a report', step_key='s',
               task_context={'execution_scope': {'goal': 'Report'}}, execution_request='Make a report')
    assert asyncio.run(execute(run))
    assert any(message.name == 'artorias_project_memory' and 'ORCHID-218' in message.content
               and '"mode": "active"' in message.content for message in requests[-1])
    assert not any('ORCHID-218' in str(message.content) for message in requests[-1] if message.type == 'tool')
    asyncio.run(command(f'/project forget . :: {ref}'))
    assert asyncio.run(execute(run))
    assert not any('ORCHID-218' in str(message.content) for message in requests[-1])


def test_history_tools_resolve_summary_evidence_and_task_steps(deployment, tmp_path):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage, ToolMessage

    from artorias_runtime.agent.checkpoints import SQLiteCheckpointProvider
    from artorias_runtime.agent.service import DeepAgentRuntime
    from artorias_runtime.integrations.memory.history_tools import conversation_history_tools
    from artorias_runtime.tasks.repository import TaskRepository
    from task_fixtures import plan_item

    store, _, _ = deployment
    session, other = store.session(), store.session()
    old = dict(submit(store, session, 'report'), input='question report')
    TaskRepository(store).install(old, Plan(kind='tasks', items=[
        plan_item('analyze', 'Analyze sales'),
        plan_item('save', 'Save report'),
    ]), [])
    with store.tx() as db:
        db.execute("UPDATE task_steps SET status='delivered',result=?,result_json=? WHERE run=? AND key='save'",
                   ('Saved report', json.dumps({'submitted': {'step_outcome': 'completed'},
                                                'verified_deliveries': {'artifact-1': {}}}), old['id']))
    store.finish(old, 'completed', 'The report is ready.')
    user, assistant = store.query('SELECT id FROM messages WHERE run=? ORDER BY rowid', (old['id'],))
    failed = dict(submit(store, session, 'failed-report'), input='question failed-report')
    TaskRepository(store).install(failed, Plan(kind='tasks', items=[plan_item('export', 'Export report')]), [])
    with store.tx() as db:
        db.execute("UPDATE task_steps SET status='failed' WHERE run=?", (failed['id'],))
    store.emit(session, failed['id'], 'task.failed', {'key': 'export', 'reason': 'Device offline'})
    store.finish(failed, 'failed')
    chat = submit(store, session, 'discussion')
    complete(store, chat)
    foreign = submit(store, other, 'foreign')
    complete(store, foreign)
    current = submit(store, session, 'ask')
    future = submit(store, session, 'future')
    complete(store, future)

    def user_ref(run):
        return store.query("SELECT id FROM messages WHERE run=? AND role='user'", (run['id'],))[0]['id']

    tools = {tool.name: tool for tool in conversation_history_tools(store, current)}
    read_interaction, read_task = tools['read_interaction'], tools['read_task']
    ref = {'message_ref': assistant['id']}
    interaction = read_interaction.invoke({**ref, 'limit': 3})
    assert interaction['content'] == 'The'
    assert interaction['message_refs'] == {'user': user['id'], 'assistant': assistant['id']}
    assert read_interaction.invoke({**ref, 'offset': interaction['next_offset']})['content'] == ' report is ready.'
    assert len({step['task_ref'] for step in interaction['steps']}) == 2
    saved = next(step for step in interaction['steps'] if step['step_key'] == 'save')
    delivery = read_task.invoke({'task_ref': saved['task_ref'], 'step_ref': {
        'run_id': saved['run_id'], 'step_key': saved['step_key'],
    }})
    assert delivery['delivery']['content'] == 'Saved report'
    assert delivery['outcome'] == 'completed'
    assert delivery['artifact_refs'] == ['artifact-1']
    assert read_interaction.invoke({'message_ref': user_ref(chat)})['steps'] == []
    failed_chat = read_interaction.invoke({'message_ref': user_ref(failed)})
    assert 'assistant' not in failed_chat['message_refs']
    step, = failed_chat['steps']
    step_call = {'task_ref': step['task_ref'], 'step_ref': {'run_id': step['run_id'], 'step_key': step['step_key']}}
    assert read_task.invoke(step_call)['failure_reason'] == 'Device offline'
    assert read_task.invoke({'task_ref': step['task_ref']})['steps'][0]['message_ref'] == user_ref(failed)
    assert read_task.invoke({**step_call, 'task_ref': interaction['steps'][0]['task_ref']}) == {'status': 'unavailable'}
    for hidden in (foreign, current, future):
        assert read_interaction.invoke({'message_ref': user_ref(hidden)}) == {'status': 'unavailable'}
    assert read_interaction.invoke({'message_ref': user_ref(old)})['steps'] == interaction['steps']

    requests = []

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            assert {'read_interaction', 'read_task'} <= {tool.name for tool in tools}
            return self

        def _generate(self, messages, *args, **kwargs):
            requests.append(messages)
            return super()._generate(messages, *args, **kwargs)

    class Workspace:
        def describe(self):
            return {}

    class Memory:
        async def context(self, run):
            return {'entries': [{'message_ids': [assistant['id']], 'text': 'Report discussion'}]}, []

    model = Model(disable_streaming=True, messages=iter([
        AIMessage(content='', tool_calls=[{'name': 'read_interaction', 'args': ref, 'id': 'recall', 'type': 'tool_call'}]),
        AIMessage(content='The report is ready.'),
    ]))
    engine = DeepAgentRuntime(
        tmp_path, store, model_factory=lambda: model, workspace_factory=lambda _: Workspace(),
        tool_factory=lambda *_: [], checkpoint_provider=SQLiteCheckpointProvider(tmp_path/'history-checkpoints.sqlite'),
    )
    engine.session_memory = Memory()

    async def execute():
        return [event async for event in engine.execute(dict(current, input='What happened?'))]

    asyncio.run(execute())
    assert any(message.name == 'artorias_session_summary' and assistant['id'] in message.content
               for message in requests[0])
    assert any(isinstance(message, ToolMessage) and 'The report is ready.' in message.content
               for message in requests[-1])


def test_manage_session_memory(deployment, monkeypatch):
    from fastapi import FastAPI
    from artorias_runtime.application import session_memory

    store, client, memory = deployment
    sid, other = store.session(), store.session()
    for key in ('one', 'two'):
        complete(store, submit(store, sid, key))
    relay = MemoryRelay(store, client)
    while relay.relay_once():
        pass
    assert asyncio.run(run_worker(deployment, monkeypatch))
    app = FastAPI()
    monkeypatch.setattr(session_memory, 'MemoryClient', lambda: client)
    monkeypatch.setattr(client, 'close', lambda: None)
    app.include_router(session_memory.memory_router(store), prefix='/api')
    base = f'/api/sessions/{sid}/memory'
    with TestClient(app) as browser:
        summary = browser.get(base).json()['summary']
        topic, = summary['topics']
        item, = topic['items']
        assert topic['started_at'] and topic['updated_at']
        mid = topic['message_ids'][0]
        assert browser.get(base + '/messages/' + mid).json()['content'] == 'question one'
        assert browser.get(f'/api/sessions/{other}/memory/messages/{mid}').status_code == 404
        edit = dict(action='edit_item', version=summary['version'], topic_id=topic['topic_id'],
                    item_id=item['item_id'], text='Corrected')
        assert browser.post(base + '/edit', json=edit).json()['summary']['topics'][0]['items'][0]['text'] == 'Corrected'
        assert browser.post(base + '/edit', json=edit).status_code == 409
        assert browser.post(base + '/edit', json=dict(edit, owner='foreign')).status_code == 422
        assert browser.post(base + '/rebuild').status_code == 202
        assert relay.relay_once()
        assert browser.get(base).json()['summary'] is None
        with memory.app.state.memory_service.database.transaction() as db:
            assert db.execute('SELECT count(*) AS n FROM memory_session_topics WHERE session=?',
                              (sid,)).fetchone()['n'] == 0


def test_indexed_recall_and_paginated_management(deployment, monkeypatch):
    from fastapi import FastAPI
    from artorias_memory_service.memory import topic_store
    from artorias_runtime.application import session_memory

    store, client, memory = deployment
    sid = store.session()
    scope = ScopeResolver(store).resolve(sid)
    key = tuple(scope[k] for k in ('source', 'owner', 'session'))
    service = memory.app.state.memory_service
    topics = [
        dict(topic_id=f't{i}', title='Deployment', overview='History', items=[],
             message_ids=['evidence'], updated_ordinal=i+1, created_ordinal=i+1,
             started_at='2000-01-01T00:00:00+00:00', updated_at='2000-01-01T00:00:00+00:00')
        for i in range(70)
    ]
    topics[0]['items'] = [
        dict(item_id='i', kind='decision', status='active', text='orionunique',
             updated_ordinal=1, message_ids=['evidence'])
    ]
    original = dict(schema_version=2, version=1, covered_ordinal=70, topics=topics, session_constraints=[])
    with service.database.transaction(write=True) as db:
        topic_store.save(db, key, original)
    projected = client.read_summary(scope, query='orionunique')
    assert projected['topics'][0]['topic_id'] == 't0'
    assert projected['topics'][0]['items'][0]['text'] == 'orionunique'
    app = FastAPI()
    monkeypatch.setattr(session_memory, 'MemoryClient', lambda: client)
    monkeypatch.setattr(client, 'close', lambda: None)
    app.include_router(session_memory.memory_router(store), prefix='/api')
    base = f'/api/sessions/{sid}/memory'
    with TestClient(app) as browser:
        first = browser.get(base, params={'offset': 0, 'limit': 20}).raise_for_status().json()
        last = browser.get(base, params={'offset': 60, 'limit': 20}).raise_for_status().json()
        assert first['next_offset'] == 20 and last['next_offset'] is None
        assert [t['topic_id'] for t in first['summary']['topics']] == [f't{i}' for i in range(69, 49, -1)]
        assert last['summary']['topics'][-1]['topic_id'] == 't0'
        edit = dict(action='merge_topic', version=1, topic_id='t69', source_id='t0', ack_only=True)
        assert browser.post(base + '/edit', json=edit).raise_for_status().json() == {'summary': None}
        assert browser.post(base + '/edit', json=edit).status_code == 409
        found = client.read_summary(scope, query='orionunique')
        assert found['topics'][0]['topic_id'] == 't69'
        assert len(client.read_summary(scope)['topics']) == 69
        with service.database.transaction() as db:
            assert db.execute('SELECT 1 FROM memory_topic_terms WHERE ' + topic_store.SCOPE +
                              " AND topic_id='t0'", key).fetchone() is None
