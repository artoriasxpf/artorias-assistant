"""Execute approved CUR jobs for the connected device, within published workspaces."""
import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import json
import os
import time
from types import SimpleNamespace

from artorias_shared.browser import origin
from artorias_shared.cur.contracts import CurResult, Delegation
from artorias_shared.cur.dispatch import CurPoll, CurResponse, CurSnapshot, CurSubmission

from ..browser.driver import BrowserDriver
from .browser import BrowserCurDriver
from .inference import session_enabled
from .model import ModelConfig, OpenAICompatibleCurModel
from .queue import DeviceQueue
from .worker import CurDriverError, CurWorker


LEASE_SECONDS = 90


class ScopedWorkspace:
    def __init__(self, device, job, access):
        self.files, published = device.open_workspace(job.workspace_id, {
            'session_id': job.session_id, 'run_id': job.run_id,
            'task_id': job.task_id, 'step_key': job.step_key,
        })
        self.owner, self.workspace = job.owner, {'id': job.workspace_id}
        self.root = self.files.root
        self.access = 'read' if 'read' in (access, published) else 'write'

    def authorize_execution(self, access):
        if access == 'write' and self.access != 'write':
            raise PermissionError('Device workspace is read-only')

    def check_access(self, path, access):
        self.authorize_execution(access)
        self.files.path(path)

    def head(self, path):
        return self.files.head(path)

    def read_binary_version(self, path):
        # Scope validation normalizes the path and the connector checks symlinks.
        return self.files.read_binary_version(path)

    def write_bytes(self, path, data, *, expected, operation_id):
        self.check_access(path, 'write')
        return self.files.write_bytes(path, data, expected=expected, operation_id=operation_id)


