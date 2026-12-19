"""Model controls and budgets for an already claimed work unit."""
import json
import os
from typing import Annotated

from pydantic import Field

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.tools import tool
from langchain_core.messages import AIMessage, ToolMessage

from artorias_runtime.tools.policy import EXECUTION_TOOLS, WRITE_TOOLS, BROWSER_TOOLS, BROWSER_EFFECT_TOOLS, CUR_TOOLS

from artorias_runtime.tools.schemas.work import FinishWorkUnit, WorkProposal
from artorias_runtime.agent.budget import ModelBudgetBoundary
from .plan_review import PlanReview
from .prompts import WORK_PLAN_REVIEW
from .repository import begin_side_effect, owned, save_submission


class SliceEnded(ModelBudgetBoundary):
    pass


class StepBudgetEnded(ModelBudgetBoundary):
    pass


class Execution(AgentMiddleware):
    def __init__(self, store, run, workspace=None, *, local_guard=False):
        self.store = store
        self.run = run
        from artorias_runtime.agent.execution_guard import ExecutionGuard
        self.guard = ExecutionGuard(store, run) if local_guard else None
        self.unit = store.query('SELECT * FROM execution_units WHERE id=?', (run['unit_id'],))[0]
        rows = store.query("""
            SELECT p.name,p.result,r.details
            FROM unit_dependencies d JOIN execution_units p ON p.id=d.prerequisite_id
            LEFT JOIN unit_result_details r ON r.unit_id=p.id
            WHERE d.unit_id=? AND p.status='done' ORDER BY p.rowid
        """, (run['unit_id'],))
        self.results = {row['name']: row['result'] for row in rows}
        self.result_details = {row['name']: json.loads(row['details']) for row in rows if row['details']}

        self.plan_review = PlanReview(store, run, workspace) if hasattr(workspace, '_target') else None

    def can_propose(self):
        return self.unit['name'] == 'root' and not self.results

    def reserve(self):
        with self.store.tx() as db:
            if owned(db, self.run) is None:
                raise ValueError('工作单元已结束')
            used, limit = db.execute("""
                SELECT COALESCE(SUM(r.calls),0), l.call_limit FROM execution_limits l
                LEFT JOIN execution_units u ON u.step_id=l.step_id
                LEFT JOIN execution_runs r ON r.unit_id=u.id WHERE l.step_id=? GROUP BY l.call_limit
            """, (self.unit['step_id'],)).fetchone()
            if used >= limit:
                raise StepBudgetEnded
            attempt = self.run['attempt_id']
            count = db.execute('SELECT calls FROM execution_runs WHERE id=?', (attempt,)).fetchone()[0]
            if count >= max(1, int(os.getenv('ARTORIAS_WORK_ATTEMPT_CALLS', '24'))):
                raise SliceEnded
            db.execute('UPDATE execution_runs SET calls=calls+1 WHERE id=?', (attempt,))

    def can_summarize(self):
        row, = self.store.query("""
            SELECT current.calls, l.call_limit,
                   (SELECT COALESCE(SUM(r.calls),0) FROM execution_runs r
                    JOIN execution_units u ON u.id=r.unit_id WHERE u.step_id=l.step_id) AS used
            FROM execution_runs current JOIN execution_limits l ON l.step_id=?
            WHERE current.id=?
        """, (self.unit['step_id'], self.run['attempt_id']))
        # The regular call has already reserved its slot in awrap_model_call.
        return (row['used'] < row['call_limit']
                and row['calls'] < max(1, int(os.getenv('ARTORIAS_WORK_ATTEMPT_CALLS', '24'))))

    @hook_config(can_jump_to=['end'])
    async def abefore_model(self, state, runtime):
        messages = state['messages']
        last = messages[-1] if messages else None
        if (isinstance(last, ToolMessage) and last.status == 'success'
                and last.name in {'propose_work_plan', 'finish_work_unit'}):
            return {'jump_to': 'end'}
        return None

    async def awrap_model_call(self, request, handler):
        self.reserve()
        system = request.system_message
        if self.can_propose() and self.plan_review and system:
            observation = self.plan_review.hint(request.state['messages'])
            if observation:
                text = f'\n\n{observation}{WORK_PLAN_REVIEW}'
                content = system.content
                updated = content + text if isinstance(content, str) else [*content, {'type': 'text', 'text': text}]
                request = request.override(system_message=system.model_copy(update={'content': updated}))
        if self.guard:
            reservation = self.guard.reserve()
            try:
                return await handler(request)
            finally:
                self.guard.charge(reservation)
        return await handler(request)

    async def awrap_tool_call(self, request, handler):
        name = request.tool_call['name']
        if name in {'propose_work_plan', 'finish_work_unit', 'finish_step', 'wait_for_retry'} or name in CUR_TOOLS or (self.guard and name in EXECUTION_TOOLS | BROWSER_TOOLS):
            message = next((item for item in reversed(request.state['messages']) if isinstance(item, AIMessage)), None)
            if message and len(message.tool_calls) + len(message.invalid_tool_calls) > 1:
                raise ValueError(f'{name} 必须单独调用，请先核对其他工具的结果')
        effects = name in WRITE_TOOLS | EXECUTION_TOOLS | BROWSER_EFFECT_TOOLS | CUR_TOOLS
        if not self.guard:
            if effects:
                begin_side_effect(self.store, self.run)
            return await handler(request)
        from artorias_runtime.actions import journal
        from langgraph.errors import GraphBubbleUp
        from artorias_runtime.scheduler.waits import ConditionPending
        call = request.tool_call
        reservation = self.guard.reserve(call['id'])
        try:
            self.guard.before(call)
            if effects:
                journal.prepare(self.store, self.run, call, resumable=name in EXECUTION_TOOLS | CUR_TOOLS or name=='browser_download')
                begin_side_effect(self.store, self.run)
            try:
                result = await handler(request)
            except (GraphBubbleUp, ConditionPending):
                if effects:
                    journal.record(self.store, self.run, call, 'waiting')
                raise
            except BaseException:
                if effects:
                    journal.record(self.store, self.run, call, 'unknown')
                raise
            if effects:
                content = getattr(result, 'content', result)
                try:
                    receipt = json.loads(content) if isinstance(content, str) else content
                except (ValueError, TypeError):
                    receipt = {}
                uncertain = getattr(result,'status',None) == 'error' or (
                    isinstance(receipt, dict) and (receipt.get('execution_status') == 'unknown' or receipt.get('status') == 'needs_reconciliation'))
                journal.record(self.store, self.run, call,
                               'unknown' if uncertain else 'returned', str(content))
            self.guard.after(call, result)
            return result
        finally:
            self.guard.charge(reservation)

    def dependency_context(self):
        return {
            key: {
                'preview': value[:1200],
                'has_more': len(value) > 1200,
                'outcome': self.result_details.get(key, {}).get('outcome', 'completed'),
                'has_details': any(field != 'outcome' for field in self.result_details.get(key, {})),
            }
            for key, value in self.results.items()
        }

    def control_tools(self):
        @tool
        def read_work_unit_result(
            key: Annotated[str, Field(description='Required direct dependency key from dependency_results.')],
            offset: Annotated[int, Field(description='Default 0. Character offset. Use 0 for outcome and handoff details, then resume at next_offset.')] = 0,
        ) -> dict:
            """Read the result of a completed direct dependency when its preview omits text or handoff details."""
            if key not in self.results or offset < 0:
                raise ValueError('只能读取直接依赖的结果，请使用有效 key 和 offset')
            value = self.results[key]
            stop = offset + 4000
            page = {'key': key, 'text': value[offset:stop], 'next_offset': stop if stop < len(value) else None}
            if offset == 0:
                page['outcome'] = 'completed'
                page.update(self.result_details.get(key, {}))
            return page

        @tool(args_schema=WorkProposal, description=(
            'Submit a work plan for the current root unit. Explore until the input scope is known. '
            'Call on its own when splitting permits independent delivery or retries. '
            'Keep simple sequential work in one unit. When CUR is available delegate one whole UI workflow, '
            'including its verification, as a computer_use unit. Example: '
            '{"units":[{"key":"inspect","executor_type":"computer_use","goal":"Inspect the visible title",'
            '"output":"Observed title","computer_use":{"surface":{"kind":"browser","url":"https://example.com/"}}}],'
            '"combine":"Report the observed title"}. Do not split navigation and clicks into units.'
        ))
        def propose_work_plan(**kwargs):
            proposal = WorkProposal.model_validate(kwargs, strict=True)
            if any(u.executor_type=='computer_use' for u in proposal.units) and not self.run.get('cur_planning'):
                raise ValueError('Computer use unavailable for this step')
            if self.unit['name'] != 'root':
                if len(proposal.units)!=1 or proposal.units[0].executor_type!='computer_use':
                    raise ValueError('A child may request only one newly discovered computer_use dependency.')
                save_submission(self.store,self.run,'add_cur_dependency',proposal.model_dump())
            else:
                save_submission(self.store, self.run, 'plan', proposal.model_dump())
            return '工作计划已保存'

        @tool(args_schema=FinishWorkUnit)
        def finish_work_unit(**kwargs):
            """Record a child unit handoff for dependents and final synthesis. Call on its own when the child is done or cannot proceed, including partial or blocked results."""
            submission = FinishWorkUnit.model_validate(kwargs)
            save_submission(self.store, self.run, 'complete', submission.model_dump(exclude_defaults=True))
            return '已记录单元结果'

        controls = [read_work_unit_result] if self.results else []
        if self.unit['name'] != 'root':
            if self.run.get('cur_planning'):
                row=self.store.query('SELECT proposal FROM execution_plans WHERE step_id=?',(self.unit['step_id'],))
                if row:
                    specs=json.loads(row[0]['proposal'])['units']
                    if len(specs)<16 and not any(s['key'] in self.results and s.get('executor_type')=='computer_use' for s in specs):
                        propose_work_plan.description = (
                            'Request one newly discovered browser dependency for this child, then resume from its result. '
                            'Provide exactly one computer_use unit, with no depends_on. Use combine for the continuation goal. '
                            'Do not repeat previously delegated actions. Example: '
                            '{"units":[{"key":"read","executor_type":"computer_use","goal":"Find the title",'
                            '"output":"Page title","computer_use":{"surface":{"kind":"browser","url":"https://example.com/"}}}],'
                            '"combine":"Continue with the title"}')
                        controls.append(propose_work_plan)
            return [*controls, finish_work_unit]
        return [propose_work_plan] if self.can_propose() else controls
