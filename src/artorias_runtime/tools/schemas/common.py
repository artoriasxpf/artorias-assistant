from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

Text = Annotated[str, Field(min_length=1, max_length=2000)]


class SchemaObject(BaseModel):
    model_config = ConfigDict(extra="forbid")


def validation_feedback(error):
    issues = []
    for issue in error.errors(include_input=False, include_url=False, include_context=False)[:12]:
        path = ""
        for part in issue["loc"]:
            path += f"[{part}]" if isinstance(part, int) else ("." if path else "") + str(part)
        issues.append(f"{path or '参数'}: {issue['msg']}")
    return "；".join(issues)[:1800]
