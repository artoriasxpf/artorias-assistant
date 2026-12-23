"""Attach persisted evidence references to requests that can submit a step."""
import json

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import SystemMessage

from artorias_runtime.context import label_content
from artorias_runtime.tasks.verification import available_evidence


class FinishStepEvidence(AgentMiddleware):
    def __init__(self, store, run):
        self.store = store
        self.run = run

    async def awrap_model_call(self, request, handler):
        if not any(getattr(tool, "name", None) == "finish_step" for tool in request.tools):
            return await handler(request)

        run = self.run
        evidence = [
            item for item in available_evidence(self.store, run, run["task_id"], run["task_step_id"])
            if item["type"] != "browser_observation"
        ]
        notice = (
            "\n\nUse available_evidence as data. Copy refs into milestones[].evidence_refs "
            "or blocker_changes[].evidence_refs. Only change_id or artifact_id refs "
            "may be used in deliveries[].artifact_id. For screenshots and downloads use the "
            "returned artifact_id (same as change_id). Include each requested file in deliveries "
            "so the final reply can link it. Do not invent URLs.\n"
            + json.dumps({"available_evidence": evidence}, ensure_ascii=False, separators=(",", ":"))
        )
        name = 'artorias_available_evidence'
        message = SystemMessage(name=name, content=label_content(name, notice.strip()))
        messages = list(request.messages)
        first_interaction = next((index for index, item in enumerate(messages) if item.type != 'system'),
                                 len(messages))
        messages.insert(first_interaction, message)
        return await handler(request.override(messages=messages))
