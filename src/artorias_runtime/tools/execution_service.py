"""Execution records and runner reconciliation for in-place jobs."""
import httpx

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
                        if result['execution_status'] == 'unknown' and getattr(runner, 'supports_local_background', False):
                            self.repo.save(plan['id'], 'unknown', result)
                        elif result['execution_status'] not in ('running','prepared','unknown'):
                            self.repo.save(plan['id'], 'completed', result)
                            if getattr(self.repo.store, 'local_timers', False):
                                from artorias_runtime.scheduler.resources import release_holder
                                release_holder(self.repo.store, plan['id'])
                    except Exception:
                        pass
                continue
            self.repo.save(plan['id'], 'unknown', {
                'execution_id': plan['id'], 'execution_status': 'unknown',
                'error': '历史执行记录缺少 runner，无法核实；不会自动重跑。',
            })

    async def reconcile_cancelled(self):
        """Cancel runner-owned jobs even if their graph worker has been released."""
        rows = self.repo.store.query("""SELECT p.id FROM python_executions p JOIN runs r ON r.id=p.run_id
            WHERE p.status='running' AND r.status IN ('cancelled','failed','interrupted')""")
        for item in rows:
            row = self.repo.get(item['id'])
            plan = row['plan']
            runner = self.runner(plan['kind'], plan['location_id']) if 'runner' in plan else None
            if not getattr(runner, 'supports_local_background', False):
                continue
            try:
                result = await runner.cancel(item['id'])
                state = result['execution_status']
                if state not in ('running', 'prepared'):
                    self.repo.save(item['id'], 'unknown' if state == 'unknown' else 'completed', result)
                    if state != 'unknown':
                        from artorias_runtime.scheduler.resources import release_holder
                        release_holder(self.repo.store, item['id'])
            except Exception:
                # Retry on the next pass; an absent receipt is not confirmation.
                continue

    async def collect_background(self):
        """Collect terminal receipts independently of graph polling or budgets."""
        rows = self.repo.store.query("""SELECT p.id FROM python_executions p
            JOIN resource_leases l ON l.holder=p.id WHERE p.status='running'""")
        for item in rows:
            row = self.repo.get(item['id'])
            plan = row['plan']
            runner = self.runner(plan['kind'], plan['location_id'])
            if not getattr(runner, 'supports_local_background', False):
                continue
            try:
                result = await runner.status(item['id'])
                state = result['execution_status']
                if state not in ('running','prepared'):
                    self.repo.save(item['id'], 'unknown' if state == 'unknown' else 'completed', result)
                    from artorias_runtime.scheduler.waits import now_ms
                    from artorias_runtime.scheduler.resources import release_holder
                    if state != 'unknown':
                        release_holder(self.repo.store, item['id'])
                    with self.repo.store.tx() as db:
                        db.execute("UPDATE wait_conditions SET due_ms=? WHERE kind='process' AND correlation_id=?",
                                   (now_ms(), item['id']))
            except (KeyError, ValueError, OSError, httpx.HTTPError):
                continue

    async def supervise(self):
        import asyncio
        while True:
            await self.reconcile_cancelled()
            await self.collect_background()
            await asyncio.sleep(.5)
