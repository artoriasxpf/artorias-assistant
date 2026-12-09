"""Versioned user preferences. A forgotten key retains only its tombstone."""

import hashlib
import json


class Conflict(ValueError):
    pass


class Preferences:
    def __init__(self, database):
        self.database = database

    @staticmethod
    def migrate(db):
        db.execute('''CREATE TABLE IF NOT EXISTS memory_preferences (
            source TEXT NOT NULL, owner TEXT NOT NULL, name TEXT NOT NULL,
            version BIGINT NOT NULL, source_order BIGINT NOT NULL, value TEXT,
            PRIMARY KEY (source,owner,name)
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS memory_preference_requests (
            source TEXT NOT NULL, owner TEXT NOT NULL, request_id TEXT NOT NULL,
            digest TEXT NOT NULL, version BIGINT NOT NULL DEFAULT 0,
            PRIMARY KEY (source,owner,request_id)
        )''')

    def read(self, scope):
        with self.database.transaction() as db:
            return self.read_for(db, scope.key())

    @staticmethod
    def read_for(db, key):
        rows = db.execute('''SELECT name,value,version FROM memory_preferences
            WHERE source=? AND owner=? AND version>0 ORDER BY name''', key).fetchall()
        return [dict(row) for row in rows]

    def command(self, command):
        key = (*command.key(), command.name)
        request = (*command.key(), command.request_id)
        fingerprint = hashlib.sha256(json.dumps(
            [command.name, command.action, command.value, command.source_order], ensure_ascii=False,
        ).encode()).hexdigest()
        with self.database.transaction(write=True) as db:
            inserted = db.execute('''INSERT INTO memory_preference_requests(source,owner,request_id,digest)
                VALUES(?,?,?,?) ON CONFLICT(source,owner,request_id) DO NOTHING''',
                                  (*request, fingerprint)).rowcount
            if not inserted:
                previous = db.execute('''SELECT digest,version FROM memory_preference_requests
                    WHERE source=? AND owner=? AND request_id=?''', request).fetchone()
                if previous['digest'] != fingerprint:
                    raise Conflict('request_conflict')
                current = self._head(db, key)
                return {'version': previous['version'], 'superseded': current['version'] != previous['version']}

            db.execute('''INSERT INTO memory_preferences(source,owner,name,version,source_order,value)
                VALUES(?,?,?,0,0,NULL) ON CONFLICT(source,owner,name) DO NOTHING''', key)
            current = self._head(db, key, self.database.lock)
            if command.source_order <= current['source_order']:
                raise Conflict('stale_source')
            if command.expected_version != current['version']:
                raise Conflict('stale_version')
            if command.action == 'remember' and current['value'] is not None and current['value'] != command.value:
                raise Conflict('correction_required')
            if command.action == 'correct' and current['value'] is None:
                raise Conflict('missing_preference')
            version = current['version'] + 1
            db.execute('''UPDATE memory_preferences SET version=?,source_order=?,value=?
                WHERE source=? AND owner=? AND name=?''', (version, command.source_order, command.value, *key))
            db.execute('''UPDATE memory_preference_requests SET version=?
                WHERE source=? AND owner=? AND request_id=?''', (version, *request))
            return {'version': version, 'superseded': False}

    @staticmethod
    def _head(db, key, lock=''):
        return db.execute('''SELECT value,source_order,version FROM memory_preferences
            WHERE source=? AND owner=? AND name=?''' + lock, key).fetchone()
