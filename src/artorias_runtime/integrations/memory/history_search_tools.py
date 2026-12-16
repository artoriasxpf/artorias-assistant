"""Model-facing search for previous conversations and tasks."""

from datetime import date
from typing import Literal

from langchain_core.tools import tool
from pydantic import Field, model_validator

from artorias_runtime.tools.schemas.common import SchemaObject

from .history_search import HistorySearch


_DEFAULT_TASK_SCOPE = 'accessible_sessions'


class SearchTasksArgs(SchemaObject):
    task_ref: str | None = Field(default=None, min_length=1, max_length=128, description=(
        'Required when query is omitted. Copy a known task ID for exact lookup. Omit when using query.'
    ))
    query: str | None = Field(default=None, min_length=1, max_length=500, description=(
        'Required when task_ref is omitted. Use focused keywords such as the project or deliverable name.'
    ))
    scope: Literal['current_session', 'accessible_sessions'] = Field(default=_DEFAULT_TASK_SCOPE, description=(
        'Optional. Defaults to accessible_sessions, covering all sessions under the current account. '
        'Use current_session only to restrict results to this conversation.'
    ))
    limit: int = Field(default=5, ge=1, le=10, description='Optional. Maximum number of matching tasks.')

    @model_validator(mode='after')
    def check_lookup(self):
        if sum(bool(value and value.strip()) for value in (self.task_ref, self.query)) != 1:
            raise ValueError('Provide exactly one nonblank task_ref or query.')
        return self


class SearchInteractionsArgs(SchemaObject):
    query: str = Field(min_length=1, max_length=500, description='Required. Use distinctive keywords from the discussion.')
    role: Literal['user', 'assistant'] | None = Field(
        default=None, description='Optional. Restrict matches to messages written by this speaker.',
    )
    date_from: date | None = Field(default=None, description='Optional. First UTC date to include, YYYY-MM-DD.')
    date_to: date | None = Field(default=None, description='Optional. Last UTC date to include, YYYY-MM-DD.')
    cursor: int = Field(default=0, ge=0, le=100, description='Optional. Copy next_cursor from the same query for more matches.')
    limit: int = Field(default=5, ge=1, le=10, description='Optional. Maximum number of distinct interactions in this page.')

    @model_validator(mode='after')
    def check_filters(self):
        if not self.query.strip():
            raise ValueError('Provide at least one search term.')
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError('date_from must be on or before date_to.')
        return self


def conversation_search_tools(task_search, run):
    history = HistorySearch(task_search, run)

    @tool(args_schema=SearchTasksArgs)
    def search_tasks(task_ref=None, query=None, scope=_DEFAULT_TASK_SCOPE, limit=5) -> dict:
        """Find previous tasks even from a new conversation. Use a returned task_ref with read_task.
        Recent activity can improve keyword ranking. Older tasks remain searchable.
        If several matches fit, clarify which task the user means. This lookup cannot count all tasks.
        An unavailable index means keyword search could not run. Use a known task ID if available.
        For a past report: search_tasks(query="sales report").
        For this conversation only: search_tasks(query="sales report", scope="current_session").
        For a known task ID: search_tasks(task_ref="<known task ID>").
        """
        return history.tasks(task_ref.strip() if task_ref else None, query.strip() if query else None, scope, limit)

    @tool(args_schema=SearchInteractionsArgs)
    def search_interactions(query, role=None, date_from=None, date_to=None, cursor=0, limit=5) -> dict:
        """Find prior discussion in the current session when the source message ID is unknown.
        Copy a returned message_ref into read_interaction to verify the original exchange.
        When incomplete is true, use narrower keywords or retry after indexing catches up.
        Example: search_interactions(query="runtime rollout", role="user").
        """
        return history.messages(query.strip(), role or '', date_from.isoformat() if date_from else '',
                                date_to.isoformat() if date_to else '', cursor, limit)

    return [search_tasks, search_interactions]
