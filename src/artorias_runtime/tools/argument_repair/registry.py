"""Opt-in registry for tools whose arguments can be regenerated."""
from collections.abc import Callable
from dataclasses import dataclass

from langchain_core.tools import BaseTool
from pydantic import BaseModel


class InvalidToolArguments(ValueError):
    """A read-only preflight found a field the model can correct."""

    def __init__(self, message, *, fields=()):
        super().__init__(message)
        self.fields = fields


@dataclass(frozen=True)
class RepairContract:
    tool: BaseTool
    schema: type[BaseModel]
    preflight: Callable[[BaseModel], object] | None

    def validate(self, args):
        value = self.schema.model_validate(args, strict=True)
        if self.preflight is not None:
            self.preflight(value)
        return value


class RepairRegistry:
    def __init__(self):
        self._contracts: dict[str, RepairContract] = {}

    def register(self, tool: BaseTool, *, preflight=None):
        schema = tool.args_schema
        if not isinstance(schema, type) or not issubclass(schema, BaseModel):
            raise TypeError(f"{tool.name} must declare a Pydantic args_schema")
        if tool.name in self._contracts:
            raise ValueError(f"Tool already registered for argument repair: {tool.name}")
        self._contracts[tool.name] = RepairContract(tool, schema, preflight)

    def get(self, name):
        return self._contracts.get(name)
