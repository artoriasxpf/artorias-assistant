import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool

from artorias_runtime.application.service import AssistantService
from artorias_api.app import create_http_app
from artorias_cloud_app.accounts import CloudAccounts
from artorias_cloud_app.api import create_app as create_cloud_app
from artorias_runtime.model_provider.factory import create_model
from artorias_runtime.model_provider.structured import prepare_structured
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.models import Plan
from artorias_shared.cloud_accounts import Registration


@pytest.mark.parametrize('protocol', ['responses','chat_completions','anthropic_messages'])
def test_selected_protocol_and_atomic_provider_crud(tmp_path, protocol):
    store = Store(tmp_path/'app.sqlite')
    sid = store.session()
    with TestClient(create_http_app(tmp_path, store, AssistantService(store))) as client:
        headers = {'x-artorias-token':client.get('/bootstrap').json()['token']}
        def post(route, payload):
            return client.post('/api/'+route,json=payload,headers=headers)
        form = dict(model='test',protocol=protocol,context_window_tokens=16000,max_output_tokens=2048,
                    supports_reasoning=True,reasoning_levels=['high'],body_mode='json_schema',tool_mode='strict')
        body = dict(name='测试',base_url='https://example.test',api_key='private-test-key',models=[form,form])
        assert post('providers', body).status_code == 409
        body['models'] = [form]
        pid = post('providers', body).json()['id']
        listing = client.get('/api/providers',headers=headers)
        assert body['api_key'] not in listing.text
        entry = next(p for p in listing.json() if p['id']==pid)
        mid = entry['models'][0]['model_id']
        assert post('sessions/'+sid+'/model',dict(model_id=mid,reasoning_level='low')).status_code == 409
        assert post('sessions/'+sid+'/model',dict(model_id=mid,reasoning_level='high')).is_success
        selection = client.get('/api/sessions/'+sid+'/model',headers=headers).json()
        assert (selection['selected_model'], selection['reasoning_level']) == (mid, 'high')
        other = client.get('/api/sessions/'+store.session()+'/model',headers=headers).json()
        assert other['selected_model'] is None and other['reasoning_level'] is None
        assert other['default_model'] == mid and other['default_name'] == form['model']
        default_model = create_model(store=store)
        assert default_model._protocol == protocol
        model = create_model(store=store,session=sid)
        assert post('sessions/'+sid+'/model',dict(model_id=mid,reasoning_level=None)).is_success
        messages = [HumanMessage(content='plan')]
        request = prepare_structured(model,messages=messages,schema=Plan.model_json_schema(),schema_name='Plan')
        wire = model._get_request_payload(messages,**request.options)
        if protocol=='responses':
            assert wire['reasoning']['effort']=='high'
            assert wire['text']['format']['type']=='json_schema'
        elif protocol=='anthropic_messages':
            assert wire['output_config']['effort']=='high'
            assert wire['output_config']['format']['type']=='json_schema'
        else:
            assert wire['reasoning_effort']=='high'
            assert wire['response_format']['type']=='json_schema'
        @tool
        def finish_step(text:str):
            """Finish the step."""
            return text
        bound=model.bind_tools([finish_step])
        definition=bound.kwargs['tools'][0]
        assert definition.get('function',definition)['strict'] is True
        assert post('providers/'+pid+'/delete',{}).is_success
        assert not store.query('SELECT model_id FROM model_metadata WHERE model_id=?',(mid,))
        assert store.query('SELECT selected_model FROM sessions WHERE id=?',(sid,))[0]['selected_model'] is None


