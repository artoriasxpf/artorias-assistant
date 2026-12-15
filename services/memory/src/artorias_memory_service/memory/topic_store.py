"""Session heads and their independently updatable topic rows."""
import json

from ..engine.tokenizer import Tokenizer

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
    db.execute("""CREATE INDEX IF NOT EXISTS memory_topics_page
        ON memory_session_topics(source,owner,session,COALESCE(updated_at,'') DESC,updated_ordinal DESC,topic_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS memory_topic_terms (
        source TEXT NOT NULL, owner TEXT NOT NULL, session TEXT NOT NULL,
        term TEXT NOT NULL, topic_id TEXT NOT NULL,
        PRIMARY KEY(source,owner,session,term,topic_id))""")
    db.execute("""CREATE INDEX IF NOT EXISTS memory_topic_terms_by_topic
        ON memory_topic_terms(source,owner,session,topic_id)""")
    db.execute('CREATE TABLE IF NOT EXISTS memory_topic_index_versions (version INTEGER PRIMARY KEY)')
    if not db.execute('SELECT 1 FROM memory_topic_index_versions WHERE version=1').fetchone():
        for row in db.execute("""SELECT source,owner,session,topic_id,title,overview,items
                                 FROM memory_session_topics"""):
            topic = dict(row, items=json.loads(row['items']))
            index_topic(db, tuple(row[k] for k in ('source', 'owner', 'session')), topic)
        db.execute('INSERT INTO memory_topic_index_versions(version) VALUES (1)')
    for row in db.execute("""SELECT source,owner,session,body FROM memory_session_summaries
                             WHERE body LIKE '%"topics"%'""").fetchall():
        data = json.loads(row['body'])
        if data.get('schema_version') == 2 and 'topics' in data:
            save(db, tuple(row[k] for k in ('source', 'owner', 'session')), data)


def index_topic(db, key, topic):
    index_key = (*key, topic['topic_id'])
    db.execute('DELETE FROM memory_topic_terms WHERE ' + SCOPE + ' AND topic_id=?', index_key)
    fields = [topic['title'], topic['overview']]
    fields.extend(item['text'] for item in topic['items'] if item['status'] != 'superseded')
    terms = sorted(set(Tokenizer().tokenize(' '.join(fields), for_index=True)))
    for start in range(0, len(terms), 100):
        batch = terms[start:start + 100]
        db.execute('INSERT INTO memory_topic_terms(source,owner,session,topic_id,term) VALUES ' +
                   ','.join(['(?,?,?,?,?)'] * len(batch)),
                   tuple(value for term in batch for value in (*index_key, term)))


def delete(db, key, *, topic_id=None):
    where = SCOPE
    if topic_id is not None:
        where += ' AND topic_id=?'
        key = (*key, topic_id)
    db.execute('DELETE FROM memory_topic_terms WHERE ' + where, key)
    db.execute('DELETE FROM memory_session_topics WHERE ' + where, key)


# Explicit NULL placement keeps ordering consistent across databases.
NEWEST = "COALESCE(updated_at,'') DESC,updated_ordinal DESC,topic_id"


def ranked_topics(db, key, query, cutoff):
    # Bound the number of topic bodies read even if a keyword matches every topic.
    limit = 32
    active = rows(db, key, ' AND updated_at>=?', (cutoff,), f'{NEWEST} LIMIT {limit}')
    terms = sorted(set(Tokenizer().tokenize(query, for_index=True)))
    archived = ' AND (updated_at<? OR updated_at IS NULL)'
    hits = []
    # Bound SQL parameters while considering every token in the input.
    for start in range(0, len(terms), 200):
        batch = terms[start:start + 200]
        placeholders = ','.join('?' for _ in batch)
        clause = f' AND topic_id IN (SELECT topic_id FROM memory_topic_terms WHERE {SCOPE} AND term IN ({placeholders}))'
        hits.extend(db.execute(
            'SELECT topic_id,updated_at,updated_ordinal FROM memory_session_topics WHERE ' +
            SCOPE + archived + clause + f' ORDER BY {NEWEST} LIMIT ?', (*key, cutoff, *key, *batch, limit),
        ).fetchall())
    unique_hits = {topic['topic_id']: topic for topic in hits}
    ranked = sorted(unique_hits.values(), key=lambda topic: (
        topic['updated_at'] or '', topic['updated_ordinal']), reverse=True)[:limit]
    matched = []
    if ranked:
        placeholders = ','.join('?' for _ in ranked)
        matched = rows(db, key, f' AND topic_id IN ({placeholders})',
                       tuple(topic['topic_id'] for topic in ranked), NEWEST)
    recent = rows(db, key, archived, (cutoff,), f'{NEWEST} LIMIT {limit}')
    return list({topic['topic_id']: topic for topic in [*active, *matched, *recent]}.values())


def rows(db, key, clause='', params=(), order='created_ordinal,topic_id'):
    records = db.execute("""SELECT topic_id,title,overview,message_ids,items,started_at,updated_at,
        created_ordinal,updated_ordinal FROM memory_session_topics WHERE """ + SCOPE +
        clause + ' ORDER BY ' + order, (*key, *params))
    return [dict(row, items=json.loads(row['items']), message_ids=json.loads(row['message_ids'])) for row in records]


def page(db, key, offset, limit):
    data = read(db, key, head_only=True)
    if not data or data.get('schema_version') != 2:
        return data, None
    candidates = rows(db, key, params=(limit + 1, offset), order=NEWEST + ' LIMIT ? OFFSET ?')
    data['topics'] = candidates[:limit]
    return data, offset + limit if len(candidates) > limit else None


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
    data['topics'] = rows(db, key, clause, (cutoff,) if cutoff else ())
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
        index_topic(db, key, topic)
    for topic_id in old:
        delete(db, key, topic_id=topic_id)
