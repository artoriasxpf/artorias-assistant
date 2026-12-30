"""Local persistent tool and time budgets, plus repeated-result guard."""
import os
from time import monotonic
from artorias_runtime.permissions import fingerprint
from artorias_runtime.scheduler.waits import now_ms
from artorias_runtime.work.repository import owned


class ExecutionGuard:
    def __init__(self, store, run):
        self.store, self.run, self.unit = store, run, run['unit_id']

    def reserve(self, call_id=None):
        from artorias_runtime.work.general import StepBudgetEnded
        with self.store.tx() as db:
            if owned(db, self.run) is None:
                raise ValueError('工作单元已结束')
            limit = db.execute('SELECT generation,paused FROM execution_limits WHERE step_id=?',
                               (self.run['step_id'],)).fetchone()
            if limit['paused']:
                raise StepBudgetEnded
            generation = limit['generation']
            db.execute("""INSERT OR IGNORE INTO unit_execution_budget(unit_id,generation,started_ms)
                VALUES(?,?,?)""", (self.unit,generation,now_ms()))
            row = db.execute('SELECT * FROM unit_execution_budget WHERE unit_id=? AND generation=?',
                             (self.unit,generation)).fetchone()
            if (row['active_ms'] >= max(1,int(os.getenv('ARTORIAS_UNIT_ACTIVE_SECONDS','3600')))*1000 or
                now_ms()-row['started_ms'] >= max(1,int(os.getenv('ARTORIAS_UNIT_WALL_SECONDS','86400')))*1000):
                raise StepBudgetEnded
            if call_id:
                already = db.execute('SELECT 1 FROM unit_tool_usage WHERE unit_id=? AND generation=? AND call_id=?',
                                     (self.unit,generation,call_id)).fetchone()
                if not already:
                    used = db.execute('SELECT count(*) FROM unit_tool_usage WHERE unit_id=? AND generation=?',
                                      (self.unit,generation)).fetchone()[0]
                    if used >= max(1,int(os.getenv('ARTORIAS_UNIT_TOOL_CALLS','256'))):
                        raise StepBudgetEnded
                    db.execute('INSERT INTO unit_tool_usage(unit_id,generation,call_id) VALUES(?,?,?)', (self.unit,generation,call_id))
            return generation, monotonic()

    def charge(self, reservation):
        generation, start = reservation
        with self.store.tx() as db:
            db.execute('UPDATE unit_execution_budget SET active_ms=active_ms+? WHERE unit_id=? AND generation=?',
                       (max(0,int((monotonic()-start)*1000)),self.unit,generation))

    def before(self, call):
        rows = self.store.query('SELECT * FROM unit_progress WHERE unit_id=?', (self.unit,))
        key = fingerprint([call['name'],call['args']])
        if rows and rows[0]['signature'].startswith(key + ':') and rows[0]['repetitions'] >= 3:
            raise ValueError('相同操作连续三次没有新结果，请观察其他状态、调整方案或报告阻塞')

    def after(self, call, result):
        # Only stable reads and error results should trigger this heuristic.
        # Repeated writes are governed by approval, journal and version checks.
        from artorias_runtime.tools.policy import READ_TOOLS
        if call['name'] not in READ_TOOLS and getattr(result,'status',None) != 'error':
            with self.store.tx() as db:
                db.execute('DELETE FROM unit_progress WHERE unit_id=?', (self.unit,))
            return
        signature = fingerprint([call['name'],call['args']]) + ':' + fingerprint(str(getattr(result,'content',result)))
        with self.store.tx() as db:
            db.execute("""INSERT INTO unit_progress(unit_id,signature,repetitions,call_id) VALUES(?,?,1,?)
                ON CONFLICT(unit_id) DO UPDATE SET repetitions=CASE
                  WHEN unit_progress.call_id=excluded.call_id THEN unit_progress.repetitions
                  WHEN unit_progress.signature=excluded.signature THEN unit_progress.repetitions+1 ELSE 1 END,
                signature=excluded.signature,call_id=excluded.call_id""",
                (self.unit,signature,call['id']))
