import json
import os
from contextlib import contextmanager
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from artorias_api.runtime_client import RuntimeCommandClient
from artorias_runtime.application.http import command_app
from artorias_shared.reviews import Decision
from artorias_shared.workspace import ConnectorUnavailable


def test_command_transport_contract():
    class Commands:
        def create_session(self):
            return {'id': 's'}

        def submit_message(self, session, text, request_key):
            raise ValueError('conflicting input')

        def decide(self, run, decision, request_seq):
            return {'run': run, 'decision': decision, 'seq': request_seq}

        def cancel_run(self, run):
            raise KeyError(run)

        def review(self, session, review_id, decision):
            return {'id': review_id, 'decision': decision.decision}

        def resume_execution(self, sid, step_id, generation, additional_calls, request_key):
            return {'step': step_id, 'budget': additional_calls}

    token = 'a' * 32
    with TestClient(command_app(Commands(), token)) as http:
        commands = RuntimeCommandClient(http)
        with pytest.raises(ConnectorUnavailable):
            commands.create_session()
        http.headers['authorization'] = 'Bearer ' + token
        assert commands.create_session() == {'id': 's'}
        with pytest.raises(ValueError, match='conflicting input'):
            commands.submit_message('s', 'hello', 'k')
        with pytest.raises(KeyError):
            commands.cancel_run('missing')
        assert commands.decide('r', {'one': 'approve'}, 4)['seq'] == 4
        review = Decision(decision='accept', decision_key='k', criterion_version=1, evidence_version='v')
        assert commands.review('s', 'rev', review)['decision'] == 'accept'
        assert commands.resume_execution('s', 'step', 1, 3, 'k')['budget'] == 3


@contextmanager
def launch(factory, env, probe):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        url = f'http://127.0.0.1:{sock.getsockname()[1]}'
        process = subprocess.Popen([sys.executable, '-m', 'uvicorn', factory, '--factory',
                                    '--fd', str(sock.fileno())], pass_fds=(sock.fileno(),), env=env)
        try:
            with httpx.Client(base_url=url, trust_env=False, timeout=0.5) as client:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    assert process.poll() is None, 'service exited during startup'
                    try:
                        if probe(client):
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail('service startup timed out')
                yield url, client
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@pytest.mark.skipif(os.name != 'posix', reason='uvicorn socket descriptor handoff uses POSIX')
@pytest.mark.parametrize("registration", [False, True])
def test_api_and_runtime_as_separate_processes(tmp_path, registration):
    root = Path(__file__).resolve().parents[1]
    routes = tmp_path/'routes.json'
    routes.write_text(json.dumps([{'kind': 'device_fs', 'location_id': 'mac',
                                   'url': 'http://127.0.0.1:1', 'token_env': 'TEST_RUNNER_TOKEN'}]))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, [root/'src', root/'services/memory/src'])),
               ARTORIAS_DATA=str(tmp_path/'data'), ARTORIAS_RUNTIME_TOKEN='a'*32,
               ARTORIAS_RUNNER_ROUTES=str(routes), TEST_RUNNER_TOKEN='b'*32, ARTORIAS_MEMORY_MODE='embedded',
               ARTORIAS_CLOUD_REGISTRATION='1' if registration else '0')
    with launch('artorias_cloud_app.remote_app:create_runtime_app', env,
                lambda c: c.post('/sessions').status_code == 401) as (url, _):
        def ready(client):
            if registration:
                return client.get('/api/sessions').status_code == 401
            return client.get('/bootstrap').is_success

        with launch('artorias_cloud_app.api:create_app', dict(env, ARTORIAS_RUNTIME_URL=url),
                    ready) as (_, client):
            if registration:
                assert 'Artorias Cloud' in client.get('/').raise_for_status().text
                assert client.get('/static/js/app.js').is_success
                assert client.get('/bootstrap').json() == {'deployment': 'cloud'}
                account = client.post('/api/auth/register', json={
                    'username': 'alice', 'email': 'alice@example.com', 'password': 'test password',
                }).raise_for_status().json()
                headers = {'Authorization': 'Bearer ' + account['access_token']}
            else:
                headers = {'x-artorias-token': client.get('/bootstrap').json()['token']}
            session = client.post('/api/sessions', headers=headers).raise_for_status().json()['id']
            rows = client.get('/api/sessions', headers=headers).raise_for_status().json()
            assert [row['id'] for row in rows] == [session]
            # No client needs to remain connected after a rule is saved.
            rule = client.post('/api/automations', headers=headers, json={'session_id':session,
                'goal':'scheduled smoke test', 'kind':'once','at':'2020-01-01T00:00:00Z'}).raise_for_status().json()
            event_rule=client.post('/api/automations',headers=headers,json={
                'session_id':session,'goal':'cloud event','kind':'event','event_type':'webhook.received','topic':'test'}).raise_for_status().json()
            receipt=client.post('/api/event-intake/events',headers=headers,json={
                'event_type':'webhook.received','topic':'test','event_key':'one'}).raise_for_status().json()
            assert client.post('/api/event-intake/events',headers=headers,json={
                'event_type':'local.signal','topic':'test','event_key':'one'}).status_code==403
            time.sleep(3)
            assert client.get('/api/event-intake/events/'+receipt['id'],headers=headers).raise_for_status().json()['deliveries'][0]['status']=='dispatched'
            assert client.get('/api/automations/'+event_rule['id']+'/events',headers=headers).raise_for_status().json()[0]['run_id']
            events = client.get('/api/automations/'+rule['id']+'/events',headers=headers).raise_for_status().json()
            assert len(events)==1 and events[0]['run_id']
            if registration:
                assert client.post(
                    f'/api/sessions/{session}/messages', headers=headers,
                    json={'text': 'hello', 'request_key': 'one'},
                ).status_code == 403


