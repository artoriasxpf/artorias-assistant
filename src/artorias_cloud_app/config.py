import os
from pathlib import Path

from dotenv import load_dotenv


def data_directory():
    load_dotenv()
    path = Path(os.environ.get('ARTORIAS_DATA', 'data')).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def runtime_token():
    token = os.environ.get('ARTORIAS_RUNTIME_TOKEN', '')
    if len(token) < 32 or not token.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in token):
        raise ValueError('请为两个进程配置相同的 ARTORIAS_RUNTIME_TOKEN（至少 32 位可打印 ASCII 字符，不含空格）')
    return token


def user_identities():
    path = os.getenv('ARTORIAS_USER_IDENTITIES')
    if path is not None:
        from artorias_shared.identity import IdentityDirectory
        return IdentityDirectory(path)


def registration_enabled():
    return os.getenv('ARTORIAS_CLOUD_REGISTRATION', '0') == '1'


def open_cloud_store(path):
    if dsn := os.getenv('ARTORIAS_POSTGRES_DSN'):
        from artorias_runtime.storage.postgres.store import PostgresStore
        return PostgresStore(dsn, path)
    from artorias_runtime.storage.sqlite import Store
    return Store(path)


def cloud_accounts(store):
    from .accounts import CloudAccounts

    catalog_admins = frozenset(
        user_id.strip() for user_id in os.getenv('ARTORIAS_CLOUD_MODEL_ADMIN_IDS', '').split(',')
        if user_id.strip()
    )
    return CloudAccounts(store, runtime_token(), catalog_admins=catalog_admins)


def gateway_runtime_token():
    token = os.getenv('ARTORIAS_GATEWAY_RUNTIME_TOKEN', '')
    if len(token) < 32:
        raise ValueError('ARTORIAS_GATEWAY_RUNTIME_TOKEN 至少需要 32 字符')
    return token
