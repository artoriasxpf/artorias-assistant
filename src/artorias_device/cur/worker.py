"""One CUR job owns the decision loop, including repair and observation refresh."""
import asyncio
import json
import time
from dataclasses import dataclass
from pydantic import ValidationError
from artorias_shared.cur.contracts import CurResult, PointTarget, Receipt, VISUAL_INPUTS
from artorias_shared.cur.model import DecisionContext, InvalidModelOutput
from artorias_shared.cur.history import History, ContextTooLarge
from .queue import CurBudgetExceeded
from .recovery import REFRESH, diagnostic, transient, backoff


class CurDriverError(RuntimeError):
    """A driver failure with a safe reason and an explicit execution outcome."""

    def __init__(self, reason: str, *, outcome_unknown: bool = False):
        super().__init__(reason)
        self.outcome_unknown = outcome_unknown


READ_ONLY_ACTIONS = frozenset({'observe', 'list_surfaces', 'wait', 'screenshot', 'zoom'})


@dataclass
class Outcome:
    receipt: Receipt
    images: tuple[bytes,...] = ()


class CurWorker:
    def __init__(self,queue,model,driver,live):
        self.queue,self.model,self.driver,self.live=queue,model,driver,live

    def valid(self,job):
        return (job.expires_at is None or time.time()*1000<job.expires_at) and self.live(job)

    async def run_action(self,job,epoch,seq,action):
        try:
            outcome = await self.driver.execute(job,epoch,seq,action)
            if not isinstance(outcome,Outcome) or not isinstance(outcome.receipt,Receipt):
                raise ValueError('Malformed driver receipt')
            return outcome
        except Exception as exc:
            if isinstance(exc, CurDriverError):
                reason, unknown = str(exc), exc.outcome_unknown
            else:
                reason = f'Unexpected driver error while executing {action.type}.'
                unknown = action.type not in READ_ONLY_ACTIONS
                if not unknown and (transient(exc) or isinstance(exc,ValueError)):
                    reason = 'browser_observation_failed'
            return Outcome(Receipt(
                action_id=f'{job.delegation_id}:{seq}',detail=reason,
                execution='unknown' if unknown else 'not_executed',
                effect='unknown' if unknown else 'pending'))

    async def execute(self,job,epoch):
        key=job.delegation_id
        valid=lambda: self.valid(job)
        visual = self.driver.capabilities.visual_only
        available=job.request.available_actions(self.driver.capabilities.actions)
        saved=self.queue.checkpoint(key)
        progress=saved.get('progress',[])
        evidence=saved.get('evidence',[])
        artifacts=saved.get('artifacts',[])
        history=History()
        latest=None
        images=()
        correction=None
        recovery=saved.get('recovery')
        require_check=bool(saved.get('require_check'))
        restored_pending=saved.get('pending_action_id')
        verify_input=any(item['action_id']==restored_pending and item['type'] in
                         ('click','type_text','select','upload','download','capture','scroll',*VISUAL_INPUTS) for item in progress)
        failures=0
        unchanged=0
        startup_retry=False
        pending=False
        paused=False
        result=None

        def checkpoint():
            return dict(progress=progress[-32:],evidence=evidence[-100:],artifacts=artifacts,
                        pending_action_id=history.pending_id or (restored_pending if verify_input else None),
                        recovery=recovery,require_check=require_check)

        async def handoff_to_user(reason):
            handoff=getattr(self.driver,'handoff',None)
            interactive=bool(handoff and await handoff(job))
            notice='请在专用浏览器中完成人工操作。' if interactive else '当前无法直接接管窗口，请先解决阻塞。'
            pause('handoff',notice+reason+' 完成后允许继续，或拒绝以停止。')

        def pause(reason,notice):
            nonlocal paused
            self.queue.pause(job,epoch,reason,notice,checkpoint())
            paused=True

        try:
            resume=getattr(self.driver,'resume',None)
            if resume and valid():
                try:
                    latest=await resume(job,epoch)
                except CurDriverError as exc:
                    if exc.outcome_unknown or str(exc).split(';')[0] not in REFRESH:
                        raise
                    self.queue.recovering(job,epoch,'resume_observation')
                if latest:
                    evidence.append(latest.observation_id)
            if saved:
                if latest and not require_check:
                    recovery=None
                correction=('Resuming this same job. Inspect fresh state and verify prior effects before proceeding. '
                            'Old element references are invalid. Do not repeat a prior write.')
                if not latest and job.request.surface.kind=='browser':
                    correction+=' No live tab was restored. Reopen the approved starting page if needed.'
                if require_check:
                    correction+=' A prior effect is uncertain. Only inspect or wait, then report verified facts or a blocker. Never repeat that input.'
                if saved.get('pending_action_id'):
                    correction+=' Verify the last pending action from restored_progress.'
            while valid():
                number=self.queue.reserve(job,epoch,media=sum(map(len,images)))
                if latest:
                    verify_input=False
                if require_check or verify_input:
                    recovery=dict(recovery or {},read_only=True)
                context=DecisionContext(job.request,self.driver.capabilities,latest,tuple(history.turns),
                                        history.pending_id,correction,recovery,tuple(progress) if saved else (),
                                        tuple(job.dependencies), delegation_id=key, decision_number=number)
                try:
                    reply=await self.model.decide(context,images)
                except (ValidationError,InvalidModelOutput,json.JSONDecodeError) as exc:
                    recovery=diagnostic(exc, visual=visual) if isinstance(exc,ValidationError) else dict(
                        error_type='INVALID_DECISION',execution_status='not_executed',
                        errors=[dict(path='decision',type='invalid_json',message='Return one JSON decision')])
                    issues=recovery['errors']
                    self.queue.model_failed(job,epoch,number,type(exc).__name__,
                                            sorted({i['type'] for i in issues}),issues=issues)
                    correction='; '.join(f"{i['path']}: {i['message']}" for i in issues)
                    correction+='. Correct the decision. No action was executed.'
                    failures+=1
                    if failures>=3:
                        correction+=' Choose a simpler valid action or a different strategy.'
                    continue
                except Exception as exc:
                    self.queue.model_failed(job,epoch,number,type(exc).__name__,[])
                    if not transient(exc):
                        raise
                    failures+=1
                    self.queue.recovering(job,epoch,'provider_backoff')
                    await backoff(failures,valid)
                    continue
                if not valid():
                    break
                decision=reply.decision
                action=decision.action
                if decision.kind == 'blocked' and visual and not startup_retry and not progress and not recovery:
                    startup_action = context.startup_action(images)
                    if startup_action:
                        startup_retry = True
                        correction = ('The browser supports visual input. Obtain the first frame before deciding '
                                      f'whether the task is blocked. Use startup_action ({startup_action["type"]}).')
                        self.queue.model_failed(job, epoch, number, 'PrematureStartupBlock', [],
                                                issues=[dict(path='kind', message=correction)])
                        continue
                if decision.kind=='done' and visual and (not images or not latest or not latest.media_refs):
                    correction='Get a fresh screenshot before reporting completion. If unavailable, report blocked.'
                    self.queue.model_failed(job,epoch,number,'MissingFreshEvidence',[],issues=[dict(path='kind',message=correction)])
                    continue
                if decision.kind=='done' and saved and not latest:
                    correction='Get a fresh observation after resuming before claiming success. If impossible, report blocked.'
                    self.queue.model_failed(job,epoch,number,'MissingFreshEvidence',[],issues=[dict(path='kind',message=correction)])
                    continue
                if action:
                    path=getattr(action,'path',None)
                    if action.type not in available or (path is not None and path not in getattr(job.request,action.type+'_paths')):
                        result=CurResult(status='blocked',reason='Action outside authorized scope')
                        break
                    obs_id=getattr(action,'observation_id',None)
                    target=getattr(action,'target',None)
                    issue=None
                    if obs_id and (not latest or obs_id!=latest.observation_id or action.surface_id!=latest.surface_id):
                        if not available or not set(available)&READ_ONLY_ACTIONS:
                            result=CurResult(status='blocked',reason='Stale observation without observation capability')
                            break
                        issue='Use the latest surface and observation IDs or observe again.'
                    elif visual and latest and (latest.pressed_buttons or latest.pressed_keys) and (
                            action.type in ('open','close','list_surfaces') or action.surface_id != latest.surface_id):
                        issue='Release buttons and modifiers on the current tab first.'
                    elif visual and obs_id and (not images or not latest.media_refs):
                        issue='Refresh with screenshot before input.'
                    elif visual and action.type=='click' and not isinstance(target, PointTarget):
                        issue='Use a point on the full frame.'
                    elif isinstance(target,PointTarget) and (not self.driver.capabilities.coordinate_click or
                            not images or not latest or not latest.media_refs):
                        issue='Choose a current element or observe in an available visual mode before a point click.'
                    elif getattr(action,'mode',None) and action.mode not in self.driver.capabilities.modes:
                        issue='Choose an available observation mode.'
                    elif recovery and recovery.get('read_only') and action.type not in READ_ONLY_ACTIONS:
                        issue='Inspect current state before any other action.'
                    if issue:
                        self.queue.model_failed(job,epoch,number,'ActionPrecondition',[],issues=[dict(path='action',message=issue)])
                        correction=issue+' No action was executed.'
                        continue
                try:
                    assessment=history.assess(decision)
                except ValueError as exc:
                    self.queue.model_failed(job,epoch,number,'InvalidAssessment',[],
                                            issues=[dict(path='assessment',message=str(exc))])
                    correction=f'{exc}. Assess the pending action. No action was executed.'
                    continue
                self.queue.record_model(job,epoch,number,reply,assessment=assessment)
                if assessment:
                    for item in reversed(progress):
                        if item['action_id']==assessment.action_id:
                            item['assessment']=assessment.status
                            item['conclusion']=assessment.conclusion
                            break
                correction=recovery=None
                if decision.kind=='handoff' and job.dispatch!='execution_unit':
                    result=CurResult(status='blocked',reason=decision.reason)
                    break
                if decision.kind=='handoff':
                    await handoff_to_user(decision.reason)
                    break
                if decision.kind!='act':
                    result=CurResult(status='candidate_done' if decision.kind=='done' and evidence else 'blocked',
                        reason=decision.reason if decision.kind!='done' or evidence else 'Completion lacks observation evidence',
                        facts=decision.facts)
                    break
                summary={k:v for k,v in (('element_ref',getattr(target,'element_ref',None)),
                        ('mode',getattr(action,'mode',None)),('amount',getattr(action,'amount',None))) if v is not None}
                if action.type=='wait':
                    summary.update(duration_ms=action.duration_ms or 250, waiting_for=history.pending_id)
                seq=self.queue.reserve(job,epoch,action=action.type,summary=summary)
                if action.type=='wait':
                    deadline=time.monotonic()+summary['duration_ms']/1000
                    while valid() and (remaining:=deadline-time.monotonic())>0:
                        await asyncio.sleep(min(.2,remaining))
                if not valid():
                    self.queue.record(job,epoch,seq,Receipt(action_id=f'{key}:{seq}',execution='not_executed'))
                    break
                pending=True
                outcome=await self.run_action(job,epoch,seq,action)
                receipt=outcome.receipt
                artifacts.extend(receipt.artifact_ids)
                if receipt.execution=='returned':
                    current=receipt.observation
                    if current and latest and (current.url,current.text,current.elements,current.media_refs)==(
                            latest.url,latest.text,latest.elements,latest.media_refs):
                        unchanged+=1
                    else:
                        unchanged=0
                    if unchanged>=3:
                        correction='No visible progress. Check whether the goal is already met, change observation mode or strategy. Do not repeat a write.'
                    history.append(decision,receipt)
                    latest=receipt.observation
                    images=outcome.images
                    if len(images)>4 or sum(map(len,images))>8_000_000:
                        images=()
                        correction='Image too large. Refresh the observation or request handoff.'
                    if latest:
                        evidence.append(latest.observation_id)
                    progress.append(dict(action_id=receipt.action_id,type=action.type,effect=receipt.effect,
                                         intent=decision.reason[:160],
                                         artifact_ids=receipt.artifact_ids))
                    failures=0
                self.queue.record(job,epoch,seq,receipt,checkpoint=checkpoint())
                pending=False
                if receipt.execution=='unknown':
                    pending=True
                    # Never replay an uncertain input. Collect fresh evidence when possible.
                    if 'observe' in available and valid() and getattr(action,'surface_id',None):
                        from artorias_shared.cur.contracts import Observe
                        inspect=Observe(type='observe',surface_id=action.surface_id)
                        n=self.queue.reserve(job,epoch,action='observe')
                        check=await self.run_action(job,epoch,n,inspect)
                        self.queue.record(job,epoch,n,check.receipt)
                        if check.receipt.observation:
                            evidence.append(check.receipt.observation.observation_id)
                    if job.dispatch=='execution_unit' and valid():
                        require_check=True
                        progress.append(dict(action_id=receipt.action_id,type=action.type,effect='unknown'))
                        pause('reconcile','上一操作的效果无法确认。请核对实际页面，允许后 CUR 只读检查，拒绝则停止。')
                    else:
                        result=CurResult(status='needs_reconciliation',reason=receipt.detail or 'Driver input outcome unknown')
                    break
                if receipt.execution=='not_executed':
                    code=receipt.detail.split(';')[0]
                    if code=='sensitive_element' and job.dispatch=='execution_unit' and valid():
                        await handoff_to_user('敏感字段需要本人填写。')
                        break
                    if code not in REFRESH or not valid():
                        result=CurResult(status='blocked' if valid() else 'cancelled',
                                         reason=receipt.detail or 'Action rejected')
                        break
                    latest=None
                    images=()
                    failures+=1
                    recovery=dict(error_type=code,execution_status='not_executed',
                                  surface_id=getattr(action,'surface_id',None))
                    correction=('No input was dispatched. Obtain a fresh observation, inspect overlays or wait. '
                                'If the session is gone, open the approved URL. Change strategy if stuck.')
                    self.queue.recovering(job,epoch,code)
                    if failures>1:
                        await backoff(failures,valid)
            if result is None and not paused:
                result=CurResult(status='cancelled',reason='Delegation expired, revoked or cancelled')
        except asyncio.CancelledError:
            raise
        except CurBudgetExceeded as exc:
            if str(exc)=='CUR step budget reached' and job.dispatch=='execution_unit':
                pause('budget',f'已用完本轮 {job.limits.decisions} 次 CUR 决策。允许继续同一任务并追加相同步数？')
            else:
                result=CurResult(status='needs_reconciliation' if pending else 'failed',reason=str(exc))
        except ContextTooLarge as exc:
            result=CurResult(status='failed',reason=str(exc))
        except Exception as exc:
            result=CurResult(status='needs_reconciliation' if pending else 'failed',
                             reason=str(exc) if isinstance(exc,CurDriverError) else 'Unexpected CUR error interrupted the delegation.')
        finally:
            try:
                release=getattr(self.driver,'release',None)
                if release is None:
                    await self.driver.close(job)
                else:
                    await release(job,retain=paused or (result is not None and result.status not in
                                  ('cancelled','needs_reconciliation') and not pending))
            except Exception as exc:
                reason=str(exc) if isinstance(exc,CurDriverError) else 'Unexpected driver error during cleanup.'
                result=CurResult(status='needs_reconciliation',reason=f'Could not release driver scope: {reason}')
            if result is not None:
                result=result.model_copy(update={'evidence_refs':list(dict.fromkeys(evidence)),
                                                 'artifact_ids':list(dict.fromkeys(artifacts))})
                self.queue.finish(key,epoch,result)

    async def loop(self):
        self.queue.recover()
        while True:
            claim=self.queue.claim()
            if claim:
                await self.execute(*claim)
            else:
                await asyncio.sleep(.2)
