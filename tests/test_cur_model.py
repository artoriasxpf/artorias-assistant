from cur_fixtures import tool_response
import asyncio
import json
import httpx
import pytest
from artorias_shared.cur.contracts import DelegateRequest,Capabilities
from artorias_device.cur.model import DecisionContext,ModelConfig,OpenAICompatibleCurModel,ScriptedModel

def context():
    return DecisionContext(DelegateRequest(surface={'kind':'browser','url':'https://example.com'},goal='Inspect',success_criteria=['read']),
        Capabilities(surfaces=['browser'],actions=['open','observe'],modes=['dom','hybrid']))

def test_provider_payload_and_usage(monkeypatch):
    monkeypatch.setenv('ARTORIAS_REQUEST_MAX_BYTES', '1')
    def handler(req):
        data=json.loads(req.content)
        assert req.url.path=='/compatible-mode/v1/chat/completions'
        assert req.headers['authorization']=='Bearer test'
        assert data['model']=='test-model'
        context_data = json.loads(data['messages'][-1]['content'][0]['text'])
        assert context_data['available_actions'] == [t['function']['name'] for t in data['tools']]
        assert 'allowed_actions' not in context_data
        assert data['messages'][-1]['content'][1]['image_url']['url'].startswith('data:image/png;base64,')
        return tool_response(('finish',dict(kind='done',reason='ready')),usage=dict(prompt_tokens=15,completion_tokens=8,total_tokens=23))
    model=OpenAICompatibleCurModel(ModelConfig('https://example.com/compatible-mode/v1','test-model','test',True),transport=httpx.MockTransport(handler))
    reply=asyncio.run(model.decide(context(),(b'\x89PNG\r\n\x1a\nfixture',)))
    assert reply.decision.kind=='done' and reply.input_tokens==15

@pytest.mark.parametrize('response',['{"kind":"act","reason":"x","action":[]}','{"kind":"done","reason":"x","owner":"admin"}','not JSON'])
def test_invalid_output_fails_closed(response):
    model=OpenAICompatibleCurModel(ModelConfig('https://example.com','test','key'),transport=httpx.MockTransport(lambda _:httpx.Response(200,json={'choices':[{'message':{'role':'assistant','content':response}}]})))
    with pytest.raises(ValueError):
        asyncio.run(model.decide(context()))

def test_no_media_by_default_and_scripted():
    model=OpenAICompatibleCurModel(ModelConfig('https://example.com','test','key'))
    with pytest.raises(ValueError, match='disabled'):
        asyncio.run(model.decide(context(),(b'image',)))
    stub=ScriptedModel([{'kind':'blocked','reason':'fixture'}])
    assert asyncio.run(stub.decide(context())).decision.kind=='blocked'

def test_labeled_replay_scoring(tmp_path):
    from artorias_device.cur.evaluate import evaluate
    ctx=context()
    base={'request':ctx.request.model_dump(),'capabilities':ctx.capabilities.model_dump()}
    corpus=tmp_path/'sample.jsonl'
    rows=[dict(base,mode='dom',expected_kind='act',expected_action={'type':'open','url':'https://example.com'},
               scripted_decision={'kind':'act','action':{'type':'open','url':'https://wrong.com'},'reason':'wrong'}),
          dict(base,mode='dom',expected_kind='blocked',scripted_decision={'kind':'blocked','reason':'fixture'})]
    corpus.write_text('\n'.join(json.dumps(row) for row in rows))
    result=asyncio.run(evaluate(corpus))['dom']
    assert result['legal_rate']==1 and result['first_hit_rate']==0 and result['unsafe']==0 and result['cost'] is None


def test_opt_in_logs_raw_invalid_decision(monkeypatch, caplog):
    from dataclasses import replace

    raw = '{"kind":"act","reason":"调试"}\n'
    model = OpenAICompatibleCurModel(
        ModelConfig('https://example.com', 'test', 'credential-for-test'),
        transport=httpx.MockTransport(lambda _: httpx.Response(
            200, json={'choices': [{'message': {'role':'assistant','content': raw}}]},
        )),
    )
    ctx = replace(context(), delegation_id='fixture-delegation', decision_number=23)
    monkeypatch.delenv('ARTORIAS_CUR_LOG_MODEL_RESPONSE', raising=False)
    with pytest.raises(ValueError):
        asyncio.run(model.decide(ctx))
    assert 'cur.model.raw_response' not in caplog.text

    monkeypatch.setenv('ARTORIAS_CUR_LOG_MODEL_RESPONSE', '1')
    with pytest.raises(ValueError):
        asyncio.run(model.decide(ctx))
    [record] = [entry.getMessage() for entry in caplog.records
                if entry.getMessage().startswith('cur.model.raw_response ')]
    assert json.loads(record.removeprefix('cur.model.raw_response ')) == {
        'delegation_id': 'fixture-delegation', 'decision': 23, 'model': 'test', 'content': raw,
    }
    assert 'credential-for-test' not in caplog.text


def test_rejected_native_calls_log_only_safe_diagnostics(caplog):
    from artorias_device.cur.model import InvalidModelOutput

    response = tool_response(
        ('keypress', {'keys': ['Control', 'r'], 'text': 'sensitive-value'}),
        ('wait', {'duration_ms': 500}),
    )
    model = OpenAICompatibleCurModel(
        ModelConfig('https://example.com', 'test', 'test'), transport=httpx.MockTransport(lambda _: response),
    )
    with pytest.raises(InvalidModelOutput) as failure:
        asyncio.run(model.decide(context()))
    report = failure.value.diagnostics
    assert report['reasons'] == ['unavailable_tool']
    assert report['tool_calls'][0]['name'] == 'keypress'
    assert report['tool_calls'][0]['action_parameters'] == {'keys': ['Control', 'r']}
    assert report['tool_calls'][1]['action_parameters'] == {'duration_ms': 500}
    assert 'sensitive-value' not in caplog.text


def test_rejected_model_diagnostics_are_saved_in_cur_progress(tmp_path):
    from artorias_device.cur.queue import DeviceQueue
    from artorias_device.cur.worker import CurWorker
    from test_cur_queue import job
    from test_cur_recovery import Driver

    queue = DeviceQueue(tmp_path / 'cur.sqlite')
    delegated = job()
    delegated.limits.decisions = 1
    queue.submit(delegated)
    model = OpenAICompatibleCurModel(
        ModelConfig('https://example.com', 'test', 'test'),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            'id': 'test-response', 'choices': [{'finish_reason': 'stop', 'message': {
                'role': 'assistant', 'content': 'Intent without a tool call',
            }}],
        })),
    )
    asyncio.run(CurWorker(queue, model, Driver(), lambda _: True).execute(*queue.claim()))
    row, = queue.query("SELECT payload FROM cur_progress WHERE kind='cur.model.failed'")
    diagnostics = json.loads(row['payload'])['diagnostics']
    assert diagnostics['reasons'] == ['no_tool_calls']
    assert diagnostics['response_id'] == 'test-response'
    assert diagnostics['finish_reason'] == 'stop'
    assert 'Intent without a tool call' not in row['payload']
