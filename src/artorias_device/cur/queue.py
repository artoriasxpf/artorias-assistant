"""Device-owned durable serial queue. Interrupted inputs never replay automatically."""
import json
import sqlite3
from contextlib import contextmanager
from artorias_shared.cur.contracts import Delegation, CurResult

class CurBudgetExceeded(ValueError):
    """A configured CUR budget prevents another decision or action."""


class DeviceQueue:
    def __init__(self,path):
        self.path = path
        with self.tx() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS cur_jobs(
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                epoch INTEGER NOT NULL DEFAULT 0, decisions INTEGER NOT NULL DEFAULT 0,
                actions INTEGER NOT NULL DEFAULT 0, media_bytes INTEGER NOT NULL DEFAULT 0, result TEXT);
            CREATE TABLE IF NOT EXISTS cur_progress(
                seq INTEGER PRIMARY KEY, job TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS cur_progress_job_seq ON cur_progress(job,seq);
            CREATE TABLE IF NOT EXISTS cur_model_calls(
                job TEXT NOT NULL, seq INTEGER NOT NULL, latency_ms INTEGER NOT NULL,
                input_tokens INTEGER, output_tokens INTEGER, PRIMARY KEY(job,seq));
            CREATE TABLE IF NOT EXISTS cur_actions(
                job TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
                receipt TEXT, PRIMARY KEY(job,seq));
            """)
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
        payload=job.model_dump_json()
        with self.tx() as db:
            db.execute('INSERT OR IGNORE INTO cur_jobs(id,payload) VALUES(?,?)',(job.delegation_id,payload))
            if db.execute('SELECT payload FROM cur_jobs WHERE id=?',(job.delegation_id,)).fetchone()[0]!=payload:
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

    def model_failed(self, job, epoch, seq, error, validation_types, *, issues=()):
        with self.tx() as db:
            if db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND status='active' AND epoch=?",
                          (job.delegation_id, epoch)).fetchone():
                self._progress(db, job.delegation_id, 'cur.model.failed', decision=seq,
                               status='failed', error_type=error, validation_types=validation_types,
                               issues=list(issues))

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

    def reserve(self,job,epoch,*,media=0,action=None,summary=None):
        with self.tx() as db:
            row=db.execute("SELECT * FROM cur_jobs WHERE id=? AND epoch=? AND status='active'",(job.delegation_id,epoch)).fetchone()
            if not row:
                raise ValueError('Lost device lease')
            if action is None:
                if row['decisions']>=job.limits.decisions or row['media_bytes']+media>job.limits.media_bytes:
                    raise CurBudgetExceeded('CUR decision or media budget exhausted')
                db.execute('UPDATE cur_jobs SET decisions=decisions+1,media_bytes=media_bytes+? WHERE id=?',(media,job.delegation_id))
                self._progress(db, job.delegation_id, 'cur.model.started', decision=row['decisions']+1)
                return row['decisions']+1
            if row['actions']>=job.limits.actions:
                raise CurBudgetExceeded(f'CUR action budget exhausted ({row["actions"]}/{job.limits.actions})')
            seq=row['actions']+1
            db.execute('UPDATE cur_jobs SET actions=? WHERE id=?',(seq,job.delegation_id))
            db.execute("INSERT INTO cur_actions(job,seq,kind,status) VALUES(?,?,?,'executing')",(job.delegation_id,seq,action))
            self._progress(db, job.delegation_id, 'cur.action.started', action=action, step=seq, **(summary or {}))
            return seq

    def record_model(self,job,epoch,seq,reply, *, assessment=None):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND status='active' AND epoch=?",(job.delegation_id,epoch)).fetchone():
                raise ValueError('Lost device lease')
            db.execute('INSERT INTO cur_model_calls(job,seq,latency_ms,input_tokens,output_tokens) VALUES(?,?,?,?,?)',
                       (job.delegation_id,seq,reply.latency_ms,reply.input_tokens,reply.output_tokens))

            reason = ' '.join(reply.decision.reason.split())
            self._progress(db, job.delegation_id, 'cur.model.finished', decision=seq,
                           assessment=assessment.model_dump() if assessment else None,
                           decision_kind=reply.decision.kind, latency_ms=reply.latency_ms,
                           input_tokens=reply.input_tokens, output_tokens=reply.output_tokens,
                           reason=reason if len(reason) <= 160 else reason[:159] + '…')

    def record(self,job,epoch,seq,receipt):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND status='active' AND epoch=?",(job.delegation_id,epoch)).fetchone():
                raise ValueError('Lost device lease')
            # Never persist raw images, entered text, or page body in the action journal.
            changed = db.execute("UPDATE cur_actions SET status=?,receipt=? WHERE job=? AND seq=? AND status='executing'",
                       (receipt.execution,receipt.model_dump_json(exclude={'observation','detail'}),job.delegation_id,seq))
            if changed.rowcount:
                action = db.execute('SELECT kind FROM cur_actions WHERE job=? AND seq=?',
                                    (job.delegation_id, seq)).fetchone()[0]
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
        for action in db.execute("SELECT seq,kind FROM cur_actions WHERE job=? AND status='executing'", (row['id'],)):
            self._progress(db, row['id'], 'cur.action.finished', action=action['kind'], step=action['seq'],
                           status='unknown', effect='unknown')
        db.execute("UPDATE cur_actions SET status='unknown' WHERE job=? AND status='executing'",(row['id'],))
        result=result.model_copy(update={k:row[k] for k in ('decisions','actions','media_bytes')})
        db.execute("UPDATE cur_jobs SET status='terminal',result=? WHERE id=?",(result.model_dump_json(),row['id']))

    def recover(self):
        with self.tx() as db:
            for row in db.execute("SELECT * FROM cur_jobs WHERE status='active'").fetchall():
                self._finish(db,row,CurResult(status='needs_reconciliation',reason='Device restarted during active delegation; inspect prior effects before retrying.'))
