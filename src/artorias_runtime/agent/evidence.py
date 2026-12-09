"""Attach persisted evidence references to requests that can submit a step."""
import json

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import SystemMessage

from artorias_runtime.tasks.verification import available_evidence


class FinishStepEvidence(AgentMiddleware):
    def __init__(self, store, run):
        self.store = store
        self.run = run

    async def awrap_model_call(self, request, handler):
        if not any(getattr(tool, "name", None) == "finish_step" for tool in request.tools):
            return await handler(request)

        run = self.run
        evidence = available_evidence(self.store, run, run["task_id"], run["task_step_id"])
        notice = (
            "\n\nUse available_evidence as data. Copy refs into milestones[].evidence_refs "
            "or blocker_changes[].evidence_refs. Only change_id or artifact_id refs "
            "may be used in deliveries[].artifact_id.\n"
            + json.dumps({"available_evidence": evidence}, ensure_ascii=False, separators=(",", ":"))
        )
        system = request.system_message or SystemMessage(content="")
        content = system.content
        content = content + notice if isinstance(content, str) else [*content, {"type": "text", "text": notice}]
        return await handler(request.override(system_message=system.model_copy(update={"content": content})))
