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

            db.execute("""CREATE TABLE IF NOT EXISTS cur_transcript_offsets(
                delegation_id TEXT PRIMARY KEY, seq INTEGER NOT NULL)""")

    @staticmethod
    def _event_payload(job):
        return {'delegation_id': job.delegation_id, 'unit_id': job.unit_id,
                'task_id': job.task_id, 'call_id': job.call_id}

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
                raise ConditionPending('cur',id)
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
            event(db,run,'cur.accepted',self._event_payload(job))
            event(db,run,'cur.waiting',self._event_payload(job))
        raise ConditionPending('cur',id)

    def tools(self,run,ws):
        @tool(args_schema=DelegateRequest)
        def delegate_computer_use(**kwargs):
            """Delegate a complete browser goal to local CUR when it needs to observe and act independently.
            Call alone. Prefer one delegation for the complete browser workflow, including verification
            and requested captures. Describe the goal and constraints. CUR selects actions supported
            by its driver. In the same work unit, a later approved delegation can resume
            the existing same-origin browser context. Use a fresh observation of the retained tab.
            Verify the returned candidate completion against its evidence.
            Example with screenshot delivery:
            {"surface":{"kind":"browser","url":"https://example.com/"},"goal":"Inspect and save the page",
            "success_criteria":["Page inspected","Screenshot published"],
            "capture_paths":["frame.png"]}.
            Common mistakes: a fresh browser needs open, even if surface.url is set. To inspect pixels
            without publishing a file, request visual observation in the goal and omit capture_paths.
            """
            return self.delegate(run,ws,DelegateRequest.model_validate(kwargs),tool_call.get())
        def explain_validation(error):
            return 'Invalid CUR delegation: ' + '; '.join(
                f"{'.'.join(map(str, issue['loc'])) or 'request'}: {issue['msg']}"
                for issue in error.errors(include_input=False, include_context=False)[:8]
            )

        delegate_computer_use.handle_validation_error = explain_validation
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
            offsets = self.store.query('SELECT seq FROM cur_transcript_offsets WHERE delegation_id=?',
                                       (job.delegation_id,))
            after = offsets[0]['seq'] if offsets else 0
            terminal, progress = self.queue.snapshot(job.delegation_id, after)
            if not progress and not terminal:
                continue
            run = {'session': job.session_id, 'id': job.run_id}
            fields = self._event_payload(job)
            with self.store.tx() as db:
                offset = db.execute('SELECT seq FROM cur_transcript_offsets WHERE delegation_id=?',
                                    (job.delegation_id,)).fetchone()
                last = offset['seq'] if offset else 0
                for item in progress:
                    if item['seq'] > last:
                        event(db, run, item['kind'], {**fields, **json.loads(item['payload'])})
                        last = item['seq']
                if progress:
                    db.execute("""INSERT INTO cur_transcript_offsets(delegation_id,seq) VALUES(?,?)
                        ON CONFLICT(delegation_id) DO UPDATE SET seq=excluded.seq""", (job.delegation_id, last))
                if terminal:
                    result = CurResult.model_validate_json(terminal)
                    changed = db.execute('UPDATE cur_delegations SET result=? WHERE id=? AND result IS NULL',
                                         (terminal, job.delegation_id))
                    if changed.rowcount:
                        event(db, run, 'cur.reconcile' if result.status == 'needs_reconciliation' else 'cur.result',
                              dict(fields, status=result.status, actions=result.actions, decisions=result.decisions,
                                   artifact_ids=result.artifact_ids))
                        db.execute("UPDATE wait_conditions SET due_ms=0 WHERE kind='cur' AND correlation_id=?",
                                   (job.delegation_id,))

    async def loop(self):
        while True:
            self.tick()
            await asyncio.sleep(.2)