def test_cloud_catalog_management_and_personal_credentials(tmp_path, monkeypatch):
    secret = 'r' * 32
    monkeypatch.setenv('ARTORIAS_DATA', str(tmp_path))
    monkeypatch.setenv('ARTORIAS_CLOUD_REGISTRATION', '1')
    monkeypatch.setenv('ARTORIAS_RUNTIME_TOKEN', secret)
    monkeypatch.delenv('ARTORIAS_POSTGRES_DSN', raising=False)
    store = Store(tmp_path / 'app.sqlite')
    accounts = CloudAccounts(store, secret)
    admin = accounts.register(Registration(username='admin', email='admin@example.test', password='password123'))
    monkeypatch.setenv('ARTORIAS_CLOUD_MODEL_ADMIN_IDS', admin['user']['id'])
    admin_headers = {'Authorization': 'Bearer ' + admin['access_token']}
    with TestClient(create_cloud_app()) as client:
        member = client.post('/api/auth/register', json={
            'username': 'member', 'email': 'member@example.test', 'password': 'password123',
        }).raise_for_status().json()
        member_headers = {'Authorization': 'Bearer ' + member['access_token']}
        assert not member['user']['can_manage_model_catalog']
        assert client.get('/api/auth/me', headers=admin_headers).json()['can_manage_model_catalog']

        provider = {'name': 'Cloud Provider', 'base_url': 'https://provider.example.test/v1'}
        assert client.post('/api/providers', json=provider).status_code == 401
        assert client.post('/api/providers', headers=member_headers, json=provider).status_code == 403
        assert client.post('/api/providers', headers=admin_headers,
                           json={**provider, 'api_key': 'shared-key'}).status_code == 422
        pid = client.post('/api/providers', headers=admin_headers, json=provider).raise_for_status().json()['id']
        path = f'/api/providers/{pid}'
        personal = f'/api/model-providers/{pid}/credential'
        listing = client.get('/api/providers', headers=admin_headers).raise_for_status().json()
        assert next(row for row in listing if row['id'] == pid)['models'] == []

        model = dict(model='cloud-model', protocol='chat_completions', context_window_tokens=16000,
                     max_output_tokens=2048, body_mode='json_schema', tool_mode='strict')
        assert client.post(path + '/models', headers=member_headers, json=model).status_code == 403
        client.post(path + '/models', headers=admin_headers, json=model).raise_for_status()
        key_form = {'api_key': 'member-key', 'base_url': provider['base_url']}
        client.put(personal, headers=member_headers, json=key_form).raise_for_status()
        selected = client.get('/api/models', headers=member_headers).raise_for_status().json()
        assert [row['model'] for row in selected] == ['cloud-model']
        mid = selected[0]['model_id']
        assert client.get('/api/models', headers=admin_headers).raise_for_status().json() == []

        assert client.post(path, headers=member_headers, json=provider).status_code == 403
        client.post(path, headers=admin_headers, json={**provider, 'name': 'Renamed Provider'}).raise_for_status()
        assert client.get('/api/models', headers=member_headers).raise_for_status().json()
        client.post(f'/api/models/{mid}', headers=admin_headers,
                    json={**model, 'model': 'new-model-id'}).raise_for_status()
        assert client.get('/api/models', headers=member_headers).json()[0]['model'] == 'new-model-id'
        new_url = 'https://new.example.test/v1'
        client.post(path, headers=admin_headers, json={**provider, 'base_url': new_url}).raise_for_status()
        assert client.get('/api/models', headers=member_headers).raise_for_status().json() == []
        assert client.put(personal, headers=member_headers, json=key_form).status_code == 409
        client.put(personal, headers=member_headers,
                   json={**key_form, 'base_url': new_url}).raise_for_status()

        session = store.session()
        with store.tx() as db:
            db.execute('UPDATE sessions SET selected_model=? WHERE id=?', (mid, session))
        assert client.post(path + '/delete', headers=member_headers, json={}).status_code == 403
        client.post(path + '/delete', headers=admin_headers, json={}).raise_for_status()
        assert not store.query('SELECT 1 FROM user_model_credentials WHERE provider_id=?', (pid,))
        assert not store.query('SELECT 1 FROM model_metadata WHERE model_id=?', (mid,))
        assert store.query('SELECT selected_model FROM sessions WHERE id=?', (session,)) == [{'selected_model': None}]
