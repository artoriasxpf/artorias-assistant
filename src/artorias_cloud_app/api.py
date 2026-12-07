"""Public-facing API assembly for the single-host split profile."""
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import artorias_web
from artorias_api.app import create_http_app
from artorias_api.runtime_client import RuntimeCommandClient
from artorias_runtime.storage.sqlite import Store
from .config import data_directory, runtime_token, user_identities


def create_app():
    from dotenv import load_dotenv
    load_dotenv()
    identities = user_identities()
    client = httpx.Client(base_url=os.environ.get('ARTORIAS_RUNTIME_URL', 'http://127.0.0.1:8767'),
                          headers={'Authorization': 'Bearer ' + runtime_token()},
                          timeout=httpx.Timeout(35, connect=3), trust_env=False)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            client.close()

    if identities:
        from artorias_api.user_app import user_app
        return user_app(RuntimeCommandClient(client), identities, lifespan)
    data = data_directory()
    store = Store(data / 'app.sqlite')
    store.bind_identity_mode(False)
    return create_http_app(data, store, RuntimeCommandClient(client),
                           web_root=Path(artorias_web.__file__).parent, lifespan=lifespan)
