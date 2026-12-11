from dataclasses import dataclass, field

@dataclass(frozen=True)
class ModelSettings:
    provider: str
    model: str
    api_key: str = field(repr=False)
    base_url: str | None = None
    timeout: float = 60
    max_retries: int = 1


def default_local_model(store):
    rows = store.query("""SELECT m.*,p.base_url,p.api_key,NULL AS reasoning_level
        FROM model_metadata m JOIN model_provider p ON p.id=m.provider_id
        WHERE trim(p.api_key)<>'' AND trim(p.base_url)<>''
          AND m.context_window_tokens IS NOT NULL AND m.max_output_tokens IS NOT NULL
        ORDER BY p.name,m.model,m.model_id LIMIT 1""")
    return rows[0] if rows else None
