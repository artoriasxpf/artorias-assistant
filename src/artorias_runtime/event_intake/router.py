"""Deterministic subscription routing, no model calls or runtime-specific branches."""


class EventRouter:
    @staticmethod
    def subscriptions(db, owner, event_type, topic):
        return db.execute("""SELECT id FROM automation_rules
            WHERE owner=? AND enabled=1 AND trigger_kind='event'
            AND event_type=? AND event_topic=? ORDER BY rowid""",
                          (owner, event_type, topic)).fetchall()
