"""Durable handoff from the conversation graph to task planning."""

import json
from typing import Literal

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.tools import tool
from pydantic import Field

from artorias_runtime.integrations.memory.history import ConversationHistory
from artorias_runtime.integrations.memory.history_tools import StepRef, conversation_history_tools
from artorias_runtime.tools.schemas.common import SchemaObject


class SourceRef(SchemaObject):
    kind: Literal['message', 'task', 'step'] = Field(description='Required. Type of the reference returned by a history tool.')
    ref: str = Field(min_length=1, max_length=128, description=(
        'Required. Use the message_ref for message, or task_ref for task and step.'
    ))
    step: StepRef | None = Field(default=None, description='Required for kind=step. Copy both run_id and step_key.')


class PlanTaskArgs(SchemaObject):
    request: str = Field(min_length=1, max_length=4000, description=(
        'Required. Describe all work the user is requesting now, with confirmed targets and constraints.'
    ))
    source_refs: list[SourceRef] = Field(default_factory=list, max_length=6, description=(
        'Optional. References verified with read_interaction or read_task and needed by the Planner.'
    ))


class TaskChoiceArgs(SchemaObject):
    task_refs: list[str] = Field(min_length=2, max_length=5, description=(
        'Required. Distinct task IDs from search results. Use the order in which the user should see them.'
    ))


class PlanHandoff(AgentMiddleware):
    @hook_config(can_jump_to=['end'])
    async def abefore_model(self, state, runtime):
        last = state['messages'][-1]
        if last.type == 'tool' and last.name in ('plan_task', 'ask_task_choice') and last.status == 'success':
            return {'jump_to': 'end'}
        return None

    async def awrap_tool_call(self, request, handler):
        if request.tool_call['name'] in ('plan_task', 'ask_task_choice'):
            last = next((message for message in reversed(request.state['messages']) if message.type == 'ai'), None)
            if last and len(last.tool_calls) + len(last.invalid_tool_calls) > 1:
                raise ValueError('Call the final tool on its own after reviewing all lookup results.')
        return await handler(request)


class ConversationEntry:
    def __init__(self, store, run):
        self.store, self.run = store, run
        self.history = ConversationHistory(store, run)

    def load(self):
        rows = self.store.query('SELECT state,payload FROM conversation_entries WHERE run=?', (self.run['id'],))
        return (rows[0]['state'], json.loads(rows[0]['payload'])) if rows else (None, None)

    def _save(self, state, payload):
        with self.store.tx() as db:
            db.execute("""
                INSERT OR IGNORE INTO conversation_entries(run,state,payload) VALUES(?,?,?)
            """, (self.run['id'], state, json.dumps(payload, ensure_ascii=False)))
            saved = db.execute('SELECT state,payload FROM conversation_entries WHERE run=?', (self.run['id'],)).fetchone()
            return saved['state'], json.loads(saved['payload'])

    def answer(self, text):
        return self._save('answered', {'text': text})

    def prior_choices(self):
        rows = self.store.query("""
            SELECT r.id,r.status,c.state,c.payload FROM runs r
            LEFT JOIN conversation_entries c ON c.run=r.id
            WHERE r.session=? AND r.rowid < (SELECT rowid FROM runs WHERE id=?)
            ORDER BY r.rowid DESC LIMIT 1
        """, (self.run['session'], self.run['id']))
        if not rows or rows[0]['status'] != 'completed' or rows[0]['state'] != 'answered':
            return []
        choices = json.loads(rows[0]['payload']).get('choices', [])
        with self.history.snapshot() as (db, anchor):
            return [choice for choice in choices
                    if self.history.task_summary(db, choice['task_ref'], anchor, accessible=True) is not None]

    def tools(self, task_search=None, *, environment=None, binding=None):
        @tool(args_schema=PlanTaskArgs)
        def plan_task(request: str, source_refs: list[dict] | None = None) -> dict:
            """Hand off work that needs actual execution. Call alone, after any relevant history lookups.
            If memory answers the question, answer directly. If you decide to verify current workspace
            state, call this tool even when a historical answer is known. Also call it to make changes,
            run code, use an available browser to inspect or operate a website, or retry work. Do not claim the check or change has happened yet.
            Execution can use project_list, project_tree, project_inventory, project_search, project_search_file, project_read,
            and project_read_many to inspect files; project_write, project_edit, project_move, and project_delete
            to change them; or run_python and run_command where supported. Tools depend on the workspace,
            permissions, and step. External local paths may require project_authorize.
            Example: plan_task(request="Check whether reports/audit.md exists in the current workspace").
            Common mistake: using an old delivery as proof that its file still exists today.
            """
            if not request.strip():
                raise ValueError('Describe the work the user requested.')
            refs = [SourceRef.model_validate(ref) for ref in source_refs or []]
            facts = [self._resolve(ref) for ref in refs]
            payload = {'request': request.strip(), 'sources': facts}
            if environment is not None:
                payload['workspace_environment'] = environment
            if binding is not None:
                payload['workspace_binding'] = binding
            state, _ = self._save('planning_requested', payload)
            return {'state': state, 'run_id': self.run['id']}

        @tool(args_schema=TaskChoiceArgs)
        def ask_task_choice(task_refs: list[str]) -> dict:
            """Ask the user to identify a task when multiple verified matches would change the action.
            Call alone. The numbered options are saved for the next turn. A choice identifies the task;
            a request to execute work is still required before calling plan_task.
            """
            if len(set(task_refs)) != len(task_refs):
                raise ValueError('Choose distinct task IDs.')
            with self.history.snapshot() as (db, anchor):
                choices = []
                for index, task_ref in enumerate(task_refs, 1):
                    row = self.history.task_summary(db, task_ref, anchor, accessible=True)
                    if row is None:
                        raise ValueError('Verify each task before asking the user to choose.')
                    choices.append({
                        'number': index, 'task_ref': task_ref, 'goal': row['goal'][:200],
                        'session_id': row['session'], 'revision': row['revision'],
                        'date': str(row['updated_at'])[:10],
                    })
            text = '你指的是哪一个任务？\n' + '\n'.join(
                f"{choice['number']}. {choice['goal']}（{choice['date']}，会话 {choice['session_id'][:8]}）"
                for choice in choices
            )
            state, _ = self._save('answered', {'text': text, 'choices': choices})
            return {'state': state, 'run_id': self.run['id']}

        tools = conversation_history_tools(self.store, self.run, accessible_tasks=task_search is not None)
        if task_search is not None:
            from artorias_runtime.integrations.memory.history_search_tools import conversation_search_tools

            tools.extend(conversation_search_tools(task_search, self.run))
        return [*tools, plan_task, ask_task_choice]

    def refresh_sources(self, handoff):
        return {**handoff, 'sources': [
            self._resolve(SourceRef.model_validate(source['reference'])) for source in handoff['sources']
        ]}

    def _resolve(self, ref):
        if (ref.kind == 'step') != (ref.step is not None):
            raise ValueError('Include step.run_id and step.step_key only for kind=step.')
        if ref.kind == 'message':
            result = self.history.read_interaction(ref.ref, 0, 800, accessible=True)
        else:
            result = self.history.read_task(ref.ref, ref.step, 0, 800, 0, accessible=True)
        if result['status'] != 'ok':
            raise ValueError('A source reference is unavailable to the current user. Verify it before submitting.')
        return {'reference': ref.model_dump(exclude_none=True), 'record': result}
