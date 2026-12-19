from .access import require_execution_task
from .errors import TaskRevisionConflict
from .models import Plan, FinishStep
from .ordering import ordered_steps
from .verification import assess
from .repository import TaskRepository
from .context import ContextBuilder
from .planner import TaskPlanner
from .conversation import ConversationEntry
from .reply import compose_reply, fallback_reply, needs_composition
import asyncio
import json
from contextlib import aclosing

from artorias_runtime.work import repository as work
from artorias_runtime.work.models import WorkProposal

class TaskRuntime:
    def __init__(self, data, store, engine=None, planner=None, *, text_index=None):
        from artorias_runtime.agent.service import DeepAgentRuntime
        self.store=store;self.repo=TaskRepository(store,text_index=text_index);self.context=ContextBuilder(self.repo)
        self.engine=engine or DeepAgentRuntime(data,store);self.planner=planner
        self.task_planner = TaskPlanner(store, planner)
        self.registry = getattr(getattr(self.engine, 'workspace_factory', None), 'registry', None)
    async def plan(self, run, candidates, *, install=None):
        return await self.task_planner.plan(run, candidates, install=install)

    async def execute(self, run):
        stored=self.store.query('SELECT plan FROM task_plans WHERE run=?',(run['id'],))
        if stored:
            saved_plan = json.loads(stored[0]['plan'])
            for item in saved_plan.get('items', []):
                item.pop('analysis', None)
            plan = Plan.model_validate(saved_plan)
        else:
            projects = getattr(self, 'project_memory', None)
            if projects:
                reply = await projects.apply(run)
                if reply is not None:
                    yield 'assistant.final', {'text': reply}
                    return
            preferences = getattr(self, 'user_preferences', None)
            if preferences:
                reply = await preferences.apply(run)
                if reply is not None:
                    yield 'assistant.final', {'text': reply}
                    return
            handoff = None
            if self.planner is None and hasattr(self.engine, 'converse') and not (
                run.get('device_resume') or run.get('decision')
            ):
                entry = ConversationEntry(self.store, run)
                state, handoff = entry.load()
                if state is None:
                    answer = None
                    choices = await asyncio.to_thread(entry.prior_choices)
                    environment, binding = await asyncio.to_thread(
                        self.engine.conversation_environment, self.repo.workspaces, run['session'])
                    conversation_run = dict(run, prior_task_choices=choices, workspace_environment=environment)
                    tools = entry.tools(self.repo.search, environment=environment, binding=binding)
                    async with aclosing(self.engine.converse(conversation_run, tools)) as events:
                        async for kind, payload in events:
                            if kind == 'assistant.final':
                                answer = payload['text']
                            else:
                                yield kind, payload
                    if answer is None:
                        state, handoff = entry.load()
                        if state is None:
                            raise ValueError('会话没有产生回复或规划请求。')
                    else:
                        state, handoff = entry.answer(answer)
                if state == 'answered':
                    yield 'assistant.final', {'text': handoff['text']}
                    return
            query = run['input']
            planning_run = run
            if handoff is not None:
                handoff = await asyncio.to_thread(entry.refresh_sources, handoff)
                task_origins = {}
                for source in handoff['sources']:
                    ref = source['reference']
                    if ref['kind'] == 'message':
                        for task_id in dict.fromkeys(step['task_ref'] for step in source['record']['steps']):
                            task_origins.setdefault(task_id, []).append(ref)
                    else:
                        task_origins.setdefault(ref['ref'], []).append(ref)
                query = ' '.join(task_origins) + '\n' + query + '\n' + handoff['request']
                planning_run = dict(run, conversation_handoff=handoff)
            candidates = await asyncio.to_thread(self.repo.candidates, run['session'], query)
            if handoff is not None:
                candidates = await asyncio.to_thread(
                    self.repo.referenced_candidates, run['session'], task_origins, candidates, origins=task_origins,
                )
            try:
                plan = await self.plan(planning_run, candidates, install=self.repo.install)
            except TaskRevisionConflict:
                yield 'assistant.final', {'text': '规划期间任务版本已变更。请核对最新任务要求后，重新确认本次要执行的操作。'}
                return
            yield 'task.plan',plan.model_dump()
            # Surface the requirements patches that actually took effect: the plan
            # only carries intent, the step rows carry the applied revisions.
            for row in self.store.query('SELECT key,task,base_revision,applied_revision,task_patch FROM task_steps WHERE run=? ORDER BY rowid',(run['id'],)):
                patch=json.loads(row['task_patch']) if row.get('task_patch') else {}
                if row['applied_revision'] != row['base_revision']:
                    yield 'task.revised',{'task_id':row['task'],'key':row['key'],'base_revision':row['base_revision'],'applied_revision':row['applied_revision'],'scope':'persistent'}
        if plan.kind=='clarify':
            yield 'assistant.final',{'text':plan.question or '请补充本次要处理的目标。'};return
        if plan.kind=='chat':
            async with aclosing(self.engine.execute(run)) as events:
                async for event in events:yield event
            return
        by_key = {step['key']: step for step in self.store.query(
            'SELECT * FROM task_steps WHERE run=?', (run['id'],))}
        started = self.store.query(
            "SELECT payload FROM events WHERE run=? AND kind='task.started' ORDER BY seq DESC LIMIT 1",
            (run['id'],),
        )
        active_key = json.loads(started[0]['payload']).get('key') if started else None
        steps = [by_key[item.key] for item in ordered_steps(plan.items, active_key=active_key)]
        if run.get('decision') and not run.get('dispatch_work'):
            # Resume the approval's graph before starting newly unblocked work.
            steps.sort(key=lambda step: step['status'] != 'waiting')
        results=[]
        def record(step, text, outcome):
            scope = json.loads(step['scope'])
            results.append({
                'key': step['key'], 'text': text, 'outcome': outcome,
                'dependencies': [*scope['depends_on'], *(item['step_key'] for item in scope['step_spec']['wait_for'])],
            })

        delivered = {
            step['key'] for step in steps if step['status'] == 'delivered'
            and json.loads(step['result_json'])['submitted']['step_outcome'] == 'completed'
        }
        pending=False
        for step in steps:
            with self.store.snapshot() as db:
                require_execution_task(db, run['session'], run['id'], step['task'])
            if step['status'] == 'failed' and run.get('dispatch_work'):
                raise ValueError(f"工作步骤 {step['key']} 未能交付，请查看单元执行结果")
            if step['status']=='needs_replan':
                continue
            if step['status']=='delivered':
                outcome = json.loads(step['result_json'])['submitted']['step_outcome']
                record(step, step['result'], outcome)
                continue
            gates=self.store.query('SELECT state FROM task_step_waits WHERE run=? AND consumer=?',(run['id'],step['key']))
            if any(g['state']=='needs_replan' for g in gates):
                with self.store.tx() as c:
                    c.execute("UPDATE task_steps SET status='needs_replan' WHERE run=? AND key=?",(run['id'],step['key']))
                record(step, '验收未通过或已失效，请按反馈修改后继续。', 'blocked')
                yield 'task.needs_replan',{'key':step['key'],'task_id':step['task']}
                continue
            if any(g['state']=='pending' for g in gates) or set(json.loads(step['scope'])['depends_on'])-delivered:
                pending=True
                continue
            task_revision=self.store.query('SELECT revision FROM tasks WHERE id=?',(step['task'],))[0]['revision']
            if task_revision != step['applied_revision']:
                raise ValueError('任务要求已修改，当前步骤需要重新规划')
            if run.get('dispatch_work'):
                proposal = json.loads(step['scope']).get('work_proposal')
                work.start_step(self.store, run, step, WorkProposal.model_validate(proposal) if proposal else None)
                return
            scoped = self._scope(run, step)
            if step['status']!='waiting':scoped.pop('decision',None)
            if step['status']=='waiting':
                if not scoped.get('decision'):
                    raise ValueError('任务仍在等待审批，缺少恢复决定')
                yield 'task.resumed',{'task_id':step['task'],'key':step['key'],'reason':'approval'}
            elif step['status']=='interrupted':
                yield 'task.resumed',{'task_id':step['task'],'key':step['key'],'reason':'interrupted'}
            else:
                yield 'task.started',{'task_id':step['task'],'key':step['key']}
            submission=None
            approval=None
            try:
                async with aclosing(self.engine.execute(scoped)) as events:
                    async for kind,payload in events:
                        if kind=='step.submitted':
                            submission=FinishStep.model_validate(payload)
                            continue
                        if kind=='assistant.final':continue
                        if kind=='approval.requested':
                            approval=dict(payload,task_id=step['task'])
                            break
                        yield kind,dict(payload,task_id=step['task'])
                if approval is None:
                    if submission is None:
                        raise ValueError('Missing structured step result')
                    evidence,verdicts=assess(self.store,run,step,submission,registry=self.registry)
                    status=self.repo.deliver(run,step,submission,evidence,verdicts)
            except asyncio.CancelledError:
                with self.store.tx() as c:c.execute("UPDATE task_steps SET status='interrupted' WHERE run=? AND key=?",(run['id'],step['key']))
                yield 'task.interrupted',{'task_id':step['task'],'key':step['key'],'reason':'cancelled'}
                raise
            except Exception as exc:
                with self.store.tx() as c:c.execute("UPDATE task_steps SET status='failed' WHERE run=? AND key=?",(run['id'],step['key']))
                yield 'task.failed',{'task_id':step['task'],'key':step['key'],'reason':str(exc)[:1000]}
                raise
            if approval is not None:
                # Graph/checkpoint teardown is complete before publishing the pause.
                with self.store.tx() as c:
                    c.execute("UPDATE task_steps SET status='waiting' WHERE run=? AND key=?",(run['id'],step['key']))
                yield 'approval.requested',approval
                return
            record(step, submission.final_text, submission.step_outcome)
            if submission.step_outcome=='completed':
                delivered.add(step['key'])
            yield 'task.delivered',{'task_id':step['task'],'key':step['key'],'text':submission.final_text,
                                    'step_outcome':submission.step_outcome,'status':status}
        if pending:
            yield 'task.awaiting_review',{}
            return
        # Keep the final reply in plan order even when a resumed group ran first.
        positions = {item.key: index for index, item in enumerate(ordered_steps(plan.items))}
        results.sort(key=lambda result: positions[result['key']])
        model_factory = getattr(self.engine, 'model_factory', None)
        if hasattr(self.engine, 'session_model'):
            model_factory = lambda: self.engine.session_model(run['session'])
        if model_factory and needs_composition(run['input'], results):
            def emit(kind, payload):
                self.store.emit(run['session'], run['id'], kind, payload)
            text = await compose_reply(model_factory, run, results, emit)
        else:
            text = fallback_reply(results)
        from artorias_runtime.workspace.artifacts import attach_deliveries
        yield 'assistant.final', {'text': attach_deliveries(self.store, run, text)}

    def _scope(self, run, step):
        scope = json.loads(step['scope'])
        groups = scope.get('allowed_tool_groups')
        locations = [*scope.get('input_locations', []), scope.get('output_target')]
        interaction_locations = []
        if any(locations):
            recent = self.store.query(
                """SELECT role,content FROM messages WHERE session=? AND
                   rowid < (SELECT rowid FROM messages WHERE id=?)
                   AND NOT EXISTS (SELECT 1 FROM memory_command_runs c WHERE c.run=messages.run)
                   ORDER BY rowid DESC LIMIT 6""",
                (run['session'], step['source_message_id']),
            )
            user_texts = [run['input'], *(row['content'] for row in recent if row['role'] == 'user')]
            interaction_locations = [item for item in locations if item and item['intent'].strip()
                                     and any(item['intent'] in user_text for user_text in user_texts)]
        isolated = bool(self.store.query('SELECT 1 FROM task_steps WHERE run=? AND key<>? LIMIT 1',
                                         (run['id'], step['key'])))
        return dict(run, allowed_tool_groups=groups, interaction_locations=interaction_locations,
                    project_locations_unresolved=len(interaction_locations) < sum(bool(item) for item in locations),
                    step_key=step['key'], task_step_id=step['key'], task_id=step['task'],
                    thread_id=run['id']+':'+step['key'],
                    task_context=self.context.build(run, step, isolated=isolated),
                    execution_request=scope['step_spec']['goal'] if isolated else run['input'])

    async def execute_unit(self, run):
        step = self.store.query('SELECT * FROM task_steps WHERE run=? AND key=?',
                                (run['id'], run['step_key']))[0]
        with self.store.snapshot() as db:
            revision = require_execution_task(db, run['session'], run['id'], step['task'])['revision']
        if revision != step['applied_revision']:
            raise ValueError('任务要求已修改，当前步骤需要重新规划')
        if run['submission']:
            self.repo.workspaces.authorized_task_binding(step['task'], run['session'], run['id'])
            return self._settle_unit(run, step, json.loads(run['submission']))
        scoped = self._scope(run, step)
        if run.get('decision'):
            self.store.emit(run['session'], run['id'], 'task.resumed',
                            {'task_id': step['task'], 'key': step['key'], 'reason': 'approval',
                             'unit_id': run['unit_id']})
        unit = self.store.query('SELECT name,dependencies FROM execution_units WHERE id=?', (run['unit_id'],))[0]
        if unit['name'] != 'root':
            # A blocked UI prerequisite cannot authorize follow-up work. The root still
            # receives the blocker and can report partial results from independent units.
            dependencies = self.store.query('''SELECT p.name,x.details FROM unit_dependencies d
                JOIN execution_units p ON p.id=d.prerequisite_id
                JOIN unit_result_details x ON x.unit_id=p.id WHERE d.unit_id=?''', (run['unit_id'],))
            for upstream in dependencies:
                details = json.loads(upstream['details'])
                if details.get('outcome') == 'blocked' and (run.get('computer_unit') or details.get('cur_blocked')):
                    reason = f"Prerequisite {upstream['name']} was blocked. No action taken."
                    return self._settle_unit(run, step, {'action':'complete','payload':{
                        'outcome':'blocked', 'result':reason, 'blockers':[reason], 'cur_blocked':True}})
            groups = scoped['allowed_tool_groups']
            scoped['can_request_cur_dependency'] = groups is None or 'computer_use' in groups
            requested = run['unit_tool_groups']
            if requested is None:
                requested = ['project_read']
            scoped['allowed_tool_groups'] = [name for name in requested if groups is None or name in groups]
        if run.get('computer_unit'):
            service = getattr(self.engine,'cur_service',None)
            if not service or self.engine.runtime_location!='local' or 'computer_use' not in scoped['allowed_tool_groups']:
                raise ValueError('Computer use is unavailable or outside the step scope')
            ws = self.engine.workspace_factory(scoped)
            ws.unit = run['unit_id']
            final = service.execute_unit(scoped, ws, run['computer_unit'])
            return self._settle_unit(run, step, final)
        final = None
        async with aclosing(self.engine.execute(scoped)) as events:
            async for kind, payload in events:
                if kind == 'step.submitted':
                    final = {'action': 'deliver', 'payload': payload}
                elif kind == 'device.waiting':
                    final = {'action': 'device_wait', 'payload': payload}
                elif kind == 'execution.boundary':
                    final = {'action': payload['action'], 'payload': payload}
                elif kind == 'approval.requested':
                    final = {'action': 'approval', 'payload': dict(payload, task_id=step['task'])}
                elif kind != 'assistant.final':
                    self.store.emit(run['session'], run['id'], kind,
                                    dict(payload, task_id=step['task'], unit_id=run['unit_id'],
                                         attempt_id=run['attempt_id']))
        saved = self.store.query('SELECT submission FROM unit_jobs WHERE unit_id=?', (run['unit_id'],))[0]['submission']
        if saved:
            final = json.loads(saved)
        if final is None:
            raise ValueError('工作单元未提交产出')
        self._settle_unit(run, step, final)

    def _settle_unit(self, run, step, final):
        if final['action'] == 'deliver':
            submission = FinishStep.model_validate(final['payload'])
            evidence, verdicts = assess(self.store, run, step, submission, registry=self.registry)
            self.repo.deliver(run, step, submission, evidence, verdicts)
        else:
            with self.store.tx() as db:
                work.finish(db, run, final['action'], final['payload'])
