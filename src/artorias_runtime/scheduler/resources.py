"""Device resource reservations with generation fencing.

Expiration is a signal to reconcile ownership; it does not prove an external
operation stopped. Only a confirmed owner can renew or release a reservation.
"""
from .waits import now_ms


def acquire(store, resource, holder, ttl_ms):
    with store.tx() as db:
        row = db.execute('SELECT * FROM resource_leases WHERE resource=?', (resource,)).fetchone()
        if row and row['holder'] not in (None, holder):
            return None
        generation = (row['generation'] if row else 0) + int(not row or row['holder'] is None)
        db.execute("""INSERT INTO resource_leases(resource,holder,generation,expires_ms)
            VALUES(?,?,?,?) ON CONFLICT(resource) DO UPDATE SET
            holder=excluded.holder,generation=excluded.generation,expires_ms=excluded.expires_ms""",
            (resource, holder, generation, now_ms() + ttl_ms))
        return generation


def valid(store, resource, holder, generation):
    return bool(store.query("""SELECT 1 FROM resource_leases WHERE resource=?
        AND holder=? AND generation=? AND expires_ms>?""", (resource, holder, generation, now_ms())))


def release(store, resource, holder, generation):
    with store.tx() as db:
        return bool(db.execute("""UPDATE resource_leases SET holder=NULL,expires_ms=0
            WHERE resource=? AND holder=? AND generation=?""", (resource, holder, generation)).rowcount)


def release_holder(store, holder):
    """Called only after the owning runner confirms a terminal receipt."""
    with store.tx() as db:
        db.execute('UPDATE resource_leases SET holder=NULL,expires_ms=0 WHERE holder=?', (holder,))


def acknowledge_unknown(store, session, execution_id):
    """Explicit user reconciliation of an unknown, already ended execution.

    This releases a reservation only; it neither certifies nor retries an effect.
    """
    with store.tx() as db:
        row = db.execute("""SELECT p.run_id,p.status FROM python_executions p
            WHERE p.id=? AND p.session_id=?""", (execution_id,session)).fetchone()
        if not row:
            raise KeyError(execution_id)
        if row['status'] != 'unknown':
            raise ValueError('仅允许核对状态未知的执行')
        count = db.execute('UPDATE resource_leases SET holder=NULL,expires_ms=0 WHERE holder=?',
                           (execution_id,)).rowcount
        from artorias_runtime.work.repository import event
        event(db, {'id':row['run_id'],'session':session}, 'execution.reconciled_by_user',
              {'execution_id':execution_id,'released':count})
        return {'released':count, 'effect_status':'unknown'}
