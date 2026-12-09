"""SQLite catalog of limits and capabilities for selectable provider models."""
import json
import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ModelMetadata:
    provider: str
    model: str
    context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    capabilities: dict = field(default_factory=dict)


def ensure_provider(db, provider, *, seed_api_key=True):
    urls = {'deepseek': 'https://api.deepseek.com', 'openai': 'https://api.openai.com/v1',
            'anthropic': 'https://api.anthropic.com'}
    db.execute("""INSERT INTO model_provider(id,name,base_url,api_key) VALUES(?,?,?,?)
                  ON CONFLICT(id) DO NOTHING""", (
        provider, provider, os.getenv(provider.upper()+'_BASE_URL') or urls.get(provider, ''),
        os.getenv(provider.upper()+'_API_KEY', '') if seed_api_key else ''))


def initialize_model_metadata(db, *, seed_provider_keys=True):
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
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='model_provider'").fetchone():
        return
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

    db.execute("""CREATE TABLE model_provider(
        id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, base_url TEXT NOT NULL, api_key TEXT NOT NULL)""")
    for column in ("provider_id TEXT", "model_id TEXT", "protocol TEXT", "body_mode TEXT",
                   "tool_mode TEXT DEFAULT 'none'", "reasoning_levels TEXT DEFAULT '[]'",
                   "supports_reasoning INTEGER DEFAULT 0"):
        db.execute('ALTER TABLE model_metadata ADD COLUMN ' + column)
    for provider, in db.execute('SELECT DISTINCT provider FROM model_metadata').fetchall():
        ensure_provider(db, provider, seed_api_key=seed_provider_keys)
    db.execute("""UPDATE model_metadata SET provider_id=provider, model_id=lower(hex(randomblob(16))),
        protocol=CASE provider WHEN 'anthropic' THEN 'anthropic_messages' ELSE 'chat_completions' END,
        body_mode=CASE provider WHEN 'deepseek' THEN 'json_object' ELSE 'json_schema' END,
        supports_reasoning=coalesce(CAST(json_extract(capabilities_json,'$.reasoning.supported') AS INTEGER),0),
        reasoning_levels=coalesce(json_extract(capabilities_json,'$.reasoning.levels'),'[]')""")
    db.execute("""UPDATE model_metadata SET reasoning_levels=json_insert(reasoning_levels,'$[#]','none')
        WHERE CAST(json_extract(capabilities_json,'$.reasoning.can_disable') AS INTEGER)=1""")
    db.execute('CREATE UNIQUE INDEX metadata_identity ON model_metadata(model_id)')
    db.execute("ALTER TABLE sessions ADD COLUMN selected_model TEXT")
    db.execute("ALTER TABLE sessions ADD COLUMN reasoning_level TEXT")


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
        provider = metadata.provider.strip().lower()
        with self.store.tx() as db:
            ensure_provider(db, provider, seed_api_key=self.store.seed_provider_keys)
            db.execute("""
                INSERT INTO model_metadata
                    (provider, model, context_window_tokens, max_output_tokens, capabilities_json,
                     provider_id,model_id,protocol,body_mode,created_at,updated_at)
                VALUES (?, ?, ?, ?, ?, ?,lower(hex(randomblob(16))),?,?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(provider, model) DO UPDATE SET
                    context_window_tokens=excluded.context_window_tokens,
                    max_output_tokens=excluded.max_output_tokens,
                    capabilities_json=excluded.capabilities_json,
                    updated_at=CURRENT_TIMESTAMP
            """, (metadata.provider.strip().lower(), metadata.model.strip(),
                  metadata.context_window_tokens, metadata.max_output_tokens,
                  json.dumps(metadata.capabilities, ensure_ascii=False), provider,
                  "anthropic_messages" if provider=="anthropic" else "chat_completions",
                  "json_object" if provider=="deepseek" else "json_schema"))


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
