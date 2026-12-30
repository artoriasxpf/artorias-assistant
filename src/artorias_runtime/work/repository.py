"""Transactional queue for general work units. Request IDs correlate delivery events."""
import json
import os

from artorias_shared.ids import uid
from .progress import general_steps


def event(db, run, kind, payload):
    return db.execute(
        'INSERT INTO events(session,run,kind,payload) VALUES(?,?,?,?) RETURNING seq',
        (run['session'], run['id'], kind, json.dumps(payload, ensure_ascii=False)),
    ).fetchone()[0]


def progress_event(db, run, kind, payload=None, *, outcome=None, always=False):
    payload = dict(payload or {}, step_id=run['step_id'], step_key=run['step_key'])
    steps = general_steps(db, run['step_id'], unit_id=payload.get('unit_id'), outcome=outcome)
    if steps:
        payload.update(plan_id=run['step_id'], steps=steps)
    if steps or always:
        event(db, run, kind, payload)
    return bool(steps)


def _add_unit(db, step_id, name, goal, groups=None):
    unit_id = uid()
    db.execute('INSERT INTO execution_units(id,step_id,name,goal,dependencies) VALUES(?,?,?,?,?)',
               (unit_id, step_id, name, goal, '[]'))
    exclusive = bool(set(groups or ()) & {'project_write', 'execution', 'browser', 'computer_use'})
    db.execute('INSERT INTO unit_jobs(unit_id,tool_groups,exclusive) VALUES(?,?,?)',
               (unit_id, json.dumps(groups), exclusive))
    return unit_id


def _dependencies(db, unit_id, names, units):
    db.execute('UPDATE execution_units SET dependencies=? WHERE id=?', (json.dumps(names), unit_id))
    db.executemany('INSERT INTO unit_dependencies(unit_id,prerequisite_id) VALUES(?,?)',
                   [(unit_id, units[name]) for name in names])


def install(db, step_id, root_id, proposal):
    units = {item.key: _add_unit(db, step_id, item.key, f'{item.goal}；产出 {item.output}', item.tool_groups)
             for item in proposal.units}
    for item in proposal.units:
        _dependencies(db, units[item.key], item.depends_on, units)
    _dependencies(db, root_id, list(units), units)
    db.execute("UPDATE execution_units SET resume_graph=0,goal=?,status='ready' WHERE id=?",
               (proposal.combine, root_id))
    db.execute('INSERT INTO execution_plans(step_id,proposal) VALUES(?,?)',
               (step_id, proposal.model_dump_json()))


def start_step(store, run, step, proposal):
    with store.tx() as db:
        previous = db.execute('SELECT id FROM execution_steps WHERE origin_run=? AND step_key=?',
                              (run['id'], step['key'])).fetchone()
        if previous:
            raise ValueError('步骤已有执行记录，请核对执行状态')
        step_id = uid()
        db.execute('INSERT INTO execution_steps(id,origin_run,step_key) VALUES(?,?,?)',
                   (step_id, run['id'], step['key']))
        root = _add_unit(db, step_id, 'root', '')
        db.execute('INSERT INTO execution_limits(step_id,call_limit) VALUES(?,?)',
                   (step_id, max(1, int(os.getenv('ARTORIAS_WORK_MODEL_CALLS', '80')))))
        if proposal:
            install(db, step_id, root, proposal)
        db.execute("UPDATE task_steps SET status='executing' WHERE run=? AND key=?",
                   (run['id'], step['key']))
        db.execute("UPDATE runs SET status='work_active' WHERE id=?", (run['id'],))
        db.execute("UPDATE jobs SET status='parked' WHERE run=?", (run['id'],))
        event(db, run, 'task.started', {'task_id': step['task'], 'key': step['key']})
        if proposal:
            progress_event(db, dict(run, step_id=step_id, step_key=step['key']), 'work.plan.created',
                           {'units': [item.key for item in proposal.units]})
    return step_id


