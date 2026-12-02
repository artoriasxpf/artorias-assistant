import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from artorias_server.model_provider.metadata import ModelMetadata, ModelMetadataError
from task_fixtures import FIXTURE_MODEL_METADATA

from artorias_server.runtime.budget import PRESERVE_TOOL_RESULT, RequestTooLarge
from artorias_server.runtime.compaction import (
    ContextCompaction, _source_id, check_request, project,
)
from artorias_server.storage.sqlite import Store


MODEL = SimpleNamespace(_artorias_model_metadata=FIXTURE_MODEL_METADATA)


def exchange(index, size=200, *, protected=False):
    call = AIMessage(content='', tool_calls=[
        {'name': 'project_read', 'id': str(index), 'args': {'path': 'guide.md'}},
    ])
    result = ToolMessage(name='project_read', tool_call_id=str(index), content='正文' * size,
                         response_metadata={PRESERVE_TOOL_RESULT: protected})
    return [call, result]


def test_projection_keeps_recent_and_protected_replies_without_mutating_state(monkeypatch):
    monkeypatch.setenv('ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES', '9500')
    original = [HumanMessage(content='概括文档'), *exchange(0, 2000),
                *exchange(1, protected=True), *exchange(2), *exchange(3)]
    fitted = project(original, {}, MODEL, allow_history=True)
    check_request(fitted, {}, MODEL)
    assert all(any(item is message for item in fitted) for message in original[3:])
    assert _source_id(original[2]) in fitted[1].content
    assert len(original[2].content) == 4000


def test_hard_limit_keeps_unconsumed_parallel_exchange(monkeypatch):
    monkeypatch.setenv('ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES', '2500')
    latest = AIMessage(content='', tool_calls=[
        {'name': 'lookup', 'id': 'a', 'args': {}},
        {'name': 'lookup', 'id': 'b', 'args': {}},
    ])
    reply = ToolMessage(tool_call_id='a', content='x' * 3000)
    messages = [HumanMessage(content='check'), *exchange(0, 600), latest, reply]
    fitted = project(messages, {}, MODEL)
    assert fitted[-2] is latest and fitted[-1] is reply
    with pytest.raises(RequestTooLarge, match='context_budget_exceeded'):
        check_request(fitted, {}, MODEL)


def test_task_preview_can_shrink_but_requirement_and_result_reference_remain(monkeypatch):
    monkeypatch.setenv('ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES', '2500')
    snapshot = SystemMessage(
        name='artorias_task_snapshot',
        content='{"effective_requirements":{"goal":"keep this"},"history":[{"result_ref":{"run_id":"r"},'
                '"content":"' + 'x' * 6000 + '"}]}',
    )
    projected = project([snapshot], {}, MODEL)
    check_request(projected, {}, MODEL)
    assert 'keep this' in projected[0].content
    assert '"run_id": "r"' in projected[0].content


def test_summary_rejects_foreign_sources_and_reuses_valid_checkpoint_prefix(monkeypatch, tmp_path):
    from artorias_server.runtime import compaction as module

    store = Store(tmp_path / 'history.sqlite')
    session = store.session()
    messages = [message for index in range(6) for message in exchange(index)]
    ref = _source_id(messages[1])
    calls = []

    async def invoke(**kwargs):
        calls.append(None)
        return SimpleNamespace(data={'items': [{
            'kind': 'finding', 'text': '页面证据', 'source_ids': ['unknown' if len(calls) == 1 else ref],
        }]})

    monkeypatch.setattr(module, 'get_stream_writer', lambda: lambda event: None)
    monkeypatch.setattr(module, 'prepare_structured', lambda model, **kwargs: SimpleNamespace(
        messages=kwargs['messages'], envelope={}, invoke=invoke,
    ))

    def middleware():
        return ContextCompaction(store, session, 'unit:x', None, mode='hybrid')

    assert asyncio.run(middleware()._summary(messages, MODEL)) is None
    assert not store.query('SELECT body FROM context_compactions')
    saved = asyncio.run(middleware()._summary(messages, MODEL))
    assert saved == asyncio.run(middleware()._summary(messages, MODEL))
    assert len(calls) == 2


