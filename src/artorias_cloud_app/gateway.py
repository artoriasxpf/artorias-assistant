"""Compose a Gateway with the deployment's shared mailbox storage."""
import os
from pathlib import Path

from artorias_device_gateway.app import create_app as create_gateway


def create_app():
    if dsn := os.getenv('ARTORIAS_POSTGRES_DSN'):
        from artorias_runtime.storage.postgres.store import PostgresStore

        path = Path(os.getenv('ARTORIAS_DATA', 'data')) / 'app.sqlite'
        return create_gateway(store=PostgresStore(dsn, path))
    return create_gateway()