def claim(db):
    row = db.execute("""
        SELECT r.*, u.id AS unit_id, u.step_id, s.step_key, j.decision, j.submission, j.tool_groups, j.repair_pending
        FROM unit_jobs j JOIN execution_units u ON u.id=j.unit_id
        JOIN execution_steps s ON s.id=u.step_id JOIN execution_limits l ON l.step_id=s.id
        JOIN runs r ON r.id=s.origin_run
        WHERE u.status='ready' AND NOT EXISTS (SELECT 1 FROM runtime_leases WHERE resource='unit/' || u.id) AND (l.paused=0 OR j.submission IS NOT NULL)
          AND r.status IN ('work_active','work_waiting','waiting','device_waiting','timer_waiting')
          AND NOT EXISTS (
            SELECT 1 FROM unit_dependencies d JOIN execution_units p ON p.id=d.prerequisite_id
            WHERE d.unit_id=u.id AND p.status!='done')
          AND NOT EXISTS (
            SELECT 1 FROM execution_units sibling JOIN unit_jobs active ON active.unit_id=sibling.id
            WHERE sibling.step_id=u.step_id AND sibling.status='running'
              AND (active.exclusive=1 OR j.exclusive=1))
        ORDER BY u.updated_at, u.rowid LIMIT 1
    """).fetchone()
    if row is None:
        return None
    attempt = uid()
    db.execute("UPDATE execution_units SET status='running' WHERE id=?", (row['unit_id'],))
    db.execute("INSERT INTO execution_runs(id,unit_id,status) VALUES(?,?,'running')",
               (attempt, row['unit_id']))
    db.execute('UPDATE unit_jobs SET attempt_id=? WHERE unit_id=?', (attempt, row['unit_id']))
    db.execute("UPDATE runs SET status='work_active' WHERE id=?", (row['id'],))
    result = dict(row)
    if row['repair_pending']:
        saved = db.execute('SELECT state FROM unit_submission_repair WHERE unit_id=?', (row['unit_id'],)).fetchone()
        result['repair_state'] = json.loads(saved[0]) if saved else {}
    plan = db.execute('SELECT proposal FROM execution_plans WHERE step_id=?',(row['step_id'],)).fetchone()
    if plan:
        name = db.execute('SELECT name FROM execution_units WHERE id=?',(row['unit_id'],)).fetchone()[0]
        spec = next((item for item in json.loads(plan[0])['units'] if item['key']==name), None)
        if spec and spec.get('executor_type')=='computer_use':
            result['computer_unit'] = spec
    result['attempt_id'] = attempt
    result['decision'] = json.loads(row['decision']) if row['decision'] else None
    result['unit_tool_groups'] = json.loads(row['tool_groups'])
    result['planned'] = progress_event(db, result, 'work.unit.started',
                                       {'unit_id': row['unit_id'], 'attempt_id': attempt})
    return result


def owned(db, run):
    return db.execute("""
        SELECT u.* FROM unit_jobs j JOIN execution_units u ON u.id=j.unit_id
        WHERE j.unit_id=? AND j.attempt_id=? AND u.status='running'
    """, (run['unit_id'], run['attempt_id'])).fetchone()


