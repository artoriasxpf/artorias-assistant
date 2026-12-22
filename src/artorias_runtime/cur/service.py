"""Bridge the device outbox to main-agent progress and completion events."""
import asyncio
import json
import os
from contextlib import contextmanager
from langchain_core.tools import tool
from artorias_runtime.permissions import fingerprint,tool_call
from artorias_runtime.scheduler.waits import ConditionPending
from artorias_runtime.work.repository import owned,event
from artorias_shared.cur.contracts import DelegateRequest,Delegation,CurResult,Limits

class ApprovalNeeded(Exception):
    def __init__(self, item):
        self.item = item


class CurService:
    def __init__(self,store,queue,device_id,authorize,live_authorization):
        self.store,self.queue,self.device_id=store,queue,device_id
        self.authorize,self.live_authorization=authorize,live_authorization
        self.store.cur_queue = queue
        # Copy before dropping. Re-running after an interrupted copy is safe.
        with store.tx() as db:
            for table, columns in (
                ('cur_delegations','id,unit_id,call_id,digest,payload,result'),
                ('cur_transcript_offsets','delegation_id,seq'),
            ):
                if not db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    continue
                rows = db.execute(f"SELECT {columns} FROM main.{table}").fetchall()
                with queue.tx() as device:
                    placeholders = ','.join('?' for _ in columns.split(','))
                    device.executemany(f"INSERT OR IGNORE INTO {table}({columns}) VALUES({placeholders})", rows)
                    for row in rows:
                        saved = device.execute(f"SELECT {columns} FROM {table} WHERE {columns.split(',')[0]}=?", (row[0],)).fetchone()
                        if not saved or tuple(saved) != tuple(row):
                            raise ValueError("Conflicting CUR migration. Original data preserved.")
                db.execute(f"DROP TABLE main.{table}")

    @contextmanager
    def _bridge(self):
        with self.store.tx() as db:
            db.execute("ATTACH DATABASE ? AS device", (str(self.queue.path),))
            yield db

    @staticmethod
    def _event_payload(job):
        return {'delegation_id': job.delegation_id, 'unit_id': job.unit_id,
                'task_id': job.task_id, 'call_id': job.call_id}

    def legacy_call(self, run):
        return bool(self.store.query("""SELECT 1 FROM action_journal
            WHERE unit_id=? AND operation='delegate_computer_use' AND status IN ('waiting','started')""",
            (run['unit_id'],)))

    def execute_unit(self, run, ws, spec):
        """Run only the deterministic dispatch/resume protocol; never start a Main model."""
        call = 'unit-' + run['unit_id']
        key = fingerprint([run['session'], run['unit_id'], call])
        def ask(item, request_id=key):
            choice = run.get('decision')
            if isinstance(choice, dict):
                choice = choice.get(request_id)
            if choice in ('approve','reject'):
                return choice
            raise ApprovalNeeded(dict(item,request_id=request_id,key=item['kind']))

        request = DelegateRequest(**spec['computer_use'],goal=spec['goal'],success_criteria=[spec['output']])
        token = tool_call.set(call)
        try:
            paused = self.queue.paused(key)
            if paused:
                choice = ask(dict(kind='browser_handoff',tool='computer_use',allow_remember=False,
                                  notice=paused['notice']), paused['request_id'])
                self.queue.respond(key, paused['request_id'], choice == 'approve')
            result = self.delegate(run,ws,request,call,ask=ask)
        except ApprovalNeeded as pending:
            return {'action':'approval','payload':{'task_id':run['task_id'],'requests':[pending.item]}}
        except ConditionPending as wait:
            return {'action':'condition_wait','payload':wait.wait}
        finally:
            tool_call.reset(token)
        completed = result['status']=='candidate_done'
        return {'action':'complete','payload':{
            'outcome':'completed' if completed else 'blocked',
            'result':json.dumps(result,ensure_ascii=False),
            'evidence':[{'kind':'artifact','ref':ref} for ref in result['artifact_ids']],
            'blockers':[] if completed else [result['reason']]}}

    def delegate(self,run,ws,request,call,*,ask=None):
        if not call:
            raise ValueError('Missing CUR call ID')
        id=fingerprint([run['session'],run['unit_id'],call])
        digest=fingerprint([request.model_dump(),ws.workspace['id'],ws.owner])
        with self._bridge() as db:
            if not owned(db,run):
                raise ValueError('Inactive work unit')
            row=db.execute('SELECT * FROM device.cur_delegations WHERE id=?',(id,)).fetchone()
            if row:
                if row['digest']!=digest:
                    raise ValueError('Delegation arguments changed')
                if row['result']:
                    return CurResult.model_validate_json(row['result']).model_dump()
                raise ConditionPending('cur',id)
            previous=db.execute('SELECT result FROM device.cur_delegations WHERE unit_id=?',(run['unit_id'],)).fetchall()
            if previous:
                return CurResult(status='blocked',reason='Earlier delegation is outstanding or needs manual reconciliation; do not repeat effects').model_dump()
        if ask is None:
            return CurResult(status='blocked',reason='Legacy delegation can only resume an existing job. Replan as a computer_use unit.').model_dump()
        dependencies = self.store.query("""SELECT p.name,p.result FROM unit_dependencies d
            JOIN execution_units p ON p.id=d.prerequisite_id WHERE d.unit_id=? AND p.status='done'
            ORDER BY p.name""", (run['unit_id'],))
        inputs = [dict(name=r['name'],result=r['result'][:4000]) for r in dependencies]
        authorization = self.authorize(dict(run,cur_inputs=inputs),ws,request,ask=ask)
        if authorization is None or authorization is False:
            return CurResult(status='blocked',reason='Delegation authorization denied').model_dump()
        job=Delegation(dispatch='execution_unit',delegation_id=id,owner=ws.owner or "local",session_id=run['session'],run_id=run['id'],
            task_id=run['task_id'],unit_id=run['unit_id'],step_key=run['task_step_id'],call_id=call,
            device_id=self.device_id,workspace_id=ws.workspace['id'],expires_at=None,request=request,
            limits=Limits(decisions=int(os.getenv('ARTORIAS_CUR_STEPS','256'))),
            dependencies=inputs,
            upload_hashes=authorization.get("upload_hashes",{}) if isinstance(authorization,dict) else {},
            authorization_ref=authorization.get("authorization_ref","") if isinstance(authorization,dict) else "")
        with self._bridge() as db:
            if not owned(db,run):
                raise ValueError('Inactive work unit')
            db.execute('INSERT INTO device.cur_delegations(id,unit_id,call_id,digest,payload) VALUES(?,?,?,?,?)',
                       (id,job.unit_id,call,digest,job.model_dump_json()))
            event(db,run,'cur.accepted',self._event_payload(job))
            event(db,run,'cur.waiting',self._event_payload(job))
        raise ConditionPending('cur',id)

    def tools(self,run,ws):
        @tool(args_schema=DelegateRequest)
        def delegate_computer_use(**kwargs):
            """Resume an existing legacy delegation only. Never issue new calls."""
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
          JOIN execution_limits l ON l.step_id=s.id
          WHERE u.id=? AND r.id=? AND r.session=? """,
          (job.unit_id,job.run_id,job.session_id))
        return bool(rows and self.queue.query('SELECT 1 FROM cur_delegations WHERE id=? AND unit_id=? AND result IS NULL',
                    (job.delegation_id,job.unit_id)) and rows[0]['status'] in ('running','ready','timer_waiting','waiting')
                    and not rows[0]['paused'] and rows[0]['run_status'] not in ('cancelled','failed','interrupted','completed')
                    and self.live_authorization(job))

    def tick(self):
        for row in self.queue.query('SELECT * FROM cur_delegations WHERE result IS NULL'):
            job=Delegation.model_validate_json(row['payload'])
            self.queue.submit(job)
            offsets = self.queue.query('SELECT seq FROM cur_transcript_offsets WHERE delegation_id=?',
                                       (job.delegation_id,))
            after = offsets[0]['seq'] if offsets else 0
            terminal, progress = self.queue.snapshot(job.delegation_id, after)
            pause=self.queue.paused(job.delegation_id)
            if pause and not self.live(job):
                self.queue.respond(job.delegation_id,pause['request_id'],False)
                continue
            if pause:
                with self._bridge() as db:
                    db.execute("UPDATE wait_conditions SET due_ms=0 WHERE kind='cur' AND correlation_id=? AND due_ms<>0",
                               (job.delegation_id,))
            if not progress and not terminal:
                continue
            run = {'session': job.session_id, 'id': job.run_id}
            fields = self._event_payload(job)
            with self._bridge() as db:
                offset = db.execute('SELECT seq FROM device.cur_transcript_offsets WHERE delegation_id=?',
                                    (job.delegation_id,)).fetchone()
                last = offset['seq'] if offset else 0
                for item in progress:
                    if item['seq'] > last:
                        event(db, run, item['kind'], {**fields, **json.loads(item['payload'])})
                        last = item['seq']
                if progress:
                    db.execute("""INSERT INTO device.cur_transcript_offsets(delegation_id,seq) VALUES(?,?)
                        ON CONFLICT(delegation_id) DO UPDATE SET seq=excluded.seq""", (job.delegation_id, last))
                if terminal:
                    result = CurResult.model_validate_json(terminal)
                    changed = db.execute('UPDATE device.cur_delegations SET result=? WHERE id=? AND result IS NULL',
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
