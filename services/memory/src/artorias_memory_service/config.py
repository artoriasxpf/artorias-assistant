import os
from pathlib import Path

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 8766


def load_config(path, token, collections):
    token = token or os.getenv('ARTORIAS_MEMORY_TOKEN')
    if not token:
        raise ValueError('ARTORIAS_MEMORY_TOKEN is required')
    allowed = set(collections if collections is not None else
                  os.getenv('ARTORIAS_MEMORY_INDEX_COLLECTIONS', 'tasks,owner_tasks,interactions').split(','))
    configured_path = path or os.getenv('ARTORIAS_MEMORY_INDEX_DB')
    path = Path(configured_path).resolve() if configured_path else Path.cwd() / 'search-data' / 'search.sqlite'
    return path, token, allowed
