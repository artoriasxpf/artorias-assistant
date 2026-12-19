"""A dedicated CUR loop, separate from the general task scheduler."""
import asyncio
import time
from dataclasses import dataclass
from pydantic import ValidationError
from .queue import CurBudgetExceeded
from artorias_shared.cur.contracts import Action, Decision, CurResult, PointTarget, Receipt
from artorias_shared.cur.model import DecisionContext
from artorias_shared.cur.history import History, ContextTooLarge

class CurDriverError(RuntimeError):
    """A driver failure with a user-safe reason and an explicit execution outcome."""

    def __init__(self, reason: str, *, outcome_unknown: bool = False):
        super().__init__(reason)
        self.outcome_unknown = outcome_unknown


# These operations do not submit an input or publish an artifact.
READ_ONLY_ACTIONS = frozenset({'observe', 'list_surfaces', 'wait'})


def validation_issues(exc: ValidationError):
    issues = []
    for error in exc.errors(include_input=False, include_url=False, include_context=False)[:12]:
        # Unknown keys originate in model output and may contain page or input text.
        location = error['loc']
        if error['type'] == 'extra_forbidden' and error.get('msg') == 'Extra inputs are not permitted':
            known = Action.model_fields if location[:1] == ('action',) else Decision.model_fields
            if location and location[-1] not in known:
                location = (*location[:-1], '<unexpected field>')
        path = '.'.join(map(str, location)) or 'decision'
        issues.append({'path': path, 'message': error['msg'], 'type': error['type']})
    return issues


@dataclass
class Outcome:
    receipt: Receipt
    images: tuple[bytes,...] = ()

