"""Durable inbox, coalesced summary jobs and versioned summary heads."""

import hashlib
import json
from time import time
from uuid import uuid4
from unicodedata import normalize

from .preferences import Preferences
from .session_summary import project


class Conflict(ValueError):
    pass


class MemoryService:
    def __init__(self, database):
        self.database = database

    def accept(self, event):
        payload = event.model_dump_json()
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        with self.database.transaction(write=True) as db:
            inserted = db.execute('''INSERT INTO memory_inbox(source,event_id,digest,payload)
                VALUES(?,?,?,?) ON CONFLICT(source,event_id) DO NOTHING''',
                                  (event.source, event.event_id, fingerprint, payload)).rowcount
            if not inserted:
                stored = db.execute("SELECT digest FROM memory_inbox WHERE source=? AND event_id=?",
                                    (event.source, event.event_id)).fetchone()
                if stored['digest'] != fingerprint:
                    raise Conflict('event_conflict')
            if inserted and event.kind in ('interaction.completed', 'summary.rebuild'):
                if event.kind == 'summary.rebuild':
                    db.execute("""INSERT INTO memory_summary_jobs(source,owner,session,target) VALUES(?,?,?,?)
                        ON CONFLICT(source,owner,session) DO UPDATE SET
                        target=CASE WHEN excluded.target>memory_summary_jobs.target THEN excluded.target
                                    ELSE memory_summary_jobs.target END,
                        settled=0,attempts=0,next_at=0,lease=NULL,lease_target=NULL,lease_until=0""",
                               (*event.key(), event.ordinal))
                    db.execute('DELETE FROM memory_session_summaries WHERE source=? AND owner=? AND session=?', event.key())
                    return {'ack': event.event_id, 'duplicate': False}
                db.execute('''INSERT INTO memory_summary_jobs(source,owner,session,target)
                    VALUES(?,?,?,?) ON CONFLICT(source,owner,session) DO UPDATE SET
                        target=excluded.target,
                        attempts=CASE WHEN memory_summary_jobs.attempts>=8 THEN 0 ELSE memory_summary_jobs.attempts END,
                        next_at=CASE WHEN memory_summary_jobs.attempts>=8 THEN 0 ELSE memory_summary_jobs.next_at END
                    WHERE excluded.target>memory_summary_jobs.target''', (*event.key(), event.ordinal))
        return {'ack': event.event_id, 'duplicate': not inserted}

    def claim(self, source):
        with self.database.transaction(write=True) as db:
            now = self._now(db)
            lock = self.database.lock + ' SKIP LOCKED' if self.database.lock else ''
            row = db.execute('''SELECT owner,session,target,attempts FROM memory_summary_jobs
                WHERE source=? AND settled<target AND next_at<=? AND lease_until<=?
                AND attempts<8 ORDER BY next_at, owner, session LIMIT 1''' + lock,
                             (source, now, now)).fetchone()
            if not row:
                return None
            lease = uuid4().hex
            key = (source, row['owner'], row['session'])
            db.execute('''UPDATE memory_summary_jobs SET lease=?,lease_until=?,lease_target=target,attempts=attempts+1
                WHERE source=? AND owner=? AND session=?''', (lease, now+120, *key))
            return dict(source=source, owner=row['owner'], session=row['session'], target=row['target'],
                        attempt=row['attempts'] + 1,
                        lease=lease, summary=self._read(db, key))

    def read(self, scope):
        with self.database.transaction() as db:
            summary = self._read(db, scope.key())
        if summary and summary.get('schema_version') == 2 and getattr(scope, 'query', None) is not None:
            return project(summary, scope.query, 4600)
        return summary

    def search(self, request):
        terms = _search_text(request.query).split()
        items = []
        with self.database.transaction() as db:
            if 'preference' in request.kinds:
                for row in Preferences.read_for(db, (request.source, request.owner)):
                    if row['value'] is not None:
                        items.append({'kind': 'preference', 'field': row['name'],
                                      'text': row['value'], 'version': row['version']})
            if 'summary' in request.kinds and (summary := self._read(db, request.key())):
                refs = dict(kind='summary', version=summary['version'], covered_ordinal=summary['covered_ordinal'])
                for entry in summary.get('entries', []):
                    items.append(dict(refs, field=entry['kind'], text=entry['text'], message_ids=entry['message_ids']))
                for topic in summary.get('topics', []):
                    topic_ref = dict(refs, topic_id=topic['topic_id'], topic_title=topic['title'])
                    items.append(dict(topic_ref, field='topic', text=topic['overview'], message_ids=topic['message_ids']))
                    items.extend(dict(topic_ref, field=item['kind'], text=item['text'], status=item['status'],
                                      message_ids=item['message_ids']) for item in topic['items']
                                 if item['status'] != 'superseded')
                items.extend(dict(refs, field=item['kind'], text=item['text'], status=item['status'],
                                  message_ids=item['message_ids']) for item in summary.get('session_constraints', [])
                             if item['status'] != 'superseded')
        hits = []
        for item in items:
            text = _search_text(f"{item['field']} {item.get('topic_title', '')} {item['text']}")
            if all(term in text for term in terms):
                hits.append(item)
        return hits[:request.limit]

    @staticmethod
    def _read(db, key):
        row = db.execute('''SELECT body FROM memory_session_summaries
            WHERE source=? AND owner=? AND session=?''', key).fetchone()
        return json.loads(row['body']) if row else None

    def settle(self, request):
        key = request.key()
        with self.database.transaction(write=True) as db:
            row = db.execute('''SELECT * FROM memory_summary_jobs
                WHERE source=? AND owner=? AND session=?''' + self.database.lock, key).fetchone()
            now = self._now(db)
            if not row or row['lease'] != request.lease or row['lease_target'] != request.target or row['lease_until'] <= now:
                raise Conflict('stale_lease')
            if request.action == 'retry':
                db.execute('''UPDATE memory_summary_jobs SET next_at=?,lease=NULL,lease_until=0
                    WHERE source=? AND owner=? AND session=?''', (now+min(300, 2**row['attempts']), *key))
                return
            if summary := request.summary:
                previous = self._read(db, key)
                if summary.version != (previous['version']+1 if previous else 1) or (
                    previous and summary.covered_ordinal <= previous['covered_ordinal']
                ):
                    raise Conflict('stale_summary')
                db.execute('''INSERT INTO memory_session_summaries(source,owner,session,covered_ordinal,version,body)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(source,owner,session) DO UPDATE SET
                        covered_ordinal=excluded.covered_ordinal,version=excluded.version,body=excluded.body''',
                           (*key, summary.covered_ordinal, summary.version, summary.model_dump_json()))
            settled = row['settled'] if request.more else request.target
            db.execute('''UPDATE memory_summary_jobs SET settled=?,attempts=0,next_at=0,lease=NULL,lease_until=0
                WHERE source=? AND owner=? AND session=?''', (settled, *key))

    def _now(self, db):
        if self.database.dsn:
            return float(db.execute('SELECT extract(epoch from clock_timestamp()) AS now').fetchone()['now'])
        return time()


def _search_text(text):
    return normalize('NFKC', text).casefold()
