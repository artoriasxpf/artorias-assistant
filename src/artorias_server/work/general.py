"""Durable general-purpose units. The request run remains the timeline owner."""
import json
import os
from .models import UnitSpec, WorkProposal
from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import tool
from artorias_shared.ids import uid


class SliceEnded(Exception):
    pass


def install(db, step, root, proposal):
    for unit in proposal.units:
        db.execute('INSERT INTO execution_units(id,step_id,name,goal,dependencies) VALUES(?,?,?,?,?)',
                   (uid(), step, unit.key, unit.goal+'；产出 '+unit.output,json.dumps(unit.depends_on)))
    db.execute('UPDATE execution_units SET resume_graph=0,goal=?,dependencies=? WHERE id=?',
               (proposal.combine,json.dumps([unit.key for unit in proposal.units]),root))
    db.execute('INSERT INTO execution_plans(step_id,proposal) VALUES(?,?)',(step,proposal.model_dump_json()))


class StepBudgetEnded(Exception):
    pass


class Execution(AgentMiddleware):
    def __init__(self, store, run):
        self.store = store
        self.changed = False
        with store.tx() as db:
            identity = (run['id'], run['step_key'])
            db.execute('INSERT OR IGNORE INTO execution_steps(id,origin_run,step_key) VALUES(?,?,?)',
                       (uid(), *identity))
            self.step = db.execute('SELECT id FROM execution_steps WHERE origin_run=? AND step_key=?', identity).fetchone()[0]
            db.execute("INSERT OR IGNORE INTO execution_units(id,step_id,name,goal,dependencies) VALUES(?,?,'root','','[]')", (uid(), self.step))
            db.execute('INSERT OR IGNORE INTO execution_limits(step_id,call_limit) VALUES(?,?)',
                       (self.step,max(1,int(os.getenv('ARTORIAS_WORK_MODEL_CALLS','80')))))
            if run.get('initial_work') and not db.execute('SELECT 1 FROM execution_plans WHERE step_id=?',(self.step,)).fetchone():
                root = db.execute("SELECT id FROM execution_units WHERE step_id=? AND name='root'",(self.step,)).fetchone()[0]
                install(db,self.step,root,WorkProposal.model_validate(run['initial_work']))
            rows = db.execute('SELECT * FROM execution_units WHERE step_id=? ORDER BY rowid', (self.step,)).fetchall()
            self.results = {r['name']: r['result'] for r in rows if r['status']=='done'}
            self.unit = next(dict(r) for r in rows if r['status']=='ready' and set(json.loads(r['dependencies'])) <= self.results.keys())
            self.id = uid()
            db.execute("UPDATE execution_runs SET status='interrupted' WHERE unit_id=? AND status='running'", (self.unit['id'],))
            db.execute("INSERT INTO execution_runs(id,unit_id,status) VALUES(?,?,'running')", (self.id,self.unit['id']))

    def close(self, status):
        with self.store.tx() as db:
            db.execute('UPDATE execution_runs SET status=? WHERE id=?',(status,self.id))

    async def awrap_model_call(self, request, handler):
        with self.store.tx() as db:
            count = db.execute('SELECT calls FROM execution_runs WHERE id=?',(self.id,)).fetchone()[0]
            used = db.execute('SELECT COALESCE(SUM(r.calls),0) FROM execution_runs r JOIN execution_units u ON u.id=r.unit_id WHERE u.step_id=?',(self.step,)).fetchone()[0]
            limit = db.execute('SELECT call_limit FROM execution_limits WHERE step_id=?',(self.step,)).fetchone()[0]
            if used >= limit:
                raise StepBudgetEnded
            if count >= max(1,int(os.getenv('ARTORIAS_WORK_ATTEMPT_CALLS','24'))):
                raise SliceEnded
            db.execute('UPDATE execution_runs SET calls=calls+1 WHERE id=?',(self.id,))
        return await handler(request)

    def control_tools(self):
        @tool(return_direct=True)
        def propose_work_plan(units: list[UnitSpec], combine: str):
            """Schedule independent subproblems and describe how their outputs will be combined."""
            proposal = WorkProposal(units=units,combine=combine)
            with self.store.tx() as db:
                install(db,self.step,self.unit['id'],proposal)
            self.changed = True
            return '工作计划已保存'

        @tool(return_direct=True)
        def finish_work_unit(result: str):
            """Save this subproblem's conclusion for its dependent units."""
            if not result.strip() or len(result)>16000:
                raise ValueError('请提交 1 到 16000 字符的结果')
            with self.store.tx() as db:
                db.execute("UPDATE execution_units SET status='done',result=? WHERE id=?", (result,self.unit['id']))
            self.changed = True
            return '已记录单元结果'

        if self.unit['name'] != 'root':
            return [finish_work_unit]
        return [] if self.unit['dependencies'] != '[]' else [propose_work_plan]