def refresh(db, run):
    step_id = run['step_id']
    db.execute("""
        WITH RECURSIVE blocked(id) AS (
            SELECT d.unit_id FROM unit_dependencies d JOIN execution_units u ON u.id=d.prerequisite_id
            WHERE u.step_id=? AND u.status IN ('failed','blocked')
            UNION
            SELECT d.unit_id FROM unit_dependencies d JOIN blocked b ON b.id=d.prerequisite_id
        )
        UPDATE execution_units SET status='blocked'
        WHERE id IN (SELECT id FROM blocked) AND status='ready'
    """, (step_id,))
    states = {row[0] for row in db.execute('SELECT status FROM execution_units WHERE step_id=?', (step_id,))}
    runnable = db.execute("""
        SELECT 1 FROM execution_units u WHERE u.step_id=? AND u.status='ready'
        AND NOT EXISTS (SELECT 1 FROM unit_dependencies d JOIN execution_units p ON p.id=d.prerequisite_id
                        WHERE d.unit_id=u.id AND p.status!='done')
    """, (step_id,)).fetchone()
    paused = db.execute('SELECT paused FROM execution_limits WHERE step_id=?', (step_id,)).fetchone()[0]
    if 'running' in states or (runnable and not paused):
        status = 'work_active'
    elif 'waiting' in states:
        status = 'waiting'
    elif 'device_waiting' in states:
        status = 'device_waiting'
    elif 'timer_waiting' in states and not (runnable and paused):
        status = 'timer_waiting'
    elif runnable and paused:
        status = 'work_waiting'
    else:
        if states & {'failed', 'blocked'}:
            db.execute("UPDATE task_steps SET status='failed' WHERE run=? AND key=? AND status='executing'",
                       (run['id'], run['step_key']))
        db.execute("UPDATE jobs SET status='queued' WHERE run=?", (run['id'],))
        status = 'queued'
    db.execute('UPDATE runs SET status=? WHERE id=?', (status, run['id']))


def finish(db, run, action, payload=None):
    unit = owned(db, run)
    if unit is None:
        return
    payload = payload or {}
    state, resume = 'ready', 1
    approval_seq = None
    progress = None
    outcome = None
    if action == 'plan':
        from .models import WorkProposal
        install(db, run['step_id'], unit['id'], WorkProposal.model_validate(payload))
        resume = 0
        progress = ('work.plan.created', {'units': [item['key'] for item in payload['units']]})
    elif action == 'add_cur_dependency':
        from .models import WorkProposal
        # Install the child and the parent edge in the same transaction as parking.
        spec, = WorkProposal.model_validate(payload).units
        if unit['name']=='root' or spec.executor_type!='computer_use' or spec.depends_on:
            raise ValueError('Invalid CUR dependency')
        plan=json.loads(db.execute('SELECT proposal FROM execution_plans WHERE step_id=?',(run['step_id'],)).fetchone()[0])
        parent=next(item for item in plan['units'] if item['key']==unit['name'])
        names=json.loads(unit['dependencies'])
        if any(item['key'] in names and item.get('executor_type')=='computer_use' for item in plan['units']):
            raise ValueError('This unit already has a CUR dependency')
        spec.key='cur_'+unit['id'][:32]
        spec.depends_on=names.copy()
        parent['depends_on']=[*names,spec.key]
        plan['units'].append(spec.model_dump())
        WorkProposal.model_validate(plan)
        child=_add_unit(db,run['step_id'],spec.key,spec.goal,spec.tool_groups)
        units={r['name']:r['id'] for r in db.execute('SELECT id,name FROM execution_units WHERE step_id=?',(run['step_id'],)).fetchall()}
        _dependencies(db,child,names,units)
        db.execute('INSERT INTO unit_dependencies(unit_id,prerequisite_id) VALUES(?,?)',(unit['id'],child))
        db.execute('UPDATE execution_units SET dependencies=? WHERE id=?',(json.dumps(parent['depends_on']),unit['id']))
        db.execute('UPDATE execution_plans SET proposal=? WHERE step_id=?',(json.dumps(plan,ensure_ascii=False),run['step_id']))
        resume=0
        progress=('work.plan.created',{'units':[spec.key]})
    elif action == 'complete':
        state, resume = 'done', 0
        db.execute('UPDATE execution_units SET result=? WHERE id=?', (payload['result'], unit['id']))
        outcome = payload.get('outcome', 'completed')
        details = {key: payload[key] for key in (
            'evidence', 'covered', 'not_covered', 'assumptions', 'blockers', 'references', 'limitations',
        ) if payload.get(key)}
        if outcome != 'completed':
            details['outcome'] = outcome
            if run.get('computer_unit') or payload.get('cur_blocked'):
                details['cur_blocked'] = True
        if details:
            db.execute('INSERT INTO unit_result_details(unit_id,details) VALUES(?,?)',
                       (unit['id'], json.dumps(details, ensure_ascii=False)))
        progress = ('work.unit.completed', {'unit_id': unit['id'], 'name': unit['name'], 'outcome': outcome})
    elif action == 'approval':
        state = 'waiting'
        approval_seq = event(db, run, 'approval.requested', dict(payload, unit_id=unit['id']))
    elif action == 'condition_wait':
        from artorias_runtime.scheduler.waits import park_condition
        park_condition(db, run, payload)
        state = 'timer_waiting'
        progress = ('condition.waiting', dict(payload, unit_id=unit['id']))
    elif action == 'timer_wait':
        from artorias_runtime.scheduler.waits import park
        park(db, run, payload)
        state = 'timer_waiting'
        progress = ('timer.waiting', dict(payload, unit_id=unit['id']))
    elif action == 'device_wait':
        from artorias_runtime.scheduler.device_wait import park
        park(db, run, payload)
        state = 'device_waiting'
        progress = ('device.waiting', payload)
    elif action == 'pause':
        changed = db.execute("""UPDATE execution_limits SET paused=1,generation=generation+1
            WHERE step_id=? AND paused=0 RETURNING generation,call_limit""", (run['step_id'],)).fetchone()
        if changed:
            outcome = 'suspended'
            progress = ('execution.pause', dict(changed, unit_id=unit['id'], status=outcome))
    elif action == 'fail':
        state, resume = 'failed', 0
        progress = ('work.unit.failed', dict(payload, unit_id=unit['id']))
    db.execute('UPDATE execution_runs SET status=? WHERE id=?', (action, run['attempt_id']))
    db.execute('UPDATE execution_units SET status=?,resume_graph=? WHERE id=?', (state, resume, unit['id']))
    db.execute('UPDATE unit_jobs SET attempt_id=NULL,decision=NULL,approval_seq=?,submission=NULL,side_effect_started=0,repair_pending=? WHERE unit_id=?',
               (approval_seq, int(payload.get('repair_pending', False)), unit['id']))
    if payload.get('repair_state') and payload.get('repair_pending'):
        db.execute('INSERT INTO unit_submission_repair(unit_id,state) VALUES(?,?) ON CONFLICT(unit_id) DO UPDATE SET state=excluded.state',
                   (unit['id'], json.dumps(payload['repair_state'], ensure_ascii=False)))
    else:
        db.execute('DELETE FROM unit_submission_repair WHERE unit_id=?', (unit['id'],))
    refresh(db, run)
    if progress:
        kind, details = progress
        progress_event(db, run, kind, details, outcome=outcome, always=True)