def test_resume_retry_after_lost_response(tmp_path):
    from artorias_runtime.application.service import AssistantService
    from artorias_runtime.storage.sqlite import Store

    store = Store(tmp_path/'app.sqlite')
    session = store.session()
    run = store.submit(session, 'work', 'k')['id']
    with store.tx() as db:
        db.execute("UPDATE runs SET status='work_waiting' WHERE id=?", (run,))
        db.execute("INSERT INTO execution_steps(id, origin_run, step_key) VALUES ('step', ?, 'a')", (run,))
        db.execute("INSERT INTO execution_limits(step_id,call_limit,paused,generation) VALUES ('step',4,1,1)")
    commands = AssistantService(store)
    expected = commands.resume_execution(session, 'step', 1, 3, 'request')
    assert commands.resume_execution(session, 'step', 1, 3, 'request') == expected
    with pytest.raises(ValueError):
        commands.resume_execution(session, 'step', 1, 4, 'request')
    assert store.query('SELECT call_limit FROM execution_limits')[0]['call_limit'] == 7
    assert len(store.query("SELECT seq FROM events WHERE kind='execution.resumed'")) == 1


def test_same_sqlite_store_has_one_runtime_during_recovery(tmp_path):
    from artorias_runtime.scheduler.ownership import sqlite_scheduler_owner
    from artorias_runtime.storage.sqlite import Store

    store = Store(tmp_path/'app.sqlite')
    with sqlite_scheduler_owner(store):
        session = store.session()
        with pytest.raises(RuntimeError, match='已有 Runtime'):
            with sqlite_scheduler_owner(store):
                pytest.fail('second owner should not enter recovery')
    with sqlite_scheduler_owner(store):
        store.require(session)


