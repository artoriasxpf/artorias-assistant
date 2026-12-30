"""Recovery classification. Model output, including arbitrary keys, is untrusted."""
import asyncio
from typing import get_args
import httpx
import openai
from artorias_shared.cur.contracts import ActionSpec, ActionType, Decision

TAGS = set(get_args(ActionType))
MODELS = {name: spec for spec in get_args(get_args(ActionSpec)[0])
          for name in get_args(spec.model_fields['type'].annotation)}
FIELDS = set(Decision.model_fields) | {'kind','x','y','element_ref','status','conclusion'}
for spec in MODELS.values():
    FIELDS.update(spec.model_fields)

REFRESH = frozenset({
    'invalid_browser_url','incompatible_control','browser_capacity','invalid_point_target',
    'stale_observation','stale_target','page_navigated','element_ref_unknown','element_check_failed',
    'element_disabled','target_obscured','target_inert','target_unstable','target_outside_viewport',
    'target_not_visible','visual_observation_required','visual_target_check_failed','visual_target_unavailable',
    'browser_observation_failed','browser_screenshot_failed','tab_unavailable',
    'browser_session_not_created','browser_disconnected','browser_session_disconnected',
})


def diagnostic(exc, *, visual=False):
    issues = []
    tag = None
    for error in exc.errors(include_input=False, include_url=False, include_context=False)[:12]:
        loc = list(error['loc'])
        if len(loc)>1 and loc[0]=='action' and loc[1] in TAGS:
            tag = loc.pop(1)
        path = '.'.join(str(k) if k in FIELDS or isinstance(k,int) or k in ('element','point')
                        else '<unexpected field>' for k in loc) or 'decision'
        code=error['type']
        message = {
            'extra_forbidden':'Remove this field',
            'union_tag_invalid':'Choose a supported discriminator',
            'union_tag_not_found':'Supply the discriminator',
            'json_invalid':'Return one valid JSON object',
        }.get(code,error['msg'])
        issues.append(dict(path=path,type=code,message=message))
    correction=dict(error_type='INVALID_DECISION', execution_status='not_executed', errors=issues)
    if tag:
        fields = list(MODELS[tag].model_fields)
        if tag == 'scroll':
            fields = [k for k in fields if k not in (('amount',) if visual else ('target','delta_x','delta_y'))]
        correction.update(action_type=tag,allowed_fields=fields)
    return correction


def transient(exc):
    if isinstance(exc, openai.APIConnectionError):
        return True
    if isinstance(exc,(httpx.HTTPStatusError,openai.APIStatusError)):
        return exc.response.status_code in (408,429) or 500<=exc.response.status_code<600
    return isinstance(exc,(httpx.TransportError,TimeoutError,ConnectionError))


async def backoff(attempt,valid):
    delay=min(8.,.25*2**min(5,attempt-1))
    while valid() and delay>0:
        await asyncio.sleep(min(.2,delay))
        delay-=.2
