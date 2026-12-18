"""Remote workspace event source. No filesystem access on the Runtime host."""
from artorias_shared.workspace import ConnectorUnavailable, UnsupportedCapability, WorkspaceContext


class WorkspaceFileSource:
    def __init__(self, registry):
        self.registry = registry

    def __call__(self, workspace, rule):
        if self.registry is None:
            raise ConnectorUnavailable('文件事件需要 Workspace 连接器')
        fs = self.registry.get(workspace['kind'], workspace['location_id']).open(
            workspace, WorkspaceContext(rule.session_id))
        snapshot = getattr(fs,'file_event_snapshot',None)
        if snapshot is None:
            raise UnsupportedCapability('file_event_snapshot')
        result = snapshot(rule.directory,rule.suffix)
        if not isinstance(result,dict) or len(result)>5000:
            raise ValueError('无效文件事件快照')
        from pathlib import PurePosixPath
        for path,version in result.items():
            if not isinstance(path,str) or not isinstance(version,str) or len(version)>256:
                raise ValueError('无效文件事件版本')
            entry=PurePosixPath(path)
            if entry.parent!=PurePosixPath(rule.directory) or entry.suffix.lower()!=rule.suffix.lower() or entry.name.startswith('.'):
                raise ValueError('文件事件超出监听范围')
        return result
