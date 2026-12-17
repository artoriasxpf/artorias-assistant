"""Local-only CUA receipts. Never persist entered text or page content here."""

import json
import time

from artorias_runtime.permissions import fingerprint
from artorias_shared.cua import ControlStopped


def install(store):
    with store.tx() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS cua_batches (
              unit_id TEXT NOT NULL, call_id TEXT NOT NULL, intent TEXT NOT NULL,
              status TEXT NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(unit_id,call_id));
            CREATE TABLE IF NOT EXISTS cua_actions (
              unit_id TEXT NOT NULL, call_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
              operation TEXT NOT NULL, execution_status TEXT NOT NULL,
              effect_status TEXT NOT NULL, reason TEXT, revision INTEGER,
              PRIMARY KEY(unit_id,call_id,ordinal));
            CREATE TABLE IF NOT EXISTS cua_grants (
              unit_id TEXT NOT NULL, scope_hash TEXT NOT NULL, expires REAL NOT NULL,
              remaining INTEGER NOT NULL, capabilities TEXT NOT NULL, PRIMARY KEY(unit_id,scope_hash));
        """)


def recover(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cua_batches'").fetchone():
        db.execute("DELETE FROM cua_grants")
        db.execute("UPDATE cua_batches SET status='interrupted' WHERE status='active'")
        db.execute("""UPDATE cua_actions SET reason='restart_unknown'
                      WHERE execution_status='unknown' AND reason IS NULL""")


class Journal:
    def __init__(self, store, unit, call, plan, scope):
        if not call:
            raise ValueError("Missing CUA tool call ID")
        self.store, self.key = store, (unit, call)
        self.plan = plan
        self.intent = fingerprint([scope, plan.model_dump()])
        # Hash each capability independently. A later subset on the same nodes is covered.
        document = {k: v for k, v in scope.items() if k not in ("bindings", "actions")}
        self.capabilities = set()
        for step in plan.actions:
            args = step.model_dump(exclude={"element_ref"})
            node = scope["bindings"][step.element_ref] if step.element_ref else None
            self.capabilities.add(fingerprint([document, node, args]))
        self.grant = (unit, fingerprint(sorted(self.capabilities)))

    def approved(self):
        rows = self.store.query(
            "SELECT scope_hash,capabilities FROM cua_grants WHERE unit_id=? AND expires>? AND remaining>=?",
            (self.key[0], time.time(), len(self.plan.actions)),
        )
        for row in rows:
            if self.capabilities.issubset(json.loads(row["capabilities"])):
                self.grant = (self.key[0], row["scope_hash"])
                return True
        return False

    def start(self, fresh):
        with self.store.tx() as db:
            if not db.execute(
                "INSERT OR IGNORE INTO cua_batches(unit_id,call_id,intent,status,cursor) VALUES(?,?,?,'active',0)",
                (*self.key, self.intent),
            ).rowcount:
                raise ControlStopped("duplicate_call", "Reconcile the original batch.")
            if fresh:
                db.execute(
                    "INSERT OR REPLACE INTO cua_grants(unit_id,scope_hash,expires,remaining,capabilities) VALUES(?,?,?,20,?)",
                    (*self.grant, time.time() + 600, json.dumps(sorted(self.capabilities))),
                )
            db.executemany(
                "INSERT INTO cua_actions(unit_id,call_id,ordinal,operation,execution_status,effect_status,reason,revision) VALUES(?,?,?,?,'not_executed','not_attempted',NULL,NULL)",
                [(*self.key, i, step.op) for i, step in enumerate(self.plan.actions)],
            )

    def dispatch(self, i):
        # A crash after commit is ambiguous, even if the device never returned.
        with self.store.tx() as db:
            if not db.execute(
                """UPDATE cua_grants SET remaining=remaining-1
                  WHERE unit_id=? AND scope_hash=? AND remaining>0 AND expires>?""",
                (*self.grant, time.time()),
            ).rowcount:
                raise ControlStopped("grant_expired", "Request a new scope.")
            if not db.execute(
                """UPDATE cua_actions SET execution_status='unknown',effect_status='unknown'
                  WHERE unit_id=? AND call_id=? AND ordinal=? AND execution_status='not_executed'
                  AND EXISTS (SELECT 1 FROM cua_batches WHERE unit_id=? AND call_id=?
                              AND cursor=? AND status='active')""",
                (*self.key, i, *self.key, i),
            ).rowcount:
                raise ValueError("Invalid batch cursor")

    def confirm(self, i, revision):
        with self.store.tx() as db:
            db.execute(
                """UPDATE cua_actions SET execution_status='succeeded',effect_status='verified',
                       revision=? WHERE unit_id=? AND call_id=? AND ordinal=?""",
                (revision, *self.key, i),
            )
            db.execute(
                """UPDATE cua_batches SET cursor=?,status=? WHERE unit_id=? AND call_id=?""",
                (i + 1, "completed" if i + 1 == len(self.plan.actions) else "active", *self.key),
            )

    def stop(self, i, phase, reason):
        with self.store.tx() as db:
            db.execute(
                """UPDATE cua_actions SET execution_status=?,reason=?
                       WHERE unit_id=? AND call_id=? AND ordinal=?""",
                (phase, reason, *self.key, i),
            )
            db.execute("UPDATE cua_batches SET status='interrupted' WHERE unit_id=? AND call_id=?", self.key)
            db.execute("DELETE FROM cua_grants WHERE unit_id=?", self.key[:1])
