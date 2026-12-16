import json
import logging
from artorias_runtime.context.budget import fit_context
from artorias_runtime.context.projection import snapshot_reductions
from artorias_runtime.integrations.memory.summary import task_history_users
from artorias_runtime.integrations.memory.history import ConversationHistory
from artorias_runtime.integrations.memory.sources import ScopeResolver
from .access import require_execution_task, require_task
from .attempts import previous_attempt
from .requirements import requirements_for
from .verification import claim_scope

# Storage guard for optional previews. The model request has its own budget.
SNAPSHOT_TARGET_BYTES = 64 * 1024
logger = logging.getLogger(__name__)


class ContextBuilder:
    def __init__(self, repo, budget=None):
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
        scope = json.loads(step['scope'])
        dependencies = []
        for key in dict.fromkeys([*scope['depends_on'], *(w['step_key'] for w in scope['step_spec']['wait_for'])]):
            row = store.query("SELECT substr(result,1,500) AS preview FROM task_steps WHERE run=? AND key=? AND status='delivered'", (run['id'],key))
            if row:
                dependencies.append({'key':key,'preview':row[0]['preview'],'result_ref':{'run_id':run['id'],'step_key':key}})
        effective = json.loads(step['effective_requirements']) or requirements_for(task)
        task = {k: task[k] for k in ('id','status','summary','progress','source_task')} | {'goal': effective['goal'], 'revision': step['applied_revision']}
        task['progress'] = json.loads(task['progress'])
        task['progress']['milestones'] = task['progress']['milestones'][-5:]
        refs = set(scope['step_spec']['criterion_refs'])
        if refs:
            effective['criteria'] = {k: v for k, v in effective['criteria'].items() if k in refs}
            task['progress']['assessment_heads'] = {k: v for k, v in task['progress']['assessment_heads'].items() if k in refs}
        task['summary'] = task['summary'][:1000]
        body = {'effective_requirements': effective, 'selection_policy': 'task-memory-v2',
                'task': task, 'execution_scope': scope['step_spec'], 'dependency_results': dependencies,
                'source_results': [], 'history': [], 'accepted_dependencies': store.query(
                    "SELECT criterion_id,criterion_version,evidence_version,assessment_id FROM task_step_waits "
                    "WHERE run=? AND consumer=? AND state='satisfied'", (run['id'], step['key'])),
                'claim_scope': claim_scope(scope['step_spec'], effective['criteria'])}
        message_refs = scope['step_spec'].get('source_message_refs')
        if message_refs:
            history = ConversationHistory(store, run)
            body['source_messages'] = []
            for ref in message_refs:
                page = history.read_interaction(ref, 0, 8000, accessible=True)
                if page['status'] != 'ok':
                    raise PermissionError('交接消息已不可用')
                body['source_messages'].append({key: page[key] for key in (
                    'message_ref', 'message_refs', 'run_id', 'role', 'total_chars', 'content', 'next_offset',
                )})
        attempt = previous_attempt(store, run['session'], step['task'], run['id'])
        if not attempt and task['source_task']:
            attempt = previous_attempt(store, run['session'], task['source_task'], run['id'])
        if attempt:
            body['previous_attempt'] = attempt
        if task['source_task']:
            for source in self._source_steps(run, task['source_task']):
                result = source['result']
                body['source_results'].append({
                    'result_ref': {'run_id': source['run'], 'step_key': source['key']},
                    'total_chars': len(result), 'content': result[:4000], 'has_more': len(result) > 4000,
                })
        recent = [] if isolated else task_history_users(store, run)
        related=store.query(f"""SELECT s.run,s.key,s.result FROM task_steps s JOIN runs r ON r.id=s.run
            WHERE s.task=? AND s.status='delivered' AND s.run!=?
              AND r.session IN ({ScopeResolver.VISIBLE_SESSIONS})
            ORDER BY s.updated_at DESC,s.rowid DESC LIMIT 5""", (step['task'],run['id'],run['session']))
        related=[{'id':m['run']+':'+m['key'],'run':m['run'],'role':'task_result','content':m['result'][:4000], 'result_ref':{'run_id':m['run'],'step_key':m['key']}} for m in related]
        # A complete explicit excerpt already carries the same historical message.
        used = {source['message_ref'] for source in body.get('source_messages', [])
                if source['next_offset'] is None}
        for m in related+list(reversed(recent)):
            if m['id'] in used: continue
            record={'message_id':m['id'],'run_id':m['run'],'role':m['role'],'content':m['content']}
            if 'result_ref' in m: record['result_ref']=m['result_ref']
            used.add(m['id'])
            body['history'].append(record)
        body = self._bounded_snapshot(body, scope['step_spec']['goal'] if isolated else run['input'])
        with store.tx() as c:
            c.execute('INSERT OR IGNORE INTO context_snapshots(run,key,body) VALUES(?,?,?)',
                      (run['id'], step['key'], json.dumps(body, ensure_ascii=False)))
            body = json.loads(c.execute('SELECT body FROM context_snapshots WHERE run=? AND key=?',
                                        (run['id'], step['key'])).fetchone()[0])
        if isolated:
            body['history'] = [entry for entry in body['history'] if entry['role'] == 'task_result']
        return body

    def _bounded_snapshot(self, body, request):
        limit = self.budget if self.budget is not None else SNAPSHOT_TARGET_BYTES
        request_bytes = len(request.encode('utf-8')) if self.budget is not None else 0

        def fits(candidate):
            return len(json.dumps(candidate, ensure_ascii=False).encode('utf-8')) + request_bytes <= limit

        if fits(body):
            return body
        # Persist original whole turns where possible. Head/tail notices belong
        # only to model requests and must not become the new source of truth.
        storage = (r for r in snapshot_reductions(body) if r.phase == 2 or r.section == 'previous_attempt')
        bounded, changes = fit_context(body, storage, fits)
        if changes:
            logger.info('context snapshot storage reductions=%s', changes)
        if not fits(bounded):
            if self.budget is not None:
                raise ValueError('Required context exceeds budget; refine the request')
            logger.warning('required context snapshot exceeds storage target bytes=%d', limit)
        return bounded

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
