"""Run against an expendable PostgreSQL database using ARTORIAS_TEST_POSTGRES_DSN."""
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest


@pytest.fixture
def connections():
    dsn = os.environ.get('ARTORIAS_TEST_POSTGRES_DSN')
    if not dsn:
        pytest.skip('ARTORIAS_TEST_POSTGRES_DSN not configured')
    import psycopg
    from psycopg import sql
    schema = sql.Identifier('test_artorias_' + uuid4().hex)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(schema))
        try:
            with psycopg.connect(dsn, autocommit=True) as a, psycopg.connect(dsn, autocommit=True) as b:
                for conn in (a, b):
                    conn.execute(sql.SQL('SET search_path TO {}').format(schema))
                yield a, b
        finally:
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(schema))


def test_core_migration_is_atomic_and_repeatable(connections):
    from artorias_runtime.storage.postgres import migrate
    a, b = connections
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(migrate, [a,b]))
    assert a.execute('SELECT version FROM artorias_schema_migrations ORDER BY version').fetchall() == [('001_core.sql',),('002_tasks_and_units.sql',)]
    a.execute("UPDATE artorias_schema_migrations SET digest='changed'")
    with pytest.raises(RuntimeError, match='内容不一致'):
        migrate(b)


def test_session_event_cursor_cannot_skip_an_uncommitted_event(connections):
    from artorias_runtime.storage.postgres import migrate
    import psycopg
    a, b = connections
    migrate(a)
    a.execute("INSERT INTO sessions(id) VALUES ('one'),('two')")
    insert = "INSERT INTO events(session,kind,payload) VALUES (%s,'progress','{}') RETURNING seq"
    b.execute("SET lock_timeout = '300ms'")
    with a.transaction():
        first = a.execute(insert, ('one',)).fetchone()[0]
        other = b.execute(insert, ('two',)).fetchone()[0]
        with pytest.raises(psycopg.errors.LockNotAvailable):
            b.execute(insert, ('one',))
        assert b.execute("SELECT seq FROM events WHERE session='one'").fetchall() == []
    second = b.execute(insert, ('one',)).fetchone()[0]
    assert first < other < second
    assert b.execute("SELECT seq FROM events WHERE session='one' AND seq>%s",(first,)).fetchall() == [(second,)]
