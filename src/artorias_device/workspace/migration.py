"""Move local workspace operation records into the device journal offline."""
from contextlib import closing
from pathlib import Path
import sqlite3

from ..storage.journal import SQLiteWorkspaceJournal


WORKSPACE_TABLES = ('workspace_bindings', 'workspace_operations', 'changes', 'resource_changes')


def verify_copy(db, table, columns):
    if db.execute(f'''SELECT {columns} FROM agent.{table}
                      EXCEPT SELECT {columns} FROM main.{table}''').fetchone():
        raise ValueError(f'Conflicting workspace records in {table}')


def migrate_workspace_journal(main, device):
    main = Path(main).resolve(strict=True)
    device = Path(device).resolve()
    if main == device or (device.exists() and main.samefile(device)):
        raise ValueError('Workspace journal must be a separate database')
    SQLiteWorkspaceJournal(device)
    with closing(sqlite3.connect(device)) as db:
        db.execute('ATTACH DATABASE ? AS agent', (str(main),))
        copied = {}
        with db:
            db.execute('BEGIN IMMEDIATE')
            for table in WORKSPACE_TABLES:
                source = [row[1] for row in db.execute(f'PRAGMA agent.table_info({table})')]
                if not source:
                    continue
                target = {row[1] for row in db.execute(f'PRAGMA main.table_info({table})')}
                if set(source) - target:
                    raise ValueError(f'Unsupported legacy schema for {table}')
                triggers = db.execute("""SELECT name,sql FROM main.sqlite_master
                                         WHERE type='trigger' AND tbl_name=?""", (table,)).fetchall()
                for name, _ in triggers:
                    db.execute('DROP TRIGGER main."' + name.replace('"', '""') + '"')
                columns = ','.join(f'"{name}"' for name in source)
                db.execute(f'''INSERT OR IGNORE INTO main.{table} ({columns})
                               SELECT {columns} FROM agent.{table} ORDER BY rowid''')
                verify_copy(db, table, columns)
                for _, statement in triggers:
                    db.execute(statement)
                copied[table] = columns
        # Commit the destination before removing the source. A crash between the
        # commits leaves two verified copies and can be resolved by running again.
        with db:
            db.execute('BEGIN IMMEDIATE')
            for table, columns in copied.items():
                verify_copy(db, table, columns)
                db.execute(f'DROP TABLE agent.{table}')
