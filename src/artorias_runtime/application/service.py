"""Application use cases independent of FastAPI and model vendors."""
class AssistantService:
    def __init__(self,repository,scheduler=None,search=None,*,event_intake=None,workspace_queries=None):
        self.search = search
        self.event_intake = event_intake
        self.workspace_queries = workspace_queries
        self.repository,self.scheduler=repository,scheduler
    def create_session(self):return {"id":self.repository.session()}
    def submit_message(self,session,text,request_key):
        if self.event_intake is not None:
            return self.event_intake.message(session,text,request_key)
        return self.repository.submit(session,text,request_key)
    def cancel_run(self,run):
        if self.scheduler is None:
            from artorias_shared.workspace import ConnectorUnavailable
            raise ConnectorUnavailable('取消运行需要配置调度器控制适配器')
        self.scheduler.cancel(run)
        return {"requested":True}
    def decide(self,run,decision,request_seq=None):
        if self.event_intake is not None:
            self.repository.decide(run,decision,request_seq,intake=self.event_intake)
        else:
            self.repository.decide(run,decision,request_seq)
        return {"accepted":True}

    def review(self, session, review_id, decision):
        if self.search is None:
            from artorias_shared.workspace import ConnectorUnavailable
            raise ConnectorUnavailable('当前部署未配置 Task 验收服务')
        from artorias_runtime.tasks.reviews import decide
        return decide(self.repository, self.search, session, review_id, decision)

    def _workspace_queries(self):
        if self.workspace_queries is None:
            from artorias_shared.workspace import ConnectorUnavailable
            raise ConnectorUnavailable('未配置工作空间适配器')
        return self.workspace_queries

    def workspace(self, session):
        return self._workspace_queries().workspace(session).describe()

    def files(self, session):
        return self._workspace_queries().files(session)

    def file(self, session, path):
        return {'content': self._workspace_queries().workspace(session).read(path)}

    def changes(self, session):
        return self._workspace_queries().changes(session)

    def revert_change(self, session, ref):
        return {'id': self._workspace_queries().workspace(session).revert(ref)}

    def workspace_artifact(self, session, ref):
        return self._workspace_queries().artifact(session, ref)

    def timeline(self, session, before, limit):
        from artorias_runtime.storage.timeline import page
        return page(self.repository, session, before, limit)

    def turn_events(self, session, run, after, through, limit):
        from artorias_runtime.storage.timeline import process_page
        return process_page(self.repository, session, run, after, through, limit)

    def events(self, session, after):
        self.repository.require(session)
        return self.repository.events(session, after)

    def resume_execution(self, sid, step_id, generation, additional_calls, request_key):
        with self.repository.tx() as db:
            if self.event_intake is not None:
                owner = self.event_intake.actor()
                self.event_intake.require_session(db,sid,owner)
            prior = db.execute("""SELECT run_id, generation, additional_calls FROM execution_resume_requests
                WHERE session_id=? AND step_id=? AND request_key=?""", (sid, step_id, request_key)).fetchone()
            if prior:
                if (prior['generation'], prior['additional_calls']) != (generation, additional_calls):
                    raise ValueError('此恢复请求键已用于不同的版本或额度')
                return {'id': prior['run_id'], 'step_id': step_id}
            row = db.execute("""SELECT s.origin_run,s.step_key FROM execution_steps s
                JOIN runs r ON r.id=s.origin_run JOIN execution_limits l ON l.step_id=s.id
                WHERE s.id=? AND r.session=? AND r.status IN ('work_waiting','work_active','waiting','timer_waiting') AND l.paused=1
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
            if self.event_intake is not None:
                eid,_ = self.event_intake.record(db,owner=owner,event_type='execution.resume_requested',
                    scope=step_id,key=request_key,payload={'generation':generation,'additional_calls':additional_calls})
                self.event_intake.target(db,eid,'execution_step',step_id)
                self.event_intake.finish(db,eid,'execution_step',step_id,session=sid,run=row['origin_run'])
            return {'id':row['origin_run'],'step_id':step_id}


def acknowledge_unknown_execution(store, session, execution_id):
    from artorias_runtime.scheduler.resources import acknowledge_unknown
    return acknowledge_unknown(store, session, execution_id)


def pause_local_step(store, session, step_id):
    from artorias_runtime.work.repository import event, refresh
    if not getattr(store, 'local_timers', False):
        raise ValueError('此入口仅支持本地 Runtime')
    with store.tx() as db:
        row = db.execute("""SELECT s.origin_run,s.step_key FROM execution_steps s
            JOIN runs r ON r.id=s.origin_run WHERE s.id=? AND r.session=?
            AND r.status IN ('work_active','timer_waiting','waiting','work_waiting')
            AND EXISTS (SELECT 1 FROM execution_units u WHERE u.step_id=s.id
                        AND u.status IN ('ready','running','waiting','timer_waiting'))""",
            (step_id,session)).fetchone()
        if not row:
            raise ValueError('没有可暂停的工作步骤')
        changed = db.execute("""UPDATE execution_limits SET paused=1,generation=generation+1
            WHERE step_id=? AND paused=0 RETURNING generation,call_limit""",(step_id,)).fetchone()
        run = dict(id=row['origin_run'],session=session,step_id=step_id,step_key=row['step_key'])
        refresh(db,run)
        if changed:
            event(db,run,'execution.pause',dict(changed,step_id=step_id,reason='user_requested'))
        return {'paused':True}
