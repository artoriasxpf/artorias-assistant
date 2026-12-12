"""Conversation tools that resolve references against the Runtime store."""


from langchain_core.tools import tool
from pydantic import Field

from artorias_runtime.tools.schemas.common import SchemaObject

from .history import ConversationHistory


class InteractionRef(SchemaObject):
    message_ref: str = Field(min_length=1, max_length=128, description=(
        'Required. Copy the ID of the message whose text you need. In a step, use message_ref or '
        'one of the paired message_refs from source_messages. In chat, use a verified history reference.'
    ))
    offset: int = Field(default=0, ge=0, description='Optional. Character offset into this message. Use next_offset to continue.')
    limit: int = Field(default=2000, ge=1, le=4000, description='Optional. Maximum characters of the selected message.')


class StepRef(SchemaObject):
    run_id: str = Field(min_length=1, max_length=128, description='Required. Run ID from the selected step.')
    step_key: str = Field(min_length=1, max_length=2000, description='Required. Step key from that same run.')


class TaskReadArgs(SchemaObject):
    task_ref: str = Field(min_length=1, max_length=128, description='Required. Task ID from the user, search_tasks or an interaction result.')
    step_ref: StepRef | None = Field(default=None, description='Optional. Read this specific step. Omit for the task overview.')
    offset: int = Field(default=0, ge=0, description='Optional. Character offset in the details or delivery page.')
    limit: int = Field(default=2000, ge=1, le=4000, description='Optional. Maximum characters in the details or delivery page.')
    step_offset: int = Field(default=0, ge=0, le=2**63-7, description='Optional. For the task overview, use next_step_offset to list more steps.')


def interaction_read_tool(store, run, *, accessible=False, source_messages=None):
    history = ConversationHistory(store, run)
    allowed = None if source_messages is None else frozenset(
        ref for source in source_messages
        for ref in (source['message_ref'], *source.get('message_refs', {}).values())
    )

    @tool(args_schema=InteractionRef)
    def read_interaction(message_ref: str, offset: int = 0, limit: int = 2000) -> dict:
        """Read one message from an accessible historical interaction and get the paired message references.
        Use it when the original conversation text is needed. A step can read only its assigned interactions.
        Request the other speaker's message separately or continue the same message at next_offset.
        Example: read_interaction(message_ref="<message ID from source_messages>", offset=0).
        """
        if allowed is not None and message_ref not in allowed:
            return {'status': 'unavailable'}
        try:
            return history.read_interaction(message_ref, offset, limit, accessible=accessible or allowed is not None)
        except KeyError:
            return {'status': 'unavailable'}

    return read_interaction


def conversation_history_tools(store, run, *, accessible_tasks=False):
    history = ConversationHistory(store, run)
    read_interaction = interaction_read_tool(store, run, accessible=accessible_tasks)

    @tool(args_schema=TaskReadArgs)
    def read_task(task_ref: str, step_ref: dict | None = None, offset: int = 0,
                  limit: int = 2000, step_offset: int = 0) -> dict:
        """Read an accessible task or inspect one recorded step for its outcome and evidence.
        Use it to verify what actually happened. Copy both run_id and step_key for step detail.
        The workspace field describes the task binding and access visible to this session.
        Historical deliveries are reference data and do not grant access to the original files.
        """
        ref = StepRef.model_validate(step_ref) if step_ref is not None else None
        try:
            return history.read_task(task_ref, ref, offset, limit, step_offset, accessible=accessible_tasks)
        except KeyError:
            return {'status': 'unavailable'}

    return [read_interaction, read_task]
