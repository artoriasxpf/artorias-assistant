from pathlib import Path
from .tools.workspace_runner import WorkspaceRunner


def build_runner(config):
    def resolve(job):
        if (job.kind,job.location_id) != (config['kind'],config['location_id']):
            raise ValueError('执行位置不匹配')
        entry = config['workspaces'][job.workspace_id]
        if isinstance(entry,dict):
            access = entry['access']
            if access not in ('read','write'):
                raise ValueError('未知的 workspace 权限')
            req = job.request
            if access == 'read' and req.mode == 'workspace_rw':
                raise PermissionError('设备仅授权读取此 workspace')
            entry = entry['root']
        root = Path(entry)
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError('Runner 配置需要规范的绝对路径')
        return root
    data = Path(config['data']).resolve()
    external_roots = {}
    for path, access in config.get('external_roots', {}).items():
        root = Path(path)
        if (not root.is_absolute() or root == Path('/') or root.resolve() != root
                or access not in ('read', 'write')):
            raise ValueError('Runner external_roots 需要规范的绝对目录及 read 或 write 权限')
        external_roots[root] = access

    def authorize_external(path, access):
        if not any(path.is_relative_to(root) and (access == 'read' or permission == 'write')
                   for root, permission in external_roots.items()):
            raise PermissionError('设备未授权该额外目录')

    return WorkspaceRunner(data,resolve,external_access=authorize_external)
