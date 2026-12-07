"""Execution records and runner reconciliation for in-place jobs."""
from artorias_runtime.storage.executions import ExecutionRepository


class ExecutionService:
    def __init__(self, data, store, runners=None):
        self.repo = ExecutionRepository(store)
        from .workspace_execution import configured_runners
        self.runners = configured_runners() if runners is None else dict(runners)

    async def recover(self, workspace_factory):
        """Reconcile runner-owned executions; never replay uncertain commands."""
        rows = self.repo.store.query(
            "SELECT id,status FROM python_executions WHERE status IN ('running','collected')")
        for item in rows:
            row = self.repo.get(item['id'])
            plan = row['plan']
            if 'runner' in plan:
                runner = self.runners.get((plan['kind'], plan['location_id']))
                if runner and not getattr(runner, "mailbox", None):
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
