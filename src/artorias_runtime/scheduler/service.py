"""Local scheduler with a bounded coroutine pool for work-unit attempts."""
import asyncio
import json
import logging
import os
from contextlib import aclosing, suppress
from artorias_shared.ids import uid
from . import leases

from artorias_runtime.tasks.errors import PlanInstallError
from artorias_runtime.work import repository as work


class Scheduler:
    def __init__(self, store, runtime, *, leased=False, lease_seconds=60):
        self.owner = uid() if leased else None
        self.lease_seconds = lease_seconds
        self.store, self.runtime = store, runtime
        self.active = {}

    async def loop(self):
        if not self.owner:
            self.store.recover()
        workers = max(1, int(os.getenv('ARTORIAS_RUNTIME_WORKERS', '4')))
        async with asyncio.TaskGroup() as group:
            for _ in range(workers):
                group.create_task(self._worker())

    async def _worker(self):
        while True:
            run = self.store.claim(self.owner, self.lease_seconds) if self.owner else self.store.claim()
            if run is None:
                await asyncio.sleep(.15)
                continue
            key = run.get('unit_id', run['id'])
            task = asyncio.create_task(self._leased_execute(run) if self.owner else self.execute(run))
            self.active[key] = (run['id'], task)
            try:
                await task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            finally:
                self.active.pop(key, None)

    async def _leased_execute(self, run):
        token = run['lease_token']
        marker = leases.current.set(token)
        try:
            execution = asyncio.create_task(self.execute(run))
        finally:
            leases.current.reset(marker)
        try:
            while True:
                done, _ = await asyncio.wait([execution], timeout=self.lease_seconds / 3)
                if done:
                    await execution
                    return
                with self.store.tx() as db:
                    leases.check(db, token)
                    db.execute('UPDATE runtime_leases SET expires=unixepoch()+? WHERE token=?',
                               (self.lease_seconds, token))
        except leases.LostLease:
            pass
        finally:
            if not execution.done():
                execution.cancel()
                with suppress(asyncio.CancelledError, leases.LostLease):
                    await execution
            # A shutdown leaves the lease for the next owner's recovery.
            if not execution.cancelled() and execution.exception() is None:
                with self.store.tx() as db:
                    db.execute('DELETE FROM runtime_leases WHERE token=?', (token,))

    async def execute(self, run):
        if run.get('unit_id'):
            try:
                await self.runtime.execute_unit(run)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                with self.store.tx() as db:
                    work.finish(db, run, 'fail', {'reason': str(error)[:1000]})
            return

        # The request run groups messages and events. It orchestrates TaskSteps
        # and produces the final reply after independently scheduled units settle.
        self.store.emit(run['session'], run['id'], 'run.started', {})
        final = ''
        approval = None
        try:
            scoped = dict(run, dispatch_work=hasattr(self.runtime, 'execute_unit'))
            async with aclosing(self.runtime.execute(scoped)) as events:
                async for kind, payload in events:
                    if kind == 'device.waiting':
                        from .device_wait import park
                        with self.store.tx() as db:
                            park(db, run, payload)
                            db.execute("UPDATE runs SET status='device_waiting' WHERE id=?", (run['id'],))
                            db.execute("UPDATE jobs SET status='device_waiting' WHERE run=?", (run['id'],))
                            work.event(db, run, kind, payload)
                        return
                    if kind == 'task.awaiting_review':
                        from artorias_runtime.tasks.reviews import park_or_requeue
                        park_or_requeue(self.store, run)
                        return
                    if kind == 'approval.requested':
                        approval = payload
                        break
                    if kind == 'assistant.final':
                        final = payload['text']
                    else:
                        self.store.emit(run['session'], run['id'], kind, payload)
            if approval is not None:
                self.store.finish(run, 'waiting', approval=approval)
                return
            if self.store.query('SELECT status FROM runs WHERE id=?', (run['id'],))[0]['status'] != 'running':
                return
            self.store.finish(run, 'completed', final)
        except asyncio.CancelledError:
            # Explicit cancellation is persisted by cancel(). App shutdown
            # leaves the claim recoverable on the next startup.
            raise
        except Exception as error:
            self.store.finish(run, 'failed')
            payload = {'error': str(error)[:1000]}
            if isinstance(error, PlanInstallError):
                payload['details'] = error.details
                logging.getLogger(__name__).warning(
                    'task.plan.install_failed run=%s session=%s details=%s',
                    run['id'], run['session'], json.dumps(error.details, ensure_ascii=False),
                )
            self.store.emit(run['session'], run['id'], 'run.failed', payload)

    def cancel(self, rid):
        rows = self.store.query('SELECT * FROM runs WHERE id=?', (rid,))
        if not rows:
            raise KeyError(rid)
        run = rows[0]
        if run['status'] in ('queued', 'running', 'waiting', 'awaiting_review', 'work_waiting', 'work_active', 'device_waiting', 'timer_waiting'):
            self.store.finish(run, 'cancelled')
            for origin, task in list(self.active.values()):
                if origin == rid:
                    task.cancel()
