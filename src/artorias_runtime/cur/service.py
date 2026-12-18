"""Main Agent durable outbox and local CUR port; no device loop in a tool call."""
import asyncio
import json
import time
from langchain_core.tools import tool
from artorias_runtime.permissions import fingerprint,tool_call
from artorias_runtime.scheduler.waits import ConditionPending
from artorias_runtime.work.repository import owned,event
from artorias_shared.cur.contracts import DelegateRequest,Delegation,CurResult

class CurService:
    def __init__(self,store,queue,device_id,authorize,live_authorization):
        self.store,self.queue,self.device_id=store,queue,device_id
        self.authorize,self.live_authorization=authorize,live_authorization
        with store.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS cur_delegations(
                id TEXT PRIMARY KEY, unit_id TEXT NOT NULL, call_id TEXT NOT NULL,
                digest TEXT NOT NULL, payload TEXT NOT NULL, result TEXT,
                UNIQUE(unit_id,call_id))""")

    def delegate(self,run,ws,request,call):
        if not call:
            raise ValueError('Missing CUR call ID')
        id=fingerprint([run['session'],run['unit_id'],call])
        digest=fingerprint([request.model_dump(),ws.workspace['id'],ws.owner])
        with self.store.tx() as db:
            if not owned(db,run):
                raise ValueError('Inactive work unit')
            row=db.execute('SELECT * FROM cur_delegations WHERE id=?',(id,)).fetchone()
            if row:
                if row['digest']!=digest:
                    raise ValueError('Delegation arguments changed')
                if row['result']:
                    return CurResult.model_validate_json(row['result']).model_dump()
                raise ConditionPending('cur',id,delay_ms=500)
            previous=db.execute('SELECT result FROM cur_delegations WHERE unit_id=?',(run['unit_id'],)).fetchall()
            if any(item['result'] is None or json.loads(item['result'])['status']=='needs_reconciliation' for item in previous):
                return CurResult(status='blocked',reason='Earlier delegation is outstanding or needs manual reconciliation; do not repeat effects').model_dump()
        authorization = self.authorize(run,ws,request)
        if authorization is None or authorization is False:
            return CurResult(status='blocked',reason='Delegation authorization denied').model_dump()
        job=Delegation(delegation_id=id,owner=ws.owner or "local",session_id=run['session'],run_id=run['id'],
            task_id=run['task_id'],unit_id=run['unit_id'],step_key=run['task_step_id'],call_id=call,
            device_id=self.device_id,workspace_id=ws.workspace['id'],expires_at=int(time.time()*1000)+600_000,request=request,
            upload_hashes=authorization.get("upload_hashes",{}) if isinstance(authorization,dict) else {},
            authorization_ref=authorization.get("authorization_ref","") if isinstance(authorization,dict) else "")
        with self.store.tx() as db:
            if not owned(db,run):
                raise ValueError('Inactive work unit')
            db.execute('INSERT INTO cur_delegations(id,unit_id,call_id,digest,payload) VALUES(?,?,?,?,?)',
                       (id,job.unit_id,call,digest,job.model_dump_json()))
            event(db,run,'cur.accepted',{'delegation_id':id,'unit_id':job.unit_id})
            event(db,run,'cur.waiting',{'delegation_id':id,'unit_id':job.unit_id})
        raise ConditionPending('cur',id,delay_ms=500)

    def tools(self,run,ws):
        @tool(args_schema=DelegateRequest)
        def delegate_computer_use(**kwargs):
            """Delegate a bounded computer-use goal to local CUR. CUR independently observes and acts; returned completion is a candidate to verify. Call alone."""
            return self.delegate(run,ws,DelegateRequest.model_validate(kwargs),tool_call.get())
        return [delegate_computer_use]

    def live(self,job):
        if job.device_id!=self.device_id:
            return False
        rows=self.store.query("""SELECT u.status,r.status AS run_status,l.paused
          FROM execution_units u JOIN execution_steps s ON s.id=u.step_id JOIN runs r ON r.id=s.origin_run
          JOIN cur_delegations d ON d.unit_id=u.id JOIN execution_limits l ON l.step_id=s.id
          WHERE u.id=? AND r.id=? AND r.session=? AND d.id=? AND d.result IS NULL""",
          (job.unit_id,job.run_id,job.session_id,job.delegation_id))
        return bool(rows and rows[0]['status'] in ('running','ready','timer_waiting')
                    and not rows[0]['paused'] and rows[0]['run_status'] not in ('cancelled','failed','interrupted','completed')
                    and self.live_authorization(job))

    def tick(self):
        for row in self.store.query('SELECT * FROM cur_delegations WHERE result IS NULL'):
            job=Delegation.model_validate_json(row['payload'])
            self.queue.submit(job)
            device=self.queue.get(job.delegation_id)
            if device['result']:
                result=CurResult.model_validate_json(device['result'])
                with self.store.tx() as db:
                    changed=db.execute('UPDATE cur_delegations SET result=? WHERE id=? AND result IS NULL',(device['result'],job.delegation_id))
                    if changed.rowcount:
                        event(db,{'session':job.session_id,'id':job.run_id},'cur.reconcile' if result.status=='needs_reconciliation' else 'cur.result',
                              {'delegation_id':job.delegation_id,'unit_id':job.unit_id,'status':result.status})
                        db.execute("UPDATE wait_conditions SET due_ms=0 WHERE kind='cur' AND correlation_id=?",(job.delegation_id,))

    async def loop(self):
        while True:
            self.tick()
            await asyncio.sleep(.2)
