"""Execution boundaries shared by in-process and remote adapters."""
from typing import Protocol, Callable, Any, AsyncContextManager, runtime_checkable
from pathlib import Path

from artorias_shared.execution.workspace import WorkspaceJob
from artorias_shared.workspace import WorkspaceFilesPort


@runtime_checkable
class WorkspaceRunnerPort(Protocol):
    def capabilities(self) -> dict: ...
    async def prepare(self, job: WorkspaceJob) -> dict: ...
    async def start(self, eid: str, plan_hash: str) -> dict: ...
    async def status(self, eid: str) -> dict: ...
    async def cancel(self, eid: str) -> dict: ...


@runtime_checkable
class WorkspaceRunnerUpdatesPort(Protocol):
    """An adapter may suspend its caller while awaiting a durable receipt."""
    @property
    def deferred(self) -> bool: ...
    async def wait_for_update(self, eid: str) -> dict: ...


class SandboxExecutor(Protocol):
    async def run_python(self, workspace: WorkspaceFilesPort, path: str) -> dict: ...


class PythonExecutionBackend(Protocol):
    location: str
    def profile(self) -> dict: ...
    async def run(self, plan: dict, root: Path) -> dict: ...


class CheckpointProvider(Protocol):
    def open(self) -> AsyncContextManager[Any]: ...


WorkspaceFactory = Callable[[dict], WorkspaceFilesPort]
