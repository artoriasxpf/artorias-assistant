"""Deployment-time PostgreSQL migrations for the server's main database."""
from hashlib import sha256
from importlib.resources import files


def migrate(connection):
    scripts = sorted(
        (p for p in files(__package__).iterdir() if p.name.endswith('.sql')),
        key=lambda p: p.name,
    )
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(1902040711, 1)")
            cursor.execute("""CREATE TABLE IF NOT EXISTS artorias_schema_migrations (
                version text PRIMARY KEY, digest text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT transaction_timestamp())""")
            cursor.execute("SELECT version,digest FROM artorias_schema_migrations ORDER BY version")
            installed = dict(cursor.fetchall())
            if list(installed) != [p.name for p in scripts[:len(installed)]]:
                raise RuntimeError('数据库迁移版本与当前发行包不匹配')
            for script in scripts:
                content = script.read_bytes()
                digest = sha256(content).hexdigest()
                if script.name in installed:
                    if digest != installed[script.name]:
                        raise RuntimeError(f'已安装迁移的内容不一致: {script.name}')
                    continue
                cursor.execute(content.decode('utf-8'))
                cursor.execute('INSERT INTO artorias_schema_migrations(version,digest) VALUES(%s,%s)',
                               (script.name, digest))


def main():
    import os
    import psycopg
    with psycopg.connect(os.environ['ARTORIAS_POSTGRES_DSN']) as connection:
        migrate(connection)
