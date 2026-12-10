import json
from artorias_runtime.integrations.memory.history import ConversationHistory
from artorias_runtime.integrations.memory.sources import ScopeResolver
from .access import require_execution_task, require_task
from .attempts import attempt_overview, previous_attempt
from .requirements import requirements_for
from .verification import claim_scope

class ContextBuilder:
    def __init__(self, repo, budget=24000):
        self.repo, self.budget = repo, budget
    def build(self, run, step, *, isolated=False):
        store=self.repo.store
        with store.snapshot() as db:
            task = require_execution_task(db, run['session'], run['id'], step['task'])
            if task['source_task']:
                require_task(db, run['session'], task['source_task'])
        old=store.query('SELECT body FROM context_snapshots WHERE run=? AND key=?',(run['id'],step['key']))
        if old:
            body = json.loads(old[0]['body'])
            history = ConversationHistory(store, run)
            for source in body.get('source_messages', []):
                page = history.read_interaction(source['message_ref'], 0, 1, accessible=True)
                if page['status'] != 'ok':
                    raise PermissionError('交接消息已不可用')
                source['message_refs'] = page['message_refs']
            with store.snapshot() as db:
                for result in [*body.get('source_results', []), *body['history']]:
                    reference = result.get('result_ref')
                    if reference:
                        owner = db.execute('SELECT session FROM runs WHERE id=?', (reference['run_id'],)).fetchone()
                        if owner is None or not ScopeResolver.same_owner(db, run['session'], owner['session']):
                            raise PermissionError('历史任务结果已不可用')
                attempt = body.get('previous_attempt')
                if attempt:
                    owner = db.execute('SELECT session FROM runs WHERE id=?', (attempt['run'],)).fetchone()
                    if owner is None or not ScopeResolver.same_owner(db, run['session'], owner['session']):
                        raise PermissionError('历史任务结果已不可用')
            if isolated:
                body['history'] = [entry for entry in body['history'] if entry['role'] == 'task_result']
            return body
        scope=json.loads(step['scope'])
        dependencies=[]
        for key in dict.fromkeys([*scope['depends_on'], *(w['step_key'] for w in scope['step_spec']['wait_for'])]):
            row=store.query("SELECT substr(result,1,500) AS preview FROM task_steps WHERE run=? AND key=? AND status='delivered'", (run['id'],key))
            if row:
                dependencies.append({'key':key,'preview':row[0]['preview'],'result_ref':{'run_id':run['id'],'step_key':key}})
        effective=json.loads(step['effective_requirements']) or requirements_for(task)
        task={k:task[k] for k in ('id','status','summary','progress','source_task')} | {'goal':effective['goal'], 'revision':step['applied_revision']}
        task['progress']=json.loads(task['progress'])
        task['progress']['milestones']=task['progress']['milestones'][-5:]
        refs=set(scope['step_spec']['criterion_refs'])
        if refs:
            effective['criteria']={k:v for k,v in effective['criteria'].items() if k in refs}
            task['progress']['assessment_heads']={k:v for k,v in task['progress']['assessment_heads'].items() if k in refs}
        task['summary']=task['summary'][:1000]
        body={'effective_requirements':effective,'selection_policy':'task-memory-v2','task':task,'execution_scope':scope['step_spec'],'dependency_results':dependencies,'source_results':[],'history':[], 'accepted_dependencies':store.query("SELECT criterion_id,criterion_version,evidence_version,assessment_id FROM task_step_waits WHERE run=? AND consumer=? AND state='satisfied'",(run['id'],step['key']))}
        body["claim_scope"] = claim_scope(scope["step_spec"], effective["criteria"])
        # A character budget, intentionally not advertised as a token budget.
        essential=len(json.dumps(body,ensure_ascii=False))+len(scope['step_spec']['goal'] if isolated else run['input'])
        message_refs = scope['step_spec'].get('source_message_refs')
        if message_refs:
            history = ConversationHistory(store, run)
            sources = []
            body['source_messages'] = []
            for ref in message_refs:
                page = history.read_interaction(ref, 0, 8000, accessible=True)
                if page['status'] != 'ok':
                    raise PermissionError('交接消息已不可用')
                record = {key: page[key] for key in ('message_ref', 'message_refs', 'run_id', 'role', 'total_chars')}
                record.update(content='', next_offset=0 if page['total_chars'] else None)
                body['source_messages'].append(record)
                sources.append((record, page))
            essential += len(json.dumps({'source_messages': body['source_messages']}, ensure_ascii=False))
            for record, page in sources:
                cost = len(json.dumps(page['content'], ensure_ascii=False))
                if essential + cost <= self.budget:
                    record.update(content=page['content'], next_offset=page['next_offset'])
                    essential += cost
        if essential>self.budget: raise ValueError('Required context exceeds budget; refine the request')
        attempt = previous_attempt(store, run['session'], step['task'], run['id'])
        if not attempt and task['source_task']:
            attempt = previous_attempt(store, run['session'], task['source_task'], run['id'])
        if attempt:
            for details in (attempt, attempt_overview(attempt)):
                cost = len(json.dumps({'previous_attempt': details}, ensure_ascii=False)) + 2
                if essential + cost <= self.budget:
                    body['previous_attempt'] = details
                    essential += cost
                    break
        if task['source_task']:
            source_steps = self._source_steps(run, task['source_task'])
            for source in source_steps:
                result=source['result']
                entry={
                    'result_ref':{'run_id':source['run'],'step_key':source['key']},
                    'total_chars':len(result),
                }
                preview=result[:4000]
                with_preview={**entry,'content':preview,'has_more':len(preview)<len(result)}
                size=len(json.dumps(with_preview,ensure_ascii=False))+100
                if essential+size>self.budget:
                    with_preview={**entry,'content':'','has_more':bool(result)}
                    size=len(json.dumps(with_preview,ensure_ascii=False))+100
                    if essential+size>self.budget:
                        break
                essential+=size
                body['source_results'].append(with_preview)
        recent=[] if isolated else store.query("SELECT m.* FROM messages m JOIN runs r ON r.id=m.run WHERE m.role='user' AND m.session=? AND r.status='completed' AND m.run!=? AND NOT EXISTS (SELECT 1 FROM memory_command_runs c WHERE c.run=m.run) ORDER BY m.rowid DESC LIMIT 6",(run['session'],run['id']))
        related=store.query(f"""SELECT s.run,s.key,s.result FROM task_steps s JOIN runs r ON r.id=s.run
            WHERE s.task=? AND s.status='delivered' AND s.run!=?
              AND r.session IN ({ScopeResolver.VISIBLE_SESSIONS})
            ORDER BY s.updated_at DESC,s.rowid DESC LIMIT 5""", (step['task'],run['id'],run['session']))
        related=[{'id':m['run']+':'+m['key'],'run':m['run'],'role':'task_result','content':m['result'][:4000], 'result_ref':{'run_id':m['run'],'step_key':m['key']}} for m in related]
        used=set()
        for m in related+list(reversed(recent)):
            if m['id'] in used: continue
            record={'message_id':m['id'],'run_id':m['run'],'role':m['role'],'content':m['content']}
            if 'result_ref' in m: record['result_ref']=m['result_ref']
            size=len(json.dumps(record,ensure_ascii=False))
            if essential+size+100>self.budget: continue
            essential+=size+100; used.add(m['id']);body['history'].append(record)
        with store.tx() as c:
            c.execute('INSERT OR IGNORE INTO context_snapshots(run,key,body) VALUES(?,?,?)',
                      (run['id'], step['key'], json.dumps(body, ensure_ascii=False)))
            body = json.loads(c.execute('SELECT body FROM context_snapshots WHERE run=? AND key=?',
                                        (run['id'], step['key'])).fetchone()[0])
        if isolated:
            body['history'] = [entry for entry in body['history'] if entry['role'] == 'task_result']
        return body

    def _source_steps(self, run, source_task):
        store = self.repo.store
        base = f"""SELECT s.run,s.key,s.result FROM task_steps s JOIN runs r ON r.id=s.run
            WHERE s.task=? AND r.session IN ({ScopeResolver.VISIBLE_SESSIONS}) AND s.status='delivered' AND s.run!=?"""
        params = (source_task, run['session'], run['id'])
        handoff = store.query("SELECT payload FROM conversation_entries WHERE run=? AND state='planning_requested'",
                             (run['id'],))
        refs = (item['reference'] for item in json.loads(handoff[0]['payload'])['sources']) if handoff else ()
        pinned = {}
        for ref in refs:
            if ref['kind'] == 'step' and ref['ref'] == source_task:
                key = (ref['step']['run_id'], ref['step']['step_key'])
                rows = store.query(base + ' AND s.run=? AND s.key=?', (*params, *key))
                if rows:
                    pinned[key] = rows[0]
                if len(pinned) == 3:
                    return list(pinned.values())
        recent = store.query(base + ' ORDER BY s.updated_at DESC,s.rowid DESC LIMIT 3', params)
        return list((pinned | {(row['run'], row['key']): row for row in recent}).values())[:3]
