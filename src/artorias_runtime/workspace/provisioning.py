"""Import administrator-approved device mappings for cloud users."""
from pathlib import PurePosixPath


def provision(store, entries):
    with store.tx() as db:
        for e in entries:
            user, wid, location, kind, root = (e[k] for k in ('user','workspace_id','location_id','kind','root'))
            if not all(isinstance(v,str) and v for v in (user,wid,location,kind,root)):
                raise ValueError('工作空间配置缺少有效标识')
            if kind not in ('device_fs','cloud_storage') or location=='cloud-default' or location.startswith('cloud-user-'):
                raise ValueError('设备位置无效或已保留')
            if '..' in PurePosixPath(root).parts:
                raise ValueError('工作空间逻辑路径无效')
            owner = db.execute('SELECT principal FROM device_location_owners WHERE location=?',(location,)).fetchone()
            if not owner and db.execute('SELECT 1 FROM workspace_locations WHERE id=?',(location,)).fetchone():
                raise ValueError('不能接管已注册位置')
            if owner and owner[0]!=user:
                raise ValueError('设备位置已属于其他用户')
            db.execute('INSERT OR IGNORE INTO device_location_owners(location,principal) VALUES(?,?)',(location,user))
            db.execute('INSERT OR IGNORE INTO workspace_locations(id,kind,root,blob_root) VALUES(?,?,?,?)',
                       (location,kind,'/',''))
            if db.execute('SELECT kind FROM workspace_locations WHERE id=?',(location,)).fetchone()[0]!=kind:
                raise ValueError('设备类型不一致')
            db.execute('INSERT OR IGNORE INTO workspaces(id,location_id,name,root) VALUES(?,?,?,?)',
                       (wid,location,e.get('name',wid),root))
            stored = db.execute('SELECT location_id,root FROM workspaces WHERE id=?',(wid,)).fetchone()
            if not stored or tuple(stored)!=(location,root):
                raise ValueError('工作空间 ID 或路径发生冲突')
