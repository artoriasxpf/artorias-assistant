"""Durable metadata for side-effecting work-unit calls.

A receipt is evidence of a tool outcome, not proof of the business effect.
Raw arguments and results stay in existing authorized stores.
"""
from artorias_runtime.permissions import fingerprint
from artorias_runtime.scheduler.waits import now_ms
from artorias_runtime.work.repository import owned


def prepare(store, run, call, *, resumable=False):
    key = call['id']
    digest = fingerprint([call['name'], call['args']])
    with store.tx() as db:
        if owned(db, run) is None:
            raise ValueError('工作单元已结束')
        prior = db.execute('SELECT * FROM action_journal WHERE unit_id=? AND call_id=?',
                           (run['unit_id'], key)).fetchone()
        if prior:
            if prior['intent_hash'] != digest:
                raise ValueError('动作 ID 参数已变化')
            if prior['status'] != 'waiting' and not resumable:
                raise ValueError('动作已有执行记录，请核对实际效果，不要重放')
            db.execute("""UPDATE action_journal SET attempt_id=?,status='started',updated_ms=?
                WHERE unit_id=? AND call_id=?""", (run['attempt_id'],now_ms(),run['unit_id'],key))
        else:
            now = now_ms()
            db.execute("""INSERT INTO action_journal(unit_id,call_id,run_id,attempt_id,operation,
                intent_hash,status,started_ms,updated_ms) VALUES(?,?,?,?,?,?,'started',?,?)""",
                (run['unit_id'],key,run['id'],run['attempt_id'],call['name'],digest,now,now))


def record(store, run, call, status, receipt=None):
    with store.tx() as db:
        if owned(db, run) is None:
            return
        db.execute("""UPDATE action_journal SET status=?,receipt_hash=?,updated_ms=?,effect_status=?
            WHERE unit_id=? AND call_id=? AND attempt_id=?""",
            (status, fingerprint(receipt) if receipt is not None else None, now_ms(),
             'unverified' if status == 'returned' else 'unknown', run['unit_id'],call['id'],run['attempt_id']))


def recover(db):
    db.execute("UPDATE action_journal SET status='unknown' WHERE status='started'")
