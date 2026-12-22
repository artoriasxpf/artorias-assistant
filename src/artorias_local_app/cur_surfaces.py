"""Route trusted device integrations by surface. A model cannot register a driver."""

from dataclasses import dataclass
from typing import Callable

from artorias_device.cur.worker import CurWorker


@dataclass(frozen=True)
class SurfaceBinding:
    driver: object
    authorize: Callable
    live: Callable


class Surfaces:
    def __init__(self, browser, desktop=None):
        self.bindings = {"browser": browser}
        if desktop:
            if "desktop" not in desktop.driver.capabilities.surfaces or not all(
                callable(getattr(desktop.driver, name, None))
                for name in ("initial", "dispatch", "sample", "close")
            ):
                raise ValueError("Desktop CUR requires a scoped observation and dispatch driver")
            self.bindings["desktop"] = desktop

    def authorize(self, run, workspace, request, *, ask):
        binding = self.bindings.get(request.surface.kind)
        if not binding:
            raise ValueError("Requested CUR surface is unavailable")
        return binding.authorize(run, workspace, request, ask=ask)

    def live(self, job):
        binding = self.bindings.get(job.request.surface.kind)
        return bool(binding and binding.live(job))


class SurfaceWorker(CurWorker):
    async def execute(self, job, epoch):
        binding = self.driver.bindings.get(job.request.surface.kind)
        if not binding:
            from artorias_shared.cur.contracts import CurResult

            self.queue.finish(
                job.delegation_id, epoch, CurResult(status="blocked", reason="CUR surface unavailable")
            )
            return
        await CurWorker(self.queue, self.model, binding.driver, self.live).execute(job, epoch)
