"""Local work-unit timers. A replay of the same graph call reads its receipt."""
import time
from contextvars import ContextVar

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from artorias_runtime.agent.budget import ModelBudgetBoundary
from artorias_runtime.permissions import tool_call


class TimerPending(ModelBudgetBoundary):
    def __init__(self, call_id, seconds):
        self.wait = dict(call_id=call_id, seconds=seconds, due_ms=now_ms() + seconds * 1000)


def now_ms():
    return time.time_ns() // 1_000_000


class WaitArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    seconds: int = Field(strict=True, ge=1, le=300, description=(
        'Required whole seconds before the next check, from 1 to 300.'))


def timer_tool(store, run):
    @tool(args_schema=WaitArgs)
    def wait_for_retry(seconds: int) -> dict:
        """Suspend only this work unit before rechecking a transient condition.
        Call alone, e.g. wait_for_retry(seconds=5). Recheck the actual result afterwards.
        Never use for user approval, scheduled reminders or proof of success.
        """
        call_id = tool_call.get()
        if not call_id:
            raise ValueError('Missing wait call ID')
        rows = store.query("""SELECT seconds, resumed_ms FROM unit_timers
            WHERE unit_id=? AND call_id=?""", (run['unit_id'], call_id))
        if rows:
            if rows[0]['seconds'] != seconds or rows[0]['resumed_ms'] is None:
                raise ValueError('Wait not ready or call ID reused with different arguments')
            return {'elapsed': True, 'recheck_required': True}
        raise TimerPending(call_id, seconds)

    return wait_for_retry


def park(db, run, wait):
    db.execute("""INSERT INTO unit_timers(unit_id,run_id,call_id,seconds,due_ms)
        VALUES(?,?,?,?,?)""", (run['unit_id'], run['id'], wait['call_id'],
                              wait['seconds'], wait['due_ms']))


def wake(db):
    from artorias_runtime.work.repository import event, refresh

    now = now_ms()
    wake_conditions(db, now)
    rows = db.execute("""SELECT r.*, u.id AS unit_id, u.step_id, s.step_key, t.call_id
        FROM unit_timers t JOIN execution_units u ON u.id=t.unit_id
        JOIN execution_steps s ON s.id=u.step_id JOIN runs r ON r.id=t.run_id
        WHERE t.resumed_ms IS NULL AND t.due_ms<=? AND u.status='timer_waiting'
        AND r.status IN ('timer_waiting','work_active','waiting','work_waiting','device_waiting')
        AND NOT EXISTS (SELECT 1 FROM runtime_leases WHERE resource='unit/' || t.unit_id)
        ORDER BY t.due_ms LIMIT 32""", (now,)).fetchall()
    for row in rows:
        unit = row['unit_id']
        db.execute('UPDATE unit_timers SET resumed_ms=? WHERE unit_id=? AND call_id=?',
                   (now, unit, row['call_id']))
        db.execute("UPDATE execution_units SET status='ready' WHERE id=?", (unit,))
        refresh(db, row)
        event(db, row, 'timer.resumed', dict(unit_id=unit, call_id=row['call_id']))


local_execution = ContextVar('local_execution', default=False)


class ConditionPending(ModelBudgetBoundary):
    def __init__(self, kind, correlation_id, delay_ms=1000):
        self.wait = dict(kind=kind, correlation_id=correlation_id,
                         due_ms=now_ms() + delay_ms)


def park_condition(db, run, wait):
    due_ms = wait['due_ms']
    if wait['kind'] == 'cur':
        # CUR signals completion by setting due_ms to zero. Recheck here
        # in case completion was recorded before the scheduler parked.
        ready = db.execute("""SELECT 1 FROM events WHERE run=? AND kind IN ('cur.result','cur.reconcile')
                           AND json_extract(payload,'$.delegation_id')=? LIMIT 1""",
                           (run['id'],wait['correlation_id'])).fetchone()
        due_ms = 0 if ready else 2**63 - 1
    db.execute("""INSERT INTO wait_conditions(unit_id,run_id,kind,correlation_id,due_ms)
        VALUES(?,?,?,?,?) ON CONFLICT(unit_id) DO UPDATE SET
        kind=excluded.kind,correlation_id=excluded.correlation_id,due_ms=excluded.due_ms""",
        (run['unit_id'], run['id'], wait['kind'], wait['correlation_id'], due_ms))


def wake_conditions(db, now):
    from artorias_runtime.work.repository import event, refresh
    rows = db.execute("""SELECT r.*,u.id AS unit_id,u.step_id,s.step_key,w.kind,w.correlation_id
        FROM wait_conditions w JOIN execution_units u ON u.id=w.unit_id
        JOIN execution_steps s ON s.id=u.step_id JOIN runs r ON r.id=w.run_id
        WHERE w.due_ms<=? AND u.status='timer_waiting'
        AND NOT EXISTS (SELECT 1 FROM runtime_leases WHERE resource='unit/' || u.id)
        ORDER BY w.due_ms LIMIT 32""", (now,)).fetchall()
    for row in rows:
        db.execute('DELETE FROM wait_conditions WHERE unit_id=?', (row['unit_id'],))
        db.execute("UPDATE execution_units SET status='ready' WHERE id=?", (row['unit_id'],))
        refresh(db, row)
        event(db, row, 'condition.resumed', {k: row[k] for k in ('unit_id','kind','correlation_id')})
