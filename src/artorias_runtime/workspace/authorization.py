"""Runtime authorization context for tools that request workspace grants."""
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from artorias_shared.workspace import WorkspaceFilesPort
from artorias_runtime.permissions import Permissions


@runtime_checkable
class WorkspaceAuthorizationPort(WorkspaceFilesPort, Protocol):
    session: str
    run: str | None
    task: str | None
    step: str | None
    unit: str | None
    once: ContextVar[Any]
    permissions: Permissions

    def _target(self, path: str, *, directory: bool = False) -> tuple[dict, Path]: ...
    def _authorize(self, workspace: dict, target: Path, action: str,
                   directory: bool = False, *, check_canonical: bool = True) -> dict: ...
    def check_grant_root(self, root: str) -> str: ...
    def authorize_execution(self, required_access: str) -> None: ...
