"""Recover a step that reached the end of the graph without a step or unit submission."""
from langchain_core.messages import HumanMessage
from pydantic import ValidationError

from artorias_server.tools.argument_repair.feedback import issues_for, merge_arguments
from artorias_server.tools.argument_repair.registry import InvalidToolArguments

from artorias_server.model_provider.structured import StructuredOutputError, prepare_structured
from artorias_server.tools.argument_repair.context import repair_messages
from artorias_server.tools.argument_repair.middleware import submission_error

from .budget import RequestTooLarge
from .compaction import fit_structured
from .model_activity import track_model_request

MAX_REPAIRS = 2


async def repair_submission(model, contract, history, emit, problem, *, reserve=None, state=None):
    # A missing call has no provider request snapshot. Use the checkpoint and
    # the normal history budget for this distinct recovery path.
    schema = contract.schema.model_json_schema()
    name = contract.tool.name
    state = state if state is not None else {}
    candidate = state.get("candidate")
    issues = state.get("issues", [])
    problem = state.get("problem", problem)
    guidance = ("根据历史完成缺失的本步交付。所有 step_outcome 都必须提交非空 final_text。"
                "没有足够证据的标准用 partial 或 unmet 并解释。" if name == "finish_step" else
                "根据本子单元的历史向下游交接。result 必填；覆盖不足或受阻时说明有效结论与缺口。")
    for attempt in range(state.get("attempts", 0), MAX_REPAIRS):
        messages = repair_messages(history, contract.tool, problem, original_args=candidate, issues=issues)
        messages[-1] = HumanMessage(content=(
            guidance + "\n" + str(messages[-1].content)
        ))
        try:
            request = prepare_structured(
                model, messages=messages, schema=schema, schema_name=contract.schema.__name__,
            )
            request, _ = fit_structured(request, model)
            if reserve is not None:
                reserve()
            with track_model_request(emit, "step_repair" if name == "finish_step" else "unit_repair"):
                reply = await request.invoke(config={"tags": ["nostream"]})
            candidate = merge_arguments(candidate, reply.data, issues)
            return contract.validate(candidate)
        except StructuredOutputError as exc:
            if exc.code not in {
                "empty_structured_output", "invalid_structured_json",
                "invalid_structured_output", "structured_output_truncated",
            }:
                raise
            problem = submission_error(exc)
        except RequestTooLarge:
            raise
        except (ValidationError, InvalidToolArguments) as exc:
            issues = issues_for(exc, candidate, name)
            problem = submission_error(exc)
        state.update(attempts=attempt + 1, candidate=candidate, issues=issues, problem=problem)
    raise ValueError(f"{name} 修正 {MAX_REPAIRS} 次后仍无法交付：{problem}")
