"""Cloud Runtime adapter for computer use on the selected connected device."""
import asyncio
import json
import logging
import os
import re

import httpx

from artorias_runtime.permissions import fingerprint
from artorias_runtime.scheduler.waits import ConditionPending
from artorias_runtime.work.repository import event, owned
from artorias_shared.cur.contracts import CurResult, DelegateRequest, Delegation, Limits
from artorias_shared.cur.dispatch import CurPoll, CurResponse, CurSnapshot, CurSubmission

logger = logging.getLogger(__name__)


def next_wait(key):
    return {'action': 'condition_wait', 'payload': ConditionPending('cur_remote', key, 2000).wait}


def approval(run, key, item):
    return {'action': 'approval', 'payload': {'task_id': run['task_id'], 'requests': [
        dict(item, request_id=key, key=item['kind'], tool='computer_use', allow_remember=False),
    ]}}


def completion(result):
    completed = result.status == 'candidate_done'
    return {'action': 'complete', 'payload': {
        'outcome': 'completed' if completed else 'blocked',
        'result': json.dumps(result.handoff(), ensure_ascii=False),
        'evidence': [{'kind': 'artifact', 'ref': ref} for ref in result.artifact_ids],
        'blockers': [] if completed else [result.reason],
    }}


class GatewayComputerUse:
    def __init__(self, store, resolve_runner):
        self.store, self.resolve_runner = store, resolve_runner
        with store.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS remote_cur_dispatches (
                id TEXT PRIMARY KEY, location TEXT NOT NULL, unit_id TEXT NOT NULL UNIQUE,
                run_id TEXT NOT NULL, submission TEXT NOT NULL, submitted INTEGER NOT NULL DEFAULT 0,
                seq INTEGER NOT NULL DEFAULT 0, result TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS remote_cur_observations (
                delegation_id TEXT NOT NULL, id TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
                digest TEXT NOT NULL, PRIMARY KEY(delegation_id,id)
            )""")
        store.cur_evidence = self.evidence

    def evidence(self, session, run, task, step):
        return self.store.query("""SELECT o.id,o.url,o.title,o.digest FROM remote_cur_observations o
            JOIN remote_cur_dispatches d ON d.id=o.delegation_id
            WHERE d.run_id=? AND json_extract(d.submission,'$.job.session_id')=?
            AND json_extract(d.submission,'$.job.task_id')=? AND json_extract(d.submission,'$.job.step_key')=?
            ORDER BY o.rowid DESC LIMIT 100""", (run, session, task, step))

    def choice(self, run, key):
        decisions = run.get('decision')
        if isinstance(decisions, dict):
            return decisions.get(key)
        if decisions not in ('approve', 'reject'):
            return None
        rows = self.store.query("""SELECT payload FROM events WHERE session=? AND run=?
            AND kind='approval.decided' AND json_extract(payload,'$.unit_id')=?
            ORDER BY seq DESC LIMIT 1""", (run['session'], run['id'], run['unit_id']))
        if rows and any(item.get('request_id') == key for item in json.loads(rows[0]['payload'])['requests']):
            return decisions
        return None

    def route(self, workspace):
        if workspace['kind'] != 'device_fs':
            return None
        return self.resolve_runner(workspace['kind'], workspace['location_id'])

    def surfaces(self, workspace):
        route = self.route(workspace)
        return frozenset(route.capabilities().get('cur_surfaces', ())) if route else frozenset()

    @staticmethod
    def fields(job):
        return {'delegation_id': job.delegation_id, 'unit_id': job.unit_id,
                'task_id': job.task_id, 'call_id': job.call_id}

    async def request(self, route, name, body):
        return await route.cur(name, body.model_dump(mode='json'))

    async def prepare(self, run, ws, spec, route, key, call):
        request = DelegateRequest(**spec['computer_use'], goal=spec['goal'], success_criteria=[spec['output']])
        if request.surface.kind not in route.capabilities().get('cur_surfaces', ()):
            return completion(CurResult(status='blocked', reason='Requested CUR surface is unavailable'))
        access = ws.describe()['access']
        for path in request.upload_paths:
            ws.check_access(path, 'read')
        for path in request.download_paths + request.capture_paths:
            ws.authorize_execution('write')
            ws.check_access(path, 'write')
        rows = self.store.query("""SELECT p.name,p.result FROM unit_dependencies d
            JOIN execution_units p ON p.id=d.prerequisite_id WHERE d.unit_id=? AND p.status='done'
            ORDER BY p.name LIMIT 16""", (run['unit_id'],))
        job = Delegation(
            dispatch='execution_unit', delegation_id=key, owner=ws.owner or 'local',
            session_id=run['session'], run_id=run['id'], task_id=run['task_id'], unit_id=run['unit_id'],
            step_key=run['task_step_id'], call_id=call, device_id=ws.workspace['location_id'],
            workspace_id=ws.workspace['id'], expires_at=None, request=request,
            limits=Limits(decisions=int(os.getenv('ARTORIAS_CUR_STEPS', '256'))),
            dynamic_files=request.surface.kind == 'browser',
            dependencies=[dict(name=row['name'], result=row['result'][:4000]) for row in rows],
        )
        submission = CurSubmission(job=job, access=access)
        details = await self.request(route, 'cur_prepare', submission)
        approval_id = fingerprint([key, details['approval_ref']])
        decision = self.choice(run, approval_id)
        if decision == 'reject':
            return completion(CurResult(status='blocked', reason='Delegation authorization denied'))
        if decision != 'approve':
            return approval(run, approval_id, {
                'kind': 'browser_action',
                'target': dict(details['target'], dependency_names=[d['name'] for d in job.dependencies]),
                'notice': '允许此设备执行浏览器任务？可见网页内容和任务相关依赖会发送到设备配置的模型服务。文件访问限于所列路径。',
            })
        submission = submission.model_copy(update={'approval_ref': details['approval_ref']})
        with self.store.tx() as db:
            if not owned(db, run):
                raise ValueError('Inactive work unit')
            db.execute("""INSERT INTO remote_cur_dispatches(id,location,unit_id,run_id,submission)
                          VALUES(?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                       (key, job.device_id, job.unit_id, job.run_id, submission.model_dump_json()))
        return submission

    async def execute_unit(self, run, ws, spec):
        route = self.route(ws.workspace)
        if route is None:
            return completion(CurResult(status='blocked', reason='No CUR route for this workspace'))
        call = 'unit-' + run['unit_id']
        key = fingerprint([run['session'], run['unit_id'], call])
        rows = self.store.query('SELECT * FROM remote_cur_dispatches WHERE id=?', (key,))
        row = rows[0] if rows else None
        try:
            if row:
                if row['location'] != ws.workspace['location_id']:
                    return completion(CurResult(status='needs_reconciliation', reason='CUR workspace binding changed'))
                if row['result']:
                    return completion(CurResult.model_validate_json(row['result']))
                submission = CurSubmission.model_validate_json(row['submission'])
            else:
                submission = await self.prepare(run, ws, spec, route, key, call)
                if not isinstance(submission, CurSubmission):
                    return submission

            if not row or not row['submitted']:
                job = submission.job
                await self.request(route, 'cur_submit', submission)
                with self.store.tx() as db:
                    if db.execute('UPDATE remote_cur_dispatches SET submitted=1 WHERE id=? AND submitted=0',
                                  (key,)).rowcount:
                        event(db, run, 'cur.accepted', self.fields(job))
                        event(db, run, 'cur.waiting', self.fields(job))
                return next_wait(key)

            snapshot = await self.poll(route, submission.job, row['seq'], live=True)
            if snapshot.result:
                return completion(snapshot.result)
            if snapshot.pause:
                request_id = snapshot.pause['request_id']
                decision = self.choice(run, request_id)
                if decision in ('approve', 'reject'):
                    await self.request(route, 'cur_respond', CurResponse(
                        delegation_id=key, request_id=request_id, approved=decision == 'approve',
                    ))
                    return next_wait(key)
                item = {'kind': 'browser_handoff', 'notice': snapshot.pause['notice']}
                if snapshot.pause['reason'] == 'file_transfer':
                    item.update(kind='browser_action', target=snapshot.pause['target'])
                return approval(run, request_id, item)
            return next_wait(key)
        except httpx.RequestError:
            return next_wait(key)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500:
                return next_wait(key)
            reason = 'Device rejected the CUR request. Check the device and its workspace permissions.'
            status = 'needs_reconciliation' if row and row['submitted'] else 'blocked'
            return completion(CurResult(status=status, reason=reason))

    async def poll(self, route, job, after, *, live):
        snapshot = CurSnapshot.model_validate(await self.request(route, 'cur_snapshot', CurPoll(
            delegation_id=job.delegation_id, after=after, live=live,
        )))
        run = {'id': job.run_id, 'session': job.session_id}
        fields = self.fields(job)
        with self.store.tx() as db:
            current = db.execute("UPDATE remote_cur_dispatches SET seq=seq WHERE id=? RETURNING seq,result",
                                 (job.delegation_id,)).fetchone()
            if current['result']:
                return snapshot.model_copy(update={'result': CurResult.model_validate_json(current['result'])})
            cursor = current['seq']
            for entry in sorted(snapshot.progress, key=lambda entry: entry.seq):
                if entry.seq > cursor:
                    event(db, run, entry.kind, dict(entry.payload, **fields))
                    cursor = entry.seq
            db.execute('UPDATE remote_cur_dispatches SET seq=? WHERE id=?', (cursor, job.delegation_id))
            if snapshot.result:
                for observation in snapshot.observations[:100]:
                    db.execute("""INSERT INTO remote_cur_observations (delegation_id,id,url,title,digest)
                                  VALUES(?,?,?,?,?) ON CONFLICT(delegation_id,id) DO NOTHING""",
                               (job.delegation_id, observation['id'], observation['url'],
                                observation['title'], observation['digest']))
                allowed = set(job.request.capture_paths) | set(job.request.download_paths)
                references = set()
                for artifact in snapshot.artifacts:
                    ref, path, digest = artifact['id'], artifact['path'], artifact.get('after_hash') or ''
                    if ref not in snapshot.result.artifact_ids or (not job.dynamic_files and path not in allowed):
                        continue
                    if (not re.fullmatch(r'[0-9a-f]{64}', digest) or ':' in path or '\\' in path or '\0' in path
                            or any(part in ('', '.', '..') for part in path.split('/'))):
                        continue
                    identity = (job.session_id, job.workspace_id, path, artifact.get('before_hash'),
                                digest, job.run_id, job.task_id, job.step_key)
                    db.execute("""INSERT INTO gateway_file_changes
                        (id,session,workspace_id,path,before_hash,after_hash,run,task_id,step_key)
                        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                               (ref, *identity))
                    saved = db.execute("""SELECT session,workspace_id,path,before_hash,after_hash,run,task_id,step_key
                                         FROM gateway_file_changes WHERE id=?""", (ref,)).fetchone()
                    if saved and tuple(saved) == identity:
                        references.add(ref)
                artifact_ids = snapshot.result.artifact_ids
                update = {'artifact_ids': [ref for ref in artifact_ids if ref in references]}
                if snapshot.result.status == 'candidate_done' and set(artifact_ids) - references:
                    update.update(status='blocked', reason='One or more device artifact receipts could not be verified.',
                                  missing_outputs=['Verified file publication'])
                snapshot.result = snapshot.result.model_copy(update=update)
                result = snapshot.result
                db.execute("UPDATE remote_cur_dispatches SET result=? WHERE id=?",
                           (result.model_dump_json(), job.delegation_id))
                event(db, run, 'cur.reconcile' if result.status == 'needs_reconciliation' else 'cur.result',
                      dict(fields, status=result.status, actions=result.actions, decisions=result.decisions,
                           artifact_ids=result.artifact_ids))
        return snapshot

    async def maintain(self):
        while True:
            rows = self.store.query("""SELECT d.*, u.status, r.status AS run_status, l.paused,
                EXISTS(SELECT 1 FROM workspace_locations loc JOIN devices dev ON dev.id=loc.device_id
                  JOIN device_workspace_access a ON a.device_id=dev.id
                  WHERE loc.id=d.location AND a.workspace_id=json_extract(d.submission,'$.job.workspace_id')
                    AND dev.owner_user_id=json_extract(d.submission,'$.job.owner')
                    AND (json_extract(d.submission,'$.access')='read' OR a.access='write'))
                OR (json_extract(d.submission,'$.job.owner')='local' AND EXISTS(
                    SELECT 1 FROM workspaces w JOIN workspace_locations loc ON loc.id=w.location_id
                    WHERE w.id=json_extract(d.submission,'$.job.workspace_id') AND loc.id=d.location
                    AND loc.device_id IS NULL)) AS authorized
                FROM remote_cur_dispatches d JOIN execution_units u ON u.id=d.unit_id
                JOIN runs r ON r.id=d.run_id JOIN execution_limits l ON l.step_id=u.step_id
                WHERE d.result IS NULL""")
            await asyncio.gather(*(self.maintain_job(row) for row in rows))
            await asyncio.sleep(2)

    async def maintain_job(self, row):
        live = row['run_status'] not in ('cancelled', 'failed', 'interrupted', 'completed') and (
            row['status'] in ('running', 'ready', 'timer_waiting', 'waiting', 'waiting_for_approval')
            and not row['paused'] and row['authorized']
        )
        if not row['submitted'] and live:
            return
        route = self.resolve_runner('device_fs', row['location'])
        if route:
            try:
                job = CurSubmission.model_validate_json(row['submission']).job
                await self.poll(route, job, row['seq'], live=live)
            except httpx.HTTPError:
                logger.debug('Remote CUR status unavailable', exc_info=True)
