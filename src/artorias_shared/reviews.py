from typing import Literal

from pydantic import BaseModel, Field


class Decision(BaseModel):
    decision: Literal["accept", "request_changes"]
    decision_key: str = Field(min_length=1, max_length=100)
    criterion_version: int
    evidence_version: str
    feedback: str = Field(default="", max_length=2000)
