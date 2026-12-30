"""Versioned publication shared by workspace clients and the device."""
import hashlib


def publish(ws, ref, path, data, kind, source):
    """Use the workspace operation ID as the public artifact ID, including retries."""
    version = hashlib.sha256(data).hexdigest()
    result = ws.write_bytes(path, data, expected=None, operation_id=ref)
    if result['change_id'] != ref or result.get('version', version) != version:
        raise ValueError('Workspace receipt mismatch')
    return dict(result, artifact_id=ref, path=path, sha256=version, size_bytes=len(data),
                artifact_kind=kind, source_id=source)