def save_submission(store, run, action, payload):
    """Persist a submission and its tool call ID before the graph exits."""
    from artorias_runtime.permissions import tool_call

    call_id = tool_call.get()
    with store.tx() as db:
        if owned(db, run) is None:
            raise ValueError('工作单元已结束')
        existing = db.execute('SELECT submission FROM unit_jobs WHERE unit_id=?', (run['unit_id'],)).fetchone()[0]
        if existing is not None:
            prior = json.loads(existing)
            if call_id and prior.get('tool_call_id') == call_id and prior['action'] == action:
                return prior['payload']
            raise ValueError('本次单元已提交结果')
        receipt = {'action': action, 'payload': payload, 'tool_call_id': call_id}
        db.execute('UPDATE unit_jobs SET submission=? WHERE unit_id=?',
                   (json.dumps(receipt, ensure_ascii=False), run['unit_id']))
        return payload


def cancel(db, run, *, status='cancelled'):
    steps = {}
    for job in db.execute("""
        SELECT j.*,s.id AS step_id,s.step_key FROM unit_jobs j JOIN execution_units u ON u.id=j.unit_id
        JOIN execution_steps s ON s.id=u.step_id WHERE s.origin_run=? AND u.status NOT IN ('done','failed','blocked')
    """, (run['id'],)).fetchall():
        steps[job['step_id']] = job['step_key']
        db.execute('DELETE FROM unit_submission_repair WHERE unit_id=?', (job['unit_id'],))
        if job['attempt_id']:
            db.execute("UPDATE execution_runs SET status='cancelled' WHERE id=?", (job['attempt_id'],))
        if job['approval_seq']:
            event(db, run, 'approval.closed', {'request_seq': job['approval_seq'], 'reason': 'cancelled'})
        db.execute("UPDATE execution_units SET status='cancelled' WHERE id=?", (job['unit_id'],))
        db.execute('UPDATE unit_jobs SET attempt_id=NULL,approval_seq=NULL,decision=NULL WHERE unit_id=?', (job['unit_id'],))

    for step_id, step_key in steps.items():
        progress_event(db, dict(run, step_id=step_id, step_key=step_key), 'work.plan.stopped',
                       {'status': status})

    if db.execute("SELECT 1 FROM sqlite_master WHERE name='task_steps'").fetchone():
        steps = db.execute("""UPDATE task_steps SET status='interrupted'
            WHERE run=? AND status='executing' RETURNING key,task""", (run['id'],)).fetchall()
        for step in steps:
            event(db, run, 'task.interrupted', {'key': step['key'], 'task_id': step['task']})


