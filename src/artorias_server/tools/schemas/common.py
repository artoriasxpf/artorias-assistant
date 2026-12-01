from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

Text = Annotated[str, Field(min_length=1, max_length=2000)]


class SchemaObject(BaseModel):
    model_config = ConfigDict(extra="forbid")
