"""Ownership checks shared by task planning, execution and history."""

from artorias_runtime.integrations.memory.sources import ScopeResolver


def require_task(db, session, task_id):
    task = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
    if task is None or not ScopeResolver.same_owner(db, session, task['session']):
        raise KeyError(task_id)
    return task


def require_execution_task(db, session, run_id, task_id):
    task = require_task(db, session, task_id)
    if not db.execute("""
        SELECT 1 FROM task_steps s JOIN runs r ON r.id=s.run
        WHERE s.task=? AND r.session=? AND r.id=?
    """, (task_id, session, run_id)).fetchone():
        raise KeyError(task_id)
    return task
