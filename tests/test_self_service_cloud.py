import json
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import httpx
from langchain_core.messages import AIMessage
import pytest

from artorias_api.runtime_client import RuntimeCommandClient
from artorias_cloud_app import api as public_api, remote_app
from artorias_device import enrollment
from artorias_local_app import bootstrap, cloud_device
from artorias_runtime.agent import service as agent
from artorias_runtime.model_provider.factory import create_model
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks import planner
from task_fixtures import finish_message
from test_runtime import FakeModel
from test_cloud_commands import launch


@pytest.mark.parametrize('registration', ['cli', 'local_web'])
def test_registered_device_workspace_runs_a_cloud_task(tmp_path, monkeypatch, registration):
    for name in ('ARTORIAS_USER_IDENTITIES', 'ARTORIAS_USER_WORKSPACES', 'ARTORIAS_RUNNER_ROUTES',
                 'ARTORIAS_GATEWAY_LOCATIONS', 'ARTORIAS_GATEWAY_ROUTES', 'ARTORIAS_POSTGRES_DSN'):
        monkeypatch.delenv(name, raising=False)
    state = tmp_path/'runtime'
    monkeypatch.setenv('ARTORIAS_DATA', str(state))
    monkeypatch.setenv('ARTORIAS_CLOUD_REGISTRATION', '1')
    monkeypatch.setenv('ARTORIAS_RUNTIME_LEASED', '1')
    monkeypatch.setenv('ARTORIAS_SEARCH_MODE', 'embedded')
    monkeypatch.setenv('ARTORIAS_RUNTIME_TOKEN', 'r'*32)
    monkeypatch.setenv('ARTORIAS_GATEWAY_RUNTIME_TOKEN', 'g'*32)
    monkeypatch.setenv('ARTORIAS_USER_IDENTITIES', str(tmp_path/'unused-identities.json'))
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'unused-deployment-key')

    plan = {'kind': 'tasks', 'tasks': [{'initial_requirements': {'goal': 'Write a note'},
              'steps': [{'key': 'note', 'step_spec': {'goal': 'Write the note'}}]}]}
    fake = FakeModel(disable_streaming=True, messages=iter([
        AIMessage(content=json.dumps(plan)),
        AIMessage(content='', tool_calls=[{'name': 'project_write', 'id': 'write-note',
                                           'args': {'path': 'note.txt', 'content': 'cloud task'}}]),
        finish_message('Note written'),
    ]))
    used_credential = []

    def model_factory(**kwargs):
        configured = create_model(**kwargs)
        used_credential.append(configured.openai_api_key.get_secret_value())
        object.__setattr__(fake, '_artorias_model_metadata', configured._artorias_model_metadata)
        object.__setattr__(fake, 'structured_output_mode', 'json_object')
        return fake

    monkeypatch.setattr(agent, 'create_model', model_factory)
    monkeypatch.setattr(planner, 'create_model', model_factory)
    runtime_app = remote_app.create_runtime_app()
    store = Store(state/'app.sqlite')
    assert store.query("SELECT api_key FROM model_provider WHERE id='deepseek'") == [{'api_key': ''}]
    with store.tx() as db:
        db.execute("UPDATE model_provider SET api_key='old-provider-key' WHERE id='deepseek'")
    root = tmp_path/'workspace'
    root.mkdir()

    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, [Path('src').resolve(),
                                                                Path('services/search/src').resolve()])))
    with TestClient(runtime_app) as internal, launch(
        'artorias_cloud_app.gateway:create_app', env,
        lambda client: client.get('/routes/probe/presence').status_code == 401,
    ) as (gateway_url, channel):
        monkeypatch.setenv('ARTORIAS_GATEWAY_URL', gateway_url)
        internal.headers['Authorization'] = 'Bearer ' + 'r'*32
        monkeypatch.setattr(public_api, 'RuntimeCommandClient', lambda _: RuntimeCommandClient(internal))
        app = public_api.create_app()
        with TestClient(app) as api, ExitStack() as devices:
            assert api.get('/bootstrap').json() == {'deployment': 'cloud'}
            assert 'id="timeline"' in api.get('/').raise_for_status().text
            assert api.get('/static/diagrams/mermaid.html').status_code == 200
            assert api.get('/api/sessions', headers={'Authorization': 'Bearer static-key'}).status_code == 401
            def register(username):
                result = api.post('/api/auth/register', json={
                    'username': username, 'email': f'{username}@example.test', 'password': 'test password',
                }).raise_for_status().json()
                return {'Authorization': 'Bearer ' + result['access_token']}

            owner, other = register('alice'), register('bob')
            assert api.get('/api/auth/me', headers=owner).json()['username'] == 'alice'
            monkeypatch.setattr(enrollment, 'httpx', SimpleNamespace(Client=lambda **_: nullcontext(api)))
            if registration == 'local_web':
                local, local_headers, location, workspace_id, config = link_local_web(
                    devices, api, owner, gateway_url, root, tmp_path, monkeypatch,
                )
            else:
                config = tmp_path/'device.json'
                location = enrollment.register(config, 'http://127.0.0.1:18765', gateway_url, 'My Mac',
                                               tmp_path/'device', owner['Authorization'].removeprefix('Bearer '))
                workspace_id = enrollment.publish_workspace(config, root, 'Mac workspace', 'write')
            device_token = json.loads(config.read_text())['device_token']
            device_auth = {'Authorization': 'Bearer ' + device_token}
            path = f'/api/devices/{location}/workspaces/{workspace_id}'
            assert api.put(path, headers=other, json={'name': 'Mac workspace', 'access': 'write'}).status_code == 401
            assert str(root) not in api.get('/api/workspaces', headers=owner).text
            assert workspace_id in {w['id'] for w in api.get('/api/workspaces', headers=owner).json()}
            assert workspace_id not in {w['id'] for w in api.get('/api/workspaces', headers=other).json()}
            other_sid = api.post('/api/sessions', headers=other).raise_for_status().json()['id']
            assert api.post(f'/api/sessions/{other_sid}/workspace', headers=other,
                            json={'workspace_id': workspace_id}).status_code == 404

            sid = api.post('/api/sessions', headers=owner).raise_for_status().json()['id']
            api.post(f'/api/sessions/{sid}/workspace', headers=owner,
                     json={'workspace_id': workspace_id}).raise_for_status()
            message = {'text': 'Write note.txt', 'request_key': 'initial'}
            assert api.post(f'/api/sessions/{sid}/messages', headers=owner, json=message).status_code == 403
            api.put('/api/model-providers/deepseek/credential', headers=owner,
                    json={'api_key': 'owner-test-provider-key'}).raise_for_status()
            assert api.get('/api/models', headers=other).json() == []
            model = api.get('/api/models', headers=owner).raise_for_status().json()[0]
            catalog = api.get('/api/providers', headers=owner).raise_for_status().json()
            assert catalog[0]['configured'] and 'api_key' not in catalog[0]
            assert api.put(f'/api/sessions/{sid}/model', headers=owner,
                           json={'model_id': model['model_id'], 'reasoning_level': 'unsupported'}).status_code == 409
            api.put(f'/api/sessions/{sid}/model', headers=owner,
                    json={'model_id': model['model_id'], 'reasoning_level': 'high'}).raise_for_status()
            selected_model = api.get(f'/api/sessions/{sid}/model', headers=owner).raise_for_status().json()
            assert selected_model['selected_model'] == model['model_id'] and selected_model['reasoning_level'] == 'high'
            assert api.get(f'/api/sessions/{sid}/model', headers=other).status_code == 404
            rid = api.post(f'/api/sessions/{sid}/messages', headers=owner,
                           json=message).raise_for_status().json()['id']
            runtime_headers = {'Authorization': 'Bearer ' + 'g'*32}
            assert channel.get(f'/routes/{location}/presence', headers=device_auth).status_code == 401
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if any(event['kind'] == 'device.waiting' for event in store.events(sid, 0)):
                    break
                time.sleep(.05)
            else:
                pytest.fail('Cloud runtime did not wait for the disconnected device')
            if registration == 'local_web':
                assert local.post('/api/cloud-device/start', headers=local_headers).raise_for_status().json()['running']
                child = None
            else:
                child = devices.enter_context(subprocess.Popen(
                    [sys.executable, '-c', 'from artorias_device.channel import main; main()'],
                    env=dict(env, ARTORIAS_RUNNER_CONFIG=str(config)),
                ))
                devices.callback(child.terminate)
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                run = store.query('SELECT status FROM runs WHERE id=?', (rid,))[0]['status']
                if run in ('completed', 'failed'):
                    break
                assert child is None or child.poll() is None
                time.sleep(.05)
            assert channel.get(f'/routes/{location}/presence', headers=runtime_headers).json()['online']
            assert run == 'completed', store.events(sid, 0)
            assert (root/'note.txt').is_file(), store.events(sid, 0)
            assert (root/'note.txt').read_text() == 'cloud task'
            assert api.get('/api/sessions', headers=owner).raise_for_status().json()[0]['title'] == message['text']
            files = api.get(f'/api/sessions/{sid}/files', headers=owner)
            assert files.is_success, files.text
            assert {'path': 'note.txt'} in files.json()
            assert api.get(f'/api/sessions/{sid}/file', params={'path': 'note.txt'}, headers=owner).json() == {'content': 'cloud task'}
            assert api.get(f'/api/sessions/{sid}/files', headers=other).status_code == 404
            assert api.get(f'/api/sessions/{sid}/permissions', headers=owner).raise_for_status().json() == []
            assert api.get(f'/api/sessions/{sid}/permissions', headers=other).status_code == 404
            registered = api.get('/api/devices', headers=owner).raise_for_status().json()[0]
            assert registered['online'] and registered['workspaces'][0]['id'] == workspace_id
            assert api.get('/api/devices', headers=other).raise_for_status().json() == []
            assert {'device.waiting', 'device.resumed', 'task.delivered', 'assistant.final'} <= {
                e['kind'] for e in store.events(sid, 0)
            }
            assert set(used_credential) == {'owner-test-provider-key'}
            assert store.query('SELECT ciphertext FROM user_model_credentials')[0]['ciphertext'] != 'owner-test-provider-key'


