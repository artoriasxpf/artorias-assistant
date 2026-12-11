import asyncio
import json

import httpx
import pytest
from artorias_runtime.model_provider.settings import ModelSettings
from artorias_runtime.model_provider.factory import create_model
from artorias_runtime.model_provider.metadata import ModelMetadata, ModelMetadataError, ModelMetadataRepository
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.agent.service import text_content

def provider_fixture(settings, tmp_path):
    store = Store(tmp_path / 'models.sqlite')
    ModelMetadataRepository(store).upsert(ModelMetadata(settings.provider, settings.model, 100_000, 12_000))
    return create_model(settings, store=store)


@pytest.mark.parametrize('provider,module,cls',[('openai','langchain_openai','ChatOpenAI'),('deepseek','langchain_deepseek','ChatDeepSeek'),('anthropic','langchain_anthropic','ChatAnthropic')])
def test_real_constructor(provider,module,cls,monkeypatch,tmp_path):
    # Constructor test: do not inherit execution-host proxy transports.
    import os
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):monkeypatch.delenv(key,raising=False)
    import importlib
    model=provider_fixture(ModelSettings(provider,'test-model','test-key'), tmp_path)
    assert isinstance(model,getattr(importlib.import_module(module),cls))
    assert hasattr(model,'bind_tools')

def test_legacy_environment_does_not_seed_or_select_a_model(monkeypatch, tmp_path):
    monkeypatch.setenv('ARTORIAS_MODEL_PROVIDER', 'deepseek')
    monkeypatch.setenv('ARTORIAS_MODEL', 'deepseek-v4-pro')
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'legacy-key')
    monkeypatch.setenv('DEEPSEEK_BASE_URL', 'https://legacy.example.test')

    store = Store(tmp_path / 'models.sqlite')
    assert store.query("SELECT base_url,api_key FROM model_provider WHERE id='deepseek'") == [
        {'base_url': 'https://api.deepseek.com', 'api_key': ''},
    ]
    with pytest.raises(ValueError, match='模型设置'):
        create_model(store=store, session=store.session())

def test_anthropic_blocks():
    assert text_content([{'type':'thinking','thinking':'private'},{'type':'text','text':'hello'},{'type':'text','text':' world'}])=='hello world'


