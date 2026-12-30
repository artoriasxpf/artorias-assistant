import json

import httpx


def tool_response(*calls, text="", usage=None):
    tools = [
        dict(id=f"call_{n}", type="function", function=dict(name=name, arguments=json.dumps(args)))
        for n, (name, args) in enumerate(calls)
    ]
    return httpx.Response(
        200,
        json=dict(
            choices=[
                dict(
                    index=0,
                    finish_reason="tool_calls",
                    message=dict(role="assistant", content=text, tool_calls=tools),
                )
            ],
            usage=usage,
        ),
    )
