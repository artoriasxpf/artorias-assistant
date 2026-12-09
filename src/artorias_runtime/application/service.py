"""Application use cases independent of FastAPI and model vendors."""
class AssistantService:
    def __init__(self,repository,scheduler=None,search=None):
        self.search = search
        self.repository,self.scheduler=repository,scheduler
    def create_session(self):return {"id":self.repository.session()}
    def submit_message(self,session,text,request_key):
        return self.repository.submit(session,text,request_key)
    def cancel_run(self,run):
        if self.scheduler is None:
            from artorias_shared.workspace import ConnectorUnavailable
            raise ConnectorUnavailable('取消运行需要配置调度器控制适配器')
        self.scheduler.cancel(run)
        return {"requested":True}
    def decide(self,run,decision,request_seq=None):
        self.repository.decide(run,decision,request_seq)
        return {"accepted":True}

    def review(self, session, review_id, decision):
        if self.search is None:
            from artorias_shared.workspace import ConnectorUnavailable
            raise ConnectorUnavailable('当前部署未配置 Task 验收服务')
        from artorias_runtime.tasks.reviews import decide
        return decide(self.repository, self.search, session, review_id, decision)

    def resume_execution(self, sid, step_id, generation, additional_calls, request_key):
        with self.repository.tx() as db:
            prior = db.execute("""SELECT run_id, generation, additional_calls FROM execution_resume_requests
                WHERE session_id=? AND step_id=? AND request_key=?""", (sid, step_id, request_key)).fetchone()
            if prior:
                if (prior['generation'], prior['additional_calls']) != (generation, additional_calls):
                    raise ValueError('此恢复请求键已用于不同的版本或额度')
                return {'id': prior['run_id'], 'step_id': step_id}
            row = db.execute("""SELECT s.origin_run,s.step_key FROM execution_steps s
                JOIN runs r ON r.id=s.origin_run JOIN execution_limits l ON l.step_id=s.id
                WHERE s.id=? AND r.session=? AND r.status IN ('work_waiting','work_active','waiting') AND l.paused=1
                AND l.generation=?""",(step_id,sid,generation)).fetchone()
            if not row or additional_calls <= 0:
                raise ValueError('需要当前暂停版本与正数追加额度')
            db.execute('UPDATE execution_limits SET paused=0,call_limit=call_limit+? WHERE step_id=?',(additional_calls,step_id))
            from artorias_runtime.work import repository as work
            run = {'id': row['origin_run'], 'session': sid, 'step_id': step_id, 'step_key': row['step_key']}
            work.refresh(db, run)
            work.event(db, run, 'execution.resumed', {'step_id': step_id, 'generation': generation})
            db.execute("""INSERT INTO execution_resume_requests
                (session_id,step_id,request_key,run_id,generation,additional_calls) VALUES (?,?,?,?,?,?)""",
                (sid, step_id, request_key, row['origin_run'], generation, additional_calls))
            return {'id':row['origin_run'],'step_id':step_id}
