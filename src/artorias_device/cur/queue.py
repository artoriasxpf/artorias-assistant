"""Device-owned durable serial queue. Interrupted inputs never replay automatically."""
import json
from .trace import TraceStore
import sqlite3
from uuid import uuid4
from contextlib import contextmanager
from artorias_shared.cur.contracts import Delegation, CurResult

class CurBudgetExceeded(ValueError):
    """A configured CUR budget prevents another decision or action."""


class DeviceQueue(TraceStore):
    def __init__(self,path):
        self.path = path
        with self.tx() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS cur_jobs(
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                epoch INTEGER NOT NULL DEFAULT 0, decisions INTEGER NOT NULL DEFAULT 0,
                actions INTEGER NOT NULL DEFAULT 0, media_bytes INTEGER NOT NULL DEFAULT 0, result TEXT);
            CREATE TABLE IF NOT EXISTS cur_checkpoints(
                job TEXT PRIMARY KEY, data TEXT NOT NULL DEFAULT '{}',
                pause TEXT, extension INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS cur_progress(
                seq INTEGER PRIMARY KEY, job TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS cur_progress_job_seq ON cur_progress(job,seq);
            CREATE TABLE IF NOT EXISTS cur_model_calls(
                job TEXT NOT NULL, seq INTEGER NOT NULL, latency_ms INTEGER NOT NULL,
                input_tokens INTEGER, output_tokens INTEGER, metrics TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(job,seq));
            CREATE TABLE IF NOT EXISTS cur_actions(
                job TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
                receipt TEXT, step_seq INTEGER, position INTEGER, call_id TEXT, params TEXT,
                policy TEXT, observation_id TEXT, error TEXT, receipt_ms INTEGER,
                input_observation_id TEXT, delay_ms INTEGER, PRIMARY KEY(job,seq));
            CREATE TABLE IF NOT EXISTS cur_file_approvals(
                job TEXT NOT NULL, target TEXT NOT NULL, approved INTEGER NOT NULL,
                PRIMARY KEY(job,target));
            """)
            self.initialize_trace(db)

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def submit(self, job: Delegation):
        with self.tx() as db:
            self.insert_job(db, job)

    @staticmethod
    def insert_job(db, job: Delegation):
        payload = job.model_dump_json()
        db.execute('INSERT OR IGNORE INTO cur_jobs(id,payload) VALUES(?,?)', (job.delegation_id, payload))
        stored = db.execute('SELECT payload FROM cur_jobs WHERE id=?', (job.delegation_id,)).fetchone()[0]
        if stored != payload and Delegation.model_validate_json(stored) != job:
            raise ValueError('Delegation identity reused with changed payload')

    def get(self,id):
        with self.tx() as db:
            row=db.execute('SELECT * FROM cur_jobs WHERE id=?',(id,)).fetchone()
            return dict(row) if row else None

    def snapshot(self, job, after):
        with self.tx() as db:
            result = db.execute('SELECT result FROM cur_jobs WHERE id=?', (job,)).fetchone()[0]
            progress = [dict(row) for row in db.execute(
                'SELECT seq,kind,payload FROM cur_progress WHERE job=? AND seq>? ORDER BY seq', (job, after))]
            return result, progress

    @staticmethod
    def _progress(db, job, kind, **payload):
        db.execute('INSERT INTO cur_progress(job,kind,payload) VALUES(?,?,?)',
                   (job, kind, json.dumps(payload, ensure_ascii=False)))

    def model_failed(self, job, epoch, seq, error, validation_types, *, issues=(), diagnostics=None):
        with self.tx() as db:
            if db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND status='active' AND epoch=?",
                          (job.delegation_id, epoch)).fetchone():
                self._progress(db, job.delegation_id, 'cur.model.failed', decision=seq,
                               status='failed', error_type=error, validation_types=validation_types,
                               issues=list(issues), **({"diagnostics": diagnostics} if diagnostics else {}))

    def claim(self):
        with self.tx() as db:
            if db.execute("SELECT 1 FROM cur_jobs WHERE status='active'").fetchone():
                return None
            row=db.execute("SELECT * FROM cur_jobs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if not row:
                return None
            db.execute("UPDATE cur_jobs SET status='active',epoch=epoch+1 WHERE id=?",(row['id'],))
            self._progress(db, row['id'], 'cur.started')
            return Delegation.model_validate_json(row['payload']),row['epoch']+1

    def reserve(self,job,epoch,*,media=0,action=None,summary=None,step=None,position=0,call_id=None,params=None,policy=None,before=None,delay=None):
        with self.tx() as db:
            row=db.execute("SELECT * FROM cur_jobs WHERE id=? AND epoch=? AND status='active'",(job.delegation_id,epoch)).fetchone()
            if not row:
                raise ValueError('Lost device lease')
            if action is None:
                extra=db.execute('SELECT extension FROM cur_checkpoints WHERE job=?',(job.delegation_id,)).fetchone()
                if row['decisions'] >= job.limits.decisions + (extra[0] if extra else 0):
                    raise CurBudgetExceeded('CUR step budget reached')
                if job.limits.media_bytes is not None and row['media_bytes']+media>job.limits.media_bytes:
                    raise CurBudgetExceeded('CUR decision or media budget exhausted')
                db.execute('UPDATE cur_jobs SET decisions=decisions+1,media_bytes=media_bytes+? WHERE id=?',(media,job.delegation_id))
                self._progress(db, job.delegation_id, 'cur.model.started', decision=row['decisions']+1)
                return row['decisions']+1
            if job.limits.actions is not None and row['actions']>=job.limits.actions:
                raise CurBudgetExceeded(f'CUR action budget exhausted ({row["actions"]}/{job.limits.actions})')
            seq=row['actions']+1
            db.execute('UPDATE cur_jobs SET actions=? WHERE id=?',(seq,job.delegation_id))
            db.execute("""INSERT INTO cur_actions(job,seq,kind,status,step_seq,position,call_id,params,policy,input_observation_id,delay_ms)
                       VALUES(?,?,?,'executing',?,?,?,?,?,?,?)""",
                       (job.delegation_id,seq,action,step,position,call_id,json.dumps(params),policy,before,delay))
            self._progress(db, job.delegation_id, 'cur.action.started', action=action, step=seq, **(summary or {}))
            return seq

    def record_model(self,job,epoch,seq,reply, *, assessment=None):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND status='active' AND epoch=?",(job.delegation_id,epoch)).fetchone():
                raise ValueError('Lost device lease')
            db.execute('INSERT INTO cur_model_calls(job,seq,latency_ms,input_tokens,output_tokens,metrics) VALUES(?,?,?,?,?,?)',
                       (job.delegation_id,seq,reply.latency_ms,reply.input_tokens,reply.output_tokens,json.dumps(reply.metrics)))

            reason = ' '.join(reply.decision.reason.split())
            self._progress(db, job.delegation_id, 'cur.model.finished', decision=seq,
                           assessment=assessment.model_dump() if assessment else None,
                           decision_kind=reply.decision.kind, latency_ms=reply.latency_ms,
                           input_tokens=reply.input_tokens, output_tokens=reply.output_tokens,
                           reason=reason if len(reason) <= 160 else reason[:159] + '…',
                           **reply.metrics)

    def record(self,job,epoch,seq,receipt,*,checkpoint=None):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND status='active' AND epoch=?",(job.delegation_id,epoch)).fetchone():
                raise ValueError('Lost device lease')
            # Never persist raw images, entered text, or page body in the action journal.
            changed = db.execute("UPDATE cur_actions SET status=?,receipt=? WHERE job=? AND seq=? AND status='executing'",
                       (receipt.execution,receipt.model_dump_json(exclude={'observation','detail'}),job.delegation_id,seq))
            if changed.rowcount:
                db.execute("""UPDATE cur_actions SET receipt_ms=CAST((julianday('now')-2440587.5)*86400000 AS INTEGER),
                           error=? WHERE job=? AND seq=?""",
                           (receipt.detail[:240] if receipt.execution!='returned' else None,job.delegation_id,seq))
                if checkpoint is not None:
                    self._save(db,job.delegation_id,checkpoint)
                action = db.execute('SELECT kind FROM cur_actions WHERE job=? AND seq=?',
                                    (job.delegation_id, seq)).fetchone()[0]
                if action=='list_surfaces' and receipt.execution=='returned':
                    db.execute('UPDATE cur_actions SET receipt=? WHERE job=? AND seq=?',
                       (receipt.model_dump_json(exclude={'observation'}),job.delegation_id,seq))
                self._progress(db, job.delegation_id, 'cur.action.finished', action=action, step=seq,
                               action_id=receipt.action_id, status=receipt.execution, effect=receipt.effect,
                               observation_id=receipt.observation.observation_id if receipt.observation else None,
                               artifact_ids=receipt.artifact_ids,
                               **({'error': receipt.detail} if receipt.execution != 'returned' and receipt.detail else {}))


    def finish(self,id,epoch,result):
        with self.tx() as db:
            row=db.execute("SELECT * FROM cur_jobs WHERE id=? AND epoch=? AND status='active'",(id,epoch)).fetchone()
            if row:
                self._finish(db,row,result)

    def _finish(self,db,row,result):
        db.execute("UPDATE cur_decision_steps SET status='interrupted' WHERE job=? AND status='running'",(row['id'],))
        for action in db.execute("SELECT seq,kind FROM cur_actions WHERE job=? AND status='executing'", (row['id'],)):
            self._progress(db, row['id'], 'cur.action.finished', action=action['kind'], step=action['seq'],
                           status='unknown', effect='unknown')
        db.execute("UPDATE cur_actions SET status='unknown' WHERE job=? AND status='executing'",(row['id'],))
        db.execute("INSERT OR REPLACE INTO cur_media_expiry VALUES(?,unixepoch()+86400)",(row['id'],))
        result=result.model_copy(update={k:row[k] for k in ('decisions','actions','media_bytes')})
        db.execute("UPDATE cur_jobs SET status='terminal',result=? WHERE id=?",(result.model_dump_json(),row['id']))

    @staticmethod
    def _save(db, job_id, data):
        db.execute("""INSERT INTO cur_checkpoints(job,data) VALUES(?,?)
                      ON CONFLICT(job) DO UPDATE SET data=excluded.data""",
                   (job_id,json.dumps(data,ensure_ascii=False)))

    def checkpoint(self, job_id):
        with self.tx() as db:
            row=db.execute('SELECT data FROM cur_checkpoints WHERE job=?',(job_id,)).fetchone()
            return json.loads(row[0]) if row else {}

    def paused(self, job_id):
        with self.tx() as db:
            row=db.execute("""SELECT pause FROM cur_checkpoints c JOIN cur_jobs j ON j.id=c.job
                              WHERE c.job=? AND j.status='paused'""",(job_id,)).fetchone()
            return json.loads(row[0]) if row and row[0] else None

    def pause(self,job,epoch,reason,notice,data,*,target=None):
        with self.tx() as db:
            changed=db.execute("UPDATE cur_jobs SET status='paused' WHERE id=? AND epoch=? AND status='active'",
                               (job.delegation_id,epoch))
            if changed.rowcount:
                db.execute("UPDATE cur_decision_steps SET status='interrupted' WHERE job=? AND status='running'",(job.delegation_id,))
                self._save(db,job.delegation_id,data)
                info=dict(reason=reason,notice=notice,request_id=uuid4().hex)
                if target is not None:
                    info['target'] = target
                db.execute('UPDATE cur_checkpoints SET pause=? WHERE job=?',
                           (json.dumps(info,ensure_ascii=False),job.delegation_id))
                self._progress(db,job.delegation_id,'cur.paused',reason=reason)

    def respond(self, job_id, request_id, approved):
        with self.tx() as db:
            self.apply_response(db, job_id, request_id, approved)

    def apply_response(self, db, job_id, request_id, approved):
        row=db.execute("""SELECT j.*,c.pause FROM cur_jobs j JOIN cur_checkpoints c ON c.job=j.id
                          WHERE j.id=? AND j.status='paused'""",(job_id,)).fetchone()
        if not row or json.loads(row['pause'])['request_id']!=request_id:
            raise ValueError('Stale CUR resume decision')
        info=json.loads(row['pause'])
        job=Delegation.model_validate_json(row['payload'])
        if info['reason'] == 'file_transfer':
            db.execute("""INSERT INTO cur_file_approvals(job,target,approved) VALUES(?,?,?)
                          ON CONFLICT(job,target) DO UPDATE SET approved=excluded.approved""",
                       (job_id, self.file_target_key(info['target']), int(approved)))
        if approved or info['reason'] == 'file_transfer':
            extension=job.limits.decisions if info['reason']=='budget' else 0
            db.execute('UPDATE cur_checkpoints SET pause=NULL,extension=extension+? WHERE job=?',(extension,job_id))
            db.execute("UPDATE cur_jobs SET status='queued' WHERE id=?",(job_id,))
            self._progress(db,job_id,'cur.resumed',reason=info['reason'])
        else:
            self._finish(db,row,CurResult(status='cancelled',reason='User declined continuation'))

    @staticmethod
    def file_target_key(target):
        return json.dumps(target, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    def consume_file_approval(self, job, target):
        with self.tx() as db:
            key = self.file_target_key(target)
            row = db.execute("SELECT approved FROM cur_file_approvals WHERE job=? AND target=?",
                             (job.delegation_id, key)).fetchone()
            if row is None:
                return None
            if row[0]:
                db.execute("DELETE FROM cur_file_approvals WHERE job=? AND target=?",
                           (job.delegation_id, key))
            return bool(row[0])

    def recovering(self,job,epoch,code):
        with self.tx() as db:
            if db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND epoch=? AND status='active'",
                          (job.delegation_id,epoch)).fetchone():
                self._progress(db,job.delegation_id,'cur.recovering',reason=code)

    def recover(self):
        with self.tx() as db:
            db.execute("""UPDATE cur_decision_steps SET status='interrupted'
                          WHERE status='running' AND job IN (SELECT id FROM cur_jobs WHERE status='active')""")
            for row in db.execute("SELECT * FROM cur_jobs WHERE status='active'").fetchall():
                uncertain=db.execute("""SELECT 1 FROM cur_actions WHERE job=? AND
                    (status='unknown' OR (status='executing' AND kind NOT IN ('observe','wait','list_surfaces','zoom','screenshot')))""",
                    (row['id'],)).fetchone()
                old=db.execute("SELECT 1 FROM cur_checkpoints WHERE job=?",(row['id'],)).fetchone()
                if uncertain or (row['actions'] and not old):
                    job=Delegation.model_validate_json(row['payload'])
                    if job.dispatch=='execution_unit':
                        cp=db.execute('SELECT data FROM cur_checkpoints WHERE job=?',(row['id'],)).fetchone()
                        data=json.loads(cp[0]) if cp else {}
                        data['require_check']=True
                        self._save(db,row['id'],data)
                        info=dict(reason='reconcile',notice='设备重启时存在未确认的操作。请核对实际结果，允许后仅进行只读检查。',request_id=uuid4().hex)
                        db.execute("UPDATE cur_jobs SET status='paused' WHERE id=?",(row['id'],))
                        db.execute("UPDATE cur_actions SET status='unknown' WHERE job=? AND status='executing'",(row['id'],))
                        db.execute("UPDATE cur_checkpoints SET pause=? WHERE job=?",(json.dumps(info),row['id']))
                        self._progress(db,row['id'],'cur.paused',reason='reconcile')
                        continue
                    self._finish(db,row,CurResult(status='needs_reconciliation',
                        reason='Interrupted input or missing checkpoint. Verify effects before continuing.'))
                    continue
                db.execute("UPDATE cur_actions SET status='not_executed' WHERE job=? AND status='executing'",(row['id'],))
                db.execute("UPDATE cur_jobs SET status='queued' WHERE id=?",(row['id'],))
                self._progress(db,row['id'],'cur.recovering',reason='restart')
