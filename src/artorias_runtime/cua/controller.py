"""Device-independent, single-writer execution of a short model plan."""

import asyncio
from typing import Protocol

from artorias_shared.cua import ControlStopped, Probe


class Surface(Protocol):
    async def prepare(self, step) -> None: ...
    async def perform(self, step) -> None: ...
    async def probe(self, step) -> Probe: ...
    async def wait(self, revision: int, seconds: float) -> None: ...


async def verify(surface, step, deadline, check):
    """Subscribe before dispatch, then compare the sequence at every wait."""
    loop = asyncio.get_running_loop()
    limit = min(deadline, loop.time() + 2)
    delay = 0.10
    while True:
        check()
        state = await surface.probe(step)
        if state.satisfied:
            return state.revision
        remaining = limit - loop.time()
        if remaining <= 0:
            raise ControlStopped("condition_timeout", "Inspect the latest state.")
        await surface.wait(state.revision, min(remaining, delay))
        delay = min(0.5, delay * 2)


async def execute(surface: Surface, steps, journal, check):
    """Never resume a suffix on stale bindings. Only verified facts advance."""
    done = []
    deadline = asyncio.get_running_loop().time() + 12
    for index, step in enumerate(steps):
        phase = "not_executed"
        try:
            async with asyncio.timeout_at(deadline):
                check()
                await surface.prepare(step)
                check()
                journal.dispatch(index)
                phase = "unknown"
                await surface.perform(step)
                phase = "succeeded"
                revision = await verify(surface, step, deadline, check)
                check()
        except Exception as exc:  # noqa: BLE001 - device failures must preserve dispatch uncertainty.
            reason = (
                exc.reason
                if isinstance(exc, ControlStopped)
                else "batch_timeout"
                if isinstance(exc, TimeoutError)
                else "controller_error"
            )
            effect = "not_attempted" if phase == "not_executed" else "unknown"
            journal.stop(index, phase, reason)
            return {
                "status": "interrupted",
                "reason": reason,
                "verified_prefix": done,
                "current": index,
                "execution_status": phase,
                "effect_status": effect,
                "not_started": list(range(index + (phase != "not_executed"), len(steps))),
                "next_action": "handoff"
                if reason in ("user_input", "sensitive_element")
                else "reconcile"
                if effect == "unknown"
                else "replan",
            }
        journal.confirm(index, revision)
        done.append(index)
    return {
        "status": "completed",
        "verified_prefix": done,
        "not_started": [],
        "execution_status": "succeeded",
        "effect_status": "verified",
    }
