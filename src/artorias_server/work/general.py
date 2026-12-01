"""Model controls and budgets for an already claimed work unit."""
import os

from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import tool
from langchain_core.messages import AIMessage

from artorias_server.tools.policy import EXECUTION_TOOLS, WRITE_TOOLS

from .models import UnitSpec, WorkProposal
from .plan_review import PlanReview
from .prompts import WORK_PLAN_GUIDANCE, WORK_PLAN_REVIEW
from .repository import begin_side_effect, owned, save_submission


class SliceEnded(Exception):
    pass


class StepBudgetEnded(Exception):
    pass


class Execution(AgentMiddleware):
    def __init__(self, store, run, workspace=None):
        self.store = store
        self.run = run
        self.unit = store.query('SELECT * FROM execution_units WHERE id=?', (run['unit_id'],))[0]
        self.results = {row['name']: row['result'] for row in store.query("""
            SELECT p.name,p.result FROM unit_dependencies d JOIN execution_units p ON p.id=d.prerequisite_id
            WHERE d.unit_id=? AND p.status='done' ORDER BY p.rowid
        """, (run['unit_id'],))}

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
                LEFT JOIN execution_runs r ON r.unit_id=u.id WHERE l.step_id=?
            """, (self.unit['step_id'],)).fetchone()
            if used >= limit:
                raise StepBudgetEnded
            attempt = self.run['attempt_id']
            count = db.execute('SELECT calls FROM execution_runs WHERE id=?', (attempt,)).fetchone()[0]
            if count >= max(1, int(os.getenv('ARTORIAS_WORK_ATTEMPT_CALLS', '24'))):
                raise SliceEnded
            db.execute('UPDATE execution_runs SET calls=calls+1 WHERE id=?', (attempt,))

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
        return await handler(request)

    async def awrap_tool_call(self, request, handler):
        name = request.tool_call['name']
        if name in {'propose_work_plan', 'finish_work_unit', 'finish_step'}:
            message = next((item for item in reversed(request.state['messages']) if isinstance(item, AIMessage)), None)
            if message and len(message.tool_calls) > 1:
                raise ValueError(f'{name} 必须单独调用，请先核对其他工具的结果')
        if name in WRITE_TOOLS | EXECUTION_TOOLS:
            begin_side_effect(self.store, self.run)
        return await handler(request)

    def dependency_context(self):
        return {key: {'preview': value[:1200], 'has_more': len(value) > 1200}
                for key, value in self.results.items()}

    def control_tools(self):
        @tool
        def read_work_unit_result(key: str, offset: int = 0) -> dict:
            """Read more of a direct dependency's saved conclusion by key."""
            if key not in self.results or offset < 0:
                raise ValueError('只能读取直接依赖的结果，请使用有效 key 和 offset')
            value = self.results[key]
            stop = offset + 4000
            return {'key': key, 'text': value[offset:stop], 'next_offset': stop if stop < len(value) else None}

        @tool(return_direct=True, description=(
            '根据已经确认的输入和边界提交工作计划。边界不清时先探索，探索后仍适合直接执行时继续当前单元。'
            '需要拆分时单独调用本工具。\n' + WORK_PLAN_GUIDANCE
        ))
        def propose_work_plan(units: list[UnitSpec], combine: str):
            proposal = WorkProposal(units=units, combine=combine)
            save_submission(self.store, self.run, 'plan', proposal.model_dump())
            return '工作计划已保存'

        @tool(return_direct=True)
        def finish_work_unit(result: str):
            """Save this subproblem's conclusion and source references for dependent units."""
            if not result.strip() or len(result) > 16000:
                raise ValueError('请提交 1 到 16000 字符的结果')
            save_submission(self.store, self.run, 'complete', {'result': result})
            return '已记录单元结果'

        controls = [read_work_unit_result] if self.results else []
        if self.unit['name'] != 'root':
            return [*controls, finish_work_unit]
        return [propose_work_plan] if self.can_propose() else controls
