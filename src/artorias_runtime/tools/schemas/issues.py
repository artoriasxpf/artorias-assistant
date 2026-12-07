"""Located validation errors shared by tool schemas and read-only preflights."""
from pydantic_core import PydanticCustomError


def field_issue(path, code, hint, *, actual=None, allowed=None, item=None):
    context = {"hint": hint}
    if actual is not None:
        context["actual"] = actual
    if allowed is not None:
        context["allowed"] = sorted(allowed)
    if item is not None:
        context["item"] = item
    return {"loc": tuple(path), "type": PydanticCustomError(code, "{hint}", context),
            "input": actual}
