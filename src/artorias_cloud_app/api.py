"""Public-facing API assembly for the single-host split profile."""
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import artorias_web
from artorias_api.app import create_http_app
from artorias_api.runtime_client import RuntimeCommandClient
from artorias_runtime.storage.sqlite import Store
from .config import cloud_accounts, data_directory, open_cloud_store, registration_enabled, runtime_token, user_identities


def create_app():
    from dotenv import load_dotenv
    load_dotenv()
    client = httpx.Client(base_url=os.environ.get('ARTORIAS_RUNTIME_URL', 'http://127.0.0.1:18767'),
                          headers={'Authorization': 'Bearer ' + runtime_token()},
                          timeout=httpx.Timeout(35, connect=3), trust_env=False)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            client.close()

    if registration_enabled():
        from artorias_api.catalog_api import catalog_management_router
        from artorias_api.user_app import user_app
        from .devices import DeviceDirectory
        from .model_credentials import credentials_router

        store = open_cloud_store(data_directory() / 'app.sqlite')
        identities = cloud_accounts(store)
        app = user_app(RuntimeCommandClient(client), identities, lifespan)
        app.include_router(identities.router())
        app.include_router(DeviceDirectory(store).router(identities))
        app.include_router(credentials_router(store, identities))
        app.include_router(catalog_management_router(store, authorize=identities.require_catalog_admin))

        from fastapi.responses import FileResponse, JSONResponse
        from fastapi.staticfiles import StaticFiles

        web = Path(artorias_web.__file__).parent
        app.mount('/static', StaticFiles(directory=web), name='static')

        @app.get('/')
        def cloud_home():
            return FileResponse(web / 'index.html')

        @app.get('/automations')
        def automation_page():
            return FileResponse(web/'automations.html')

        @app.get('/bootstrap')
        def bootstrap():
            return JSONResponse({'deployment': 'cloud'}, headers={'Cache-Control': 'no-store'})

        return app

    if identities := user_identities():
        from artorias_api.user_app import user_app
        return user_app(RuntimeCommandClient(client), identities, lifespan)
    data = data_directory()
    store = Store(data / 'app.sqlite')
    store.bind_identity_mode(False)
    commands = RuntimeCommandClient(client)
    return create_http_app(data, store, commands, workspace_client=commands,
                           web_root=Path(artorias_web.__file__).parent, lifespan=lifespan)
