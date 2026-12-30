"""One CUR job owns the decision loop, including repair and observation refresh."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from artorias_shared.cur.contracts import (
    VISUAL_INPUTS,
    Action,
    CurResult,
    PointTarget,
    Receipt,
)
from artorias_device.cur.history import ContextTooLarge, History
from artorias_device.cur.model import DecisionContext, InvalidModelOutput

from .file_delivery import missing_screenshots
from .policy import POLICIES, delay_ms
from .queue import CurBudgetExceeded
from .recovery import REFRESH, backoff, diagnostic, transient


class LoopState(TypedDict):
    route: str


class CurDriverError(RuntimeError):
    """A driver failure with a safe reason and an explicit execution outcome."""

    def __init__(self, reason: str, *, outcome_unknown: bool = False):
        super().__init__(reason)
        self.outcome_unknown = outcome_unknown


READ_ONLY_ACTIONS = frozenset({"observe", "list_surfaces", "wait", "screenshot", "zoom"})


@dataclass
class Outcome:
    receipt: Receipt
    images: tuple[bytes, ...] = ()
    surface_id: str | None = None
    approval: dict | None = None


class CurWorker:
    def __init__(self, queue, model, driver, live):
        self.queue, self.model, self.driver, self.live = queue, model, driver, live

    def valid(self, job):
        return (job.expires_at is None or time.time() * 1000 < job.expires_at) and self.live(job)

    async def run_action(self, job, epoch, seq, action):
        try:
            if action.type == "wait" and getattr(self.driver, "sample", None):
                return Outcome(
                    Receipt(action_id=f"{job.delegation_id}-{seq}", execution="returned"),
                    surface_id=action.surface_id,
                )
            dispatch = getattr(self.driver, "dispatch", None) or self.driver.execute
            outcome = await dispatch(job, epoch, seq, action)
            if not isinstance(outcome, Outcome) or not isinstance(outcome.receipt, Receipt):
                raise ValueError("Malformed driver receipt")
            return outcome
        except Exception as exc:
            if isinstance(exc, CurDriverError):
                reason, unknown = str(exc), exc.outcome_unknown
            else:
                reason = f"Unexpected driver error while executing {action.type}."
                unknown = action.type not in READ_ONLY_ACTIONS
                if not unknown and (transient(exc) or isinstance(exc, ValueError)):
                    reason = "browser_observation_failed"
            return Outcome(
                Receipt(
                    action_id=f"{job.delegation_id}:{seq}",
                    detail=reason,
                    execution="unknown" if unknown else "not_executed",
                    effect="unknown" if unknown else "pending",
                )
            )

    async def execute(self, job, epoch):
        key = job.delegation_id
        valid = lambda: self.valid(job)
        visual = self.driver.capabilities.visual_only
        available = job.available_actions(self.driver.capabilities.actions)
        saved = self.queue.checkpoint(key)
        progress = saved.get("progress", [])
        evidence = saved.get("evidence", [])
        artifacts = saved.get("artifacts", [])
        published = saved.get("published", [])
        history = History()
        latest = None
        images = ()
        correction = None
        recovery = saved.get("recovery")
        require_check = bool(saved.get("require_check"))
        restored_pending = saved.get("pending_action_id")
        verify_input = any(
            item["action_id"] == restored_pending
            and item["type"]
            in ("click", "type_text", "select", "upload", "download", "capture", "scroll", *VISUAL_INPUTS)
            for item in progress
        )
        failures = 0
        missing_delivery_attempts = 0
        unchanged = 0
        startup_retry = False
        bound_workspace_root = None
        pending = False
        paused = False
        result = None

        def missing_files(*claims):
            return missing_screenshots(
                job.request, published, *claims, workspace_root=bound_workspace_root,
            )

        def checkpoint():
            return dict(
                progress=progress[-32:],
                evidence=evidence[-100:],
                artifacts=artifacts,
                published=published,
                pending_action_id=history.pending_id or (restored_pending if verify_input else None),
                recovery=recovery,
                require_check=require_check,
            )

        async def handoff_to_user(reason):
            handoff = getattr(self.driver, "handoff", None)
            interactive = bool(handoff and await handoff(job))
            notice = "请在专用浏览器中完成人工操作。" if interactive else "当前无法直接接管窗口，请先解决阻塞。"
            pause("handoff", notice + reason + " 完成后允许继续，或拒绝以停止。")

        def pause(reason, notice, *, target=None):
            nonlocal paused
            self.queue.pause(job, epoch, reason, notice, checkpoint(), target=target)
            paused = True

        number = position = seq = 0
        decision = outcome = action = batch_input = None
        calls = []
        native = False

        def route(name):
            return {"route": name if valid() and not paused and not result else END}

        async def initialize(state):
            nonlocal latest, images, correction, recovery, result, require_check, bound_workspace_root
            if not valid():
                return route(END)
            if job.request.surface.kind not in self.driver.capabilities.surfaces:
                result = CurResult(status="blocked", reason="Unsupported CUR surface")
                return route(END)
            if job.dynamic_files and (get_root := getattr(self.driver, 'workspace_root', None)):
                bound_workspace_root = get_root(job)
            missed = self.queue.interrupted_sample(key) if saved else None
            if missed:
                due = (missed["receipt_ms"] + missed["delay_ms"]) / 1000
                while valid() and (remaining := due - time.time()) > 0:
                    await asyncio.sleep(min(0.2, remaining))
                if not valid():
                    return route(END)
            initial = getattr(self.driver, "initial", None)
            if initial:
                latest, images = await initial(job, epoch)
                if not latest:
                    raise CurDriverError("Missing initial observation")
            elif job.request.surface.kind == "desktop":
                result = CurResult(
                    status="blocked", reason="Desktop driver must provide an authorized initial observation"
                )
                return route(END)
            elif getattr(self.driver, "resume", None):
                latest = await self.driver.resume(job, epoch)
            if latest and latest.epoch != epoch:
                raise CurDriverError("Stale initial observation")
            if latest and valid():
                # A newly opened blank browser is not evidence of the interrupted action.
                link = missed if missed and latest.url != "about:blank" else None
                latest = self.queue.save_observation(key, epoch, latest, images, link["seq"] if link else None)
                if link:
                    with self.queue.tx() as db:
                        self.queue.fence(db, key, epoch)
                        db.execute(
                            "UPDATE cur_decision_steps SET output_observation_id=? WHERE job=? AND seq=?",
                            (latest.observation_id, key, link["step_seq"]),
                        )
                elif missed and missed["kind"] not in READ_ONLY_ACTIONS:
                    require_check = True
                evidence.append(latest.observation_id)
            if saved:
                if latest and latest.url != "about:blank" and not require_check:
                    recovery = None
                correction = (
                    "Resuming this same job. Inspect fresh state and verify prior effects before proceeding. "
                    "Old element references are invalid. Do not repeat a prior write."
                )
                if (not latest or latest.url == "about:blank") and job.request.surface.kind == "browser":
                    correction += " No live tab was restored. Reopen the approved starting page if needed."
                if require_check:
                    correction += " A prior effect is uncertain. Only inspect or wait, then report verified facts or a blocker. Never repeat that input."
                if saved.get("pending_action_id"):
                    correction += " Verify the last pending action from restored_progress."

            return route("decide")

        async def decide(state):
            nonlocal number, decision, calls, position, native, batch_input, correction, recovery
            nonlocal verify_input, failures, result, startup_retry, action
            nonlocal missing_delivery_attempts
            if not valid():
                return route(END)
            number = self.queue.reserve(job, epoch, media=sum(map(len, images)))
            if latest:
                verify_input = False
            if require_check or verify_input:
                recovery = dict(recovery or {}, read_only=True)
            context = DecisionContext(
                job.request,
                self.driver.capabilities,
                latest,
                tuple(history.turns),
                history.pending_id,
                correction,
                recovery,
                tuple(progress) if saved else (),
                tuple(job.dependencies),
                delegation_id=key,
                decision_number=number,
                trace=self.queue,
                epoch=epoch,
                authorized=valid,
                dynamic_files=job.dynamic_files,
                published=tuple(published),
            )
            try:
                reply = await self.model.decide(context, images)
            except (ValidationError, InvalidModelOutput, json.JSONDecodeError) as exc:
                recovery = (
                    diagnostic(exc, visual=visual)
                    if isinstance(exc, ValidationError)
                    else dict(
                        error_type="INVALID_DECISION",
                        execution_status="not_executed",
                        errors=[
                            dict(
                                path="decision",
                                type="invalid_json",
                                message=str(exc)
                                if isinstance(exc, InvalidModelOutput)
                                else "Return valid tool calls",
                            )
                        ],
                    )
                )
                issues = recovery["errors"]
                self.queue.model_failed(
                    job, epoch, number, type(exc).__name__, sorted({i["type"] for i in issues}), issues=issues,
                    diagnostics=exc.diagnostics if isinstance(exc, InvalidModelOutput) else None,
                )
                correction = "; ".join(f"{i['path']}: {i['message']}" for i in issues)
                correction += ". Correct the decision. No action was executed."
                failures += 1
                if failures >= 3:
                    correction += " Choose a simpler valid action or a different strategy."
                return route("decide")
            except Exception as exc:
                self.queue.model_failed(job, epoch, number, type(exc).__name__, [])
                if not transient(exc):
                    raise
                failures += 1
                self.queue.recovering(job, epoch, "provider_backoff")
                await backoff(failures, valid)
                return route("decide")
            if not valid():
                return route(END)
            decision = reply.decision
            action = decision.action
            if decision.kind == "blocked" and visual and not startup_retry and not progress and not recovery:
                startup_action = context.startup_action(images)
                if startup_action:
                    startup_retry = True
                    correction = (
                        "The browser supports visual input. Obtain the first frame before deciding "
                        f"whether the task is blocked. Use startup_action ({startup_action['type']})."
                    )
                    self.queue.model_failed(
                        job,
                        epoch,
                        number,
                        "PrematureStartupBlock",
                        [],
                        issues=[dict(path="kind", message=correction)],
                    )
                    return route("decide")
            if decision.kind == "done":
                missing = [
                    *decision.missing_outputs,
                    *missing_files(decision.reason, *decision.facts),
                ]
                unknown = set(decision.artifact_ids) - set(artifacts)
                if missing or unknown:
                    missing = list(dict.fromkeys(missing))
                    description = ", ".join(missing) if missing else "unverified artifact IDs"
                    message = f"Completion has no matching file publication receipt for {description}."
                    correction = message + " Publish the missing file or report it as blocked."
                    self.queue.model_failed(job, epoch, number, "MissingArtifactReceipt", [],
                                            issues=[dict(path="finish", message=message)])
                    missing_delivery_attempts += 1
                    if missing_delivery_attempts >= 2:
                        result = CurResult(status="blocked", reason=message, missing_outputs=missing)
                        return route(END)
                    return route("decide")
            if decision.kind == "done" and visual and (not images or not latest or not latest.media_refs):
                correction = (
                    "Get a fresh screenshot before reporting completion. If unavailable, report blocked."
                )
                self.queue.model_failed(
                    job,
                    epoch,
                    number,
                    "MissingFreshEvidence",
                    [],
                    issues=[dict(path="kind", message=correction)],
                )
                return route("decide")
            if decision.kind == "done" and (
                (not latest and (saved or reply.calls)) or (latest and latest.url == "about:blank")
            ):
                correction = "Get a fresh observation of the actual target before claiming success. If impossible, report blocked."
                self.queue.model_failed(
                    job,
                    epoch,
                    number,
                    "MissingFreshEvidence",
                    [],
                    issues=[dict(path="kind", message=correction)],
                )
                return route("decide")

            native = bool(reply.calls)
            calls = list(reply.calls) if decision.kind in ("act", "query") else []
            if action and not calls:
                calls = [
                    dict(
                        id=f"call_{number}",
                        name=action.type,
                        type="tool_call",
                        args=action.model_dump(exclude={"type"}, exclude_none=True),
                    )
                ]
            batch_input = latest
            position = 0
            assessment = history.assess(decision) if decision.assessment else None
            safe_calls = [
                dict(c, args={k: "[redacted]" if k in ("value", "text") else v for k, v in c["args"].items()})
                for c in calls
            ]
            self.queue.start_step(key, epoch, number, decision, safe_calls, latest)
            if decision.kind == "query":
                self.queue.record_model(job, epoch, number, reply)
                self.queue.recall(key, epoch, number, calls[0])
                self.queue.end_step(key, epoch, number, "completed", latest)
                return route("decide")
            if not action:
                self.queue.end_step(key, epoch, number, "completed", latest)
            self.queue.record_model(job, epoch, number, reply, assessment=assessment)
            if assessment:
                for item in reversed(progress):
                    if item["action_id"] == assessment.action_id:
                        item.update(assessment=assessment.status, conclusion=assessment.conclusion)
                        break
            correction = None
            if not require_check and not verify_input and not (recovery or {}).get("read_only"):
                recovery = None
            if decision.kind == "handoff" and job.dispatch != "execution_unit":
                result = CurResult(status="blocked", reason=decision.reason)
                return route(END)
            if decision.kind == "handoff":
                await handoff_to_user(decision.reason)
                return route(END)
            if decision.kind != "act":
                result = CurResult(
                    status="candidate_done" if decision.kind == "done" and evidence else "blocked",
                    reason=decision.reason
                    if decision.kind != "done" or evidence
                    else "Completion lacks observation evidence",
                    facts=decision.facts,
                    missing_outputs=decision.missing_outputs or missing_files(),
                )
                return route(END)

            return route("dispatch")

        async def dispatch(state):
            nonlocal action, seq, pending, outcome, correction, result
            nonlocal latest, images, recovery, failures, require_check
            if not valid():
                return route(END)
            call = calls[position]
            action = Action.model_validate(dict(call["args"], type=call["name"]))
            if position:
                # Never replay a stale target after a transition. Only permit target-free
                # input continuations on an unchanged surface and a verified focus.
                follow = getattr(self.driver, "can_continue", None)
                safe = (
                    latest
                    and batch_input
                    and calls[position - 1]["name"] not in ("open", "close", "upload", "download")
                    and latest.epoch == batch_input.epoch
                    and (latest.surface_id, latest.url) == (batch_input.surface_id, batch_input.url)
                    and getattr(action, "surface_id", None) == latest.surface_id
                )
                if not safe or (
                    action.type not in READ_ONLY_ACTIONS
                    and (not follow or not await follow(job, action, latest))
                ):
                    self.queue.end_step(key, epoch, number, "interrupted", latest)
                    correction = "Batch stopped. Re-evaluate the remaining inputs using the new frame."
                    return route("decide")
                if getattr(action, "observation_id", None) == batch_input.observation_id:
                    action = action.model_copy(update={"observation_id": latest.observation_id})
            if action:
                if action.type not in available or not job.permits_file_action(action):
                    self.queue.end_step(key, epoch, number, "rejected", latest)
                    result = CurResult(status="blocked", reason="Action outside authorized scope")
                    return route(END)
                obs_id = getattr(action, "observation_id", None)
                target = getattr(action, "target", None)
                issue = None
                if obs_id and (
                    not latest or obs_id != latest.observation_id or action.surface_id != latest.surface_id
                ):
                    if not available or not set(available) & READ_ONLY_ACTIONS:
                        self.queue.end_step(key, epoch, number, "rejected", latest)
                        result = CurResult(
                            status="blocked", reason="Stale observation without observation capability"
                        )
                        return route(END)
                    issue = "Use the latest surface and observation IDs or observe again."
                elif action.type == "wait" and latest and action.surface_id != latest.surface_id:
                    issue = "Wait on the latest surface."
                elif (
                    visual
                    and latest
                    and (latest.pressed_buttons or latest.pressed_keys)
                    and (
                        action.type in ("open", "close", "list_surfaces")
                        or action.surface_id != latest.surface_id
                    )
                ):
                    issue = "Release buttons and modifiers on the current tab first."
                elif visual and obs_id and (not images or not latest.media_refs):
                    issue = "Refresh with screenshot before input."
                elif visual and action.type == "click" and not isinstance(target, PointTarget):
                    issue = "Use a point on the full frame."
                elif isinstance(target, PointTarget) and (
                    not self.driver.capabilities.coordinate_click
                    or not images
                    or not latest
                    or not latest.media_refs
                ):
                    issue = (
                        "Choose a current element or observe in an available visual mode before a point click."
                    )
                elif getattr(action, "mode", None) and action.mode not in self.driver.capabilities.modes:
                    issue = "Choose an available observation mode."
                elif recovery and recovery.get("read_only") and action.type not in READ_ONLY_ACTIONS:
                    issue = "Inspect current state before any other action."
                if issue:
                    self.queue.model_failed(
                        job, epoch, number, "ActionPrecondition", [], issues=[dict(path="action", message=issue)]
                    )
                    self.queue.end_step(key, epoch, number, "rejected", latest)
                    correction = issue + " This call and any remaining calls were not executed."
                    return route("decide")
            summary = {
                k: v
                for k, v in (
                    ("element_ref", getattr(target, "element_ref", None)),
                    ("mode", getattr(action, "mode", None)),
                    ("amount", getattr(action, "amount", None)),
                )
                if v is not None
            }
            if action.type == "wait":
                summary.update(duration_ms=action.duration_ms or 250, waiting_for=history.pending_id)

            params = {k: "[redacted]" if k in ("text", "value") else v for k, v in call["args"].items()}
            seq = self.queue.reserve(
                job,
                epoch,
                action=action.type,
                summary=summary,
                step=number,
                position=position,
                call_id=call["id"],
                params=params,
                policy=POLICIES[action.type].value,
                before=latest.observation_id if latest else None,
                delay=delay_ms(action),
            )
            if not valid():
                self.queue.record(job, epoch, seq, Receipt(action_id=f"{key}:{seq}", execution="not_executed"))
                return route(END)
            pending = True
            outcome = await self.run_action(job, epoch, seq, action)
            receipt = outcome.receipt
            artifacts.extend(receipt.artifact_ids)
            if receipt.artifact_path:
                published.extend(
                    dict(artifact_id=ref, path=receipt.artifact_path, action=action.type)
                    for ref in receipt.artifact_ids
                )
            if receipt.execution == "returned":
                progress.append(
                    dict(
                        action_id=receipt.action_id,
                        type=action.type,
                        effect=receipt.effect,
                        intent=decision.reason[:160],
                        artifact_ids=receipt.artifact_ids,
                    )
                )
            self.queue.record(job, epoch, seq, receipt, checkpoint=checkpoint())
            pending = False
            if outcome.approval:
                self.queue.end_step(key, epoch, number, "not_executed", latest)
                if job.dispatch != "execution_unit" or not valid():
                    result = CurResult(status="blocked", reason="File publication or transfer needs approval")
                    return route(END)
                target = outcome.approval
                pause("file_transfer", f"允许本次 {target['operation']} 操作？工作区路径：{target['path']}",
                      target=target)
                return route(END)
            if receipt.execution == "returned":
                return route("sample")
            if (
                receipt.execution == "unknown"
                and "observe" in available
                and valid()
                and getattr(action, "surface_id", None)
            ):
                # Reconcile without resending the input. Reuse the source action link.
                from artorias_shared.cur.contracts import Observe

                inspect = Observe(type="observe", surface_id=action.surface_id)
                try:
                    if getattr(self.driver, "sample", None):
                        current, frames = await self.driver.sample(
                            job, epoch, inspect, Outcome(receipt, surface_id=action.surface_id)
                        )
                    else:
                        check = await self.run_action(job, epoch, seq, inspect)
                        current, frames = check.receipt.observation, check.images
                    if current and valid():
                        latest = self.queue.save_observation(key, epoch, current, frames, seq)
                        evidence.append(latest.observation_id)
                except Exception:
                    latest = None
            self.queue.end_step(key, epoch, number, receipt.execution, latest)
            if receipt.execution == "unknown":
                pending = True
                if job.dispatch == "execution_unit" and valid():
                    require_check = True
                    progress.append(dict(action_id=receipt.action_id, type=action.type, effect="unknown"))
                    pause(
                        "reconcile", "上一操作的效果无法确认。请核对实际页面，允许后 CUR 只读检查，拒绝则停止。"
                    )
                else:
                    result = CurResult(
                        status="needs_reconciliation", reason=receipt.detail or "Driver input outcome unknown"
                    )
                return route(END)
            if receipt.execution == "not_executed":
                code = receipt.detail.split(";")[0]
                if code in ("file_approval_denied", "file_access_denied"):
                    correction = receipt.detail + ". Continue within scope or report the missing file."
                    return route("decide")
                if code == "sensitive_element" and job.dispatch == "execution_unit" and valid():
                    await handoff_to_user("敏感字段需要本人填写。")
                    return route(END)
                if code not in REFRESH or not valid():
                    result = CurResult(
                        status="blocked" if valid() else "cancelled", reason=receipt.detail or "Action rejected"
                    )
                    return route(END)
                latest = None
                images = ()
                failures += 1
                recovery = dict(
                    error_type=code,
                    execution_status="not_executed",
                    surface_id=getattr(action, "surface_id", None),
                )
                correction = (
                    "No input was dispatched. Obtain a fresh observation, inspect overlays or wait. "
                    "If the session is gone, open the approved URL. Change strategy if stuck."
                )
                self.queue.recovering(job, epoch, code)
                if failures > 1:
                    await backoff(failures, valid)

            return route("decide")

        async def sample(state):
            nonlocal latest, images, unchanged, correction, failures, position, recovery, result
            deadline = time.monotonic() + delay_ms(action) / 1000
            while valid() and (remaining := deadline - time.monotonic()) > 0:
                await asyncio.sleep(min(0.2, remaining))
            if not valid():
                return route(END)
            receipt = outcome.receipt
            if getattr(self.driver, "sample", None):
                try:
                    current, images = await self.driver.sample(job, epoch, action, outcome)
                    if not current:
                        raise CurDriverError("browser_observation_failed")
                except Exception as exc:
                    code = str(exc).split(";")[0]
                    if code not in REFRESH:
                        code = "browser_observation_failed"
                    self.queue.end_step(key, epoch, number, "sample_failed", None)
                    recovery = dict(error_type=code, execution_status="returned", read_only=True)
                    correction = (
                        "Action returned but sampling failed. Inspect again without replaying the input."
                    )
                    latest, images = None, ()
                    self.queue.recovering(job, epoch, code)
                    return route("decide")
            else:
                current, images = receipt.observation, outcome.images
            if not valid():
                return route(END)
            if current and current.epoch != epoch:
                raise CurDriverError("Stale driver sample")
            if current:
                current = self.queue.save_observation(key, epoch, current, images, seq)
                evidence.append(current.observation_id)
            if (
                current
                and latest
                and (current.url, current.text, current.elements, current.media_refs)
                == (latest.url, latest.text, latest.elements, latest.media_refs)
            ):
                unchanged += 1
            else:
                unchanged = 0
            if unchanged >= 3:
                correction = "No visible progress. Change strategy or inspect the goal. Do not repeat a write."
            latest = current
            if current and not require_check:
                recovery = None
            if not native:
                history.append(decision, receipt.model_copy(update={"observation": latest}))
            failures = 0
            with self.queue.tx() as db:
                self.queue.fence(db, key, epoch)
                self.queue._save(db, key, checkpoint())
            position += 1
            if position < len(calls):
                return route("dispatch")
            self.queue.end_step(key, epoch, number, "completed", latest)
            return route("decide")

        try:
            graph = StateGraph(LoopState)
            nodes = dict(initialize=initialize, decide=decide, dispatch=dispatch, sample=sample)
            for name, fn in nodes.items():
                graph.add_node(name, fn)
                graph.add_conditional_edges(name, lambda state: state["route"], [*nodes, END])
            graph.add_edge(START, "initialize")
            await graph.compile().ainvoke({"route": "initialize"}, config={"recursion_limit": 1_000_000})
            if result is None and not paused:
                result = CurResult(status="cancelled", reason="Delegation expired, revoked or cancelled")
        except asyncio.CancelledError:
            raise
        except CurBudgetExceeded as exc:
            if str(exc) == "CUR step budget reached" and job.dispatch == "execution_unit":
                pause(
                    "budget", f"已用完本轮 {job.limits.decisions} 次 CUR 决策。允许继续同一任务并追加相同步数？"
                )
            else:
                result = CurResult(status="needs_reconciliation" if pending else "failed", reason=str(exc))
        except ContextTooLarge as exc:
            result = CurResult(status="failed", reason=str(exc))
        except Exception as exc:
            logging.getLogger(__name__).debug("CUR execution failed", exc_info=True)
            result = CurResult(
                status="needs_reconciliation" if pending else "failed",
                reason=str(exc)
                if isinstance(exc, CurDriverError)
                else "Unexpected CUR error interrupted the delegation.",
            )
        finally:
            try:
                release = getattr(self.driver, "release", None)
                if release is None:
                    await self.driver.close(job)
                else:
                    await release(
                        job,
                        retain=paused
                        or (
                            result is not None
                            and result.status not in ("cancelled", "needs_reconciliation")
                            and not pending
                        ),
                    )
            except Exception as exc:
                reason = (
                    str(exc) if isinstance(exc, CurDriverError) else "Unexpected driver error during cleanup."
                )
                result = CurResult(
                    status="needs_reconciliation", reason=f"Could not release driver scope: {reason}"
                )
            if result is not None:
                result = result.model_copy(
                    update={
                        "evidence_refs": list(dict.fromkeys(evidence)),
                        "artifact_ids": list(dict.fromkeys(artifacts)),
                        "missing_outputs": result.missing_outputs or missing_files(),
                    }
                )
                self.queue.finish(key, epoch, result)

    async def loop(self):
        self.queue.recover()
        next_gc = 0
        while True:
            if time.monotonic() >= next_gc:
                await asyncio.to_thread(self.queue.expire_media)
                next_gc = time.monotonic() + 600
            claim = self.queue.claim()
            if claim:
                await self.execute(*claim)
            else:
                await asyncio.sleep(0.2)