@pytest.mark.skipif(os.name != 'posix', reason='uvicorn descriptor handoff uses POSIX')
@pytest.mark.parametrize('backend', ['sqlite', 'postgres'])
def test_two_real_runtime_replicas_share_user_sessions(tmp_path, backend):
    from contextlib import ExitStack

    dsn = os.getenv('ARTORIAS_TEST_POSTGRES_DSN') if backend == 'postgres' else None
    if backend == 'postgres' and not dsn:
        pytest.skip('ARTORIAS_TEST_POSTGRES_DSN not configured')
    import hashlib
    root = Path(__file__).resolve().parents[1]
    identities = tmp_path/'identities.json'
    identities.write_text(json.dumps({hashlib.sha256(b'alice-token').hexdigest():'alice',
                                      hashlib.sha256(b'bob-token').hexdigest():'bob'}))
    routes = tmp_path/'routes.json'
    routes.write_text(json.dumps([{'kind':'device_fs','location_id':'test',
                                   'url':'http://127.0.0.1:1','token_env':'TEST_RUNNER_TOKEN'}]))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(root/'src'), str(root/'services/memory/src'),
                                                      os.environ.get('PYTHONPATH','')]),
               ARTORIAS_DATA=str(tmp_path/'data'),ARTORIAS_RUNTIME_TOKEN='r'*32,ARTORIAS_RUNTIME_LEASED='1',
               ARTORIAS_USER_IDENTITIES=str(identities),ARTORIAS_RUNNER_ROUTES=str(routes),
               TEST_RUNNER_TOKEN='d'*32,ARTORIAS_MEMORY_MODE='embedded')
    factory = 'artorias_cloud_app.remote_app:create_runtime_app'
    def ready(c):
        return c.post('/sessions').status_code == 401
    with ExitStack() as stack:
        if dsn:
            from artorias_runtime.storage.postgres.store import PostgresStore
            search_token = 's'*32
            search_env = dict(env, ARTORIAS_MEMORY_TOKEN=search_token, ARTORIAS_MEMORY_INDEX_DB=str(tmp_path/'search.sqlite'))
            search_url, _ = stack.enter_context(launch('artorias_memory_service.api.app:create_app',
                search_env, lambda c: c.get('/readyz',headers={'Authorization':'Bearer '+search_token}).is_success))
            env.update(ARTORIAS_POSTGRES_DSN=dsn, ARTORIAS_MEMORY_MODE='remote',
                       ARTORIAS_MEMORY_TOKEN=search_token, ARTORIAS_MEMORY_URL=search_url)
        _, a = stack.enter_context(launch(factory,env,ready))
        replica = dict(env, ARTORIAS_DATA=str(tmp_path/'second-node')) if dsn else env
        url, _ = stack.enter_context(launch(factory,replica,ready))
        headers = {'authorization':'Bearer '+'r'*32,'X-Artorias-User-Authorization':'Bearer alice-token'}
        sid = a.post('/sessions',headers=headers).raise_for_status().json()['id']
        with launch('artorias_cloud_app.api:create_app',dict(env,ARTORIAS_RUNTIME_URL=url, ARTORIAS_DATA=str(tmp_path/'unused-api-data')),
                    lambda c:c.get('/api/sessions').status_code==401) as (_,api):
            assert [r['id'] for r in api.get('/api/sessions',headers={'authorization':'Bearer alice-token'}).json()] == [sid]
            assert api.get(f'/api/sessions/{sid}/workspace',headers={'authorization':'Bearer bob-token'}).status_code==404
            assert api.post(f'/api/sessions/{sid}/messages',headers={'authorization':'Bearer bob-token'},
                            json={'text':'hello','request_key':'k'}).status_code==404
            from artorias_runtime.storage.sqlite import Store
            path = tmp_path/'data'/'app.sqlite'
            store = PostgresStore(dsn, path) if dsn else Store(path)
            store.emit(sid,None,'first',{})
            first_seq = store.events(sid,0)[-1]['seq']
            store.emit(sid,None,'next',{})
            headers = {'authorization':'Bearer alice-token','Last-Event-ID':str(first_seq)}
            with api.stream('GET',f'/api/sessions/{sid}/events', headers=headers) as stream:
                stream.raise_for_status()
                lines = stream.iter_lines()
                assert next(lines) == f"id: {store.events(sid,first_seq)[0]['seq']}"
                assert json.loads(next(lines).removeprefix('data: '))['kind'] == 'next'
            assert not (tmp_path/'unused-api-data').exists()