def test_deepseek_round_trips_streamed_reasoning_after_tool_call():
    from deepagents import create_deep_agent
    from langchain_core.tools import tool
    from artorias_runtime.model_provider.deepseek import DeepSeekChatModel

    @tool
    def lookup() -> str:
        """Return a fixture value."""
        return 'fixture result'

    def stream(*deltas, finish_reason):
        chunks = [
            {'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]}
            for delta in deltas
        ]
        chunks.append({'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish_reason}]})
        return ''.join(f'data: {json.dumps(chunk)}\n\n' for chunk in chunks) + 'data: [DONE]\n\n'

    replies = iter([
        stream({'role': 'assistant', 'reasoning_content': ' First fragment\n'},
               {'reasoning_content': 'Second fragment '},
               {'tool_calls': [{'index': 0, 'id': 'call_fixture', 'type': 'function',
                                'function': {'name': 'lookup', 'arguments': '{}'}}]},
               finish_reason='tool_calls'),
        stream({'role': 'assistant', 'content': 'Done.'}, finish_reason='stop'),
    ])
    requests = []

    def dispatch(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=next(replies))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
            model = DeepSeekChatModel(model='deepseek-reasoner', api_key='offline-test',
                                      http_async_client=client, streaming=True)
            agent = create_deep_agent(model=model, tools=[lookup])
            return await agent.ainvoke({'messages': [{'role': 'user', 'content': 'Use lookup.'}]})

    result = asyncio.run(run())
    assert result['messages'][-1].content == 'Done.'
    assert len(requests) == 2
    assert all(request['stream'] and request['tools'] for request in requests)
    assistant, tool_result = requests[1]['messages'][-2:]
    assert assistant['role'] == 'assistant'
    assert assistant['reasoning_content'] == ' First fragment\nSecond fragment '
    assert assistant['tool_calls'][0]['id'] == tool_result['tool_call_id'] == 'call_fixture'
    assert tool_result['content'] == 'fixture result'
    assert all('reasoning_content' not in message for message in requests[0]['messages'])


def test_deepseek_budget_compaction_does_not_invent_assistant_turns(tmp_path):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from artorias_runtime.agent.budget import _fit_messages, _size

    def tool_batch(call_id, argument, reasoning):
        return [
            AIMessage(content='', additional_kwargs={'reasoning_content': reasoning},
                      tool_calls=[{'id': call_id, 'name': 'lookup', 'args': {'value': argument}}]),
            ToolMessage(content='result', tool_call_id=call_id),
        ]

    latest = tool_batch('current', 'small input', 'original current reasoning')
    messages = [HumanMessage(content='Use lookup.'),
                *tool_batch('old', 'x' * 20000, 'old reasoning'), *latest]
    compacted = _fit_messages(messages, {}, 5000)
    assert _size({'messages': [message.model_dump() for message in compacted]}) <= 5000
    assert compacted[-2:] == latest

    model = provider_fixture(ModelSettings('deepseek', 'deepseek-reasoner', 'offline-test'), tmp_path)
    payload = model._get_request_payload(compacted)['messages']
    assert payload[1]['role'] == 'user'
    assert '历史工具调用摘录' in payload[1]['content']
    assistant, = [message for message in payload if message['role'] == 'assistant']
    assert assistant['reasoning_content'] == 'original current reasoning'
    assert assistant['tool_calls'][0]['id'] == payload[-1]['tool_call_id'] == 'current'

    # Even the last-resort fallback must not drop the current reasoning exchange.
    assert _fit_messages(messages, {}, 100)[-2] is latest[0]


def test_request_budget_preserves_pending_batch_with_newer_tool_result():
    from langchain_core.messages import AIMessage, ToolMessage
    from artorias_runtime.agent.budget import PRESERVE_TOOL_RESULT, _fit_messages, _size

    def exchange(call_id, tool_name, content, *, protected=False):
        return [
            AIMessage(content='', tool_calls=[{'id': call_id, 'name': tool_name, 'args': {}}]),
            ToolMessage(content=content, name=tool_name, tool_call_id=call_id,
                        response_metadata={PRESERVE_TOOL_RESULT: protected}),
        ]

    pending = exchange('read', 'project_read', '原始正文' * 200, protected=True)
    history = exchange('history', 'read_work_unit_result', '旧内容' * 2000)
    latest = exchange('next', 'read_work_unit_result', '新笔记')
    fitted = _fit_messages([*history, *pending, *latest], {}, 5000)
    assert _size({'messages': [message.model_dump() for message in fitted]}) <= 5000
    assert all(message in fitted for message in pending)
    assert all(message in _fit_messages([*pending, *latest], {}, 100) for message in pending)


@pytest.mark.parametrize(('provider', 'name', 'model_name', 'expected_mode'), [
    ('openai', 'step', 'gpt-4o-mini', 'openai_schema'),
    ('openai', 'plan', 'gpt-4o-mini', 'openai_schema'),
    ('anthropic', 'step', 'claude-sonnet-4-6', 'anthropic_schema'),
    ('anthropic', 'plan', 'claude-sonnet-4-6', 'anthropic_schema'),
    ('deepseek', 'step', 'deepseek-v4-pro', 'json_object'),
    ('deepseek', 'plan', 'deepseek-v4-pro', 'json_object'),
])
def test_structured_provider_wire_payload(monkeypatch, tmp_path, provider, name, model_name, expected_mode):
    from langchain_core.messages import AIMessage, HumanMessage
    from artorias_runtime.model_provider.structured import prepare_structured
    from artorias_runtime.tasks.models import Plan
    from artorias_runtime.tools.schemas.step import FinishStep

    endpoints = {'openai': 'https://api.openai.com/v1', 'anthropic': 'https://api.anthropic.com',
                 'deepseek': 'https://api.deepseek.com'}
    model = provider_fixture(ModelSettings(provider, model_name, 'offline-key', endpoints[provider]), tmp_path)
    schema = Plan if name == 'plan' else FinishStep
    args = {'kind': 'chat'} if name == 'plan' else {'step_outcome': 'partial', 'final_text': '已提交部分结果'}
    if expected_mode == 'openai_schema':
        args.update({field: None for field in schema.model_fields if field not in args})
    captured = []

    async def invoke(self, messages, config=None, **kwargs):
        captured.append(self._get_request_payload(messages, **kwargs))
        return AIMessage(content=json.dumps(args), usage_metadata={
            'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15,
        })

    monkeypatch.setattr(type(model), 'ainvoke', invoke)
    request = prepare_structured(model, messages=[HumanMessage(content='生成输出')],
                                 schema=schema.model_json_schema(), schema_name=schema.__name__)
    result = asyncio.run(request.invoke())
    payload, = captured
    token_field = 'max_completion_tokens' if provider == 'openai' else 'max_tokens'
    assert payload[token_field] == 12_000
    assert result.mode == expected_mode
    value = schema.model_validate(result.data, strict=True)
    if expected_mode == 'json_object':
        assert payload['response_format'] == {'type': 'json_object'}
        assert 'JSON Schema' in payload['messages'][0]['content']
        assert payload['messages'][-1]['content'] == '生成输出'
    elif expected_mode == 'openai_schema':
        native = payload['response_format']['json_schema']
        assert native['strict'] is True
        assert native['schema']['required'] == list(schema.model_fields)
        if name == 'step':
            assert value.criterion_claims == [] and value.schema_version == 2
    elif expected_mode == 'anthropic_schema':
        assert payload['output_config']['format']['type'] == 'json_schema'
        assert set(schema.model_fields) == set(payload['output_config']['format']['schema']['properties'])



def test_structured_provider_returns_decoded_data_for_caller_validation():
    from langchain_core.messages import AIMessage
    from artorias_runtime.model_provider.structured import prepare_structured
    from artorias_runtime.tasks.models import Plan

    class Model:
        structured_output_mode = 'json_object'

        async def ainvoke(self, messages, **kwargs):
            return AIMessage(content='{"kind":"tasks","items":[{"key":"a","step_spec":{"goal":"分析目录"}}]}')

    request = prepare_structured(Model(), messages=[{'role': 'user', 'content': '分析目录'}],
                                 schema=Plan.model_json_schema(), schema_name='Plan')
    result = asyncio.run(request.invoke())
    assert result.data['items'][0]['step_spec']['goal'] == '分析目录'
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as error:
        Plan.model_validate(result.data, strict=True)
    issue, = error.value.errors()
    assert issue['loc'] == ('items', 0, 'initial_requirements')


def test_output_budget_matches_anthropic_request_and_reserves_input(tmp_path):
    from langchain_core.messages import HumanMessage
    from artorias_runtime.agent.compaction import usage

    store = Store(tmp_path / 'catalog.sqlite')
    settings = ModelSettings('anthropic', 'unlisted-test-model', 'offline-key')
    with pytest.raises(ModelMetadataError, match='context_window_tokens, max_output_tokens'):
        create_model(settings, store=store)

    catalog = ModelMetadataRepository(store)
    catalog.upsert(ModelMetadata('anthropic', settings.model, 8192))
    with pytest.raises(ModelMetadataError, match='缺少 max_output_tokens'):
        create_model(settings, store=store)

    messages = [HumanMessage(content='test')]
    for model_max, expected_output, expected_input in ((6000, 1228, 6452), (1024, 1024, 6656)):
        catalog.upsert(ModelMetadata('anthropic', settings.model, 8192, model_max))
        model = create_model(settings, store=store)
        payload = model._get_request_payload(messages)
        metrics = usage(messages, {}, model)
        assert payload['max_tokens'] == metrics['output_reserve_tokens'] == expected_output
        assert metrics['token_cap'] == expected_input


def test_structured_provider_records_redacted_error_message(caplog):
    from openai import UnprocessableEntityError
    from pydantic import SecretStr

    from artorias_runtime.model_provider.structured import StructuredOutputError, prepare_structured

    class Model:
        openai_api_key = SecretStr('configured-secret')

        async def ainvoke(self, messages, **kwargs):
            response = httpx.Response(
                422, request=httpx.Request('POST', 'https://example.com'),
                headers={'x-request-id': 'vendor-422'},
            )
            raise UnprocessableEntityError(
                'Invalid request', response=response,
                body={'error': {'code': 'invalid_request', 'message': (
                    'Invalid response_format. Key: configured-secret. '
                    'Authorization: Bearer echoed-token'
                )}},
            )

    request = prepare_structured(Model(), messages=[], schema={'type': 'object'}, schema_name='Example')
    with pytest.raises(StructuredOutputError) as raised:
        asyncio.run(request.invoke())

    assert raised.value.provider_error == {
        'http_status': 422,
        'provider_request_id': 'vendor-422',
        'provider_error_code': 'invalid_request',
        'provider_error_message': 'Invalid response_format. Key: [redacted]. Authorization: Bearer [redacted]',
    }
    assert 'Invalid response_format' in caplog.text and 'vendor-422' in caplog.text
    assert 'configured-secret' not in caplog.text and 'echoed-token' not in caplog.text
