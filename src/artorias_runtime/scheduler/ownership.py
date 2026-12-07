"""Single-host ownership for SQLite schedulers that recover abandoned queue rows."""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3


class OwnershipBusy(RuntimeError):
    pass


@contextmanager
def sqlite_scheduler_owner(store, *, shared=False, role="scheduler"):
    if hasattr(store, "scheduler_owner"):
        with store.scheduler_owner(shared=shared, role=role):
            yield
        return
    # Keep the lock off app.sqlite so API requests and workers can still write.
    # SQLite releases the transaction when the process exits, including on a crash.
    path = Path(store.path).with_suffix(f'.{role}-lock.sqlite')
    with closing(sqlite3.connect(path, timeout=0)) as connection:
        try:
            connection.execute('BEGIN' if shared else 'BEGIN EXCLUSIVE')
            if shared:
                connection.execute('SELECT count(*) FROM sqlite_master').fetchone()
        except sqlite3.OperationalError as error:
            if getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY:
                raise
            raise OwnershipBusy('此 SQLite 主库已有 Runtime 正在运行') from error
        try:
            yield
        finally:
            connection.rollback()
