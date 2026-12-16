"""Read authoritative interaction and task history in the current session."""

import json
from contextlib import contextmanager

from artorias_runtime.workspace.catalog import WorkspaceCatalog

from .sources import ScopeResolver


VISIBLE_STEPS = """
                FROM task_steps s JOIN runs r ON r.id=s.run
                JOIN messages u ON u.id=COALESCE(s.source_message_id, (
                    SELECT source.id FROM messages source
                    WHERE source.session=r.session AND source.run=r.id AND source.role='user'
                    ORDER BY source.rowid LIMIT 1
                )) AND u.run=r.id AND u.session=r.session AND u.role='user'
                WHERE s.task=? AND r.session IN ({sessions}) AND u.rowid<?
                  AND NOT EXISTS (SELECT 1 FROM memory_command_runs c WHERE c.run=r.id)
            """


def history_message(row):
    return {'message_ref': row['id'], 'run_id': row['run'], 'role': row['role'], 'content': row['content']}


def page(content, offset, limit):
    end = offset + limit
    return {'content': content[offset:end], 'offset': offset,
            'next_offset': end if end < len(content) else None, 'total_chars': len(content)}


class ConversationHistory:
    def __init__(self, store, run):
        self.store = store
        self.session = run['session']
        self.run_id = run['id']

    @contextmanager
    def snapshot(self):
        with self.store.snapshot() as db:
            ScopeResolver.session(db, self.session)
            anchor = db.execute("""
                SELECT min(rowid) AS position FROM messages
                WHERE session=? AND run=? AND role='user'
            """, (self.session, self.run_id)).fetchone()['position']
            if anchor is None:
                raise KeyError(self.run_id)
            yield db, anchor

    def read_interaction(self, message_ref, offset, limit, *, accessible=False):
        with self.snapshot() as (db, anchor):
            message = db.execute("""
                SELECT m.session,m.run,m.role,m.content,m.created_at,r.status AS run_status
                FROM messages m JOIN runs r ON r.id=m.run AND r.session=m.session
                WHERE m.id=? AND m.rowid<? AND m.role IN ('user','assistant')
                  AND NOT EXISTS (SELECT 1 FROM memory_command_runs c WHERE c.run=m.run)
            """, (message_ref, anchor)).fetchone()
            if message is None:
                return {'status': 'unavailable'}
            session = message['session']
            if session != self.session and (not accessible or not ScopeResolver.same_owner(db, self.session, session)):
                return {'status': 'unavailable'}
            refs = db.execute("""
                SELECT m.id,m.role FROM messages m
                LEFT JOIN interaction_commits i ON i.run=m.run AND i.session=m.session
                WHERE m.session=? AND m.run=? AND m.rowid<? AND m.role IN ('user','assistant')
                  AND (i.run IS NULL OR m.id IN (i.user_message_id,i.final_message_id))
                ORDER BY m.rowid
            """, (session, message['run'], anchor)).fetchall()
            pair = {}
            for ref in refs:
                if ref['role'] == 'user':
                    pair.setdefault('user', ref['id'])
                else:
                    pair['assistant'] = ref['id']
            steps = db.execute("""
                SELECT s.task AS task_ref,s.run AS run_id,s.key AS step_key,s.status,
                       substr(t.goal,1,180) AS task_goal,t.session AS task_session_id
                FROM task_steps s JOIN tasks t ON t.id=s.task
                WHERE s.run=? AND (s.source_message_id=? OR s.source_message_id IS NULL)
                ORDER BY s.rowid
            """, (message['run'], pair.get('user'))).fetchall()
            return {
                'status': 'ok', 'message_ref': message_ref, 'session_id': session, 'run_id': message['run'], 'role': message['role'],
                'run_status': message['run_status'], 'created_at': message['created_at'],
                'message_refs': pair, 'steps': [dict(step) for step in steps
                                                  if ScopeResolver.same_owner(db, self.session, step['task_session_id'])],
                **page(message['content'], offset, limit),
            }

    def task_summary(self, db, task_ref, anchor, *, accessible=False):
        current = ScopeResolver.session(db, self.session)
        task = db.execute("""
            SELECT id,session,goal,status,revision,summary,constraints,criteria,progress,updated_at
            FROM tasks WHERE id=?
        """, (task_ref,)).fetchone()
        if task is None:
            return None
        if task['session'] != self.session:
            if not accessible:
                return None
            try:
                if ScopeResolver.session(db, task['session'])['owner'] != current['owner']:
                    return None
            except KeyError:
                return None
        visible, params = self._step_scope(task_ref, anchor)
        latest_step = db.execute(
            'SELECT s.updated_at ' + visible + ' ORDER BY s.updated_at DESC LIMIT 1', params,
        ).fetchone()
        if latest_step is None:
            return None
        return dict(task, last_step_updated_at=latest_step['updated_at'])

    def read_task(self, task_ref, step_ref, offset, limit, step_offset, *, accessible=False):
        with self.snapshot() as (db, anchor):
            task = self.task_summary(db, task_ref, anchor, accessible=accessible)
            if task is None:
                return {'status': 'unavailable'}
            workspace = WorkspaceCatalog.describe_task(db, task_ref, self.session)
            visible, scope = self._step_scope(task_ref, anchor)
            if step_ref is not None:
                step = db.execute("""
                    SELECT s.run,s.key,s.status,s.applied_revision,s.result,s.result_json,
                           r.status AS run_status,r.session AS run_session,u.id AS message_ref,
                           substr(json_extract(s.scope,'$.step_spec.goal'),1,500) AS goal
                """ + visible + ' AND s.run=? AND s.key=?',
                    (*scope, step_ref.run_id, step_ref.step_key)).fetchone()
                if step is None:
                    return {'status': 'unavailable'}
                return {**self._step(db, task_ref, step['run_session'], step, offset, limit),
                        'workspace': workspace}
            steps = db.execute("""
                SELECT s.run AS run_id,s.key AS step_key,s.status,r.session AS session_id,u.id AS message_ref,
                       substr(json_extract(s.scope,'$.step_spec.goal'),1,180) AS goal
            """ + visible + ' ORDER BY s.rowid DESC LIMIT 6 OFFSET ?', (*scope, step_offset)).fetchall()
            details = {key: json.loads(task[key]) for key in ('constraints', 'criteria', 'progress')}
            details['summary'] = task['summary']
            return {
                'status': 'ok', 'task_ref': task_ref, 'session_id': task['session'], 'goal': task['goal'][:500],
                'current_status': task['status'], 'current_revision': task['revision'], 'workspace': workspace,
                'steps': [dict(step) for step in steps[:5]],
                'next_step_offset': step_offset + 5 if len(steps) > 5 else None,
                'details': page(json.dumps(details, ensure_ascii=False), offset, limit),
            }

    def _step_scope(self, task_ref, anchor):
        return VISIBLE_STEPS.format(sessions=ScopeResolver.VISIBLE_SESSIONS), (task_ref, self.session, anchor)

    def _step(self, db, task_ref, session, step, offset, limit):
        result = json.loads(step['result_json'] or '{}')
        reason = None
        if step['status'] in ('failed', 'interrupted'):
            reason = db.execute("""
                SELECT substr(json_extract(payload,'$.reason'),1,500) AS reason FROM events
                WHERE session=? AND run=? AND kind IN ('task.failed','task.interrupted','work.unit.failed')
                  AND nullif(json_extract(payload,'$.reason'),'') IS NOT NULL
                  AND coalesce(json_extract(payload,'$.step_key'),json_extract(payload,'$.key'))=?
                ORDER BY seq DESC LIMIT 1
            """, (session, step['run'], step['key'])).fetchone()
        reply = {key: step[key] for key in ('goal', 'run_status', 'applied_revision', 'message_ref')}
        reply.update(task_ref=task_ref, session_id=session, step_ref={'run_id': step['run'], 'step_key': step['key']},
                     step_status=step['status'], status='ok',
                     outcome=(result.get('submitted') or {}).get('step_outcome'),
                     artifact_refs=list((result.get('verified_deliveries') or {}).keys())[:20],
                     delivery=page(step['result'], offset, limit))
        if reason is not None:
            reply['failure_reason'] = reason['reason']
        elif step['run_status'] == 'failed' and step['status'] != 'delivered':
            failure = db.execute("""
                SELECT substr(json_extract(payload,'$.error'),1,500) AS error FROM events
                WHERE session=? AND run=? AND kind='run.failed' ORDER BY seq DESC LIMIT 1
            """, (session, step['run'])).fetchone()
            if failure is not None and failure['error']:
                reply['run_error'] = failure['error']
        return reply
