"""Delegation-local action history. Only the request copy is reduced."""
import json
from dataclasses import dataclass, replace
from artorias_shared.token_budget import estimate_tokens, token_limits
from .contracts import ActionSpec, BoundAssessment, Decision, Receipt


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

    def wire(self, latest):
        observation = self.receipt.observation
        return {
            'action': self.action.model_dump(exclude_none=True, exclude_unset=True),
            'intent': self.intent,
            'receipt': self.receipt.model_dump(exclude={'observation'}),
            'observation': (None if not observation else
                            {'ref': 'observation', 'observation_id': observation.observation_id}
                            if latest else observation.model_dump()),
            'assessment': self.assessment.model_dump() if self.assessment else None,
            'assessed_after': self.assessed_after,
        }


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


# Temporary Qwen3.8-Flash profile pending CUR provider metadata.
# https://help.aliyun.com/zh/model-studio/qwen3-8-flash
_, INPUT_TOKENS = token_limits(1_000_000, 131_072)
IMAGE_RESERVE = 16_384  # Conservative per-image allowance, independent of PNG size.


def render(data, turns, request, limit=INPUT_TOKENS, *, image_count=0):
    """Compact at 80% toward 65%, protecting pending evidence up to the input cap."""
    history = [turn.wire(i == len(turns)-1) for i, turn in enumerate(turns)]
    data = dict(data, history=history)

    def usage():
        request['messages'][1]['content'][0]['text'] = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
        serialized = json.dumps(request, ensure_ascii=False, separators=(',', ':'))
        framing = 32 + 4 * len(request['messages'])
        return estimate_tokens(serialized) + framing + image_count * IMAGE_RESERVE

    high, target = int(limit * .80), int(limit * .65)
    tokens = usage()
    if tokens < high:
        return
    # Collapse completed runs of waits first, never the active tail.
    groups = []
    for i, item in enumerate(history):
        if item['action']['type'] not in SAMPLING:
            groups.append(i)
    collapsed = False
    for start, end in reversed(list(zip(groups, groups[1:]))):
        if history[start]['assessment'] and end > start + 1:
            collapsed = True
            history[start+1:end] = [{'truncated': 'waits', 'count': end-start-1,
                                     'after': history[start]['receipt']['action_id']}]
    if collapsed:
        tokens = usage()
        if tokens <= target:
            return
    for item in history:
        obs = item.get('observation')
        if item.get('assessment') and obs and 'ref' not in obs:
            item['observation'] = {'observation_id': obs['observation_id'], 'truncated': True}
            tokens = usage()
            if tokens <= target:
                return
    if tokens > limit:
        raise ContextTooLarge(f'CUR estimated input {tokens} exceeds {limit} tokens with pending evidence protected')
