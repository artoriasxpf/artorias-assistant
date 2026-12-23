"""Delegation-local action history. In-memory pending actions for scripted drivers only."""
from dataclasses import dataclass, replace
from artorias_shared.cur.contracts import ActionSpec, BoundAssessment, Decision, Receipt


SAMPLING = frozenset({'wait', 'screenshot', 'zoom'})


class ContextTooLarge(ValueError):
    pass


@dataclass(frozen=True)
class Turn:
    action: ActionSpec
    intent: str
    receipt: Receipt
    assessment: BoundAssessment | None = None
    assessed_after: str | None = None


class History:
    def __init__(self):
        self.turns: list[Turn] = []
        self.pending: int | None = None

    @property
    def pending_id(self):
        return None if self.pending is None else self.turns[self.pending].receipt.action_id

    def assess(self, decision: Decision):
        assessment = decision.assessment
        if assessment is None:
            if self.pending is not None and not (decision.action and decision.action.type in SAMPLING):
                raise ValueError('Missing assessment for pending action')
            return
        if self.pending is None:
            return None
        bound = BoundAssessment(action_id=self.pending_id, **assessment.model_dump())
        self.turns[self.pending] = replace(self.turns[self.pending], assessment=bound,
                                           assessed_after=self.turns[-1].receipt.action_id)
        self.pending = None
        return bound

    def append(self, decision: Decision, receipt: Receipt):
        assessment = None
        if decision.action.type in ('capture', 'download') and receipt.effect == 'verified' and receipt.artifact_ids:
            assessment = BoundAssessment(action_id=receipt.action_id, status='achieved',
                                         conclusion='Artifact publication verified by the driver.')
        elif decision.action.type not in SAMPLING:
            self.pending = len(self.turns)
        self.turns.append(Turn(decision.action, decision.reason, receipt, assessment,
                               receipt.action_id if assessment else None))