def link_local_web(devices, cloud, owner, gateway_url, root, tmp_path, monkeypatch):
    exchanged = []

    def forward(request):
        exchanged.append(json.loads(request.content))
        result = cloud.request(request.method, request.url.path, json=exchanged[-1])
        assert result.is_success, result.text
        return httpx.Response(result.status_code, headers=result.headers, content=result.content)

    monkeypatch.setattr(cloud_device, 'httpx', SimpleNamespace(
        AsyncClient=lambda **options: httpx.AsyncClient(**options, transport=httpx.MockTransport(forward)),
        HTTPStatusError=httpx.HTTPStatusError, RequestError=httpx.RequestError, HTTPError=httpx.HTTPError,
    ))
    local_data = tmp_path/'local'
    local_app = bootstrap.create_app(data=local_data, runtime_factory=lambda *_: object())
    local = devices.enter_context(TestClient(local_app, base_url='http://127.0.0.1:8765'))
    path = '/api/cloud-device'
    assert local.get(path).status_code == 401
    headers = {'x-artorias-token': local.get('/bootstrap').json()['token']}
    assert local.get('/api/sessions', headers=headers).raise_for_status().json() == []
    assert local.get(path, headers=headers).raise_for_status().json()['user'] is None

    def authorize():
        result = local.post(path+'/begin', headers=headers, json={
            'api_url': 'http://127.0.0.1:18765', 'gateway_url': gateway_url,
        }).raise_for_status().json()
        query = parse_qs(urlsplit(result['url']).query)
        assert query['device_link_origin'] == ['http://127.0.0.1:8765']
        ticket = cloud.post('/api/devices/link', headers=owner, json={
            'challenge': query['device_link_challenge'][0],
        }).raise_for_status().json()['ticket']
        return {'state': result['state'], 'ticket': ticket}

    form = authorize()
    assert local.post(path+'/complete', headers=headers, json={**form, 'state': 'z'*32}).status_code == 409
    assert cloud.post('/api/devices/link/exchange', json={
        'ticket': form['ticket'], 'verifier': 'z'*43, 'name': 'wrong verifier',
    }).status_code == 401
    result = local.post(path+'/complete', headers=headers, json=form).raise_for_status().json()
    assert result['user']['username'] == 'alice' and result['running']
    assert 'device_token' not in result
    assert cloud.post('/api/devices/link/exchange', json=exchanged[-1]).status_code == 401
    location = result['location_id']
    result = local.post(path+'/workspace', headers=headers, json={
        'root': str(root.resolve()), 'access': 'write',
    }).raise_for_status().json()
    workspace = result['workspaces'][0]
    assert workspace['published'] and workspace['access'] == 'write'
    result = local.post(path+'/complete', headers=headers, json=authorize()).raise_for_status().json()
    assert result['location_id'] == location and result['workspaces'][0]['id'] == workspace['id']
    assert not local.post(path+'/stop', headers=headers).raise_for_status().json()['running']
    return local, headers, location, workspace['id'], local_data/'cloud-device'/'profiles'/(location + '.json')
