from .metadata import ModelMetadataRepository, model_token_limits
from .settings import ModelSettings


def create_model(settings: ModelSettings | None = None, *, store):
    settings = settings or ModelSettings.from_env()
    metadata = ModelMetadataRepository(store).get(settings.provider, settings.model)
    limits = model_token_limits(metadata, f'{settings.provider}/{settings.model}')
    kwargs = dict(model=settings.model, api_key=settings.api_key, timeout=settings.timeout,
                  max_retries=settings.max_retries, max_tokens=limits.output)
    if settings.base_url is not None:
        kwargs['base_url'] = settings.base_url

    if settings.provider == 'openai':
        from langchain_openai import ChatOpenAI as adapter
    elif settings.provider == 'deepseek':
        from .deepseek import DeepSeekChatModel as adapter
    elif settings.provider == 'anthropic':
        from langchain_anthropic import ChatAnthropic as adapter
    else:
        raise ValueError(f'Unsupported model provider: {settings.provider}')

    model = adapter(**kwargs)
    object.__setattr__(model, '_artorias_model_metadata', metadata)
    return model
