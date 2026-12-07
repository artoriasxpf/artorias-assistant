"""Local checkpoint adapter. A cloud deployment must inject shared storage."""
from pathlib import Path
import asyncio
import sqlite3
from contextlib import asynccontextmanager
from artorias_runtime.storage.migrations import ensure_timestamps
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

class SQLiteCheckpointProvider:
    def __init__(self, path):
        self.path = Path(path)

    @asynccontextmanager
    async def open(self):
        async with AsyncSqliteSaver.from_conn_string(str(self.path)) as saver:
            await saver.setup()
            def migrate():
                with sqlite3.connect(self.path) as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    ensure_timestamps(connection)
            await asyncio.to_thread(migrate)
            from artorias_runtime.scheduler.leases import current
            token = current.get()
            if token:
                # The checkpoint and queue share one SQLite file in leased mode.
                # Check ownership in the checkpoint write transaction itself.
                await saver.conn.create_function("artorias_token", 0, lambda: token)
                for table in ("writes", "checkpoints"):
                    await saver.conn.execute(f"""CREATE TEMP TRIGGER guard_{table}
                        BEFORE INSERT ON main.{table} WHEN NOT EXISTS (
                        SELECT 1 FROM runtime_leases WHERE token=artorias_token() AND expires>unixepoch())
                        BEGIN SELECT RAISE(ABORT,'Runtime checkpoint lease expired'); END""")
                await saver.conn.commit()
            yield saver
