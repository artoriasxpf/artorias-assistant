"""Paginated retrieval of current Task and direct source Task deliveries."""
from typing import Annotated

from langchain_core.tools import tool
from pydantic import Field

from artorias_runtime.integrations.memory.sources import ScopeResolver
from .access import require_execution_task, require_task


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
        with store.snapshot() as db:
            try:
                current = (require_execution_task(db, session_id, consumer_run, task_id) if consumer_run
                           else require_task(db, session_id, task_id))
                if not consumer_run and current['session'] != session_id:
                    raise KeyError(task_id)
                consumer = db.execute('SELECT scope FROM task_steps WHERE task=? AND run=? AND key=?',
                                      (task_id, consumer_run, consumer_key)).fetchone()
                scope = json.loads(consumer['scope']) if consumer else {}
                declared = scope.get('depends_on', []) + [
                    wait['step_key'] for wait in scope.get('step_spec', {}).get('wait_for', [])
                ]
                dependency = consumer_run == run_id and step_key in declared
                if consumer_run == run_id and not dependency:
                    raise ValueError('Current-run result is not a declared dependency of this step')
                row = db.execute("""
                    SELECT s.result,s.task,r.session FROM task_steps s JOIN runs r ON r.id=s.run
                    WHERE s.run=? AND s.key=? AND s.status='delivered'
                """, (run_id, step_key)).fetchone()
                if row is None or not ScopeResolver.same_owner(db, session_id, row['session']):
                    raise KeyError(step_key)
                if not dependency and row['task'] not in (task_id, current['source_task']):
                    raise KeyError(step_key)
                require_task(db, session_id, row['task'])
            except KeyError as exc:
                raise ValueError('Result not available in this Task or its direct source') from exc
        result = row['result']
        next_offset = offset+limit if offset+limit < len(result) else None
        return {'content': result[offset:offset+limit], 'offset': offset, 'next_offset': next_offset,
                'total_chars': len(result), 'has_more': next_offset is not None}
    return task_result_read
