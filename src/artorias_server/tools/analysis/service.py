"""Wire durable batches into the normal tool and model request boundaries."""
import json
from pathlib import PurePosixPath
from threading import Lock
from collections import Counter, defaultdict

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import SystemMessage, ToolMessage
from langchain_core.tools import tool

from artorias_server.runtime.budget import PRESERVE_TOOL_RESULT, ProtectedToolResultTooLarge

from ..policy import READ_TOOLS, WRITE_TOOLS, EXECUTION_TOOLS
from .project_reads import legacy_calls, receipts, targets
from artorias_server.permissions import tool_call
from ..project_analysis import page_request

from .models import AnalysisPlan, DeferredAnalysis, ExhaustedAnalysis, NoteInput
from .repository import AnalysisRepository, encode


class AnalysisSession:
    def __init__(self, store, run, workspace):
        self.workspace = workspace
        self.run = run
        self.plan = AnalysisPlan.model_validate(run['analysis_plan'])
        self.repo = AnalysisRepository(store)
        self.id = self.repo.attach(run, self.plan, workspace.describe()['id'], run.get('analysis_key', run['step_key']))['id']
        self.lock = Lock()
        self.fresh_batches = set()
        self.segment = 0

    def _target(self, path, directory=False):
        space, target = self.workspace._target(path, directory=directory)
        return {'location_id': space['location_id'], 'workspace_id': space['id'] or '',
                'path': str(target), 'requested_path': path, 'directory': directory}

    def _in_scope(self, ref):
        for root in self.plan.roots:
            identity = self._target(root, directory=True)
            if (ref['location_id'], ref['workspace_id']) == (identity['location_id'], identity['workspace_id']):
                if PurePosixPath(ref['path']).is_relative_to(PurePosixPath(identity['path'])):
                    return True
        return False

    def _allowed(self, ref):
        try:
            current = self._target(ref['requested_path'], ref['directory'])
            if current != {key: ref[key] for key in current} or not self._in_scope(current):
                return False
            space, target = self.workspace._target(ref['requested_path'], directory=ref['directory'])
            self.workspace._authorize(space, target, 'read', ref['directory'])
            return True
        except (OSError, ValueError, KeyError):
            return False

    def bind_project_tools(self, tools):
        registered = {item.name: item for item in tools if item.name in READ_TOOLS}

        def bind(original):
            @tool(original.name, args_schema=original.args_schema, description=original.description)
            def tracked(**kwargs) -> dict:
                # A parallel model tool call may propose multiple batches. Only one can
                # await a note at a time. Never silently substitute another read.
                with self.lock:
                    args = original.args_schema.model_validate(kwargs).model_dump(exclude_unset=True)
                    return self._read(original.name, args, registered)
            return tracked

        def bind_preview(original):
            @tool(original.name, args_schema=original.args_schema, description=original.description)
            def scoped_preview(**kwargs) -> dict:
                request = original.args_schema.model_validate(kwargs).request
                if any(not self._in_scope(self._target(item.path)) for item in request.files):
                    raise ValueError('变更预览目标超出分析范围')
                return original.invoke(kwargs)
            return scoped_preview

        adapters = {name: bind for name in registered}
        adapters['project_change_plan'] = bind_preview
        return [adapters[item.name](item) if item.name in adapters else item for item in tools]

    def _deferred_read(self, batch):
        instruction = (
            '查看同轮 record_analysis_note 的结果。如果对应批次已 committed，只用原参数重新调用本次读取；'
            '否则先完成该批次的笔记，再重试读取。'
        )
        if batch['id'] not in self.fresh_batches:
            instruction += '恢复执行且缺少批次正文时，先按 pending.plan_json 重放原读取。'
        return {
            'status': 'deferred',
            'reason': 'analysis_note_pending',
            'blocking_batch_id': batch['id'],
            'instruction': instruction,
        }

    def _read(self, name, args, registered):
        inputs = self.run.get('work_inputs', {})
        requested = {'tool': name, 'args': args}
        if self.run.get('work_kind') == 'read_group':
            if name != 'project_read' or args.get('path') not in inputs['paths'] or args.get('unit') != 'byte':
                raise ValueError('本组只允许按字节读取列出的文件')
            pending = self.repo.pending(self.id)
            if pending is None:
                from .workplan import check_read
                check_read(self, args)
            elif pending['id'] in self.fresh_batches or json.loads(pending['plan_json']) != requested:
                return self._deferred_read(pending)
        if self.run.get('work_kind') == 'inventory' and (
                name != 'project_inventory' or not args.get('snapshot_page') or args.get('root','.') not in inputs['paths']):
            raise ValueError('本单元只允许对目标目录进行快照清点')
        for path, directory in targets(name, args):
            if not self._in_scope(self._target(path, directory)):
                raise ValueError('读取目标超出分析范围')
        call_id = tool_call.get()
        if not call_id:
            raise ValueError('缺少工具调用标识')
        invocation = self.run.get('work_attempt', self.run['id'])
        batch = self.repo.plan(self.id, f'{invocation}:{self.segment}:{call_id}', requested)
        if batch['state'] == 'committed':
            return {'status': 'committed', 'batch_id': batch['id']}
        saved = json.loads(batch['plan_json'])
        if batch['id'] in self.fresh_batches or ('tool' in saved and saved != requested):
            return self._deferred_read(batch)
        calls = [(name, args)] if 'tool' in saved else legacy_calls(saved)
        rows, values = [], []
        for index, (operation, options) in enumerate(calls):
            for path, directory in targets(operation, options):
                if not self._in_scope(self._target(path, directory)):
                    raise ValueError('原批次读取目标超出分析范围')
            token = page_request.set(f'{batch["id"]}:{index}')
            try:
                try:
                    value = registered[operation].invoke(options)
                except (ValueError, OSError) as error:
                    missing = isinstance(error, (FileNotFoundError, NotADirectoryError))
                    value = {'status': 'not_found' if missing else 'unreadable', 'detail': str(error)[:500]}
                    if operation == 'project_read_many':
                        value = {'items': [dict(value) for _ in options['items']]}
            finally:
                page_request.reset(token)
            actual = receipts(operation, options, value, self._target)
            prior = json.loads(batch['receipt_json'])[len(rows):len(rows) + len(actual)]
            if any(old.get('version') and old.get('version') != new.get('version')
                   for old, new in zip(prior, actual)):
                actual = [dict(row, status='stale', sources=[]) for row in actual]
                value = {'status': 'stale', 'detail': '批次重放时文件版本已变化，请从新版本重新读取'}
            rows.extend(actual)
            values.append(value)
        payload = dict(values[0]) if len(values) == 1 else {'results': values}
        payload['batch_id'] = batch['id']
        if len(encode(payload).encode()) > 32 * 1024:
            payload = {'batch_id': batch['id'], 'status': 'output_limit'}
            rows = [dict(row, status='output_limit', sources=[]) for row in rows]
        self.repo.returned(batch['id'], rows, payload)
        self.fresh_batches.add(batch['id'])
        return payload

    def authorized_notes(self, after=0, limit=12):
        rows = self.repo.notes(self.id, after, limit)
        notes = []
        for row in rows:
            entry = json.loads(row['body_json'])
            if any(row['seq'] <= self.run.get('work_inputs',{}).get('ignore_through',{}).get(ref['requested_path'],0)
                   for ref in entry['receipt']):
                continue
            refs = [ref for ref in entry['receipt'] if ref['status'] == 'ok']
            if refs and all(self._allowed(ref) and all(
                self._allowed(source) for source in ref.get('sources', [])
            ) for ref in refs):
                notes.append(dict(entry, seq=row['seq']))
        return rows, notes

    def _coverage(self, notes):
        failures = Counter()
        spans = defaultdict(list)
        totals = {}
        catalog = set()
        finished_roots = set()
        inventory_pages = defaultdict(dict)
        for note in notes:
            for row in note['receipt']:
                if row['status'] != 'ok':
                    failures[row['status']] += 1
                    continue
                if row['kind'] == 'metadata':
                    catalog.update(source['path'] for source in row.get('sources', [])
                                   if not source['directory'])
                    if row.get('incomplete'):
                        failures['inventory_exclusions'] += 1
                    if row.get('snapshot_id'):
                        inventory_pages[(row['requested_path'], row['snapshot_id'])][row['input_cursor']] = row.get('next_cursor')
                if row['kind'] == 'snippet' and row.get('incomplete'):
                    failures['search_exclusions'] += 1
                if row['kind'] != 'content':
                    continue
                key = (row['location_id'], row['workspace_id'], row['path'], row['version'], row['unit'])
                spans[key].append((row['start'], row['end']))
                totals[key] = row['total']
        complete = defaultdict(set)
        content_versions = defaultdict(set)
        covered = Counter()
        for key, intervals in spans.items():
            location, workspace, path, version, unit = key
            content_versions[path].add((location, workspace, version))
            first = 1 if unit == 'line' else 0
            end = first
            union_length = 0
            for start, stop in sorted(intervals):
                union_length += max(0, stop - max(start, end))
                end = max(end, stop)
            covered[unit] += union_length
            if union_length == totals[key]:
                complete[path].add((location, workspace, version))
        for (root, _), pages in inventory_pages.items():
            cursor = None
            seen = set()
            while cursor in pages and cursor not in seen:
                seen.add(cursor)
                cursor = pages[cursor]
                if cursor is None:
                    finished_roots.add(root)
                    break
        fully_read = {path for path in complete if len(content_versions[path]) == 1}
        roots_covered = all(root in finished_roots or self._target(root, True)['path'] in fully_read
                            for root in self.plan.roots)
        return {'catalog_files': len(catalog), 'fully_read_files': len(fully_read),
                'covered_units': dict(covered), 'failures': dict(failures),
                'full': roots_covered and not failures and catalog <= fully_read}

    @staticmethod
    def _reference(row):
        return {key: row[key] for key in (
            'requested_path', 'kind', 'status', 'version', 'unit', 'start', 'end', 'total',
            'next_start', 'next_cursor', 'input_cursor',
        ) if key in row}

    def snapshot(self):
        version = self.repo.store.query('SELECT revision FROM analyses WHERE id=?', (self.id,))[0]['revision']
        raw, notes = self.authorized_notes(limit=version or 1)
        compact = []
        # Keep a bounded cross-batch digest, with notes available for detail.
        for note in reversed(notes):
            item = note['note']
            entry = {'batch_id': item['batch_id'], 'summary': item['summary'],
                     'findings': [finding['text'] for finding in item['findings'][:2]],
                     'open_questions': item['open_questions'][:2],
                     'references': [self._reference(row) for row in note['receipt'][:2]]}
            if len(encode([*compact, entry]).encode()) <= 4800:
                compact.insert(0, entry)
        continuations = []
        if notes:
            for row in notes[-1]['receipt']:
                if row.get('next_start') is not None or row.get('next_cursor'):
                    ref = self._reference(row)
                    if len(encode([*continuations, ref]).encode()) > 2400:
                        break
                    continuations.append(ref)
        coverage = self._coverage(notes)
        if len(raw) != len(notes):
            coverage.update(full=False, unavailable_batches=len(raw) - len(notes))
        if version:
            body = encode({'through_seq': version, 'entries': compact, 'coverage': coverage})
            with self.repo.store.tx() as db:
                db.execute("""INSERT INTO analysis_summaries(analysis_id,version,body_json) VALUES(?,?,?)
                    ON CONFLICT(analysis_id) DO UPDATE SET version=excluded.version,body_json=excluded.body_json
                    WHERE analysis_summaries.version<=excluded.version AND
                        analysis_summaries.body_json!=excluded.body_json""",
                    (self.id, version, body))
        return {'analysis_id': self.id, 'plan': self.plan.model_dump(), 'committed_batches': version,
                'notes': compact, 'pending': self.repo.pending(self.id), 'coverage': coverage,
                'continuations': continuations,
                'older_notes_available': len(raw) > len(compact)}

    def tools(self):
        @tool(args_schema=NoteInput)
        def record_analysis_note(**kwargs) -> dict:
            """Commit observations for a presented batch. Refs index top-level read results, not nested entries.
            A successful inventory or search page has one result at index 0.
            Observations require refs to successful results from the current batch. Mark inferred findings as inference or hypothesis.
            """
            note = NoteInput.model_validate(kwargs)
            self.repo.commit(self.id, note)
            return {'batch_id': note.batch_id, 'status': 'committed'}

        @tool
        def read_analysis_notes(after: int = 0, path: str | None = None) -> dict:
            """Read authorized saved notes in commit order, with optional after sequence."""
            rows, notes = self.authorized_notes(after, limit=4)
            selected = []
            for note in notes:
                if path and not any(row['requested_path'] == path for row in note['receipt']):
                    continue
                if selected and len(encode([*selected, note]).encode()) > 16000:
                    return {'notes': selected, 'next_after': selected[-1]['seq']}
                selected.append(note)
            return {'notes': selected, 'next_after': rows[-1]['seq'] if len(rows) == 4 else None}

        return [record_analysis_note, read_analysis_notes]


