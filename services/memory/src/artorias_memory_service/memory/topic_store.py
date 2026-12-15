"""Session heads and their independently updatable topic rows."""
import json

SCOPE = 'source=? AND owner=? AND session=?'


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS memory_session_topics (
        source TEXT NOT NULL, owner TEXT NOT NULL, session TEXT NOT NULL, topic_id TEXT NOT NULL,
        title TEXT NOT NULL, overview TEXT NOT NULL, message_ids TEXT NOT NULL, items TEXT NOT NULL,
        started_at TEXT, updated_at TEXT, created_ordinal BIGINT, updated_ordinal BIGINT NOT NULL,
        PRIMARY KEY(source,owner,session,topic_id),
        FOREIGN KEY(source,owner,session) REFERENCES memory_session_summaries(source,owner,session)
        ON DELETE CASCADE)""")
    db.execute("""CREATE INDEX IF NOT EXISTS memory_topics_time
        ON memory_session_topics(source,owner,session,updated_at DESC)""")
    for row in db.execute("""SELECT source,owner,session,body FROM memory_session_summaries
                             WHERE body LIKE '%"topics"%'""").fetchall():
        data = json.loads(row['body'])
        if data.get('schema_version') == 2 and 'topics' in data:
            save(db, tuple(row[k] for k in ('source', 'owner', 'session')), data)


def read(db, key, *, head_only=False, cutoff=None):
    row = db.execute('SELECT body FROM memory_session_summaries WHERE ' + SCOPE, key).fetchone()
    if not row:
        return None
    data = json.loads(row['body'])
    if data.get('schema_version') != 2:
        return data
    data['topics'] = []
    if head_only:
        return data
    clause = ' AND updated_at>=?' if cutoff else ''
    rows = db.execute('''SELECT topic_id,title,overview,message_ids,items,started_at,updated_at,
                         created_ordinal,updated_ordinal FROM memory_session_topics WHERE ''' + SCOPE +
                      clause + ' ORDER BY created_ordinal,topic_id', (*key, cutoff) if cutoff else key)
    for row in rows:
        data['topics'].append(dict(row, items=json.loads(row['items']), message_ids=json.loads(row['message_ids'])))
    return data


def save(db, key, summary, previous=None):
    head = dict(summary)
    topics = head.pop('topics', [])
    old = {t['topic_id']: t for t in (previous or {}).get('topics', [])}
    db.execute("""INSERT INTO memory_session_summaries(source,owner,session,covered_ordinal,version,body)
        VALUES(?,?,?,?,?,?) ON CONFLICT(source,owner,session) DO UPDATE SET
        covered_ordinal=excluded.covered_ordinal,version=excluded.version,body=excluded.body""",
               (*key, head['covered_ordinal'], head['version'], json.dumps(head, ensure_ascii=False)))
    for topic in topics:
        if old.pop(topic['topic_id'], None) == topic:
            continue
        db.execute("""INSERT INTO memory_session_topics
            (source,owner,session,topic_id,title,overview,message_ids,items,started_at,updated_at,
             created_ordinal,updated_ordinal) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source,owner,session,topic_id) DO UPDATE SET
            title=excluded.title,overview=excluded.overview,message_ids=excluded.message_ids,
            items=excluded.items,started_at=excluded.started_at,updated_at=excluded.updated_at,
            created_ordinal=excluded.created_ordinal,updated_ordinal=excluded.updated_ordinal""",
            (*key, topic['topic_id'], topic['title'], topic['overview'], json.dumps(topic['message_ids']),
             json.dumps(topic['items'], ensure_ascii=False), topic.get('started_at'), topic.get('updated_at'),
             topic.get('created_ordinal'), topic['updated_ordinal']))
    for topic_id in old:
        db.execute('DELETE FROM memory_session_topics WHERE ' + SCOPE + ' AND topic_id=?', (*key, topic_id))
