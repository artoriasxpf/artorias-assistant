"""Arguments exposed to the runtime model for in-place execution."""

from typing import Annotated, Literal

from langchain_core.tools import InjectedToolCallId
from pydantic import BaseModel, ConfigDict, Field, model_validator

from artorias_shared.execution.models import CommandRequest, PythonRequest


class WorkspaceExecutionArguments(BaseModel):
    model_config = ConfigDict(extra='forbid')

    tool_call_id: Annotated[str, InjectedToolCallId]
    mode: Literal['workspace_ro', 'workspace_rw'] = Field(
        default='workspace_ro',
        description='选择就地执行权限。查看、分析或验证用 workspace_ro；确实需要写入或删除时才用 workspace_rw。',
    )
    working_directory: str | None = Field(
        default=None, description='工作区内的相对工作目录。省略时从工作区根目录执行。',
    )
    timeout_seconds: int = Field(
        default=120, ge=1, le=300, description='最长运行秒数，范围 1 到 300。',
    )
    read_roots: list[str] = Field(
        default_factory=list, max_length=16,
        description='代码或命令确实需要读取的额外本机绝对目录。已在工作目录内的路径无需重复声明。要求执行端支持。',
    )
    write_roots: list[str] = Field(
        default_factory=list, max_length=16,
        description='确实需要写入或删除的额外本机绝对目录。仅在 workspace_rw 使用，超出授权范围时需审批。',
    )


class RunPythonArguments(WorkspaceExecutionArguments):
    path: str | None = Field(
        default=None, min_length=1, description='已有 Python 脚本相对 working_directory 的路径，禁止绝对路径和上级跳转。与 code 恰选一项。',
    )
    code: str | None = Field(
        default=None, min_length=1, max_length=65536,
        description='内联 Python 源码，最多 64 KiB UTF-8。与 path 恰选一项。',
    )
    args: list[str] = Field(
        default_factory=list, max_length=100, description='按顺序传入脚本的命令行参数，每个参数独立一项。',
    )
    dependencies: list[str] = Field(
        default_factory=list, max_length=32,
        description='脚本需要的额外 Python 包。支持此功能的 macOS 执行端接受包名或包名==版本。',
    )

    @model_validator(mode='after')
    def validate_request(self):
        self.to_request()
        return self

    def to_request(self):
        return PythonRequest.model_validate(self.model_dump(exclude={'tool_call_id'}, exclude_unset=True) | {
            'mode': self.mode,
        })


class CommandArguments(WorkspaceExecutionArguments):
    command: str = Field(
        min_length=1, description='要执行的 bash 命令文本；执行端使用 bash -c 运行，沙箱限制文件影响。',
    )
    justification: str = Field(
        default='', max_length=2000, description='向用户说明为什么需要这条命令以及它准备读写哪些目录。',
    )

    @model_validator(mode='after')
    def validate_request(self):
        self.to_request()
        return self

    def to_request(self):
        return CommandRequest.model_validate(self.model_dump(exclude={'tool_call_id'}, exclude_unset=True) | {
            'mode': self.mode,
        })
