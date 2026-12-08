"""Schema helpers shared by SQLite and the Runtime PostgreSQL adapter."""
import sqlite3


def table_exists(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def rename_table(db, old, new):
    if not table_exists(db, old):
        return False
    if table_exists(db, new):
        raise RuntimeError(f'Cannot migrate {old}: {new} already exists')
    db.execute(f'ALTER TABLE {old} RENAME TO {new}')
    if isinstance(db, sqlite3.Connection):
        for suffix in ('insert', 'update'):
            db.execute(f'DROP TRIGGER IF EXISTS {old}_timestamps_{suffix}')
    return True
