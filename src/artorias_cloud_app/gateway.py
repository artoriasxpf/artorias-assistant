"""Compose the Gateway with the Cloud account and mailbox stores."""
import hmac
import os

from artorias_device_gateway.app import create_app as create_gateway

from .config import data_directory, gateway_runtime_token, open_cloud_store, registration_enabled


def create_app():
    if registration_enabled():
        from .devices import DeviceDirectory

        store = open_cloud_store(data_directory() / 'app.sqlite')
        directory = DeviceDirectory(store)
        runtime_header = ('Bearer ' + gateway_runtime_token()).encode()

        def authenticate(location, role, authorization):
            if role == 'device':
                return directory.authenticate(location, authorization)
            return hmac.compare_digest(runtime_header, authorization.encode()) and directory.exists(location)

        return create_gateway(store=store, authenticate_registered=authenticate)
    if os.getenv('ARTORIAS_POSTGRES_DSN'):
        return create_gateway(store=open_cloud_store(data_directory() / 'app.sqlite'))
    return create_gateway()
