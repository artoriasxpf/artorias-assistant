"""A dedicated CUR loop, separate from the general task scheduler."""
import asyncio
import time
from dataclasses import dataclass
from artorias_shared.cur.contracts import CurResult,Receipt
from artorias_shared.cur.model import DecisionContext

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
        receipts=[]
        images=()
        evidence=[]
        artifacts=[]
        result=None
        pending=False
        try:
            while self.valid(job):
                decision_seq=self.queue.reserve(job,epoch,media=sum(map(len,images)))
                reply=await self.model.decide(DecisionContext(job.request,self.driver.capabilities,latest,tuple(receipts[-4:])),images)
                self.queue.record_model(job,epoch,decision_seq,reply)
                if not self.valid(job):
                    break
                decision=reply.decision
                if decision.kind!='act':
                    result=CurResult(status='candidate_done' if decision.kind=='done' and evidence else 'blocked',
                        reason=decision.reason if decision.kind!='done' or evidence else 'Completion lacks observation evidence',facts=decision.facts)
                    break
                action=decision.action
                if (action.type not in job.request.allowed_actions or action.type not in self.driver.capabilities.actions
                    or (action.mode and action.mode not in self.driver.capabilities.modes)
                    or (action.type=='upload' and action.path not in job.request.upload_paths)
                    or (action.type=='download' and action.path not in job.request.download_paths)
                    or (action.type=='capture' and action.path not in job.request.capture_paths)
                    or (action.observation_id and (not latest or action.observation_id!=latest.observation_id or action.surface_id!=latest.surface_id))):
                    result=CurResult(status='blocked',reason='Action outside delegation capability or stale observation')
                    break
                seq=self.queue.reserve(job,epoch,action=action.type)
                if not self.valid(job):
                    self.queue.record(job,epoch,seq,Receipt(action_id=f'{job.delegation_id}:{seq}',execution='not_executed'))
                    break
                pending=True
                outcome=await self.driver.execute(job,epoch,seq,action)
                receipt=outcome.receipt
                self.queue.record(job,epoch,seq,receipt)
                pending=False
                artifacts.extend(receipt.artifact_ids)
                if receipt.execution=='unknown':
                    result=CurResult(status='needs_reconciliation',reason='Driver input outcome unknown')
                    break
                if receipt.execution=='not_executed':
                    result=CurResult(status='blocked',reason=receipt.detail or 'Driver rejected action')
                    break
                receipts.append(receipt)
                latest=receipt.observation
                images=outcome.images
                if latest: evidence.append(latest.observation_id)
            if result is None:
                result=CurResult(status='cancelled',reason='Delegation expired, revoked or cancelled')
        except asyncio.CancelledError:
            # Keep durable executing state for startup reconciliation.
            raise
        except Exception as exc:
            result=CurResult(status='needs_reconciliation' if pending else 'failed',reason=f'CUR stopped: {type(exc).__name__}')
        finally:
            try:
                await self.driver.close(job)
            except Exception:
                result=CurResult(status='needs_reconciliation',reason='Could not release browser scope; inspect device before retry')
                raise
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
