"""Contracts shared between the runtime and local surface adapters."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Probe:
    satisfied: bool
    revision: int


class ControlStopped(ValueError):
    def __init__(self, reason, notice):
        self.reason = reason
        super().__init__(f"{reason}; {notice}")
