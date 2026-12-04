"""Wire format shared by the runtime and workspace owner."""
import hashlib
import json
from pathlib import PurePosixPath
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import PythonRequest, CommandRequest


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def execution_result(exit_code=None, stdout='', stderr='', truncated=False, *, timed_out=False,
                     sandbox=None, phase='execute', status=None):
    return dict(
        execution_status=status or ('timed_out' if timed_out else 'succeeded' if exit_code == 0 else 'failed'),
        exit_code=exit_code, signal=-exit_code if exit_code is not None and exit_code < 0 else None,
        timed_out=timed_out, stdout_tail=stdout, stderr_tail=stderr, logs_truncated=truncated,
        sandbox=sandbox, effects='none', phase=phase,
    )


class WorkspaceJob(BaseModel):
    model_config = ConfigDict(extra='forbid')
    execution_id: str = Field(pattern=r'^exec_[a-f0-9]{40}$')
    workspace_id: str
    location_id: str
    kind: Literal['device_fs', 'cloud_storage']
    request: CommandRequest | PythonRequest

    @model_validator(mode='after')
    def validate_scope(self):
        req = self.request
        if self.kind != 'device_fs' and (req.read_roots or req.write_roots):
            raise ValueError('额外绝对目录需要任务绑定的本机设备；云工作空间请使用工作空间路径')
        for value in (req.working_directory, getattr(req, 'path', None)):
            if value is not None and (not value or PurePosixPath(value).is_absolute()
                                      or '..' in PurePosixPath(value).parts or '\\' in value or '\x00' in value):
                raise ValueError('执行路径必须是 workspace 内相对路径')
        return self
