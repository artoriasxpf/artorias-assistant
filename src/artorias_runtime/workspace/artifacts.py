"""Versioned file receipts. Resolve from the original session and workspace only."""
import hashlib
import json
import re
from pathlib import Path

from artorias_shared.workspace import ConnectorUnavailable, WorkspaceChangeContentPort, WorkspaceContext, UnsupportedCapability
from artorias_shared.workspace_artifacts import publish as publish
from .catalog import WorkspaceCatalog


def execution_alias(store, sid, ref):
    # Compatibility with historical runners whose artifact ID differs from the change.
    if not store.query("SELECT 1 FROM sqlite_master WHERE name='python_executions'"):
        return None
    for row in store.query("""SELECT id,result FROM python_executions WHERE session_id=?
                            AND status='completed' AND result LIKE ?""", (sid, '%'+ref+'%')):
        result = json.loads(row['result'])
        published = {p['artifact_id']:p['change_id'] for p in result.get('published', [])}
        for item in result.get('artifacts', []):
            if item['id']==ref and item['action']=='write' and ref in published:
                return published[ref], item['sha256'], row['id']
    return None


def read(store, registry, sid, ref, *, expected=None, workspace_id=None):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', ref):
        raise KeyError(ref)
    record = registry.find_change(ref, sid)
    if not record:
        alias = execution_alias(store, sid, ref)
        if alias:
            cid, version, _ = alias
            if expected is not None and version != expected:
                raise ValueError('Artifact version mismatch')
            expected = version
            record = registry.find_change(cid, sid)
    state = getattr(store, 'browser_state', None)
    if not record and state and (item := state.screenshot(sid, ref)):
        # Resolve the original workspace from Runtime, without joining device tables.
        rows = store.query("""SELECT b.workspace_id FROM execution_units u
            JOIN execution_steps s ON s.id=u.step_id AND s.origin_run=?
            JOIN task_steps t ON t.run=s.origin_run AND t.key=s.step_key
            JOIN run_workspace_bindings b ON b.run=s.origin_run AND b.task=t.task
            WHERE u.id=?""", (item['run_id'], item['unit_id']))
        if rows:
            original = rows[0]['workspace_id']
            catalog = WorkspaceCatalog(store)
            catalog.access_for(catalog.get(original), catalog.owner(sid))
            if workspace_id and original != workspace_id:
                raise PermissionError('截图属于其他工作空间')
            content = item['png']
            version = hashlib.sha256(content).hexdigest()
            if item['sha256'] != version or (expected and version != expected):
                raise ValueError('历史截图摘要校验失败')
            return dict(artifact_id=ref, workspace_id=original, sha256=version,
                        path=ref+'.png', content=content, size_bytes=len(content), legacy=True)
    if not record or record.get('status','committed') != 'committed' or not record.get('after_hash'):
        raise KeyError(ref)
    if record['session'] != sid or (workspace_id and workspace_id != record['workspace_id']):
        raise PermissionError('产物不属于当前会话或授权工作空间')
    version = record['after_hash']
    if expected is not None and version != expected:
        raise ValueError('产物版本不一致')
    catalog = WorkspaceCatalog(store)
    target = catalog.get(record['workspace_id'])
    catalog.access_for(target, catalog.owner(sid))
    if (target['kind'],target['location_id']) != (record['backend'],record['location_id']):
        raise PermissionError('产物所属位置发生变化')
    fs = registry.get(target['kind'],target['location_id']).open(target, WorkspaceContext(sid))
    if not isinstance(fs, WorkspaceChangeContentPort):
        raise UnsupportedCapability('change_content')
    try:
        data = fs.change_content(record['id'], version)
    except FileNotFoundError as exc:
        raise KeyError(ref) from exc
    if hashlib.sha256(data).hexdigest() != version:
        raise ValueError('产物摘要校验失败')
    return dict(artifact_id=ref, change_id=record['id'], workspace_id=target['id'],
                path=record['path'], sha256=version, size_bytes=len(data), content=data)


def attach_deliveries(store, run, text):
    """Only committed step deliveries produce links, including after reply composition."""
    links = {}
    for row in store.query("""SELECT result_json FROM task_steps WHERE run=? AND status='delivered' AND result_json IS NOT NULL
                             ORDER BY rowid""", (run['id'],)):
        for ref, item in (json.loads(row['result_json']).get('verified_deliveries') or {}).items():
            if ref == 'response' or not item.get('change_id') or not re.fullmatch(r'[A-Za-z0-9_-]+',ref):
                continue
            name = Path(item['path']).name
            label = re.sub(r'[^\w. -]', '_', name) or ref
            links[ref] = f'[{label}](artifact:{ref})'
    return text + ('\n\n'+'\n\n'.join(links.values()) if links else '')


def publish_outputs(ws, execution_id, paths):
    """Capture declared outputs after a successful in-place command. No workspace scan."""
    items, published, errors = [], [], []
    for path in paths:
        ref = 'out_' + hashlib.sha256(f'{execution_id}\0{path}'.encode()).hexdigest()[:40]
        destination = f'.artorias/outputs/{ref}/{Path(path).name}'
        try:
            data, version = ws.read_binary_version(path)
            if hashlib.sha256(data).hexdigest()!=version:
                raise ValueError('Output hash mismatch')
            output = publish(ws, ref, destination, data, 'execution', execution_id)
        except (OSError, ValueError, KeyError, ConnectorUnavailable) as error:
            errors.append(dict(path=path, error=type(error).__name__))
            continue
        items.append(dict(id=ref, action='write', path=path, sha256=version, size_bytes=len(data)))
        published.append(dict(artifact_id=ref,change_id=output['change_id'],path=destination))
    return dict(artifacts=items, published=published, publication_errors=errors)
