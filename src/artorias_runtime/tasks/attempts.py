"""Bounded execution facts for planning and continuing unfinished tasks."""

import json
from collections import Counter

from artorias_runtime.integrations.memory.sources import ScopeResolver
from .access import require_task


def previous_attempt(store, session, task_id, current_run):
    with store.snapshot() as db:
        try:
            require_task(db, session, task_id)
        except KeyError:
            return None
        rows = db.execute(f"""
        SELECT s.run,s.key,s.task,s.status,r.status AS run_status,r.session AS run_session,
               substr(json_extract(s.scope,'$.step_spec.goal'),1,180) AS goal,
               json_extract(s.scope,'$.depends_on') AS deps,
               json_extract(s.scope,'$.step_spec.wait_for') AS waits,
               json_extract(s.result_json,'$.submitted.step_outcome') AS outcome
        FROM task_steps s JOIN runs r ON r.id=s.run
        WHERE s.run=(
            SELECT p.run FROM task_steps p JOIN runs pr ON pr.id=p.run
            WHERE p.task=? AND pr.session IN ({ScopeResolver.VISIBLE_SESSIONS}) AND pr.rowid < (SELECT rowid FROM runs WHERE id=?)
            ORDER BY p.rowid DESC LIMIT 1
        ) ORDER BY s.rowid
    """, (task_id, session, current_run)).fetchall()
    # Old flat plans could put a prerequisite and its consumer in different tasks.
    related = {row['key'] for row in rows if row['task'] == task_id}
    dependencies = {
        row['key']: set(json.loads(row['deps'] or '[]')) |
        {gate['step_key'] for gate in json.loads(row['waits'] or '[]')}
        for row in rows
    }
    while True:
        expanded = related.copy()
        for key, deps in dependencies.items():
            if key in related or deps & related:
                expanded.update({key, *deps})
        if expanded == related:
            break
        related = expanded
    steps = [r for r in rows if r['key'] in related]
    if not steps or all(r['status'] == 'delivered' and r['outcome'] == 'completed' for r in steps):
        return None
    run_id = steps[0]['run']
    originating_session = steps[0]['run_session']
    facts = []
    for row in steps:
        key = row['key']
        fact = {k: row[k] for k in ('task', 'key', 'goal', 'status')}
        if dependencies[key]:
            fact['prerequisites'] = sorted(dependencies[key])
        if waits := json.loads(row['waits'] or '[]'):
            fact['review_gates'] = [
                {k: gate[k] for k in ('step_key', 'criterion_ref', 'artifact_role') if k in gate}
                for gate in waits
            ]
        if row['outcome']:
            fact['outcome'] = row['outcome']
        if row['status'] in ('failed', 'interrupted'):
            reasons = store.query("""
                SELECT substr(json_extract(payload,'$.reason'),1,300) AS reason FROM events
                WHERE session=? AND run=? AND kind IN ('task.failed','task.interrupted','work.unit.failed')
                  AND nullif(json_extract(payload,'$.reason'),'') IS NOT NULL
                  AND coalesce(json_extract(payload,'$.step_key'),json_extract(payload,'$.key'))=?
                ORDER BY seq DESC LIMIT 1
            """, (originating_session, run_id, key))
            if reasons and reasons[0]['reason']:
                fact['reason'] = reasons[0]['reason']
        facts.append(fact)
    attempt = {'run': run_id, 'run_status': steps[0]['run_status'], 'steps': facts}
    if attempt['run_status'] == 'failed' and not any(f.get('reason') for f in facts):
        failure = store.query("""SELECT substr(json_extract(payload,'$.error'),1,300) AS error
            FROM events WHERE session=? AND run=? AND kind='run.failed' ORDER BY seq DESC LIMIT 1""",
            (originating_session, run_id))
        if failure and failure[0]['error']:
            attempt['run_error'] = failure[0]['error']
    return attempt

def attempt_overview(attempt):
    return {
        'run': attempt['run'], 'run_status': attempt['run_status'],
        'step_counts': dict(Counter(step['status'] for step in attempt['steps'])),
        'details_omitted': True,
    }
