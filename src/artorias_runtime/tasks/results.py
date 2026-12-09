"""Paginated retrieval of current Task and direct source Task deliveries."""
from typing import Annotated

from langchain_core.tools import tool
from pydantic import Field


def result_tool(store, session_id, task_id, consumer_run=None, consumer_key=None):
    @tool
    def task_result_read(
        run_id: Annotated[str, Field(description='Required run_id from result_ref.')],
        step_key: Annotated[str, Field(description='Required step_key from the same result_ref.')],
        offset: Annotated[int, Field(description='Default 0. Character offset in the delivery. Resume at next_offset.')] = 0,
        limit: Annotated[int, Field(description='Default 4000. Maximum characters to return (1-8000).')] = 4000,
    ) -> dict:
        """Read a declared dependency in this run, or a past delivery from this task or its direct source. Use when a preview is incomplete and the text is needed for reuse."""
        if offset < 0 or not 1 <= limit <= 8000:
            raise ValueError('Invalid result page')
        import json
        consumers=store.query('SELECT scope FROM task_steps WHERE task=? AND run=? AND key=?',(task_id,consumer_run,consumer_key))
        scope=json.loads(consumers[0]['scope']) if consumers else {}
        declared=scope.get('depends_on',[])+[w['step_key'] for w in scope.get('step_spec',{}).get('wait_for',[])]
        dependency=consumer_run==run_id and step_key in declared
        if consumer_run == run_id and not dependency:
            raise ValueError('Current-run result is not a declared dependency of this step')
        rows = store.query(
            "SELECT s.result FROM task_steps s JOIN tasks t ON t.id=s.task "
            "JOIN tasks current ON current.id=? AND current.session=t.session "
            "WHERE t.session=? AND (t.id=current.id OR t.id=current.source_task OR ?=1) "
            "AND s.run=? AND s.key=? AND s.status='delivered'",
            (task_id, session_id, int(dependency), run_id, step_key),
        )
        if not rows:
            raise ValueError('Result not available in this Task or its direct source')
        result = rows[0]['result']
        next_offset = offset+limit if offset+limit < len(result) else None
        return {'content': result[offset:offset+limit], 'offset': offset, 'next_offset': next_offset,
                'total_chars': len(result), 'has_more': next_offset is not None}
    return task_result_read