class CurWorker:
    def __init__(self,queue,model,driver,live):
        self.queue,self.model,self.driver,self.live=queue,model,driver,live

    def valid(self,job):
        return time.time()*1000<job.expires_at and self.live(job)

    async def execute(self,job,epoch):
        latest=None
        available_actions = job.request.available_actions(self.driver.capabilities.actions)
        history=History()
        correction=None
        images=()
        evidence=[]
        artifacts=[]
        result=None
        pending=False
        try:
            resume = getattr(self.driver, 'resume', None)
            if resume is not None and self.valid(job):
                latest = await resume(job, epoch)
                if latest:
                    evidence.append(latest.observation_id)
            while self.valid(job):
                decision_seq=self.queue.reserve(job,epoch,media=sum(map(len,images)))
                try:
                    context=DecisionContext(job.request,self.driver.capabilities,latest,
                                            tuple(history.turns),history.pending_id,correction)
                    reply=await self.model.decide(context,images)
                    try:
                        assessment = history.assess(reply.decision)
                    except ValueError as exc:
                        self.queue.model_failed(job,epoch,decision_seq,'InvalidAssessment',[],
                                                issues=[{'path': 'assessment', 'message': str(exc)}])
                        if correction:
                            result=CurResult(status='blocked',reason=str(exc))
                            break
                        correction=f'{exc}. Provide a brief assessment of the pending action. No action was executed.'
                        continue
                    correction=None
                except ValidationError as exc:
                    issues = validation_issues(exc)
                    types = sorted({error['type'] for error in exc.errors(include_input=False)})
                    self.queue.model_failed(job, epoch, decision_seq, 'ValidationError', types, issues=issues)
                    details = '; '.join(f"{issue['path']}: {issue['message']}" for issue in issues)
                    if 'missing' in types and not correction:
                        correction = f'Invalid decision: {details}. Return a corrected decision. No action was executed.'
                        continue
                    result = CurResult(status='failed', reason=f'Invalid CUR decision: {details}')
                    break
                except Exception as exc:
                    self.queue.model_failed(job, epoch, decision_seq, type(exc).__name__, [])
                    raise
                self.queue.record_model(job,epoch,decision_seq,reply,assessment=assessment)
                if not self.valid(job):
                    break
                decision=reply.decision
                if decision.kind!='act':
                    result=CurResult(status='candidate_done' if decision.kind=='done' and evidence else 'blocked',
                        reason=decision.reason if decision.kind!='done' or evidence else 'Completion lacks observation evidence',facts=decision.facts)
                    break
                action=decision.action
                if (action.type not in available_actions
                    or (action.mode and action.mode not in self.driver.capabilities.modes)
                    or (action.type=='upload' and action.path not in job.request.upload_paths)
                    or (action.type=='download' and action.path not in job.request.download_paths)
                    or (action.type=='capture' and action.path not in job.request.capture_paths)
                    or (action.observation_id and (not latest or action.observation_id!=latest.observation_id or action.surface_id!=latest.surface_id))):
                    result=CurResult(status='blocked',reason='Action outside delegation capability or stale observation')
                    break
                if isinstance(action.target, PointTarget) and (
                    not self.driver.capabilities.coordinate_click or not images
                    or not latest or not latest.media_refs
                ):
                    result = CurResult(status='blocked', reason=(
                        'Point clicks require driver coordinate support and a current viewport screenshot. '
                        'Observe in hybrid mode before using a point target.'
                    ))
                    break
                target_ref = getattr(action.target, 'element_ref', None)
                summary = {
                    key: value for key, value in
                    (('element_ref', target_ref), ('mode', action.mode), ('amount', action.amount))
                    if value is not None
                }
                if action.type=='wait':
                    summary['duration_ms']=action.duration_ms or 250
                    summary['waiting_for']=history.pending_id
                seq=self.queue.reserve(job,epoch,action=action.type,summary=summary)
                if action.type=='wait':
                    # All drivers sample after the same bounded delay.
                    deadline=time.monotonic()+summary['duration_ms']/1000
                    while self.valid(job) and (remaining:=deadline-time.monotonic())>0:
                        await asyncio.sleep(min(.2,remaining))
                if not self.valid(job):
                    self.queue.record(job,epoch,seq,Receipt(action_id=f'{job.delegation_id}:{seq}',execution='not_executed'))
                    break
                pending=True
                try:
                    outcome=await self.driver.execute(job,epoch,seq,action)
                except Exception as exc:
                    if isinstance(exc, CurDriverError):
                        reason, unknown = str(exc), exc.outcome_unknown
                    else:
                        reason = f'Unexpected driver error while executing {action.type}.'
                        unknown = action.type not in READ_ONLY_ACTIONS
                    outcome = Outcome(Receipt(
                        action_id=f'{job.delegation_id}:{seq}', detail=reason,
                        execution='unknown' if unknown else 'not_executed',
                        effect='unknown' if unknown else 'pending',
                    ))
                receipt=outcome.receipt
                self.queue.record(job,epoch,seq,receipt)
                pending=False
                artifacts.extend(receipt.artifact_ids)
                if receipt.execution=='unknown':
                    result=CurResult(status='needs_reconciliation',reason=receipt.detail or 'Driver input outcome unknown')
                    break
                if receipt.execution=='not_executed':
                    result=CurResult(status='blocked',reason=receipt.detail or 'Driver rejected action')
                    break
                history.append(decision,receipt)
                latest=receipt.observation
                images=outcome.images
                if latest: evidence.append(latest.observation_id)
            if result is None:
                result=CurResult(status='cancelled',reason='Delegation expired, revoked or cancelled')
        except asyncio.CancelledError:
            # Keep durable executing state for startup reconciliation.
            raise
        except (CurBudgetExceeded,ContextTooLarge) as exc:
            result=CurResult(status='failed',reason=str(exc))
        except Exception as exc:
            result=CurResult(status='needs_reconciliation' if pending else 'failed',
                             reason=str(exc) if isinstance(exc, CurDriverError) else 'Unexpected CUR error interrupted the delegation.')
        finally:
            try:
                release = getattr(self.driver, 'release', None)
                if release is None:
                    await self.driver.close(job)
                else:
                    await release(job, retain=result is not None and result.status not in (
                        'cancelled', 'needs_reconciliation',
                    ) and not pending)
            except Exception as exc:
                reason = str(exc) if isinstance(exc, CurDriverError) else 'Unexpected driver error during cleanup.'
                prior = f'{result.reason} ' if result else ''
                result=CurResult(status='needs_reconciliation',reason=f'{prior}Could not release driver scope: {reason}')
            finally:
                if result is not None:
                    result=result.model_copy(update={'evidence_refs':list(dict.fromkeys(evidence)),'artifact_ids':list(dict.fromkeys(artifacts))})
                    self.queue.finish(job.delegation_id,epoch,result)

    async def loop(self):
        self.queue.recover()
        while True:
            claim=self.queue.claim()
            if claim:
                await self.execute(*claim)
            else:
                await asyncio.sleep(.2)
