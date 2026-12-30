"""Runtime-facing computer-use operations independent of the device transport."""

from typing import Protocol


class ComputerUsePort(Protocol):
    def surfaces(self, workspace: dict) -> frozenset[str]:
        """Return usable surface kinds for this workspace location."""

    async def execute_unit(self, run: dict, workspace, spec: dict) -> dict:
        """Return the next approval, wait, or terminal action for this work unit."""
