"""Wire representation of file content and the device operation allowlist."""
import base64

READ = {'files','files_under','list_directory','tree','head','read_bytes','read_version',
        'read_binary_version','analysis_text','analysis_range','analysis_inventory_page',
        'analysis_search_page','analysis_search','analysis_observation','change_content','file_event_snapshot'}
CUR_OPERATIONS = frozenset({'cur_prepare', 'cur_submit', 'cur_snapshot', 'cur_respond'})
WRITE = {'write','write_bytes','delete','delete_version','mkdir','revert'}


def pack(value):
    if isinstance(value, bytes):
        return {'$bytes':base64.b64encode(value).decode('ascii')}
    if isinstance(value, (tuple,list)):
        return [pack(v) for v in value]
    if isinstance(value, dict):
        return {k:pack(v) for k,v in value.items()}
    return value


def unpack(value):
    if isinstance(value,dict):
        if value.keys()=={'$bytes'}:
            return base64.b64decode(value['$bytes'],validate=True)
        return {k:unpack(v) for k,v in value.items()}
    if isinstance(value,list):
        return [unpack(v) for v in value]
    return value


# 32 MB binary files expand to approximately 43 MB on the JSON wire.
MAX_FRAME_BYTES = 64 * 1024 * 1024


def websocket_url(http_url):
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(http_url)
    return urlunsplit(parts._replace(scheme={'https': 'wss', 'http': 'ws'}[parts.scheme]))
