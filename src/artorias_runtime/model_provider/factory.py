import os
import json
from functools import lru_cache
from copy import deepcopy
from urllib.parse import urlsplit

from .metadata import ModelMetadata, ModelMetadataRepository, model_token_limits
from .settings import ModelSettings
from .structured import _openai_schema


class SubmissionTools:
    def bind_tools(self, tools, **kwargs):
        strict = getattr(self, '_strict_submissions', False)
        if strict or self._protocol == 'responses':
            from langchain_core.utils.function_calling import convert_to_openai_tool
            adapted = []
            for tool in tools:
                if strict and getattr(tool, 'name', None) in {'finish_step','finish_work_unit','propose_work_plan'}:
                    definition = deepcopy(convert_to_openai_tool(tool))
                    fn = definition['function']
                    fn['parameters'] = _openai_schema(fn['parameters'])
                    fn['strict'] = True
                    if self._protocol == 'anthropic_messages':
                        definition = dict(name=fn['name'], description=fn.get('description',''),
                                          input_schema=fn['parameters'], strict=True)
                    tool = definition
                elif self._protocol == 'responses' and hasattr(tool, 'args_schema'):
                    tool = convert_to_openai_tool(tool, strict=False)
                adapted.append(tool)
            tools = adapted
        return super().bind_tools(tools, **kwargs)


@lru_cache(maxsize=3)
def configured_adapter(adapter):
    class ConfiguredModel(SubmissionTools, adapter):
        pass
    return ConfiguredModel


def create_model(settings: ModelSettings | None = None, *, store, session=None):
    rows = []
    user_credentials = getattr(store, 'user_model_credentials', None)
    if user_credentials is not None:
        row = user_credentials.model(session)
        rows = [row]
        settings = ModelSettings(row['provider'], row['model'], row['api_key'], row['base_url'])
    elif settings is None:
        rows = store.query("""SELECT m.*,p.base_url,p.api_key,s.reasoning_level FROM sessions s
            JOIN model_metadata m ON m.model_id=s.selected_model JOIN model_provider p ON p.id=m.provider_id
            WHERE s.id=?""",(session,))
        if not rows:
            rows = store.query("""SELECT m.*,p.base_url,p.api_key,NULL AS reasoning_level FROM model_metadata m
                JOIN model_provider p ON p.id=m.provider_id WHERE m.provider=? AND m.model=?""",
                (os.getenv('ARTORIAS_MODEL_PROVIDER','openai'),os.getenv('ARTORIAS_MODEL','')))
        if rows:
            row = rows[0]
            if not row['api_key']:
                raise ValueError('请在模型设置中配置 Provider 的 API Key')
            settings = ModelSettings(row['provider'],row['model'],row['api_key'],row['base_url'])
        else:
            settings = ModelSettings.from_env()
    row = rows[0] if rows else {}
    if rows:
        metadata = ModelMetadata(row['provider'], row['model'], row['context_window_tokens'],
                                 row['max_output_tokens'], json.loads(row['capabilities_json']))
    else:
        metadata = ModelMetadataRepository(store).get(settings.provider, settings.model)
        configured = store.query("SELECT protocol,body_mode,tool_mode FROM model_metadata WHERE provider=? AND model=?",
                                 (settings.provider,settings.model))
        row = configured[0] if configured else {}
    limits = model_token_limits(metadata, f'{settings.provider}/{settings.model}')
    protocol = row.get('protocol') or ('anthropic_messages' if settings.provider=='anthropic' else 'chat_completions')
    deepseek = settings.provider=='deepseek' or settings.model.startswith('deepseek-') or urlsplit(settings.base_url or '').hostname=='api.deepseek.com'
    effort = row.get('reasoning_level')
    kwargs = dict(model=settings.model, api_key=settings.api_key, timeout=settings.timeout,
                  max_retries=settings.max_retries, max_tokens=limits.output)
    if settings.base_url:
        kwargs['base_url'] = settings.base_url
    if protocol=='anthropic_messages':
        from langchain_anthropic import ChatAnthropic as adapter
        if effort:
            kwargs['thinking'] = {'type':'disabled' if effort=='none' else 'adaptive'}
            if effort!='none':
                kwargs['reasoning_effort'] = effort
    elif deepseek and protocol=='chat_completions':
        from .deepseek import DeepSeekChatModel as adapter
        if effort:
            kwargs['extra_body'] = {'thinking':{'type':'disabled' if effort=='none' else 'enabled'}}
            if effort!='none':
                kwargs['reasoning_effort'] = effort
    else:
        from langchain_openai import ChatOpenAI as adapter
        kwargs['use_responses_api'] = protocol=='responses'
        if effort:
            if protocol=='responses':
                kwargs['reasoning'] = {'effort':effort}
            else:
                kwargs['reasoning_effort'] = effort

    model = configured_adapter(adapter)(**kwargs)
    body = row.get('body_mode') or ('json_object' if deepseek else 'json_schema')
    mode = ('anthropic_schema' if protocol=='anthropic_messages' else 'openai_schema') if body=='json_schema' else body
    object.__setattr__(model, 'structured_output_mode', mode)
    object.__setattr__(model, '_strict_submissions', row.get('tool_mode')=='strict')
    object.__setattr__(model, '_protocol', protocol)
    object.__setattr__(model, '_artorias_model_metadata', metadata)
    return model
