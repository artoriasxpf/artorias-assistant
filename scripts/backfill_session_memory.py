#!/usr/bin/env python3
"""Backfill completed conversation turns for one session without changing its summary cursor."""
import argparse
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
from time import time
from uuid import uuid4

from dotenv import load_dotenv

from artorias_cloud_app.config import open_cloud_store
from artorias_runtime.integrations.memory.sources import ScopeResolver, enabled, publish
from artorias_runtime.scheduler.ownership import sqlite_scheduler_owner


@contextmanager
def existing_database(path, dsn, schema, *, lock_summary_jobs=False):
    if dsn:
        from psycopg import connect
        from artorias_runtime.storage.postgres.store import Connection, row_factory

        with connect(dsn, options=f'-c search_path={schema},public', row_factory=row_factory) as conn:
            if lock_summary_jobs:
                conn.execute("SET LOCAL lock_timeout = '5s'")
                conn.execute('LOCK TABLE memory_summary_jobs IN SHARE ROW EXCLUSIVE MODE')
            else:
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            yield Connection(conn)
        return

    mode = 'rw' if lock_summary_jobs else 'ro'
    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode={mode}', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN IMMEDIATE' if lock_summary_jobs else 'BEGIN')
        yield db


def backfill(db, memory, session, *, apply=False, rebuild=False):
    scope = ScopeResolver.session(db, session)
    key = (scope['source'], scope['owner'], scope['session'])
    job = memory.execute("""SELECT j.target,j.lease_until,s.covered_ordinal
        FROM memory_summary_jobs j LEFT JOIN memory_session_summaries s
        ON s.source=j.source AND s.owner=j.owner AND s.session=j.session
        WHERE j.source=? AND j.owner=? AND j.session=?""", key).fetchone()
    old = [dict(row) for row in db.execute("""SELECT ordinal,run,user_message_id,final_message_id,accepted_order
        FROM interaction_commits WHERE session=? ORDER BY ordinal""", (session,)).fetchall()]
    if old and not job:
        raise ValueError('未在指定 Memory 数据库找到该会话的任务，请核对数据库或先让 Runtime 投递已有事件')
    covered = (job['covered_ordinal'] or 0) if job else 0
    if (job and job['target'] > len(old)) or [row['ordinal'] for row in old] != list(range(1, len(old) + 1)):
        raise ValueError('Runtime 和 Memory 的回合编号不一致')
    if covered > len(old):
        raise ValueError('现有摘要游标超出了 Runtime 的回合范围')

    missing = [dict(row) for row in db.execute("""
        SELECT r.id AS run,u.id AS user_message_id,a.id AS final_message_id,u.rowid AS accepted_order
        FROM runs r
        JOIN messages u ON u.id=(
            SELECT id FROM messages WHERE session=r.session AND run=r.id AND role='user' ORDER BY rowid LIMIT 1)
        JOIN messages a ON a.id=(
            SELECT id FROM messages WHERE session=r.session AND run=r.id AND role='assistant' ORDER BY rowid DESC LIMIT 1)
        WHERE r.session=? AND r.status='completed'
        AND NOT EXISTS (SELECT 1 FROM memory_command_runs c WHERE c.run=r.id)
        AND NOT EXISTS (SELECT 1 FROM interaction_commits c WHERE c.run=r.id)
    """, (session,)).fetchall()]
    if apply and missing:
        if job and job['lease_until'] > time():
            raise ValueError('摘要任务仍持有租约，请等待该任务结束或租约到期后重试')
        # Only reorder the suffix. Memory still uses the original ordinal-to-message mapping for its summary.
        tail = sorted([*old[covered:], *missing], key=lambda row: row['accepted_order'])
        db.execute('UPDATE interaction_commits SET ordinal=ordinal+? WHERE session=? AND ordinal>?',
                   (len(old) + len(missing), session, covered))
        for ordinal, row in enumerate(tail, covered + 1):
            if 'ordinal' in row:
                db.execute('UPDATE interaction_commits SET ordinal=? WHERE run=?', (ordinal, row['run']))
            else:
                db.execute("""INSERT INTO interaction_commits
                    (session,ordinal,run,user_message_id,final_message_id,accepted_order) VALUES(?,?,?,?,?,?)""",
                    (session, ordinal, row['run'], row['user_message_id'], row['final_message_id'], row['accepted_order']))
        target = len(old) + len(missing)
        if not rebuild:
            # Older event IDs already refer to their original payloads, so notify Memory with a new ID.
            publish(db, session, 'interaction.completed', tail[-1]['run'], version=f'backfill:{target}', ordinal=target)
    if apply and rebuild and (old or missing):
        last = db.execute('SELECT run,ordinal FROM interaction_commits WHERE session=? ORDER BY ordinal DESC LIMIT 1',
                          (session,)).fetchone()
        publish(db, session, 'summary.rebuild', last['run'], version=uuid4().hex, ordinal=last['ordinal'])
    return len(missing), covered


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--session', help='Runtime session ID')
    selection.add_argument('--all-sessions', action='store_true', help='Process every session in this Runtime database')
    parser.add_argument('--data', type=Path, help='Runtime data directory (ARTORIAS_DATA or ./data)')
    parser.add_argument('--memory-db', type=Path, help='Existing SQLite summary database, for local Memory')
    parser.add_argument('--apply', action='store_true', help='Write missing commits and queue summarization')
    parser.add_argument('--rebuild-summary', action='store_true', help='Reset the summary head and replay from ordinal 1')
    args = parser.parse_args()
    path = (args.data or Path(os.getenv('ARTORIAS_DATA', 'data'))).resolve() / 'app.sqlite'
    runtime_dsn = os.getenv('ARTORIAS_POSTGRES_DSN')
    memory_dsn = None if args.memory_db else os.getenv('ARTORIAS_MEMORY_DSN')
    index = Path(os.getenv('ARTORIAS_MEMORY_INDEX_DB') or path.parent / 'search' / 'search.sqlite')
    memory_path = args.memory_db or Path(os.getenv('ARTORIAS_MEMORY_DB') or index.with_name('memory.sqlite'))
    if not runtime_dsn and not path.is_file():
        parser.error(f'找不到 Runtime 数据库：{path}')
    if not memory_dsn and not memory_path.is_file():
        parser.error(f'找不到 Memory 数据库：{memory_path}，请指定 --memory-db 或 ARTORIAS_MEMORY_DSN')
    if args.apply and not enabled():
        parser.error('请先设置 ARTORIAS_MEMORY_ENABLED=1')

    def process(db, memory):
        sessions = [args.session] if args.session else [row['id'] for row in db.execute('''SELECT s.id FROM sessions s
            WHERE EXISTS (SELECT 1 FROM runs r WHERE r.session=s.id AND r.status='completed')''').fetchall()]
        for session in sessions:
            missing, covered = backfill(db, memory, session, apply=args.apply, rebuild=args.rebuild_summary)
            yield session, missing, covered

    try:
        if args.apply:
            store = open_cloud_store(path)
            with sqlite_scheduler_owner(store), existing_database(
                memory_path, memory_dsn, 'artorias_memory', lock_summary_jobs=True,
            ) as memory, store.tx() as db:
                results = list(process(db, memory))
        else:
            with existing_database(path, runtime_dsn, 'artorias_runtime') as db, existing_database(
                memory_path, memory_dsn, 'artorias_memory',
            ) as memory:
                results = list(process(db, memory))
    except (KeyError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f'{error}\n')
    for session, missing, covered in results:
        print(f"{session} {'已回填' if args.apply else '可回填'} {missing} 轮，原摘要覆盖到第 {covered} 轮")
    if args.rebuild_summary and args.apply:
        print('Runtime 启动后将投递摘要重建事件')


if __name__ == '__main__':
    main()
