from pathlib import PurePosixPath
from typing import Literal
from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator


def safe_relative(value: str) -> str:
    p = PurePosixPath(value)
    if not value or value.startswith('/') or any(x in value for x in ('\\', '\x00', ':')) or '..' in p.parts or str(p)=='.':
        raise ValueError('需要无越界的相对文件路径')
    return str(p)


def absolute_directories(values: list[str]) -> list[str]:
    paths = []
    for value in values:
        path = PurePosixPath(value)
        if (path.anchor != '/' or len(path.parts) < 2 or '..' in path.parts
                or '\\' in value or '\x00' in value or len(value) > 1024):
            raise ValueError('请提供规范的本机绝对目录，不能使用根目录或上级跳转')
        paths.append(str(path))
    return list(dict.fromkeys(paths))


class DirectoryAccessError(ValueError):
    def __init__(self, path, access, code, message):
        super().__init__(message)
        self.details = dict(path=path, access=access, error_code=code, error=message)


MAX_INLINE_CODE_BYTES = 64 * 1024
MAX_COMMAND_BYTES = 16 * 1024


class ExecutionDirectories(BaseModel):
    artifact_paths: list[str] = Field(default_factory=list, max_length=8,
        description='Optional output files relative to the workspace root, up to 8. Use only in workspace_rw. Successful execution publishes versioned copies and returns artifact IDs.')
    read_roots: list[str] = Field(default_factory=list, max_length=16,
                                  description='Additional absolute local directories to read. Listed in the execution approval.')
    write_roots: list[str] = Field(default_factory=list, max_length=16,
                                   description='Additional absolute local directories to modify in workspace_rw. Explicit approval required.')

    @field_validator('read_roots', 'write_roots')
    @classmethod
    def validate_roots(cls, values):
        return absolute_directories(values)

    @field_validator('artifact_paths')
    @classmethod
    def validate_outputs(cls, values):
        return list(dict.fromkeys(safe_relative(path) for path in values))

    def validate_execution_roots(self):
        if self.artifact_paths and self.mode != 'workspace_rw':
            raise ValueError('artifact_paths requires workspace_rw')
        if self.write_roots and self.mode != 'workspace_rw':
            raise ValueError('write_roots 仅用于 workspace_rw')


class PythonRequest(ExecutionDirectories):
    model_config = ConfigDict(extra='forbid')
    path: str | None = Field(default=None, min_length=1, description='Workspace path to a Python script. Provide exactly one of path or code.')
    code: str | None = Field(default=None, min_length=1, max_length=MAX_INLINE_CODE_BYTES,
                             description='Inline Python source, up to 64 KiB in UTF-8. Provide exactly one of path or code.')
    args: list[str] = Field(default_factory=list, max_length=100)
    mode: Literal['workspace_ro', 'workspace_rw'] = 'workspace_ro'
    working_directory: str | None = None
    environment: Literal['python-default'] = 'python-default'
    dependencies: list[str] = Field(default_factory=list, max_length=32)
    timeout_seconds: int = Field(default=120, ge=1, le=3600)

    @model_validator(mode='after')
    def validate_entrypoint(self):
        self.validate_execution_roots()
        if (self.path is None) == (self.code is None):
            raise ValueError('请选择 path 或 code，且只能提供一个')
        return self

    @field_validator('code')
    @classmethod
    def validate_code(cls, code):
        if code is not None and (not code.strip() or '\x00' in code or len(code.encode()) > MAX_INLINE_CODE_BYTES):
            raise ValueError('code 需要非空 Python 源码，最多 64 KiB UTF-8')
        return code

    @field_validator('args')
    @classmethod
    def validate_args(cls, args):
        if any('\x00' in a for a in args) or sum(map(len,args))>16000:raise ValueError('参数过长或非法')
        return args


class CommandRequest(ExecutionDirectories):
    model_config = ConfigDict(extra='forbid')
    command: str = Field(min_length=1, description='Bash command text; executed as bash -c.')
    mode: Literal['workspace_ro', 'workspace_rw'] = 'workspace_ro'
    working_directory: str | None = None
    timeout_seconds: int = Field(default=120, ge=1, le=3600)
    justification: str = Field(default='', max_length=2000)

    @model_validator(mode='after')
    def validate_command(self):
        self.validate_execution_roots()
        if '\x00' in self.command or len(self.command.encode()) > MAX_COMMAND_BYTES:
            raise ValueError('命令为空、过长或包含非法字符')
        return self
