"""Execution records and runner reconciliation for in-place jobs."""
from artorias_shared.ports.execution import WorkspaceRunnerPort, WorkspaceRunnerUpdatesPort
from artorias_runtime.storage.executions import ExecutionRepository


class ExecutionService:
    def __init__(self, data, store, runners: dict[tuple[str, str], WorkspaceRunnerPort] | None = None, *, resolve_runner=None):
        self.repo = ExecutionRepository(store)
        from artorias_runtime.workspace.connectors.runner import configured_runners
        self.resolve_runner = resolve_runner
        self.runners = dict(configured_runners() if runners is None else runners)

    runners: dict[tuple[str, str], WorkspaceRunnerPort]

    def runner(self, kind, location):
        runner = self.runners.get((kind, location))
        return runner if runner is not None or self.resolve_runner is None else self.resolve_runner(kind, location)

    async def recover(self, workspace_factory):
        """Reconcile runner-owned executions; never replay uncertain commands."""
        rows = self.repo.store.query(
            "SELECT id,status FROM python_executions WHERE status IN ('running','collected')")
        for item in rows:
            row = self.repo.get(item['id'])
            if row is None:
                continue
            plan = row['plan']
            if 'runner' in plan:
                runner = self.runner(plan['kind'], plan['location_id'])
                if runner and not (isinstance(runner, WorkspaceRunnerUpdatesPort) and runner.deferred):
                    try:
                        result = await runner.status(plan['id'])
                        if result['execution_status'] not in ('running','prepared','unknown'):
                            self.repo.save(plan['id'], 'completed', result)
                    except Exception:
                        pass
                continue
            self.repo.save(plan['id'], 'unknown', {
                'execution_id': plan['id'], 'execution_status': 'unknown',
                'error': '历史执行记录缺少 runner，无法核实；不会自动重跑。',
            })
