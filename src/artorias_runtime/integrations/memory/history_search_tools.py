"""Model-facing search for previous conversations and tasks."""

from datetime import date
from typing import Literal

from langchain_core.tools import tool
from pydantic import Field, model_validator

from artorias_runtime.tools.schemas.common import SchemaObject

from .history_search import HistorySearch


class SearchTasksArgs(SchemaObject):
    task_ref: str | None = Field(default=None, min_length=1, max_length=128, description=(
        'Provide exactly one of task_ref and query. Copy a known task ID for exact lookup.'
    ))
    query: str | None = Field(default=None, min_length=1, max_length=500, description=(
        'Provide exactly one of task_ref and query. Use focused keywords for unknown task IDs.'
    ))
    scope: Literal['current_session', 'accessible_sessions'] = Field(default='current_session', description=(
        'Optional. Use accessible_sessions when the user refers to work from another session.'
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
    def search_tasks(task_ref=None, query=None, scope='current_session', limit=5) -> dict:
        """Find task candidates and return references for read_task.
        If several matches fit, use the conversation to clarify which task the user means.
        Examples: search_tasks(query="sales report") or search_tasks(task_ref="<known task ID>").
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
