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


class PostgresCheckpointProvider:
    """Persist the graph in the same database as the cross-host lease."""
    def __init__(self, store):
        self.store = store

    @asynccontextmanager
    async def open(self):
        from psycopg import AsyncConnection
        from psycopg.rows import dict_row
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        from artorias_runtime.scheduler.leases import current
        from artorias_runtime.storage.postgres.store import LOCK_NAMESPACE

        async with await AsyncConnection.connect(
            self.store.dsn, autocommit=True, prepare_threshold=0, row_factory=dict_row,
            options=f'-c search_path={self.store.schema},public',
        ) as conn:
            saver = AsyncPostgresSaver(conn)
            migration_lock = (LOCK_NAMESPACE, 23)
            await conn.execute('SELECT pg_advisory_lock(%s,%s)', migration_lock)
            try:
                result = await conn.execute("SELECT to_regprocedure('guard_checkpoint_lease()') AS guard")
                installed = (await result.fetchone())['guard']
                if not installed:
                    await saver.setup()
                    async with conn.transaction():
                        await conn.execute("""CREATE OR REPLACE FUNCTION guard_checkpoint_lease()
                            RETURNS trigger LANGUAGE plpgsql AS $$
                            DECLARE claim_token text := nullif(current_setting('artorias.lease',true),'');
                            BEGIN
                                PERFORM pg_advisory_xact_lock(1902040711,20);
                                IF claim_token IS NULL OR NOT EXISTS (
                                    SELECT 1 FROM runtime_leases AS lease
                                    WHERE lease.token = claim_token AND expires > unixepoch()
                                ) THEN
                                    RAISE EXCEPTION 'Runtime checkpoint lease expired or was revoked';
                                END IF;
                                RETURN NEW;
                            END
                            $$""")
                        for table in ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes'):
                            await conn.execute(f"""DO $$ BEGIN
                                IF NOT EXISTS (SELECT 1 FROM pg_trigger
                                    WHERE tgrelid='{table}'::regclass AND tgname='checkpoint_lease') THEN
                                    CREATE TRIGGER checkpoint_lease BEFORE INSERT OR UPDATE ON {table}
                                    FOR EACH ROW EXECUTE FUNCTION guard_checkpoint_lease();
                                END IF;
                            END $$""")
            finally:
                await conn.execute('SELECT pg_advisory_unlock(%s,%s)', migration_lock)
            await conn.execute("SELECT set_config('artorias.lease',%s,false)", (current.get() or '',))
            yield saver
