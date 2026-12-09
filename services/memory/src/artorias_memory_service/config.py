import os
from pathlib import Path

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 8766


def load_config(path, token, collections):
    token = token or os.getenv('ARTORIAS_SEARCH_TOKEN') or os.getenv('ARTORIAS_MEMORY_TOKEN')
    if not token:
        raise ValueError('ARTORIAS_MEMORY_TOKEN or ARTORIAS_SEARCH_TOKEN is required')
    allowed = set(collections if collections is not None else
                  os.getenv('ARTORIAS_SEARCH_COLLECTIONS', 'tasks').split(','))
    configured_path = path or os.getenv('ARTORIAS_SEARCH_DB')
    if configured_path:
        path = Path(configured_path).resolve()
    else:
        cwd = Path.cwd()
        path = cwd / 'search-data' / 'search.sqlite'
        if (cwd.name == 'memory' and cwd.parent.name == 'services'
                and not path.parent.exists() and (old_data := cwd.with_name('search') / 'search-data').is_dir()):
            path = old_data / 'search.sqlite'
    return path, token, allowed
