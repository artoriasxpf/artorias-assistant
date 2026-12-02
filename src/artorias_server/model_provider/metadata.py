"""SQLite catalog of limits and capabilities for selectable provider models."""
import json
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ModelMetadata:
    provider: str
    model: str
    context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    capabilities: dict = field(default_factory=dict)


def initialize_model_metadata(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS model_metadata (
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            context_window_tokens INTEGER CHECK (context_window_tokens > 0),
            max_output_tokens INTEGER CHECK (max_output_tokens > 0),
            capabilities_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (provider, model),
            CHECK (json_valid(capabilities_json) AND json_type(capabilities_json) = 'object')
        )
    """)
    # Sources: DeepSeek Models API, Thinking Mode and Context Caching docs.
    for model, version, alias_for in (
        ('deepseek-v4-pro', 'DeepSeek-V4-Pro-0813', None),
        ('deepseek-flash', 'DeepSeek-V4.1-Flash-1017', None),
        ('deepseek-v4-flash', 'DeepSeek-V4.1-Flash-1017', 'deepseek-flash'),
    ):
        capabilities = {
            'version': version,
            'reasoning': {'supported': True, 'levels': ['low', 'high', 'max'],
                          'default_level': 'high', 'can_disable': True},
            'structured_output': {'chat_completions': ['json_object', 'tool_call']},
            'prompt_cache': {'supported': True, 'mode': 'automatic_prefix'},
        }
        if alias_for:
            capabilities['alias_for'] = alias_for
        db.execute("""
            INSERT OR IGNORE INTO model_metadata
                (provider, model, context_window_tokens, max_output_tokens, capabilities_json,
                 created_at, updated_at)
            VALUES ('deepseek', ?, 1048576, 393216, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """, (model, json.dumps(capabilities)))


class ModelMetadataRepository:
    def __init__(self, store):
        self.store = store

    def get(self, provider: str, model: str) -> ModelMetadata | None:
        rows = self.store.query("""
            SELECT provider, model, context_window_tokens, max_output_tokens, capabilities_json
            FROM model_metadata WHERE provider=? AND model=?
        """, (provider.strip().lower(), model.strip()))
        if not rows:
            return None
        row = rows[0]
        return ModelMetadata(
            row['provider'], row['model'], row['context_window_tokens'], row['max_output_tokens'],
            json.loads(row['capabilities_json']),
        )

    def upsert(self, metadata: ModelMetadata):
        with self.store.tx() as db:
            db.execute("""
                INSERT INTO model_metadata
                    (provider, model, context_window_tokens, max_output_tokens, capabilities_json,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(provider, model) DO UPDATE SET
                    context_window_tokens=excluded.context_window_tokens,
                    max_output_tokens=excluded.max_output_tokens,
                    capabilities_json=excluded.capabilities_json,
                    updated_at=CURRENT_TIMESTAMP
            """, (metadata.provider.strip().lower(), metadata.model.strip(),
                  metadata.context_window_tokens, metadata.max_output_tokens,
                  json.dumps(metadata.capabilities, ensure_ascii=False)))


class ModelMetadataError(ValueError):
    """A model cannot safely be used with the available catalog data."""


@dataclass(frozen=True)
class ModelTokenLimits:
    window: int
    output: int
    input: int


def model_token_limits(metadata: ModelMetadata | None, identity: str = 'unknown') -> ModelTokenLimits:
    window = metadata.context_window_tokens if metadata else None
    max_output = metadata.max_output_tokens if metadata else None
    if not window or not max_output:
        missing = ', '.join(field for field, value in (
            ('context_window_tokens', window), ('max_output_tokens', max_output),
        ) if not value)
        raise ModelMetadataError(
            f'model_metadata_missing: {identity} 缺少 {missing}。请补全 model_metadata 后重试。'
        )
    output = min(window * 15 // 100, max_output)
    safety = max(512, window // 50)
    input_limit = window - output - safety
    if output <= 0 or input_limit <= 0:
        raise ModelMetadataError(f'model_metadata_invalid: {identity} 的输入或输出预算不足。')
    return ModelTokenLimits(window, output, input_limit)


def limits_for_model(model) -> ModelTokenLimits:
    metadata = getattr(model, '_artorias_model_metadata', None)
    identity = (f'{metadata.provider}/{metadata.model}' if metadata else
                getattr(model, 'model_name', None) or getattr(model, 'model', None) or type(model).__name__)
    return model_token_limits(metadata, identity)
