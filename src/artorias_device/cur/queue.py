"""Device-owned durable serial queue. Interrupted inputs never replay automatically."""
import sqlite3
from contextlib import contextmanager
from artorias_shared.cur.contracts import Delegation, CurResult

class DeviceQueue:
    def __init__(self,path):
        self.path = path
        with self.tx() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS cur_jobs(
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                epoch INTEGER NOT NULL DEFAULT 0, decisions INTEGER NOT NULL DEFAULT 0,
                actions INTEGER NOT NULL DEFAULT 0, media_bytes INTEGER NOT NULL DEFAULT 0, result TEXT);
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

    def claim(self):
        with self.tx() as db:
            if db.execute("SELECT 1 FROM cur_jobs WHERE status='active'").fetchone():
                return None
            row=db.execute("SELECT * FROM cur_jobs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if not row:
                return None
            db.execute("UPDATE cur_jobs SET status='active',epoch=epoch+1 WHERE id=?",(row['id'],))
            return Delegation.model_validate_json(row['payload']),row['epoch']+1

    def reserve(self,job,epoch,*,media=0,action=None):
        with self.tx() as db:
            row=db.execute("SELECT * FROM cur_jobs WHERE id=? AND epoch=? AND status='active'",(job.delegation_id,epoch)).fetchone()
            if not row:
                raise ValueError('Lost device lease')
            if action is None:
                if row['decisions']>=job.limits.decisions or row['media_bytes']+media>job.limits.media_bytes:
                    raise ValueError('Decision or media budget exhausted')
                db.execute('UPDATE cur_jobs SET decisions=decisions+1,media_bytes=media_bytes+? WHERE id=?',(media,job.delegation_id))
                return row['decisions']+1
            if row['actions']>=job.limits.actions:
                raise ValueError('Action budget exhausted')
            seq=row['actions']+1
            db.execute('UPDATE cur_jobs SET actions=? WHERE id=?',(seq,job.delegation_id))
            db.execute("INSERT INTO cur_actions(job,seq,kind,status) VALUES(?,?,?,'executing')",(job.delegation_id,seq,action))
            return seq

    def record_model(self,job,epoch,seq,reply):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND status='active' AND epoch=?",(job.delegation_id,epoch)).fetchone():
                raise ValueError('Lost device lease')
            db.execute('INSERT INTO cur_model_calls(job,seq,latency_ms,input_tokens,output_tokens) VALUES(?,?,?,?,?)',
                       (job.delegation_id,seq,reply.latency_ms,reply.input_tokens,reply.output_tokens))

    def record(self,job,epoch,seq,receipt):
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM cur_jobs WHERE id=? AND status='active' AND epoch=?",(job.delegation_id,epoch)).fetchone():
                raise ValueError('Lost device lease')
            # Never persist raw images, entered text, or page body in the action journal.
            db.execute("UPDATE cur_actions SET status=?,receipt=? WHERE job=? AND seq=? AND status='executing'",
                       (receipt.execution,receipt.model_dump_json(exclude={'observation','detail'}),job.delegation_id,seq))

    def finish(self,id,epoch,result):
        with self.tx() as db:
            row=db.execute("SELECT * FROM cur_jobs WHERE id=? AND epoch=? AND status='active'",(id,epoch)).fetchone()
            if row:
                self._finish(db,row,result)

    def _finish(self,db,row,result):
        db.execute("UPDATE cur_actions SET status='unknown' WHERE job=? AND status='executing'",(row['id'],))
        result=result.model_copy(update={k:row[k] for k in ('decisions','actions','media_bytes')})
        db.execute("UPDATE cur_jobs SET status='terminal',result=? WHERE id=?",(result.model_dump_json(),row['id']))

    def recover(self):
        with self.tx() as db:
            for row in db.execute("SELECT * FROM cur_jobs WHERE status='active'").fetchall():
                db.execute("UPDATE cur_actions SET status='unknown' WHERE job=? AND status='executing'",(row['id'],))
                self._finish(db,row,CurResult(status='needs_reconciliation',reason='Device restarted during active delegation; inspect prior effects before retrying.'))