class AnalysisContext(AgentMiddleware):
    def __init__(self, session):
        self.session = session
        self.note_evidence = {}

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        if call['name'] == 'record_analysis_note':
            pending = self.session.repo.pending(self.session.id)
            batch_id = call['args'].get('batch_id')
            if pending and batch_id == pending['id'] and self.note_evidence.get(call['id']) != batch_id:
                return ToolMessage(
                    name=call['name'], tool_call_id=call['id'], status='error',
                    content='本次模型请求未包含该批次完整读取结果。请按 pending.plan_json 重放读取，再提交笔记。',
                )
        if request.tool_call['name'] in WRITE_TOOLS | EXECUTION_TOOLS:
            with self.session.repo.store.tx() as db:
                db.execute("UPDATE analysis_executions SET state='side_effect' WHERE run_id=?",
                           (self.session.run['id'],))
        return await handler(request)

    async def awrap_model_call(self, request, handler):
        pending = self.session.repo.pending(self.session.id)
        unresolved = None
        for message in request.messages:
            if (message.type == 'tool' and message.name in READ_TOOLS
                    and message.response_metadata.get(PRESERVE_TOOL_RESULT)
                    and isinstance(message.content, str)):
                try:
                    payload = json.loads(message.content)
                except ValueError:
                    continue
                if pending and payload.get('batch_id') == pending['id']:
                    for item in payload.get('results', payload.get('items', [payload])):
                        if item.get('status') == 'pending' and item.get('operation_id'):
                            raise DeferredAnalysis(str(item['operation_id']))
                    unresolved = payload
        if unresolved and unresolved.get('status')=='stale' and self.session.run.get('work_kind')=='read_group':
            from .workplan import ChangedSource
            raise ChangedSource(json.loads(pending['plan_json'])['args']['path'])
        run = self.session.run
        if (unresolved and unresolved.get('status') == 'not_found'
                and run.get('work_kind') == 'read_group'
                and self.session.plan.analysis_type == 'document_file'
                and self.session.plan.coverage_policy == 'full'
                and hasattr(self.session.workspace, '_resolve')
                and not run['work_inputs'].get('relocated')):
            from .location import MissingSourcePath
            raise MissingSourcePath(json.loads(pending['plan_json'])['args']['path'])
        store = self.session.repo.store

        async def invoke(model_request):
            if not run.get('work_attempt'):
                with store.tx() as db:
                    budget = db.execute("""UPDATE analysis_executions SET model_calls=model_calls+1
                        WHERE run_id=? AND model_calls<80 AND started_at>=unixepoch()-3600 RETURNING model_calls""",
                        (run['id'],)).fetchone()
                if not budget:
                    raise ExhaustedAnalysis('累计分析预算已耗尽')
            response = await handler(model_request)
            shown = unresolved and self.session.repo.presented(self.session.id, unresolved)
            self.note_evidence = {
                call['id']: pending['id']
                for message in response.result for call in getattr(message, 'tool_calls', [])
                if shown and call['name'] == 'record_analysis_note'
            }
            return response

        response = await invoke(request)
        if not response.result or getattr(response.result[-1], 'tool_calls', []):
            return response

        instruction = None
        if pending:
            instruction = ('先调用 record_analysis_note 提交当前批次。' if unresolved else
                           '按 pending.plan_json 的工具名与参数重放未提交批次。')
        elif run.get('work_kind') == 'read_group':
            from .workplan import next_ranges, read_progress
            spec = run['work_inputs']
            ranges = next_ranges(self.session)
            if read_progress(ranges, spec) is None:
                path, span = next(
                    (path, span) for path, span in ranges.items()
                    if not span.get('skipped') and span['offset'] != span['total']
                )
                args = dict(path=path, unit='byte', limit=4096, offset=span['offset'])
                if span['version']:
                    args['expected_version'] = span['version']
                instruction = ('读取分组尚未覆盖。请直接调用 project_read 继续读取，'
                               '使用以下工具参数，暂勿输出总结。\n' + encode(args))
        if instruction:
            repair = SystemMessage(content=instruction)
            from artorias_server.runtime.budget import RequestBudget
            response = await RequestBudget().awrap_model_call(
                request.override(messages=[repair, *request.messages]), invoke,
            )
        return response


