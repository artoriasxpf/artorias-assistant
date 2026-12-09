"""Group-aware topological order for plan installation and orchestration."""


def task_group(item):
    return item.task_group if item.task_group is not None else item.key


def ordered_steps(items, *, active_key=None):
    groups = {item.key: task_group(item) for item in items}
    dependencies = {
        item.key: set(item.depends_on) | {wait.step_key for wait in item.step_spec.wait_for}
        for item in items
    }
    remaining = list(items)
    ordered = []
    placed = set()
    active_group = groups.get(active_key)
    while remaining:
        ready = [item for item in remaining if dependencies[item.key] <= placed]
        if not ready:
            raise ValueError('Invalid or cyclic dependencies')
        item = next((item for item in ready if groups[item.key] == active_group), ready[0])
        ordered.append(item)
        placed.add(item.key)
        remaining.remove(item)
        active_group = groups[item.key]
    return ordered
