"""Read-only tools bound to one execution thread."""

import asyncio

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from .projects import UNAVAILABLE


class SearchMemoryArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: str = Field(min_length=1, max_length=256, description=(
        'Required. Search terms describing the project convention or fact you need. '
        'Use a focused topic, such as report output directory.'))
    limit: int = Field(default=4, ge=1, le=4, description='Optional. Maximum matching references to return. Defaults to four.')


class ReadMemoryArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ref: str = Field(min_length=1, max_length=128, description='Required. Copy the id from a search_memory hit in this thread.')
    version: int = Field(ge=1, description='Required. Copy the version from the same hit to check that the memory is still current.')
    offset: int = Field(default=0, ge=0, le=800, description='Optional. Character offset into the fact. Defaults to zero.')
    limit: int = Field(default=400, ge=1, le=800, description='Optional. Maximum characters to load starting at offset. Defaults to 400.')


def project_memory_tools(execution):
    @tool(args_schema=SearchMemoryArgs)
    async def search_memory(query: str, limit: int = 4) -> dict:
        """Find saved project facts relevant to the current step or work unit.
        This returns references. Call read_memory to load a hit.
        Example: search_memory(query="report output directory", limit=2).
        Use a few specific terms before retrying; the thread allows four distinct searches.
        """
        query = ' '.join(query.split())
        if not query:
            return {'hits': [], 'status': 'empty_query'}
        try:
            return await asyncio.to_thread(execution.search, query, limit)
        except UNAVAILABLE:
            return {'hits': [], 'status': 'unavailable'}

    @tool(args_schema=ReadMemoryArgs)
    async def read_memory(ref: str, version: int, offset: int = 0, limit: int = 400) -> dict:
        """Load a project fact from this thread's search results into the next model request.
        Example: read_memory(ref="<id from search>", version=1, offset=0).
        The result confirms the requested reference. If it is unavailable, search again for a current reference.
        """
        try:
            return await asyncio.to_thread(execution.read, ref, version, offset, limit)
        except UNAVAILABLE:
            return {'status': 'unavailable'}

    return [search_memory, read_memory]
