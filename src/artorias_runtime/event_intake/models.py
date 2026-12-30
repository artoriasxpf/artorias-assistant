"""Public event input, intentionally excludes owner, source, run and permission fields."""
from pydantic import BaseModel, ConfigDict, Field, JsonValue

TOPIC_PATTERN = r'^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}$'


class EventInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    event_type: str = Field(min_length=1, max_length=100)
    topic: str = Field(pattern=TOPIC_PATTERN)
    event_key: str = Field(min_length=1, max_length=160)
    payload: dict[str, JsonValue] = Field(default_factory=dict)
