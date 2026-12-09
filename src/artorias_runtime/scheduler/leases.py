"""SQLite lease operations. Callers hold the store's write transaction."""
from contextvars import ContextVar
from artorias_shared.ids import uid

current = ContextVar('runtime_claim', default=None)


class LostLease(RuntimeError):
    pass


def check(db, token):
    if not db.execute('SELECT 1 FROM runtime_leases WHERE token=? AND expires>unixepoch()', (token,)).fetchone():
        raise LostLease('Runtime claim expired or was revoked')


def acquire(db, run, owner, ttl):
    token = uid()
    resource = ('unit/' + run['unit_id']) if run.get('unit_id') else ('run/' + run['id'])
    db.execute('INSERT INTO runtime_leases(resource,run_id,owner,token,expires) VALUES(?,?,?,?,unixepoch()+?)',
               (resource, run['id'], owner, token, ttl))
    run['lease_token'] = token


def recover_expired(db):
    from artorias_runtime.work.repository import finish, event
    for lease in db.execute('SELECT * FROM runtime_leases WHERE expires<=unixepoch()').fetchall():
        kind, key = lease['resource'].split('/', 1)
        if kind == 'unit':
            row = db.execute("""SELECT r.*,s.id AS step_id,s.step_key,j.* FROM unit_jobs j
                JOIN execution_units u ON u.id=j.unit_id JOIN execution_steps s ON s.id=u.step_id
                JOIN runs r ON r.id=s.origin_run WHERE j.unit_id=? AND u.status='running'""", (key,)).fetchone()
            if row and row['side_effect_started'] and not row['submission']:
                finish(db, row, 'fail', {'reason': '执行器失联，已有外部操作需核对'})
            elif row:
                db.execute("UPDATE execution_runs SET status='interrupted' WHERE id=?", (row['attempt_id'],))
                db.execute("UPDATE execution_units SET status='ready',resume_graph=1 WHERE id=?", (key,))
                db.execute("UPDATE unit_jobs SET attempt_id=NULL WHERE unit_id=?", (key,))
        else:
            row = db.execute("SELECT runs.*,jobs.status AS job_status FROM runs JOIN jobs ON jobs.run=runs.id WHERE runs.id=? AND runs.status='running' ", (key,)).fetchone()
            if row:
                has_table = db.execute("SELECT 1 FROM sqlite_master WHERE name='task_plans'").fetchone()
                plan = has_table and db.execute(
                    "SELECT json_extract(plan,'$.kind') FROM task_plans WHERE run=?", (key,)
                ).fetchone()
                # TaskRuntime commits its plan before invoking the agent and tools.
                # An interrupted chat can have effects without a work-unit receipt.
                device_resume = row['job_status'] == 'device_running'
                resumable = device_resume or plan is None or plan[0] in ('tasks', 'clarify')
                db.execute("UPDATE runs SET status=? WHERE id=?", ('queued' if resumable else 'interrupted',key))
                db.execute("UPDATE jobs SET status=? WHERE run=?", ('device_ready' if device_resume else 'queued' if resumable else 'done',key))
                if not resumable:
                    event(db, row, 'run.interrupted', {'reason':'会话执行中断，请核对已有结果后继续'})
        db.execute('DELETE FROM runtime_leases WHERE token=?', (lease['token'],))
