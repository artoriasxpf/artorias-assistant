"""Arguments exposed to the runtime model for in-place execution."""

from typing import Annotated, Literal

from langchain_core.tools import InjectedToolCallId
from pydantic import BaseModel, ConfigDict, Field, model_validator

from artorias_shared.execution.models import CommandRequest, PythonRequest


class WorkspaceExecutionArguments(BaseModel):
    model_config = ConfigDict(extra='forbid')

    artifact_paths: list[str] = Field(default_factory=list, max_length=8,
        description='Optional output files relative to the workspace root, up to 8. Use only in workspace_rw. Successful execution publishes versioned copies and returns artifact IDs.')
    tool_call_id: Annotated[str, InjectedToolCallId, Field(description='Runtime-injected identifier for approval and results.')]
    mode: Literal['workspace_ro', 'workspace_rw'] = Field(
        default='workspace_ro',
        description='Default workspace_ro for inspection. Use workspace_rw only when writes or deletes are required.',
    )
    working_directory: str | None = Field(
        default=None, description='Optional workspace-relative working directory. Defaults to the workspace root.',
    )
    timeout_seconds: int = Field(
        default=120, ge=1, le=3600, description='Default 120. Maximum execution time in seconds. Local background runner supports up to 3600; other runners up to 300.',
    )
    read_roots: list[str] = Field(
        default_factory=list, max_length=16,
        description='Optional extra local absolute directories to read. Omit paths already covered by the working directory. Requires runner support.',
    )
    write_roots: list[str] = Field(
        default_factory=list, max_length=16,
        description='Optional extra local absolute directories to modify. Requires workspace_rw and approval outside existing grants.',
    )


class RunPythonArguments(WorkspaceExecutionArguments):
    path: str | None = Field(
        default=None, min_length=1, description='Script path relative to working_directory. No absolute paths or parent traversal. Required if code is omitted.',
    )
    code: str | None = Field(
        default=None, min_length=1, max_length=65536,
        description='Inline Python source, up to 64 KiB UTF-8. Required if path is omitted. Provide exactly one of path and code.',
    )
    args: list[str] = Field(
        default_factory=list, max_length=100, description='Optional script arguments in order, one per array item.',
    )
    dependencies: list[str] = Field(
        default_factory=list, max_length=32,
        description='Optional extra Python packages. Supported macOS runners accept package names or name==version.',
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
        min_length=1, description='Required shell command passed to bash -c.',
    )
    justification: str = Field(
        default='', max_length=2000, description='Optional approval rationale describing why the command is needed and which directories it will access.',
    )

    @model_validator(mode='after')
    def validate_request(self):
        self.to_request()
        return self

    def to_request(self):
        return CommandRequest.model_validate(self.model_dump(exclude={'tool_call_id'}, exclude_unset=True) | {
            'mode': self.mode,
        })
