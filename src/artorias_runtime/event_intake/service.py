"""Shared durable ingress; callers pass the same transaction as their enqueue/receipt."""
import hashlib
import json
import time

from artorias_shared.identity import principal
from artorias_shared.ids import uid
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from .router import EventRouter


def canonical(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


class EventIntake:
    def __init__(self, store, profile, *, multi_user=False, clock=time.time):
        self.store, self.profile = store, profile
        self.multi_user, self.clock = multi_user, clock
        with store.tx() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS event_inbox(
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, source TEXT NOT NULL,
                event_type TEXT NOT NULL, scope TEXT NOT NULL, event_key TEXT NOT NULL,
                payload TEXT NOT NULL, observed_at BIGINT NOT NULL,
                UNIQUE(owner,source,event_type,scope,event_key));
            CREATE TABLE IF NOT EXISTS event_deliveries(
                event_id TEXT NOT NULL, target_kind TEXT NOT NULL, target_id TEXT NOT NULL,
                status TEXT NOT NULL, session_id TEXT, run_id TEXT, error TEXT,
                PRIMARY KEY(event_id,target_kind,target_id));
            CREATE INDEX IF NOT EXISTS event_delivery_pending ON event_deliveries(status,target_kind);
            CREATE INDEX IF NOT EXISTS event_inbox_owner ON event_inbox(owner,observed_at);
            """)

    def actor(self):
        owner = principal.get() if self.multi_user else ''
        if self.multi_user and not owner:
            raise PermissionError('Missing event user')
        return owner

    @staticmethod
    def require_session(db, sid, owner):
        row = db.execute("""SELECT s.id,COALESCE(o.principal,'') AS owner
            FROM sessions s LEFT JOIN session_owners o ON o.session=s.id WHERE s.id=?""", (sid,)).fetchone()
        if not row or row['owner'] != owner:
            raise KeyError(sid)

    def record(self, db, *, owner, event_type, scope, key, payload, ingress='internal'):
        entry = self.profile.require(event_type, ingress)
        body = canonical(payload)
        if ingress == 'authenticated' and len(body.encode('utf-8')) > 4096:
            raise ValueError('事件内容超过 4096 字节')
        prior = db.execute("""SELECT id,payload FROM event_inbox
            WHERE owner=? AND source=? AND event_type=? AND scope=? AND event_key=?""",
                           (owner,entry.source,event_type,scope,key)).fetchone()
        if prior:
            if prior['payload'] != body:
                raise ValueError('事件幂等键已用于不同内容')
            return prior['id'], False
        eid = uid()
        db.execute("""INSERT INTO event_inbox(id,owner,source,event_type,scope,event_key,payload,observed_at)
            VALUES(?,?,?,?,?,?,?,?)""",
                   (eid,owner,entry.source,event_type,scope,key,body,int(self.clock())))
        return eid, True

    @staticmethod
    def target(db, eid, kind, target):
        db.execute("""INSERT INTO event_deliveries(event_id,target_kind,target_id,status)
            VALUES(?,?,?,'pending') ON CONFLICT(event_id,target_kind,target_id) DO NOTHING""",
                   (eid,kind,target))

    @staticmethod
    def finish(db, eid, kind, target, *, status='dispatched', session=None, run=None, error=None):
        db.execute("""UPDATE event_deliveries SET status=?,session_id=?,run_id=?,error=?
            WHERE event_id=? AND target_kind=? AND target_id=? AND status='pending'""",
                   (status,session,run,error,eid,kind,target))

    def message(self, session, text, key):
        owner = self.actor()
        with self.store.snapshot() as db:
            self.require_session(db,session,owner)
        WorkspaceCatalog(self.store).current(session)
        with self.store.tx() as db:
            self.require_session(db,session,owner)
            # Actual user text lives in messages/runs; inbox holds only its identity.
            eid,_ = self.record(db, owner=owner,event_type='message.received',scope=session,key=key,
                                payload={'text_sha256':hashlib.sha256(text.encode()).hexdigest()})
            self.target(db,eid,'session',session)
            result = self.store.enqueue(db,session,text,key)
            self.finish(db,eid,'session',session,session=session,run=result['id'])
            return result

    def accept(self, event):
        owner = self.actor()
        with self.store.tx() as db:
            eid,new = self.record(db,owner=owner,event_type=event.event_type,scope=event.topic,
                                  key=event.event_key,payload=event.payload,ingress='authenticated')
            if new:
                for row in EventRouter.subscriptions(db,owner,event.event_type,event.topic):
                    self.target(db,eid,'automation',row['id'])
            return self._receipt(db,eid,owner)

    @staticmethod
    def _receipt(db, eid, owner):
        row = db.execute("""SELECT id,event_type,source,scope,event_key,observed_at FROM event_inbox
            WHERE id=? AND owner=?""", (eid,owner)).fetchone()
        if not row:
            raise KeyError(eid)
        return {**dict(row), 'deliveries': [dict(d) for d in db.execute("""SELECT target_kind,target_id,
            status,session_id,run_id,error FROM event_deliveries WHERE event_id=? ORDER BY rowid""",(eid,))]}

    def receipt(self, eid):
        with self.store.snapshot() as db:
            return self._receipt(db,eid,self.actor())
