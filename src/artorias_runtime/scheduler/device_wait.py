"""Park an attempt until the device mailbox has a receipt or reaches its deadline."""
import json
from contextvars import ContextVar
from uuid import NAMESPACE_URL, uuid5

from artorias_runtime.agent.budget import ModelBudgetBoundary
from artorias_runtime.permissions import tool_call

active = ContextVar('device_wait_run', default=None)


class DevicePending(ModelBudgetBoundary):
    def __init__(self, location, request_id):
        self.wait = {'location': location, 'request_id': request_id}


def exchange(mailbox, location, operation, body):
    call = tool_call.get()
    run_id = active.get()
    if not run_id or not call:
        return None
    seed = json.dumps([run_id, location, call, operation, body], sort_keys=True)
    key = str(uuid5(NAMESPACE_URL, seed))
    result = mailbox.deferred(location, key, operation, body, run_id=run_id)
    if result is None:
        raise DevicePending(location, key)
    return result


def park(db, run, wait):
    resource = 'unit/' + run['unit_id'] if run.get('unit_id') else 'run/' + run['id']
    db.execute("""INSERT INTO device_waits(resource,run_id,unit_id,location,request_id)
        VALUES(?,?,?,?,?) ON CONFLICT(resource) DO UPDATE SET
        location=excluded.location,request_id=excluded.request_id""",
        (resource, run['id'], run.get('unit_id'), wait['location'], wait['request_id']))


def wake(db, mailbox):
    from artorias_runtime.work.repository import event, refresh

    rows = db.execute("""SELECT w.*,r.session,s.id AS step_id,s.step_key
        FROM device_waits w JOIN runs r ON r.id=w.run_id
        LEFT JOIN execution_units u ON u.id=w.unit_id
        LEFT JOIN execution_steps s ON s.id=u.step_id
        WHERE NOT EXISTS (SELECT 1 FROM runtime_leases WHERE resource=w.resource)""").fetchall()
    ready = mailbox.ready(db, [(row['location'], row['request_id']) for row in rows])
    for row in rows:
        if (row['location'], row['request_id']) not in ready:
            continue
        rid, unit = row['run_id'], row['unit_id']
        db.execute('DELETE FROM device_waits WHERE resource=?', (row['resource'],))
        run = dict(row, id=rid)
        if unit is not None:
            updated = db.execute("""UPDATE execution_units SET status='ready'
                WHERE id=? AND status='device_waiting'""", (unit,)).rowcount
            if updated:
                refresh(db, run)
        else:
            updated = db.execute("""UPDATE runs SET status='queued'
                WHERE id=? AND status='device_waiting'""", (rid,)).rowcount
            if updated:
                db.execute("UPDATE jobs SET status='device_ready' WHERE run=?", (rid,))
        if updated:
            event(db, run, 'device.resumed', {'request_id': row['request_id'], 'unit_id': unit})
