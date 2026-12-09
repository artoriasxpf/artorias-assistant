import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from artorias_runtime.integrations.memory.client import MemoryClient
from artorias_runtime.integrations.memory.sources import ScopeResolver
from artorias_runtime.integrations.memory.summary import SessionMemory, SessionSummarizer
from artorias_runtime.integrations.memory.worker import MemoryWorker
from artorias_runtime.integrations.search.client import SearchProtocolError
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.models import Plan
from artorias_runtime.tasks.planner import TaskPlanner
from artorias_search_service.api.app import create_app


@pytest.fixture(params=['sqlite', 'postgres'])
def deployment(request, tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_MEMORY_ENABLED', '1')
    monkeypatch.setenv('ARTORIAS_MEMORY_TOKEN', 'memory-token')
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
        store = PostgresStore(dsn, tmp_path/'app.sqlite', schema=schema)

        def cleanup():
            with psycopg.connect(dsn) as connection:
                connection.execute(SQL('DROP SCHEMA {} CASCADE').format(Identifier(schema)))
    else:
        store = Store(tmp_path/'app.sqlite')
    try:
        with TestClient(create_app(tmp_path/'search.sqlite', token='search-token', memory_dsn=dsn)) as http:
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
            with psycopg.connect(dsn) as connection:
                source = store.query('SELECT id FROM memory_identity')[0]['id']
                for table in ('memory_inbox', 'memory_summary_jobs', 'memory_session_summaries'):
                    connection.execute(SQL('DELETE FROM artorias_memory.{} WHERE source=%s').format(Identifier(table)),
                                       (source,))
            cleanup()


def submit(store, session, key):
    return dict(store.submit(session, f'question {key}', key), session=session)


def complete(store, run):
    store.finish(run, 'completed', f"answer {run['id']}")


class Summarizer(SessionSummarizer):
    async def summarize(self, session, previous, messages):
        return {'entries': [
            {'kind': 'decision', 'text': 'Earlier decision', 'message_ids': [messages[0]['id']]}
        ]}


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
    worker = MemoryWorker(store, client, Summarizer(store, None, keep=1, threshold=1))
    outbox = store.query('SELECT payload FROM memory_outbox ORDER BY rowid')
    # Deliver latest first. The committed earlier interactions are available by ordinal already.
    for row in [*reversed(outbox), outbox[0]]:
        client.publish(json.loads(row['payload']))
    scope = ScopeResolver(store).resolve(session)
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(client.claim_summary, [scope['source']]*2))
    [abandoned] = [claim for claim in claims if claim]
    from artorias_search_service.memory import service
    with monkeypatch.context() as clock:
        clock.setattr(service.MemoryService, '_now', lambda self, db: 10**10)
        assert asyncio.run(worker.summarize_once())
        with pytest.raises(SearchProtocolError, match='stale_lease'):
            client.settle_summary(abandoned)
    assert client.read_summary(scope)['covered_ordinal'] == 2
    assert client.read_summary(dict(scope, owner='another-user')) is None

    memory = SessionMemory(store, client)
    recent_ids = [row['id'] for row in store.query('SELECT id FROM messages WHERE session=?', (session,))]
    assert asyncio.run(memory.read(older, recent_ids)) == (None, set())
    next_run = submit(store, session, 'next')
    summary, covered = asyncio.run(memory.read(next_run, recent_ids))
    assert summary['entries'][0]['text'] == 'Earlier decision'
    assert len(covered) == 4
    assert not store.query('SELECT 1 FROM memory_outbox WHERE failed<>0')


def test_transactional_publication_scope_and_planner(deployment):
    store, client, server = deployment
    session = store.session()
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
    assert server.post('/v2/memory/events', json=event, headers={'Authorization':'Bearer search-token'}).status_code == 401
    with pytest.raises(SearchProtocolError, match='event_conflict'):
        client.publish(event)
        client.publish(dict(event, ordinal=10))
    worker = MemoryWorker(store, client, Summarizer(store, None, keep=1, threshold=1))
    while worker.relay_once():
        pass
    assert not store.query('SELECT event_id FROM memory_outbox')
    assert asyncio.run(worker.summarize_once())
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
    assert {'role':'user','content':'question completed'} not in sent[1]['recent']
    assert {'role':'user','content':'question second'} in sent[1]['recent']


def test_source_validation_leaves_job_pending(deployment):
    store, client, _ = deployment
    session = store.session()
    for key in ('source', 'tail'):
        complete(store, submit(store, session, key))

    class BadSummary(Summarizer):
        async def summarize(self, session, previous, messages):
            return {'entries': [{'kind':'topic','text':'made up','message_ids':['foreign-id']}]}

    worker = MemoryWorker(store, client, BadSummary(store, None, keep=1, threshold=1))
    while worker.relay_once():
        pass
    assert asyncio.run(worker.summarize_once())
    assert client.read_summary(ScopeResolver(store).resolve(session)) is None
    assert client.claim_summary(worker.source) is None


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
    worker = MemoryWorker(store, client, Summarizer(store, None, keep=1, threshold=1))
    while worker.relay_once():
        pass
    assert asyncio.run(worker.summarize_once())
    requests = []

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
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

    task = dict(submit(store, session, 'scoped'), input='question scoped')
    runtime = TaskRuntime(tmp_path, store, engine=engine, text_index=OutboxTextIndex(client))
    runtime.repo.install(task, Plan(kind='tasks', items=[plan_item('only', 'scoped goal')]), [])
    step = store.query('SELECT * FROM task_steps WHERE run=?', (task['id'],))[0]

    async def execute_step():
        return [event async for event in engine.execute(runtime._scope(task, step))]

    assert any(kind == 'step.submitted' for kind, _ in asyncio.run(execute_step()))
    assert not any('Earlier decision' in str(message.content) for message in requests[1])
