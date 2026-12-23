"""Versioned messages for CUR requests between Runtime and Device."""
from typing import Literal

from pydantic import Field

from .contracts import CurResult, Delegation, Strict


class CurSubmission(Strict):
    job: Delegation = Field(description="Required approved delegation. Its identity and scope are immutable.")
    access: Literal["read", "write"] = Field(description="Required maximum workspace access approved for this work unit.")
    approval_ref: str = Field(default="", description="Required for submission. The reference returned by device preparation.")


class CurPoll(Strict):
    delegation_id: str = Field(description="Required approved delegation ID on this device.")
    after: int = Field(default=0, ge=0, description="Optional last progress sequence already projected by Runtime.")
    live: bool = Field(description="Required. True extends the lease. False permanently revokes execution.")


class CurResponse(Strict):
    delegation_id: str = Field(description="Required ID of the paused delegation.")
    request_id: str = Field(description="Required current pause request ID.")
    approved: bool = Field(description="Required user's decision for this pause.")


class CurProgress(Strict):
    seq: int
    kind: Literal[
        'cur.started', 'cur.model.started', 'cur.model.finished', 'cur.model.failed',
        'cur.action.started', 'cur.action.finished', 'cur.paused', 'cur.resumed', 'cur.recovering',
    ]
    payload: dict


class CurSnapshot(Strict):
    progress: list[CurProgress]
    pause: dict | None
    result: CurResult | None
    artifacts: list[dict]
    observations: list[dict] = Field(default_factory=list)