class RemoteCurDevice:
    def __init__(self, device, config):
        self.device, self.config = device, config
        self.queue = DeviceQueue(device.data / 'cur.sqlite')
        self.model = OpenAICompatibleCurModel(config)
        origins = [origin.strip() for origin in os.getenv('ARTORIAS_BROWSER_ORIGINS', '').split(',') if origin.strip()]
        self.browser = BrowserDriver(
            device.data / 'browser', origins,
            mode=os.getenv('ARTORIAS_BROWSER_SECURITY_MODE', 'balanced').strip().lower(),
            headless=os.getenv('ARTORIAS_BROWSER_HEADLESS', '1') != '0',
            executable_path=os.getenv('ARTORIAS_BROWSER_EXECUTABLE') or None,
        )
        self.driver = BrowserCurDriver(
            SimpleNamespace(driver=self.browser), self.workspace_for_run,
            config.media_enabled, file_approval=self.queue.consume_file_approval, visual_only=os.getenv('ARTORIAS_CUR_VISUAL_ONLY') == '1',
        )
        self.driver.live = self.live
        self.worker = CurWorker(self.queue, self.model, self.driver, self.live)
        with self.queue.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS cur_remote_leases (
                job TEXT PRIMARY KEY, unit_id TEXT NOT NULL UNIQUE, access TEXT NOT NULL,
                deadline REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS cur_remote_responses (
                job TEXT NOT NULL, request_id TEXT NOT NULL, approved INTEGER NOT NULL,
                PRIMARY KEY(job,request_id))""")

    @asynccontextmanager
    async def running(self):
        try:
            async with asyncio.TaskGroup() as tasks:
                worker = tasks.create_task(self.worker.loop())
                leases = tasks.create_task(self.expire_leases())
                try:
                    yield
                finally:
                    worker.cancel()
                    leases.cancel()
        finally:
            try:
                await self.browser.close()
            finally:
                await self.model.aclose()

    async def expire_leases(self):
        while True:
            with self.queue.tx() as db:
                rows = db.execute("""SELECT j.* FROM cur_jobs j JOIN cur_remote_leases l ON l.job=j.id
                    WHERE j.status IN ('queued','paused') AND (l.deadline<=? OR l.revoked=1)""",
                                  (time.time(),)).fetchall()
                for row in rows:
                    self.end_lease(db, row)
                closed = []
                for _, _, unit in list(self.browser.sessions):
                    terminal = db.execute("""SELECT j.payload FROM cur_remote_leases l
                        JOIN cur_jobs j ON j.id=l.job WHERE l.unit_id=? AND j.status='terminal'""",
                                          (unit,)).fetchone()
                    if terminal:
                        closed.append(Delegation.model_validate_json(terminal['payload']))
            for job in closed:
                if self.driver.scope(job) in self.browser.sessions:
                    with suppress(CurDriverError):
                        await self.driver.close(job)
            await asyncio.sleep(2)

    def end_lease(self, db, row):
        db.execute("UPDATE cur_remote_leases SET revoked=1 WHERE job=?", (row['id'],))
        if row['status'] in ('queued', 'paused'):
            status = 'needs_reconciliation' if row['actions'] else 'cancelled'
            self.queue._finish(db, row, CurResult(status=status, reason='Device execution lease ended'))

    def live(self, job):
        rows = self.queue.query(
            "SELECT deadline FROM cur_remote_leases WHERE job=? AND revoked=0",
            (job.delegation_id,),
        )
        return bool(rows and rows[0]['deadline'] > time.time()
                    and job.workspace_id in self.device.config['workspaces'])

    def workspace_for_run(self, run):
        # A work unit has a single immutable delegation, even after transport retries.
        rows = self.queue.query("""SELECT j.payload,l.access FROM cur_remote_leases l
                                   JOIN cur_jobs j ON j.id=l.job WHERE l.unit_id=?""", (run['unit_id'],))
        row, = rows
        return ScopedWorkspace(self.device, Delegation.model_validate_json(row['payload']), row['access'])

    def prepare(self, submission):
        job = submission.job
        if job.device_id != self.device.config['location_id'] or job.request.surface.kind != 'browser':
            raise PermissionError('Requested CUR surface or device is unavailable')
        if len(job.dependencies) > 16 or any(not isinstance(d.get('result'), str) or len(d['result']) > 4000
                                             for d in job.dependencies):
            raise ValueError('CUR dependencies exceed the device limit')
        ws = ScopedWorkspace(self.device, job, submission.access)
        hashes = {}
        for path in job.request.upload_paths:
            data, version = ws.read_binary_version(path)
            if len(data) > 32_000_000:
                raise ValueError('Upload exceeds 32 MB')
            hashes[path] = version
        for path in job.request.download_paths + job.request.capture_paths:
            ws.check_access(path, 'write')
            if ws.head(path) is not None:
                raise ValueError('CUR output destination already exists')
        target = {
            'origin': origin(job.request.surface.url), 'goal': job.request.goal,
            'success_criteria': job.request.success_criteria,
            'allowed_actions': job.available_actions(self.driver.capabilities.actions),
            'upload_paths': job.request.upload_paths, 'download_paths': job.request.download_paths,
            'capture_paths': job.request.capture_paths, 'provider': self.config.base_url,
            'model': self.config.model, 'media_enabled': self.config.media_enabled,
            'provider_session_cache': session_enabled(self.config),
        }
        reference = hashlib.sha256(json.dumps(
            [job.model_dump(mode='json'), ws.access, target, hashes], sort_keys=True, ensure_ascii=False
        ).encode()).hexdigest()
        return {'target': target, 'approval_ref': reference, 'upload_hashes': hashes}

    def submit(self, submission):
        job = submission.job
        existing = self.queue.get(job.delegation_id)
        if existing:
            saved = Delegation.model_validate_json(existing['payload'])
            if saved.authorization_ref != submission.approval_ref or saved.model_copy(
                update={'authorization_ref': '', 'upload_hashes': {}}
            ) != job:
                raise PermissionError('CUR delegation scope changed')
            return {'accepted': True}

        approved = self.prepare(submission)
        if approved['approval_ref'] != submission.approval_ref:
            raise PermissionError('CUR request or device configuration changed since approval')
        accepted_job = job.model_copy(update={
            'authorization_ref': submission.approval_ref, 'upload_hashes': approved['upload_hashes'],
        })
        with self.queue.tx() as db:
            self.queue.insert_job(db, accepted_job)
            db.execute("INSERT INTO cur_remote_leases (job,unit_id,access,deadline) VALUES(?,?,?,?)",
                       (job.delegation_id, job.unit_id, submission.access, time.time() + LEASE_SECONDS))
        return {'accepted': True}

    def snapshot(self, poll):
        with self.queue.tx() as db:
            row = db.execute("""SELECT j.*,l.revoked,l.deadline FROM cur_jobs j
                                JOIN cur_remote_leases l ON l.job=j.id WHERE j.id=?""",
                             (poll.delegation_id,)).fetchone()
            if not row:
                raise KeyError(poll.delegation_id)
            if row['status'] != 'terminal':
                live = poll.live and not row['revoked'] and row['deadline'] > time.time()
                if live:
                    db.execute("UPDATE cur_remote_leases SET deadline=? WHERE job=?",
                               (time.time() + LEASE_SECONDS, poll.delegation_id))
                else:
                    self.end_lease(db, row)
        raw, progress = self.queue.snapshot(poll.delegation_id, poll.after)
        result = CurResult.model_validate_json(raw) if raw else None
        artifacts = []
        observations = []
        if result:
            job = Delegation.model_validate_json(row['payload'])
            observations = self.queue.evidence(job.session_id, job.run_id, job.task_id, job.step_key)
            for ref in result.artifact_ids:
                record = self.device.connector.journal.find_change(ref, job.session_id)
                if (record and record['status'] == 'committed' and record['workspace_id'] == job.workspace_id
                        and record['run'] == job.run_id and record['task_id'] == job.task_id):
                    artifacts.append({key: record[key] for key in ('id', 'path', 'before_hash', 'after_hash')})
        return CurSnapshot(
            progress=[dict(item, payload=json.loads(item['payload'])) for item in progress],
            pause=self.queue.paused(poll.delegation_id), result=result, artifacts=artifacts,
            observations=observations,
        ).model_dump(mode='json')

    def respond(self, reply):
        with self.queue.tx() as db:
            prior = db.execute("SELECT approved FROM cur_remote_responses WHERE job=? AND request_id=?",
                               (reply.delegation_id, reply.request_id)).fetchone()
            if prior:
                if bool(prior['approved']) != reply.approved:
                    raise ValueError('CUR pause decision changed')
                return {'accepted': True}
            lease = db.execute("SELECT deadline FROM cur_remote_leases WHERE job=? AND revoked=0",
                               (reply.delegation_id,)).fetchone()
            if not lease or lease['deadline'] <= time.time():
                raise PermissionError('CUR execution lease ended')
            self.queue.apply_response(db, reply.delegation_id, reply.request_id, reply.approved)
            db.execute("INSERT INTO cur_remote_responses VALUES(?,?,?)",
                       (reply.delegation_id, reply.request_id, reply.approved))
        return {'accepted': True}

    def execute(self, operation, payload):
        if operation in ('cur_prepare', 'cur_submit'):
            submission = CurSubmission.model_validate(payload)
            return self.prepare(submission) if operation == 'cur_prepare' else self.submit(submission)
        if operation == 'cur_snapshot':
            return self.snapshot(CurPoll.model_validate(payload))
        if operation == 'cur_respond':
            return self.respond(CurResponse.model_validate(payload))
        raise ValueError('Unknown CUR operation')
