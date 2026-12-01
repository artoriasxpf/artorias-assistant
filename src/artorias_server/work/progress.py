"""Timeline projections for current plans and archived analysis plans."""
import json
from graphlib import TopologicalSorter
from heapq import heapify, heappop, heappush


def ordered(units, dependencies):
    """Follow dependency order, using scheduler order to break ties."""
    graph = TopologicalSorter(dependencies)
    graph.prepare()
    positions = {key: index for index, key in enumerate(units)}
    ready = [positions[key] for key in graph.get_ready()]
    keys = list(units)
    heapify(ready)
    while ready:
        key = keys[heappop(ready)]
        yield units[key]
        graph.done(key)
        for successor in graph.get_ready():
            heappush(ready, positions[successor])


def analysis_steps(db, plan):
    units, dependencies = {}, {}
    for row in db.execute(
        "SELECT id,kind,inputs,dependencies,status FROM work_units WHERE plan=? AND status!='obsolete' ORDER BY ordinal",
        (plan,),
    ):
        inputs = json.loads(row['inputs'])
        paths = inputs.get('paths', [])
        units[row['id']] = dict(
            id=row['id'], kind=row['kind'], status=row['status'],
            target=inputs.get('reference') or '、'.join(paths[:2]),
            target_count=len(paths), start=inputs.get('start'),
        )
        dependencies[row['id']] = json.loads(row['dependencies'])
    return list(ordered(units, {key: [dep for dep in deps if dep in units]
                                for key, deps in dependencies.items()}))


def general_steps(db, step, *, unit_id=None, outcome=None):
    row = db.execute('SELECT proposal FROM execution_plans WHERE step_id=?', (step,)).fetchone()
    if row is None:
        return []
    proposal = json.loads(row['proposal'])
    specs = {unit['key']: unit for unit in proposal['units']}
    units, dependencies = {}, {}
    for row in db.execute("""
        SELECT u.id,u.name,u.status,u.dependencies,json_extract(r.details,'$.outcome') AS outcome
        FROM execution_units u LEFT JOIN unit_result_details r ON r.unit_id=u.id
        WHERE u.step_id=? ORDER BY u.rowid
    """, (step,)):
        name = row['name']
        spec = specs.get(name, {})
        status = {'done': row['outcome'] or 'completed', 'ready': 'pending'}.get(row['status'], row['status'])
        if outcome and row['id'] == unit_id:
            status = outcome
        units[name] = dict(
            id=row['id'], kind='synthesis' if name == 'root' else 'work',
            goal=spec.get('goal', proposal['combine']), output=spec.get('output'), status=status,
        )
        dependencies[name] = json.loads(row['dependencies'])
    return list(ordered(units, dependencies))
