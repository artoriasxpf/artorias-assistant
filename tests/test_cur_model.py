import asyncio
import json
import httpx
import pytest
from artorias_shared.cur.contracts import DelegateRequest,Capabilities
from artorias_shared.cur.model import DecisionContext,ModelConfig,OpenAICompatibleCurModel,ScriptedModel

def context():
    return DecisionContext(DelegateRequest(surface={'kind':'browser','url':'https://example.com'},goal='Inspect',success_criteria=['read']),
        Capabilities(surfaces=['browser'],actions=['open','observe'],modes=['dom','hybrid']))

def test_provider_payload_and_usage():
    def handler(req):
        data=json.loads(req.content)
        assert req.url.path=='/compatible-mode/v1/chat/completions'
        assert req.headers['authorization']=='Bearer test'
        assert data['model']=='test-model'
        assert data['messages'][1]['content'][1]['image_url']['url'].startswith('data:image/png;base64,')
        return httpx.Response(200,json={'choices':[{'message':{'content':'{"kind":"done","reason":"observed"}'}}],'usage':{'prompt_tokens':15,'completion_tokens':8}})
    model=OpenAICompatibleCurModel(ModelConfig('https://example.com/compatible-mode/v1','test-model','test',True),transport=httpx.MockTransport(handler))
    reply=asyncio.run(model.decide(context(),(b'\x89PNG\r\n\x1a\nfixture',)))
    assert reply.decision.kind=='done' and reply.input_tokens==15

@pytest.mark.parametrize('response',['{"kind":"act","reason":"x","action":[]}','{"kind":"done","reason":"x","owner":"admin"}','not JSON'])
def test_invalid_output_fails_closed(response):
    model=OpenAICompatibleCurModel(ModelConfig('https://example.com','test','key'),transport=httpx.MockTransport(lambda _:httpx.Response(200,json={'choices':[{'message':{'content':response}}]})))
    with pytest.raises(ValueError):
        asyncio.run(model.decide(context()))

def test_no_media_by_default_and_scripted():
    model=OpenAICompatibleCurModel(ModelConfig('https://example.com','test','key'))
    with pytest.raises(ValueError, match='disabled'):
        asyncio.run(model.decide(context(),(b'image',)))
    stub=ScriptedModel([{'kind':'blocked','reason':'fixture'}])
    assert asyncio.run(stub.decide(context())).decision.kind=='blocked'
