import json
import logging
from artorias_runtime.integrations.memory.sources import ScopeResolver
from artorias_runtime.integrations.search.models import IndexUnavailable
from artorias_shared.ids import uid
from artorias_runtime.integrations.search.tasks.indexing import TaskSearch
from .access import require_execution_task, require_task
from .errors import CriterionReferenceError, PlanInstallError, TaskRevisionConflict
from .requirements import requirements_for, initial_requirements, apply_patch
from .models import Plan, TaskDefinition, stored_review_rules
from .ordering import ordered_steps, task_group
from pathlib import Path
from .memory import refresh, deliver_result
from artorias_runtime.workspace.catalog import WorkspaceCatalog

class TaskRepository:
    def __init__(self, store, *, text_index=None):
        self.store = store
        self.workspaces = WorkspaceCatalog(store)
        with store.tx() as c:
            schema = Path(__file__).parents[1] / 'storage' / 'task_schema.sql'
            c.executescript(schema.read_text())
        self.search = TaskSearch(store, text_index)
        try:
            self.search.prepare()
        except IndexUnavailable as exc:
            logging.getLogger(__name__).warning('task.index unavailable: %s', exc)

    def rebuild_search(self):
        """Rebuild from authoritative tasks, including after a missing-index repair."""
        return self.search.prepare(force=True)

    def candidates(self, session, text):
        candidates = self.search.candidates(session, text)
        if candidates:
            with self.store.snapshot() as db:
                for candidate in candidates:
                    candidate['workspace'] = self.workspaces.describe_task(db, candidate['id'], session)
        return candidates
    def referenced_candidates(self, session, task_refs, candidates, *, origins=None):
        by_id = {candidate['id']: candidate for candidate in candidates}
        with self.store.snapshot() as db:
            for task_id in dict.fromkeys(task_refs):
                row = require_task(db, session, task_id)
                candidate = {key: row[key] for key in ('id', 'goal', 'status', 'revision', 'source_task', 'updated_at')}
                signals = list(dict.fromkeys(['explicit', *by_id.get(task_id, {}).get('recall_sources', [])]))
                candidate.update(summary=row['summary'][-2000:], effective_requirements=requirements_for(row),
                                 recall_sources=signals, session_id=row['session'])
                if origins:
                    candidate['handoff_evidence'] = self._handoff_evidence(db, session, row, origins[task_id])
                candidate['workspace'] = self.workspaces.describe_task(db, task_id, session)
                by_id[task_id] = candidate
        explicit = {task_id: by_id[task_id] for task_id in task_refs}
        return list((explicit | by_id).values())[:20]

    @staticmethod
    def _handoff_evidence(db, session, task, refs):
        ancestors = []
        seen = {task['id']}
        parent_id = task['source_task']
        while parent_id and parent_id not in seen and len(ancestors) < 4:
            try:
                parent = require_task(db, session, parent_id)
            except KeyError:
                break
            ancestors.append(parent_id)
            seen.add(parent_id)
            parent_id = parent['source_task']
        latest = db.execute(f"""SELECT s.run AS run_id,s.key AS step_key,s.updated_at AS delivered_at
            FROM task_steps s JOIN runs r ON r.id=s.run
            WHERE s.task=? AND s.status='delivered' AND r.session IN ({ScopeResolver.VISIBLE_SESSIONS})
            ORDER BY s.updated_at DESC,s.rowid DESC LIMIT 1""", (task['id'], session)).fetchone()
        return {'references': refs, 'source_chain': ancestors,
                'latest_delivery': dict(latest) if latest else None}

    def install(self, run, plan, candidates):
        existing = self.store.query('SELECT plan FROM task_plans WHERE run=?', (run['id'],))
        if existing:
            return Plan.model_validate_json(existing[0]['plan'])
        allowed = {r['id']:r for r in candidates}
        keys = [i.key for i in plan.items]
        if len(keys)!=len(set(keys)) or (plan.kind=='tasks') != bool(keys):
            raise ValueError('Invalid task count/keys')
        owners = {item.key: task_group(item) for item in plan.items}
        definitions = {}
        for item in plan.items:
            group = owners[item.key]
            definition = item.model_dump(include=set(TaskDefinition.model_fields))
            if definitions.setdefault(group, definition) != definition:
                raise PlanInstallError('同组步骤的任务定义不一致', {'code': 'inconsistent_task_group'})
            refs = [*item.depends_on, *(w.step_key for w in item.step_spec.wait_for)]
            if any(owners.get(key) != group for key in refs):
                raise PlanInstallError('依赖步骤必须属于同一个任务', {'code': 'cross_task_dependency'})
        ordered = ordered_steps(plan.items)
        messages = list(dict.fromkeys(
            source['reference']['ref'] for source in (run.get('conversation_handoff') or {}).get('sources', [])
            if source['reference']['kind'] == 'message'
        ))
        for item in ordered:
            refs = item.step_spec.source_message_refs
            if refs is None and len(ordered) == 1 and messages:
                item.step_spec.source_message_refs = messages
            elif refs is not None and (len(set(refs)) != len(refs) or not set(refs) <= set(messages)):
                raise PlanInstallError('步骤消息引用必须来自本轮已核实的交接，且不能重复。', {
                    'code': 'invalid_source_message_reference', 'step_key': item.key,
                    'field': 'step_spec.source_message_refs', 'available_ids': messages,
                })
            if item.relation == 'new':
                if item.task_id: raise ValueError('New task cannot reference an existing ID')
            elif item.task_id not in allowed:
                raise PlanInstallError(f'步骤 {item.key} 的 task_id 不在本轮候选中。', {
                    'code': 'invalid_task_reference', 'step_key': item.key,
                    'field': 'task_id', 'available_ids': list(allowed),
                })
        plan.items = ordered
        binding = (run.get('conversation_handoff') or {}).get('workspace_binding')
        workspace = dict(self.workspaces.get(binding['id']), binding_access=binding['binding_access']) if binding else None
        default = self.workspaces.snapshot_run(run['id'], run['session'], workspace=workspace)
        for tid in dict.fromkeys(i.task_id for i in ordered if i.relation in ('continue', 'refine')):
            try:
                self.workspaces.authorized_task_binding(tid, run['session'])
            except (KeyError, PermissionError) as exc:
                raise PlanInstallError('任务或其工作空间不可用。', {'code': 'task_unavailable', 'task_id': tid}) from exc
        with self.store.tx() as c:
            saved = c.execute('SELECT plan FROM task_plans WHERE run=?',(run['id'],)).fetchone()
            if saved:
                return Plan.model_validate_json(saved[0])
            source = c.execute("SELECT id FROM messages WHERE run=? AND role='user' ORDER BY rowid LIMIT 1", (run['id'],)).fetchone()
            if not source: raise ValueError('Missing source message')
            c.execute('INSERT INTO task_plans(run,plan) VALUES(?,?)',(run['id'],plan.model_dump_json()))
            groups = {}
            plan_aliases = {}
            for item in ordered:
                group = owners[item.key]
                first = group not in groups
                if first:
                    groups[group] = self._install_task(c, run, item, allowed, default)
                tid, revision, applied, baseline, effective, aliases = groups[group]
                plan_aliases[item.key] = aliases
                spec = item.step_spec
                for wait in spec.wait_for:
                    wait.criterion_ref = plan_aliases[wait.step_key].get(wait.criterion_ref, wait.criterion_ref)
                spec.criterion_refs = [aliases.get(k,k) for k in spec.criterion_refs]
                criterion_ids = effective['criteria'].keys()
                unknown = set(spec.criterion_refs) - criterion_ids
                collisions = {rule.key for rule in spec.local_reviews} & criterion_ids
                issues = []
                if unknown:
                    issues.append(dict(field='step_spec.criterion_refs', reason='unknown_id', ids=sorted(unknown)))
                if collisions:
                    issues.append(dict(field='step_spec.local_reviews', reason='conflicting_criterion_id', ids=sorted(collisions)))
                if issues:
                    raise CriterionReferenceError(item.key, criterion_ids, issues)
                step_revision = revision if first else applied
                step_patch = item.task_patch.model_dump_json() if first else '{}'
                step_baseline = baseline if first else effective
                c.execute("INSERT INTO task_steps(run,key,task,scope,status,result,source_message_id,base_revision,applied_revision,task_patch,effective_requirements,baseline_requirements) VALUES(?,?,?,?,'pending','',?,?,?,?,?,?)",
                    (run['id'],item.key,tid,item.model_dump_json(),source[0],step_revision,applied,step_patch,
                     json.dumps(effective,ensure_ascii=False),json.dumps(step_baseline,ensure_ascii=False)))
                for wait in spec.wait_for:
                    producer = c.execute('SELECT scope,effective_requirements FROM task_steps WHERE run=? AND key=?',
                                         (run['id'],wait.step_key)).fetchone()
                    rules = json.loads(producer['effective_requirements'])['criteria']
                    local = stored_review_rules(json.loads(producer['scope'])['step_spec'])
                    criteria = {**rules, **local}
                    criterion = criteria.get(wait.criterion_ref)
                    if criterion is None or criterion['verification']['method'] != 'user':
                        user_ids = sorted(key for key, rule in criteria.items()
                                          if rule['verification']['method'] == 'user')
                        raise CriterionReferenceError(item.key, user_ids, [{
                            'field': 'step_spec.wait_for.criterion_ref',
                            'producer': wait.step_key,
                            'reason': 'unknown_id' if criterion is None else 'requires_user_confirmation',
                            'ids': [wait.criterion_ref],
                            'hint': '仅引用生产者的用户确认标准。普通先后顺序请改用 depends_on。',
                        }])
                    version = rules.get(wait.criterion_ref,{}).get('v',1)
                    c.execute("INSERT INTO task_step_waits(run,consumer,producer,criterion_id,criterion_version,artifact_role,state) VALUES(?,?,?,?,?,?,'pending')",
                              (run['id'],item.key,wait.step_key,wait.criterion_ref,version,wait.artifact_role))
            for tid, *_ in groups.values():
                refresh(c, tid, self.search)
            c.execute('UPDATE task_plans SET plan=? WHERE run=?',(plan.model_dump_json(),run['id']))
        return plan

    def _install_task(self, c, run, item, allowed, default):
        reused = item.relation in ('continue', 'refine')
        tid = item.task_id if reused else uid()
        source_task = None
        if item.task_id:
            try:
                source_task = require_task(c, run['session'], item.task_id)
            except KeyError as exc:
                raise PlanInstallError('任务不可用。', {'code': 'task_unavailable', 'task_id': item.task_id}) from exc
            # Keep using the revision the planner actually saw, also for followup.
            if source_task['revision'] != allowed[item.task_id]['revision']:
                raise TaskRevisionConflict(item.task_id)
        if reused:
            task = dict(source_task)
            baseline = requirements_for(task)
            revision = task['revision']
        else:
            baseline = initial_requirements(item)
            revision = 0
        patch = item.task_patch
        if reused and patch.expected_revision != revision:
            raise TaskRevisionConflict(item.task_id)
        effective, aliases = apply_patch(baseline, patch, run['input'])
        goal, constraints, criteria = (
            effective['goal'], json.dumps(effective['constraints'],ensure_ascii=False),
            json.dumps(effective['criteria'],ensure_ascii=False),
        )
        applied = revision + int(effective != baseline)
        if reused:
            if applied != revision:
                changed = c.execute("UPDATE tasks SET status='open',goal=?,constraints=?,criteria=?,revision=? WHERE id=? AND revision=?",
                    (goal,constraints,criteria,applied,tid,revision))
                if changed.rowcount != 1: raise TaskRevisionConflict(tid)
        else:
            c.execute("INSERT INTO tasks(id,session,source_task,goal,constraints,criteria,status,revision) VALUES(?,?,?,?,?,?,'open',?)",
                (tid,run['session'],item.task_id,goal,constraints,criteria,applied))
            c.execute('INSERT INTO task_workspaces(task,workspace_id,access) VALUES(?,?,?)',
                      (tid,default['id'],default['binding_access']))
        if not reused or applied != revision:
            from .reviews import supersede
            supersede(c, tid, effective["criteria"])
        return tid, revision, applied, baseline, effective, aliases

    def deliver(self, run, step, result, evidence, verdicts):
        from artorias_runtime.work import repository as work
        with self.store.tx() as c:
            if run.get('unit_id') and work.owned(c, run) is None:
                return None
            require_execution_task(c, run['session'], run['id'], step['task'])
            current = c.execute("""SELECT t.revision FROM task_steps s JOIN tasks t ON s.task=t.id
                WHERE s.run=? AND s.key=?""", (run['id'], step['key'])).fetchone()
            if current[0] != step['applied_revision']:
                raise ValueError('任务要求已修改，当前步骤需要重新规划')
            status = deliver_result(c, self.search, run, step, result, evidence, verdicts)
            if run.get('unit_id'):
                work.event(c, run, 'task.delivered', {'task_id': step['task'], 'key': step['key'],
                    'text': result.final_text, 'step_outcome': result.step_outcome, 'status': status,
                    'unit_id': run['unit_id']})
                work.finish(c, run, 'complete', {'result': result.final_text, 'outcome': result.step_outcome})
            elif step['status'] == 'waiting':
                c.execute('DELETE FROM decisions WHERE run=?', (run['id'],))
            return status