def test_history_receipt_requires_current_permission(tmp_path):
    import json

    class Workspace:
        allowed = False

        def _resolve(self, path, action):
            assert (path, action) == ('guide.md', 'read')
            if not self.allowed:
                raise PermissionError(path)

    workspace = Workspace()
    store = Store(tmp_path / 'history.sqlite')
    middleware = ContextCompaction(store, store.session(), 'unit:x', workspace, mode='deterministic')
    messages = exchange(0)
    request = SimpleNamespace(state={'messages': messages}, tool_call={
        'name': 'context_history_read', 'id': 'receipt',
        'args': {'ref': _source_id(messages[-1])},
    })
    denied = asyncio.run(middleware.awrap_tool_call(request, None))
    assert json.loads(denied.content) == {'availability': 'unavailable'}
    workspace.allowed = True
    allowed = asyncio.run(middleware.awrap_tool_call(request, None))
    assert json.loads(allowed.content)['content'] == messages[-1].content
    request.state = {'messages': []}
    other_thread = asyncio.run(middleware.awrap_tool_call(request, None))
    assert json.loads(other_thread.content) == {'availability': 'unavailable'}


def test_catalog_drives_budget_and_missing_metadata_fails(tmp_path):
    from artorias_server.model_provider.metadata import (
        ModelMetadataRepository,
    )
    from artorias_server.runtime.compaction import usage

    path = tmp_path / 'catalog.sqlite'
    store = Store(path)
    catalog = ModelMetadataRepository(store)
    pro = catalog.get('DEEPSEEK', 'deepseek-v4-pro')
    flash = catalog.get('deepseek', 'deepseek-v4-flash')
    assert pro.context_window_tokens == flash.context_window_tokens == 1_048_576
    assert flash.capabilities['alias_for'] == 'deepseek-flash'
    assert pro.capabilities['reasoning']['levels'] == ['low', 'high', 'max']
    assert pro.capabilities['prompt_cache']['supported']
    assert 'json_object' in pro.capabilities['structured_output']['chat_completions']
    replacement = ModelMetadata('deepseek', pro.model, 900_000, capabilities={
        'reasoning': {'supported': False}, 'structured_output': {},
        'prompt_cache': {'supported': False}, 'future_field': ['kept'],
    })
    catalog.upsert(replacement)
    assert ModelMetadataRepository(Store(path)).get('deepseek', pro.model) == replacement

    messages = [HumanMessage(content='简体中文' * 30_000)]
    known_model = SimpleNamespace(_artorias_model_metadata=catalog.get('deepseek', 'deepseek-flash'))
    metrics = check_request(messages, {}, known_model)
    assert metrics['request_bytes'] > 160_000
    assert metrics['warning_tokens'] == int(metrics['token_cap'] * 0.80)
    assert metrics['output_reserve_tokens'] == 157_286
    assert not metrics['should_compact']

    unknown_model = SimpleNamespace(model_name='unlisted', profile={'max_input_tokens': 1_000_000})
    with pytest.raises(ModelMetadataError, match='model_metadata_missing: unlisted'):
        usage(messages, {}, unknown_model)


def test_estimator_counts_tools_and_reasoning_without_checkpoint_artifacts():
    from artorias_server.model_provider.tokens import count_input_tokens

    assistant = AIMessage(content='English 与中文', additional_kwargs={'reasoning_content': '分析'})
    receipt = ToolMessage(content='结果', tool_call_id='x', artifact='large payload' * 1000)
    baseline = count_input_tokens([assistant, receipt])
    envelope = {'tools': [{'name': 'search', 'description': '查找资料'}],
                'response_format': {'schema': {'answer': 'string'}}}
    assert count_input_tokens([assistant, receipt], envelope).tokens > baseline.tokens
    assert count_input_tokens([assistant, receipt.model_copy(update={'artifact': None})]) == baseline
    assert baseline.method == 'estimated'
    assert baseline.tokens != baseline.request_bytes


def test_token_warning_triggers_projection_before_hard_limit():
    from artorias_server.runtime.compaction import usage

    model = SimpleNamespace(_artorias_model_metadata=ModelMetadata('test', 'small', 20_000, 4_096))
    messages = [HumanMessage(content='概括文档'), *exchange(0, 4700), *exchange(1), *exchange(2)]
    before = check_request(messages, {}, model)
    assert before['warning_tokens'] == 13_190
    assert before['should_compact']
    fitted = project(messages, {}, model)
    assert fitted[-4:] == messages[-4:]
    assert not usage(fitted, {}, model)['should_compact']