def begin_side_effect(store, run):
    with store.tx() as db:
        if owned(db, run) is None:
            raise ValueError('工作单元已结束')
        db.execute('UPDATE unit_jobs SET side_effect_started=1 WHERE unit_id=?', (run['unit_id'],))


def recover(db):
    # The local app has one scheduler process. Its former workers are gone.
    for row in db.execute("""
        SELECT r.*, s.id AS step_id, s.step_key, j.unit_id, j.attempt_id
        FROM unit_jobs j JOIN execution_units u ON u.id=j.unit_id
        JOIN execution_steps s ON s.id=u.step_id JOIN runs r ON r.id=s.origin_run
        WHERE j.attempt_id IS NOT NULL AND j.submission IS NULL AND j.side_effect_started=1
    """).fetchall():
        finish(db, row, 'fail', {'reason': '执行中断时存在未核对的写入或命令，请检查实际产物后继续。'})
    db.execute("""UPDATE execution_runs SET status='interrupted' WHERE id IN
        (SELECT attempt_id FROM unit_jobs WHERE attempt_id IS NOT NULL)""")
    db.execute("""UPDATE execution_units SET status='ready',resume_graph=1 WHERE status='running'
        AND id IN (SELECT unit_id FROM unit_jobs WHERE attempt_id IS NOT NULL)""")
    db.execute('UPDATE unit_jobs SET attempt_id=NULL WHERE attempt_id IS NOT NULL')


def record_plan_review(store, run, round_id, update):
    """Consume a completed round and reserve at most one hint per root."""
    unit_id = run['unit_id']
    select_state = 'SELECT * FROM unit_plan_review_state WHERE unit_id=?'
    while True:
        rows = store.query(select_state, (unit_id,))
        previous = rows[0] if rows else None
        if previous and (previous['hint_reserved_at'] or previous['last_round_id'] == round_id):
            return None
        facts = json.loads(previous['facts']) if previous else {}
        # The update resolves workspace paths and can query the workspace catalog.
        reason, observation = update(facts)
        if not facts:
            return None
        with store.tx() as db:
            if owned(db, run) is None:
                return None
            current = db.execute(select_state, (unit_id,)).fetchone()
            if (dict(current) if current else None) != previous:
                continue
            db.execute("""
                INSERT INTO unit_plan_review_state(unit_id,last_round_id,facts,hint_reserved_at,trigger_reason)
                VALUES (?,?,?,CASE WHEN CAST(? AS TEXT) IS NOT NULL THEN CURRENT_TIMESTAMP END,?)
                ON CONFLICT(unit_id) DO UPDATE SET last_round_id=excluded.last_round_id,
                    facts=excluded.facts, hint_reserved_at=excluded.hint_reserved_at,
                    trigger_reason=excluded.trigger_reason, updated_at=CURRENT_TIMESTAMP
            """, (unit_id, round_id, json.dumps(facts), reason, reason))
            return observation
