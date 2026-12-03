"""Recover a step that reached the end of the graph without a step or unit submission."""
from json import JSONDecodeError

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
PREVIEW_CHARS = 600


def _structured_diagnostics(error):
    raw = error.raw
    diagnostic = {"error_code": error.code, "output_chars": len(raw)}
    if len(raw) > 2 * PREVIEW_CHARS:
        diagnostic.update(output_head=raw[:PREVIEW_CHARS], output_tail=raw[-PREVIEW_CHARS:])
    elif raw:
        diagnostic["output_preview"] = raw

    cause = error.__cause__
    if isinstance(cause, JSONDecodeError):
        diagnostic["json_error"] = {
            "message": cause.msg, "line": cause.lineno, "column": cause.colno,
            "offset": cause.pos, "near": cause.doc[max(0, cause.pos - 100):cause.pos + 100],
        }
    elif error.code == "provider_request_failed":
        diagnostic.update(http_status=getattr(cause, "status_code", None),
                          provider_request_id=getattr(cause, "request_id", None))
    return diagnostic


async def repair_submission(model, contract, history, emit, problem, *, reserve=None, state=None):
    # A missing call has no provider request snapshot. Use the checkpoint and
    # the normal history budget for this distinct recovery path.
    schema = contract.schema.model_json_schema()
    name = contract.tool.name
    state = state if state is not None else {}
    candidate = state.get("candidate")
    issues = state.get("issues", [])
    problem = state.get("problem", problem)
    stage = "step_repair" if name == "finish_step" else "unit_repair"
    for attempt in range(state.get("attempts", 0), MAX_REPAIRS):
        messages = repair_messages(history, contract.tool, problem, original_args=candidate, issues=issues)
        mode = request_id = None

        def report_failure(error, failure_stage, **details):
            emit("task.submission_repair.failed", {
                "tool": name, "stage": stage, "attempt": attempt + 1, "max_attempts": MAX_REPAIRS,
                "mode": mode, "request_id": request_id, "failure_stage": failure_stage,
                "reason": submission_error(error), "status": "error", **details,
            })

        try:
            request = prepare_structured(
                model, messages=messages, schema=schema, schema_name=contract.schema.__name__,
            )
            mode = request.mode
            request, _ = fit_structured(request, model)
            if reserve is not None:
                reserve()
            with track_model_request(emit, stage) as request_id:
                reply = await request.invoke(config={"tags": ["nostream"]})
            candidate = merge_arguments(candidate, reply.data, issues)
            return contract.validate(candidate)
        except StructuredOutputError as exc:
            failure_stage = "decode" if request_id else "prepare"
            if exc.code == "provider_request_failed":
                failure_stage = "provider"
            report_failure(exc, failure_stage, **_structured_diagnostics(exc))
            if exc.code not in {
                "empty_structured_output", "invalid_structured_json",
                "invalid_structured_output", "structured_output_truncated",
            }:
                raise
            problem = submission_error(exc)
        except RequestTooLarge as exc:
            report_failure(exc, "request_budget", error_code="request_too_large")
            raise
        except (ValidationError, InvalidToolArguments) as exc:
            issues = issues_for(exc, candidate, name)
            report_failure(exc, "validation", error_code="invalid_submission",
                           issues=[{"path": issue["path"], "code": issue["code"]} for issue in issues[:20]])
            problem = submission_error(exc)
        state.update(attempts=attempt + 1, candidate=candidate, issues=issues, problem=problem)
    raise ValueError(f"{name} 修正 {MAX_REPAIRS} 次后仍无法交付：{problem}")
