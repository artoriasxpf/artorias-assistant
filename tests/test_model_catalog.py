import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool

from artorias_runtime.application.service import AssistantService
from artorias_api.app import create_http_app
from artorias_runtime.model_provider.factory import create_model
from artorias_runtime.model_provider.structured import prepare_structured
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.models import Plan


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