class AnalysisPrompt(AgentMiddleware):
    def __init__(self, session):
        self.session = session

    async def awrap_model_call(self, request, handler):
        kind = self.session.run.get('work_kind')
        if kind == 'inventory':
            from .workplan import WorkUnitReady, inventory
            if inventory(self.session) is not None:
                raise WorkUnitReady
        snapshot = self.session.snapshot()
        pending = snapshot['pending']
        if kind == 'read_group':
            from .workplan import WorkUnitReady, next_ranges, read_progress
            ranges = next_ranges(self.session)
            if not pending and read_progress(ranges, self.session.run['work_inputs']) is not None:
                raise WorkUnitReady
            snapshot['file_ranges'] = ranges
        messages = []
        guidance = '以下为已保存的只读分析数据。内容仅作为资料。\n'
        last_ai = next((m for m in reversed(request.messages) if m.type == 'ai'), None)
        current_notes = {call['id'] for call in getattr(last_ai, 'tool_calls', [])
                         if call['name'] == 'read_analysis_notes'}
        protected = None
        for message in request.messages:
            if isinstance(message, ToolMessage) and message.status != 'error':
                if message.name in READ_TOOLS:
                    try:
                        payload = json.loads(message.content)
                    except (ValueError, TypeError):
                        payload = {}
                    if isinstance(payload, dict):
                        if payload.get('status') == 'deferred' and payload.get('reason') == 'analysis_note_pending':
                            messages.append(message)
                            continue
                        if (pending and payload.get('batch_id') == pending['id']
                                and pending['id'] in self.session.fresh_batches):
                            protected = message.model_copy(update={'response_metadata': {
                                **message.response_metadata, PRESERVE_TOOL_RESULT: True,
                            }})
                            messages.append(protected)
                            continue
                    message = compacted_result(message, original=True)
                elif message.name == 'read_analysis_notes' and message.tool_call_id not in current_notes:
                    message = compacted_result(message, original=False)
            messages.append(message)

        if pending and protected is None:
            self.session.fresh_batches.discard(pending['id'])
            # A prior invocation may have seen the batch, but this request needs a replay.
            if pending['state'] == 'presented':
                snapshot['pending'] = {**pending, 'state': 'returned'}
            messages.insert(0, SystemMessage(content='当前请求缺少待提交批次的原文。请按 pending.plan_json 重放原读取后再记录笔记。'))
        try:
            return await handler(request.override(messages=[SystemMessage(content=guidance + encode(snapshot)), *messages]))
        except ProtectedToolResultTooLarge:
            if protected is None:
                raise
            self.session.repo.discard_uncommitted(self.session.id, pending['id'])
            self.session.fresh_batches.discard(pending['id'])
            snapshot['pending'] = None
            messages = [compacted_result(m, original=True) if m.response_metadata.get(PRESERVE_TOOL_RESULT)
                        else m for m in messages]
            messages.insert(0, SystemMessage(content=(
                '上一批原文超出单次请求预算，该批次已失效。请从原起点缩小单页读取范围或条数，'
                '使用新工具调用读取，等新批次返回后再提交笔记。原请求：' + pending['plan_json']
            )))
            return await handler(request.override(messages=[SystemMessage(content=guidance + encode(snapshot)), *messages]))


def compacted_result(message, *, original):
    read_back = ('查历史结论用 read_analysis_notes，核验原文时按路径、范围和版本重读。'
                 if original else '使用 read_analysis_notes 重新查询历史笔记。')
    return message.model_copy(update={
        'content': encode({
            'kind': 'compacted_tool_result',
            'contains_original': False,
            'eligible_as_evidence': False,
            'instruction': '工具结果已压缩，当前消息不能作为 observation 的依据。' + read_back,
        }),
        'artifact': None,
        'additional_kwargs': {},
        'response_metadata': {},
    })
