import json, sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from artorias_shared.ids import uid
from artorias_runtime.model_provider.metadata import initialize_model_metadata

from artorias_runtime.scheduler import leases
from artorias_runtime.integrations.memory import sources as memory_sources
from .device_schema import initialize_devices
from .migrations import ensure_timestamps, rename_business_tasks

class StoreConnection(sqlite3.Connection):
    def executescript(self, script):
        # sqlite3.executescript implicitly commits, which would drop the fence.
        pending = ''
        for char in script:
            pending += char
            if char == ';' and sqlite3.complete_statement(pending):
                self.execute(pending)
                pending = ''
        if pending.strip():
            self.execute(pending)


class Store:
    def __init__(self, path):
        self.path = str(path)
        self.local_timers = True
        self._schema_version = None
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            if db.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
                db.execute('PRAGMA journal_mode=WAL')
        self.initialize()

    def initialize(self):
        with self.tx() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS decisions(run TEXT PRIMARY KEY, value TEXT, created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,session TEXT,run TEXT,role TEXT,content TEXT, created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,session TEXT,turn TEXT,request_key TEXT,input TEXT,status TEXT, created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', UNIQUE(session,request_key));
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,run TEXT,status TEXT, created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,session TEXT,run TEXT,kind TEXT,payload TEXT, created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS event_session ON events(session,seq);
            CREATE INDEX IF NOT EXISTS event_run_seq ON events(session,run,seq);
            CREATE TABLE IF NOT EXISTS task_plan_failures(
                id INTEGER PRIMARY KEY,
                run TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                stage TEXT NOT NULL,
                raw_output TEXT NOT NULL,
                errors TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS task_plan_failures_run ON task_plan_failures(run, id);
            CREATE TABLE IF NOT EXISTS context_compactions(
                session TEXT NOT NULL, thread TEXT NOT NULL, digest TEXT NOT NULL, body TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(session,thread,digest)
            );
            CREATE TABLE IF NOT EXISTS changes(id TEXT PRIMARY KEY,session TEXT,run TEXT,path TEXT,before_hash TEXT,after_hash TEXT,reverts TEXT, created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');
            """)
        with self.tx() as c:
            c.executescript((Path(__file__).parents[1]/"work"/"schema.sql").read_text())
        with self.tx() as c:
            rename_business_tasks(c)
            initialize_model_metadata(c)
            initialize_devices(c)
            memory_sources.migrate(c)

    @contextmanager
    def tx(self):
        c=sqlite3.connect(self.path,timeout=5,factory=StoreConnection);c.row_factory=sqlite3.Row
        try:
            c.execute('BEGIN IMMEDIATE')
            token = leases.current.get()
            if token:
                leases.check(c, token)
            yield c
            version = c.execute('PRAGMA schema_version').fetchone()[0]
            if version != self._schema_version:
                ensure_timestamps(c)
            if token:
                leases.check(c, token)
            c.commit()
            self._schema_version = c.execute('PRAGMA schema_version').fetchone()[0]
        except BaseException:
            c.rollback();raise
        finally:c.close()
    @contextmanager
    def snapshot(self):
        uri = Path(self.path).absolute().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as c:
            c.row_factory = sqlite3.Row
            c.execute('BEGIN')
            yield c

    def query(self, sql, args=()):
        with self.snapshot() as c:
            return [dict(row) for row in c.execute(sql, args)]
    def session(self):
        s=uid()
        with self.tx() as c:c.execute('INSERT INTO sessions(id) VALUES(?)',(s,))
        return s
    def require(self,s):
        if not self.query('SELECT id FROM sessions WHERE id=?',(s,)):raise KeyError(s)
    def submit(self,s,text,key):
        self.require(s)
        from artorias_runtime.workspace.catalog import WorkspaceCatalog
        WorkspaceCatalog(self).current(s)
        with self.tx() as c:
            return self.enqueue(c,s,text,key)

    @staticmethod
    def enqueue(c,s,text,key):
        """Insert a normal ingress run inside the caller’s transaction."""
        old=c.execute('SELECT * FROM runs WHERE session=? AND request_key=?',(s,key)).fetchone()
        if old:
            if old['input']!=text:raise ValueError('幂等键对应不同输入')
            return dict(old)
        run,turn=uid(),uid()
        c.execute('INSERT INTO runs(id,session,turn,status,input,request_key) VALUES(?,?,?,?,?,?)',(run,s,turn,'queued',text,key))
        c.execute('INSERT INTO messages(id,session,run,role,content) VALUES(?,?,?,?,?)',(uid(),s,run,'user',text))
        c.execute('INSERT INTO jobs(id,run,status) VALUES(?,?,?)',(uid(),run,'queued'))
        c.execute('''INSERT INTO run_workspace_bindings(run,task,workspace_id,access)
                  SELECT ?,'',workspace_id,access FROM session_workspaces WHERE session=?''',(run,s))
        c.execute('INSERT INTO events(session,run,kind,payload) VALUES(?,?,?,?)',(s,run,'message.accepted',json.dumps({'text':text})))
        return {'id':run,'turn':turn,'status':'queued'}
    def emit(self,s,run,kind,payload):
        with self.tx() as c:c.execute('INSERT INTO events(session,run,kind,payload) VALUES(?,?,?,?)',(s,run,kind,json.dumps(payload,ensure_ascii=False)))
    def events(self,s,after):return self.query('SELECT * FROM events WHERE session=? AND seq>? ORDER BY seq LIMIT 100',(s,after))
    def claim(self, owner=None, ttl=60):
        with self.tx() as c:
            from artorias_runtime.work.repository import claim
            if not owner and getattr(self, 'local_dispatch_control', False) and c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='local_runtime_control'").fetchone():
                if c.execute('SELECT paused FROM local_runtime_control WHERE id=1').fetchone()[0]:
                    return None
            if owner:
                leases.recover_expired(c)
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='gateway_commands'").fetchone():
                    from artorias_runtime.scheduler.device_wait import wake
                    wake(c)
            if getattr(self, 'local_timers', False):
                from artorias_runtime.scheduler.waits import wake as wake_timers
                wake_timers(c)
            unit = claim(c)
            if unit:
                if owner:
                    leases.acquire(c, unit, owner, ttl)
                return unit
            row = c.execute("""
                SELECT r.*, j.status AS job_status FROM runs r JOIN jobs j ON j.run=r.id
                WHERE j.status IN ('queued','device_ready') AND r.status='queued' AND NOT EXISTS (
                    SELECT 1 FROM runtime_leases WHERE resource='run/' || r.id) AND NOT EXISTS (
                    SELECT 1 FROM runs active WHERE active.session=r.session AND active.id!=r.id
                    AND active.status='waiting')
                ORDER BY CASE WHEN EXISTS (SELECT 1 FROM execution_steps s WHERE s.origin_run=r.id)
                              THEN 0 ELSE 1 END, j.rowid LIMIT 1
            """).fetchone()
            if row:
                job_status = 'device_running' if row['job_status'] == 'device_ready' else 'running'
                c.execute("UPDATE jobs SET status=? WHERE run=?", (job_status, row['id']))
                c.execute("UPDATE runs SET status='running' WHERE id=?", (row['id'],))
                result=dict(row)
                decision=c.execute('SELECT value FROM decisions WHERE run=?',(row['id'],)).fetchone()
                if row['job_status'] == 'device_ready':
                    result['device_resume'] = True
                elif decision:
                    value = decision[0]
                    result['decision'] = json.loads(value) if value.startswith('{') else value
                if owner:
                    leases.acquire(c, result, owner, ttl)
                return result
    def finish(self,run,status,text=None,*,approval=None):
        with self.tx() as c:
            if status == 'completed' and text is not None and memory_sources.enabled():
                if c.execute('''SELECT 1 FROM interaction_commits WHERE run=?
                    UNION ALL SELECT 1 FROM messages m JOIN memory_command_runs c ON c.run=m.run
                    WHERE m.run=? AND m.role='assistant' LIMIT 1''', (run['id'], run['id'])).fetchone():
                    return
            if status == 'cancelled':
                current = c.execute('SELECT status FROM runs WHERE id=?',(run['id'],)).fetchone()
                if not current or current[0] not in ('queued','running','waiting','awaiting_review','work_waiting','work_active','device_waiting','timer_waiting'):
                    return
                from artorias_runtime.work.repository import event
                if current[0] == 'waiting' and not c.execute(
                    'SELECT 1 FROM execution_steps WHERE origin_run=?',(run['id'],)).fetchone():
                    request = c.execute("""SELECT seq,payload FROM events WHERE run=? AND kind='approval.requested'
                        ORDER BY seq DESC LIMIT 1""", (run['id'],)).fetchone()
                    if request:
                        pending = json.loads(request['payload'])
                        event(c, run, 'approval.closed', {'request_seq':request['seq'],'reason':'cancelled',
                            'task_id':pending.get('task_id'),
                            'request_ids':[item.get('request_id') for item in pending.get('requests',[])]})
                c.execute('DELETE FROM runtime_leases WHERE run_id=?', (run['id'],))
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='gateway_commands'").fetchone():
                    # A command already delivered may have acted. Prevent only unclaimed work.
                    c.execute('''UPDATE gateway_commands SET deadline=0 WHERE next_delivery=0 AND receipt IS NULL
                        AND EXISTS (SELECT 1 FROM device_dispatches d WHERE d.run_id=?
                            AND d.location=gateway_commands.location AND d.request_id=gateway_commands.id)''',
                        (run['id'],))
                c.execute('DELETE FROM device_waits WHERE run_id=?', (run['id'],))
            if getattr(self, 'local_timers', False) and status in ('completed','cancelled','failed','interrupted'):
                c.execute('DELETE FROM unit_timers WHERE run_id=?', (run['id'],))
                c.execute('DELETE FROM wait_conditions WHERE run_id=?', (run['id'],))
                c.execute("UPDATE action_journal SET status='unknown' WHERE run_id=? AND status IN ('started','waiting')", (run['id'],))
            c.execute('UPDATE runs SET status=? WHERE id=?',(status,run['id']))
            c.execute("UPDATE jobs SET status='done' WHERE run=?",(run['id'],))
            if status in ('cancelled','failed','interrupted'):
                from artorias_runtime.work.repository import cancel
                cancel(c, run, status=status)
            if status=='cancelled' and c.execute("SELECT 1 FROM sqlite_master WHERE name='task_review_requests'").fetchone():
                for row in c.execute("SELECT id FROM task_review_requests WHERE run=? AND state='pending'",(run['id'],)).fetchall():
                    c.execute("UPDATE task_review_requests SET state='cancelled' WHERE id=?",(row[0],))
                    c.execute("INSERT INTO events(session,run,kind,payload) VALUES(?,?,'review.closed',?)",
                              (run['session'],run['id'],json.dumps({'id':row[0],'state':'cancelled'})))
                c.execute("UPDATE task_step_waits SET state='cancelled' WHERE run=? AND state='pending'",(run['id'],))
            if text is not None:
                from artorias_runtime.work.repository import event
                final_message_id = uid()
                c.execute('INSERT INTO messages(id,session,run,role,content) VALUES(?,?,?,?,?)',
                          (final_message_id, run['session'], run['id'], 'assistant', text))
                if status == 'completed' and memory_sources.enabled():
                    memory_sources.complete_interaction(c, run['session'], run['id'], final_message_id)
                event(c, run, 'assistant.final', {'text': text})
                event(c, run, 'run.completed', {})
            if status in ('failed', 'cancelled', 'completed', 'interrupted') and c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='permission_requests'"
            ).fetchone():
                c.execute(
                    """UPDATE permission_requests SET state='cancelled' WHERE run_id=?
                       AND (state='pending' OR (state='approved' AND choice='approve'))""",
                    (run['id'],),
                )
            if status == 'cancelled':
                event(c, run, 'run.cancelled', {})
            if status in ('completed', 'failed', 'cancelled', 'interrupted'):
                c.execute("""INSERT OR IGNORE INTO interaction_search_pending(run)
                    SELECT ? WHERE NOT EXISTS (SELECT 1 FROM memory_command_runs WHERE run=?)""",
                    (run['id'], run['id']))
            if approval is not None:
                c.execute("INSERT INTO events(session,run,kind,payload) VALUES(?,?,'approval.requested',?)",
                          (run['session'],run['id'],json.dumps(approval,ensure_ascii=False)))
    def recover(self):
        from artorias_runtime.work.repository import event, recover
        with self.tx() as c:
            c.execute("DELETE FROM runtime_leases")
            recover(c)
            from artorias_runtime.actions.journal import recover as recover_actions
            recover_actions(c)
            has_plans = c.execute("SELECT 1 FROM sqlite_master WHERE name='task_plans'").fetchone()
            for run in c.execute("SELECT * FROM runs WHERE status IN ('running','analysis_waiting','work_waiting','waiting')").fetchall():
                rid, status = run['id'], run['status']
                has_units = c.execute("""SELECT 1 FROM execution_steps s JOIN execution_units u ON u.step_id=s.id
                    JOIN unit_jobs j ON j.unit_id=u.id WHERE s.origin_run=?""", (rid,)).fetchone()
                if has_units or status == 'waiting':
                    if status != 'running':
                        continue
                plan = has_plans and c.execute("""SELECT 1 FROM task_plans WHERE run=?
                    AND json_extract(plan,'$.kind') IN ('tasks','clarify')""", (rid,)).fetchone()
                resume = status == 'running' and plan
                c.execute('UPDATE runs SET status=? WHERE id=?', ('queued' if resume else 'interrupted', rid))
                c.execute('UPDATE jobs SET status=? WHERE run=?', ('queued' if resume else 'done', rid))
                if not resume:
                    event(c, run, 'run.interrupted', {'reason': '执行中断，请核对已有产物后继续。'})

    def decide(self,rid,value,request_seq=None,*,intake=None):
        allowed = ('approve', 'remember', 'reject')
        individual = isinstance(value, dict)
        if not individual and value not in allowed:
            raise ValueError('Invalid decision')
        with self.tx() as c:
            row=c.execute('SELECT session,status FROM runs WHERE id=?',(rid,)).fetchone()
            if not row:
                raise ValueError('审批不存在')
            if intake is not None:
                owner = intake.actor()
                intake.require_session(c,row['session'],owner)
            if request_seq is not None:
                previous = c.execute(
                    """SELECT payload FROM events WHERE run=? AND kind='approval.decided'
                       AND CAST(json_extract(payload,'$.request_seq') AS INTEGER)=? ORDER BY seq DESC LIMIT 1""",
                    (rid, request_seq),
                ).fetchone()
                if previous:
                    payload = json.loads(previous['payload'])
                    if payload.get('decisions' if individual else 'decision') == value:
                        return
                    raise ValueError('此审批已提交不同决定')
            unit_requests = c.execute("""
                SELECT j.unit_id,j.approval_seq,s.id AS step_id,s.step_key
                FROM unit_jobs j JOIN execution_units u ON u.id=j.unit_id
                JOIN execution_steps s ON s.id=u.step_id
                WHERE s.origin_run=? AND u.status='waiting' AND (CAST(? AS INTEGER) IS NULL OR j.approval_seq=?)
            """, (rid, request_seq, request_seq)).fetchall()
            if len(unit_requests) > 1:
                raise ValueError('请选择具体的审批批次')
            unit = unit_requests[0] if unit_requests else None
            if unit is None and (row['status'] != 'waiting' or c.execute(
                'SELECT 1 FROM execution_steps WHERE origin_run=?', (rid,)
            ).fetchone()):
                raise ValueError('审批已处理或不存在')
            request = c.execute(
                """SELECT seq,payload FROM events WHERE session=? AND run=? AND kind='approval.requested'
                   AND (CAST(? AS INTEGER) IS NULL OR seq=?) ORDER BY seq DESC LIMIT 1""",
                (row['session'], rid, unit['approval_seq'] if unit else None, unit['approval_seq'] if unit else None),
            ).fetchone()
            if request_seq is not None and (not request or request['seq'] != request_seq):
                raise ValueError('审批请求已更新，请处理最新请求')
            pending=json.loads(request['payload']) if request else {}
            items = pending.get('requests', [])
            choices = value if individual else {item['request_id']: value for item in items}
            if individual and (not items or set(choices) != {item['request_id'] for item in items}):
                raise ValueError('请处理当前批次的所有审批项')
            if value == 'remember' and len(items) != 1:
                raise ValueError('请选择一项具体权限')
            from artorias_runtime.permissions import record_decision
            for item in items:
                choice = choices[item['request_id']]
                if choice not in allowed or (choice == 'remember' and not item.get('allow_remember')):
                    raise ValueError('无效的权限决定')
                permission_ids = item.get('permission_request_ids', [])
                if item.get('permission_request_id'):
                    permission_ids = [item['permission_request_id']]
                for permission_id in permission_ids:
                    record_decision(c, permission_id, row['session'], rid, choice)
            resume_value = json.dumps({
                key: 'approve' if choice == 'remember' else choice for key, choice in choices.items()
            }) if individual else ('approve' if value == 'remember' else value)
            decision={
                'decision':None if individual else value,
                **({'decisions': choices} if individual else {}),
                'task_id':pending.get('task_id'),
                'request_seq':request['seq'] if request else None,
                'requests':[
                    {key: item.get(key) for key in ('request_id','key','kind')}
                    for item in pending.get('requests',[]) if isinstance(item,dict)
                ],
            }
            if unit:
                if not individual:
                    resume_value = json.dumps(resume_value)
                c.execute('UPDATE unit_jobs SET decision=?,approval_seq=NULL WHERE unit_id=?',
                          (resume_value, unit['unit_id']))
                c.execute("UPDATE execution_units SET status='ready' WHERE id=?", (unit['unit_id'],))
                from artorias_runtime.work.repository import refresh
                refresh(c, {'id': rid, 'step_id': unit['step_id'], 'step_key': unit['step_key']})
                decision['unit_id'] = unit['unit_id']
            else:
                c.execute('INSERT INTO decisions(run,value) VALUES(?,?) ON CONFLICT(run) DO UPDATE SET value=excluded.value',
                          (rid, resume_value))
                c.execute("UPDATE runs SET status='queued' WHERE id=?", (rid,))
                c.execute("UPDATE jobs SET status='queued' WHERE run=?", (rid,))
            receipt = c.execute("INSERT INTO events(session,run,kind,payload) VALUES(?,?,'approval.decided',?) RETURNING seq",
                      (row['session'],rid,json.dumps(decision,ensure_ascii=False))).fetchone()
            if intake is not None:
                key = str(request['seq']) if request else 'receipt:'+str(receipt[0])
                eid,_ = intake.record(c,owner=owner,event_type='approval.decided',scope=rid,key=key,
                                       payload={'decision':value,'request_seq':decision['request_seq']})
                intake.target(c,eid,'run',rid)
                intake.finish(c,eid,'run',rid,session=row['session'],run=rid)

    def bind_identity_mode(self, multi_user):
        """Keep a data directory tied to its authentication boundary across restarts."""
        mode = 'users' if multi_user else 'local'
        with self.tx() as db:
            db.execute('INSERT OR IGNORE INTO deployment_identity_mode(id,mode) VALUES(1,?)', (mode,))
            if db.execute('SELECT mode FROM deployment_identity_mode WHERE id=1').fetchone()[0] != mode:
                raise ValueError('数据目录与当前身份模式不一致，请使用对应的独立数据目录')
            if multi_user and db.execute("""SELECT 1 FROM sessions s WHERE NOT EXISTS
                    (SELECT 1 FROM session_owners o WHERE o.session=s.id) LIMIT 1""").fetchone():
                raise ValueError('多用户部署需使用独立数据目录或先迁移无归属的会话')
