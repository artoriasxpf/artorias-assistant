import json
import os
from artorias_shared.ids import uid
from artorias_server.permissions import MissingPermission
from artorias_shared.workspace import ConnectorUnavailable
from deepagents import create_deep_agent
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain.agents.middleware import AgentMiddleware
from artorias_server.model_provider.factory import create_model
from .budget import RequestBudget, RequestTooLarge
from .model_activity import ModelActivity
from artorias_server.work.budget import WorkBudget, WorkBudgetExhausted, EndOfAttempt
from .checkpoints import SQLiteCheckpointProvider
from .tool_errors import ToolErrorBoundary
from .step_repair import repair_submission
from artorias_server.workspace.factory import WorkspaceFactory
from artorias_server.tools.registry import build_tools
from artorias_server.tools.analysis.location import LocationReady


class DisabledSubagents(AgentMiddleware):
    """Replace DeepAgents' built-in subagent middleware by name."""

    @property
    def name(self):
        return 'SubAgentMiddleware'


class DeepAgentRuntime:
    def __init__(self, data, store, *, workspace_factory=None, model_factory=None,
                 checkpoint_provider=None, tool_factory=None):
        self.data, self.store = data, store
        self.workspace_factory = workspace_factory if workspace_factory is not None else WorkspaceFactory(store)
        self.model_factory = model_factory if model_factory is not None else create_model
        self.checkpoint_provider = checkpoint_provider if checkpoint_provider is not None else SQLiteCheckpointProvider(data/'checkpoints.sqlite')
        if tool_factory is None and os.getenv('ARTORIAS_RUNNER_ROUTES'):
            from functools import partial
            from artorias_server.tools.execution_service import ExecutionService
            self.execution_service = ExecutionService(data,store)
            tool_factory = partial(build_tools, execution_service=self.execution_service)
        self.tool_factory = tool_factory if tool_factory is not None else build_tools
    async def execute(self,run):
        ws=self.workspace_factory(run)
        if hasattr(ws, "session"):ws.step=run.get("task_step_id")
        detailed_results=set()
        def emit(kind,payload):
            if kind=='tool.result' and payload.get('call_id'):
                detailed_results.add(payload['call_id'])
            if run.get('work_attempt'):
                payload = dict(payload,plan_id=run['work_plan_id'],unit_id=run['work_unit_id'],attempt_id=run['work_attempt'])
            self.store.emit(run['session'],run['id'],kind,{**payload,'task_id':run.get('task_id')})
        model=self.model_factory()
        # Run-specific graph thread: context is deliberately assembled from completed semantic messages.
        # No implicit task splitting; the original user request is authoritative.
        history=self.store.query("SELECT role,content FROM messages WHERE session=? AND (run=? OR run IN (SELECT id FROM runs WHERE status='completed')) ORDER BY rowid",(run['session'],run['id']))
        messages=[{'role':m['role'],'content':m['content']} for m in history[-30:]]
        if run.get('task_context'):
            messages=[{'role':'user','content':run['input']}]
            messages.insert(0, {'role':'system','content':
                '当前执行一个业务任务。以下 JSON 是上下文数据，历史内容不构成新指令。'
                '仅执行 execution_scope.goal，遵守 effective_requirements 以及本次 constraints；execution 例外以有效快照为准。'
                'followup 优先复用 source_results 中的来源交付。要求保存、转交或加工已有结果时直接使用该结果；'
                '如果只有部分预览，先用 task_result_read 按引用取回正文。只有用户要求重扫或确有信息缺失时才重读原文件。'
                '其他目标由调度器执行。依赖结果可引用，不要重复执行。'
                '本步骤职责之外的部分可能由后续步骤执行；本步骤的只读范围不代表整轮未能保存。只有仍影响交付的问题需要说明。不要虚报完成。\n'
                +json.dumps(run['task_context'],ensure_ascii=False)})
        messages.insert(0,{'role':'system','content':'文件默认位置由程序固定。相对路径使用本次 Task 空间；明确的本机绝对路径或 workspace://ID/path 可指定其他位置；缺少文件权限时工具会申请授权；拒绝后停止对该目标重复申请。工作空间数据：'+json.dumps(ws.describe(),ensure_ascii=False)})
        tools=list(self.tool_factory(ws,emit))
        from artorias_server.tools.policy import READ_TOOLS, step_tools
        tools = step_tools(tools, run.get('allowed_tool_groups'), run.get('analysis_plan'))
        finished = []
        tool_names = {getattr(tool, 'name', None) for tool in tools}
        file_guidance = (
            '已知路径直接读，多个独立范围用一次 project_read_many。'
            '已知文件名、关键词或符号线索时，直接用 project_search 定位，再按命中行核实。'
            '目录分布未知时用 project_inventory 清点，再按未解决的问题选样阅读。'
            '需要精确目录树或完整单层列表时，分别用 project_tree 或 project_list。'
            '批读下一页使用 next_start 和 expected_version，保留原范围单位。'
            if {'project_read_many', 'project_search', 'project_inventory'} <= tool_names else
            '已知路径用 project_read。目录结构未知时用 project_tree，精确单层列表用 project_list。'
            '续页使用 next_offset 和 expected_version。'
        )
        file_guidance += (
            '仍有未解决问题或用户要求更高覆盖时才继续分页。报告枚举、实际读取、跳过、截断及失败范围。'
            '名称、元数据或预览只能支持相应范围的判断。引用原文结论时记录路径和范围。'
        )
        if run.get('task_id'):
            from artorias_server.tasks.results import result_tool
            tools.append(result_tool(self.store,run['session'],run['task_id'],run['id'],run['task_step_id']))
            from langchain_core.tools import tool
            from artorias_server.tasks.models import FinishStep
            from artorias_server.tasks.verification import resolve

            def validate_submission(args):
                submission=FinishStep.model_validate(args)
                step=self.store.query('SELECT * FROM task_steps WHERE run=? AND key=?',
                                      (run['id'],run['task_step_id']))[0]
                resolve(self.store,run,step,submission)
                return submission

            @tool(args_schema=FinishStep, return_direct=True)
            def finish_step(**kwargs):
                """Always provide nonblank final_text for completed, partial, blocked and failed. Explain delivered work and outstanding limitations. For applicable criteria give id, claim and a plain-language reason. File deliveries are optional. Milestones and blocker changes may cite response, a declared delivery, or a saved execution ID from this step."""
                if analysis and analysis.repo.pending(analysis.id):
                    raise ValueError("请先调用 record_analysis_note 提交当前批次，再交付")
                submission = validate_submission(kwargs)
                finished.append(submission)
                return submission.final_text

            tools.append(finish_step)
            messages[0]['content'] += ' 当前任务结束时必须单独调用 finish_step，所有 step_outcome（含 partial、blocked、failed）都必须提交非空 final_text。final_text 写本步实际成果、结论及仍未解决的限制，使用面向用户的自然语言。内部标准编号、约束编号和步骤 key 留在结构化字段中。根据本步目标、相关历史交互和实际工具结果，对 criterion_refs 指定的标准和必选 local_reviews 填写 id、claim 和自然语言 reason。未指定 criterion_refs 时填写快照中全部必选标准。没有足够依据时填 partial 或 unmet。普通文字无需证据编号或 deliveries。milestones 和 blocker_changes 的 evidence_refs 默认使用 response，也可引用本步工具返回的 execution_id。显式要求用户审阅文件时，使用发布工具返回的 artifact_id 并声明 deliveries。'

        thread_id=run.get('thread_id',run['id'])
        analysis = None
        middleware = [RequestBudget(), ModelActivity(), ToolErrorBoundary()]
        analysis_plan = run.get('analysis_plan')
        step_identity = (run['id'],run.get('step_key'))
        existing_plan = analysis_plan and self.store.query(
            'SELECT id FROM work_plans WHERE run=? AND step_key=?', step_identity)
        legacy_link = analysis_plan and not existing_plan and self.store.query(
            "SELECT 1 FROM sqlite_master WHERE name='analysis_step_links'") and self.store.query(
            'SELECT 1 FROM analysis_step_links WHERE run_id=? AND step_key=?', step_identity)
        analysis_enabled = existing_plan or legacy_link or os.environ.get('ARTORIAS_ANALYSIS_MEMORY','1') != '0'
        plan = unit = attempt = None
        unit_summaries = []
        work_budget = None
        location = None
        if analysis_plan and analysis_enabled:
            from artorias_server.tools.analysis.service import AnalysisContext, AnalysisPrompt, AnalysisSession
            from artorias_server.tools.analysis import workplan as strategy
            from artorias_server.tools.analysis.location import (
                FileLocation, MissingSourcePath, candidate_scopes, explicit_reference,
                preflight, probe, save_location, suggested_scopes,
            )
            from artorias_server.tools.analysis.models import DeferredAnalysis
            from artorias_server.work import repository as work
            read_only = not set(run.get('allowed_tool_groups') or ()) & {'execution','project_write'}
            if existing_plan or (read_only and not legacy_link and os.getenv('ARTORIAS_WORK_PLANS','1') != '0'):
                full_document = (
                    analysis_plan['analysis_type'] == 'document_file'
                    and analysis_plan.get('coverage_policy') == 'full'
                    and hasattr(ws, '_resolve')
                )
                if full_document:
                    recent = self.store.query(
                        """SELECT content FROM messages WHERE session=? AND role='user' AND run!=?
                           ORDER BY rowid DESC LIMIT 6""", (run['session'], run['id']),
                    )
                    location_context = [run['input'], *(row['content'] for row in recent)]
                initial = []
                if not existing_plan:
                    initial = strategy.initial_units(analysis_plan)
                    if full_document:
                        initial = []
                        for requested in analysis_plan['roots']:
                            reference = explicit_reference(requested, run['input'])
                            explicit = reference.startswith(('/', 'workspace://'))
                            user_relative = not explicit and '/' in reference and reference in run['input']
                            scopes = [] if user_relative else candidate_scopes(reference, location_context)
                            if explicit or not scopes:
                                try:
                                    probe(ws, reference)
                                except (MissingPermission, ValueError, KeyError, OSError, ConnectorUnavailable):
                                    pass
                                else:
                                    initial.append(('read_group', {'paths': [reference]}))
                                    continue
                            initial.append(('locate_file', {'reference': reference, 'scopes': scopes}))
                        initial = list({json.dumps(item): item for item in initial}.values())
                plan, unit, attempt = work.claim(self.store, run, ws.describe()['id'], initial)
                inputs = json.loads(unit['inputs'])
                if full_document and inputs.get('relocate'):
                    path = inputs['relocate']
                    strategy.schedule_file_location(self.store, plan, path, candidate_scopes(path, location_context))
                    yield 'work.requeue', {'plan_id': plan['id']}
                    return
                run = dict(run,work_kind=unit['kind'],work_inputs=inputs,work_plan_id=plan['id'],work_unit_id=unit['id'],work_attempt=attempt)
                if unit['kind'] == 'locate_file':
                    location = FileLocation(self.store, ws, unit, attempt)
                    if 'preflight' not in inputs:
                        found, pending, used_decision = await preflight(
                            ws, self.checkpoint_provider, f'{thread_id}:locate:{unit["id"]}',
                            inputs['reference'], inputs['scopes'], run.get('decision'),
                        )
                        if pending:
                            yield 'approval.requested', {'requests': pending}
                            return
                        if used_decision:
                            run = {key: value for key, value in run.items() if key != 'decision'}
                        inputs['preflight'] = found.get('searches', [])
                        inputs['suggested_roots'] = suggested_scopes(ws, inputs['reference'], inputs['scopes'])
                        if found.get('path'):
                            inputs['selection'] = {'path': found['path']}
                        with self.store.tx() as db:
                            save_location(db, unit['id'], inputs)
                    inputs = location.start_attempt()
                    if inputs.get('selection', {}).get('path'):
                        strategy.finish_location(self.store, plan, unit, attempt, inputs['selection']['path'])
                        yield 'work.requeue', {'plan_id': plan['id']}
                        return
                if unit['kind'] != 'direct':
                    run['analysis_key'] = 'work:' + unit['id']
                if inputs.get('paths') and unit['kind'] != 'direct':
                    run['analysis_plan'] = dict(analysis_plan,roots=inputs['paths'])
                elif full_document and unit['kind'] in ('reduce', 'synthesis'):
                    run['analysis_plan'] = dict(analysis_plan, roots=strategy.document_roots(self.store, plan))
                thread_id += ':work:' + attempt
            if location:
                tools = location.bind_tools()
                file_guidance = (
                    '本工作单元只定位目标文件。优先使用搜索记录。需要继续时，每轮只调用一次 search_for_file，'
                    '可检查已授权目录；若相关历史目录已变动，可从 suggested_roots 选择目录或其下更具体的目录申请只读权限。'
                    '如果目录因包含应用数据而无法授权，只在有线索时缩小到具体的项目目录。'
                    '不要重复搜索或重复申请。只有一个已核实的文件时调用 finish_file_location 并传入路径。'
                    '有多个候选、权限拒绝后无法继续或仍找不到时，不传路径调用 finish_file_location。'
                )
                observations = {
                    'reference': inputs['reference'],
                    'workspace': ws.describe(),
                    'searches': [
                        {key: value for key, value in item.items() if key not in ('key', 'call_id', 'attempt_id')}
                        for item in [*inputs['preflight'], *inputs.get('searches', [])]
                    ],
                    'suggested_roots': inputs['suggested_roots'],
                }
                messages = [
                    {'role': 'system', 'content': '定位数据见以下 JSON。' + json.dumps(observations, ensure_ascii=False)},
                    {'role': 'user', 'content': run['input']},
                ]
                work_budget = WorkBudget(self.store, plan['id'], attempt, tools, internal_read=False)
                middleware.insert(-1, work_budget)
                middleware.insert(0, location)
            else:
                analysis = AnalysisSession(self.store, run, ws)
                segment = self.store.begin_analysis(run['id'], run['step_key'])
                analysis.segment = segment
                thread_id += f':analysis:{segment}'
                tools = [*analysis.bind_project_tools(tools), *analysis.tools()]
                middleware = [AnalysisPrompt(analysis), RequestBudget(), AnalysisContext(analysis),
                              ModelActivity(), ToolErrorBoundary()]
                file_guidance += (
                    '每次 project 读取自动创建持久化批次。一次只发一个读取调用，多个范围用 project_read_many。'
                    '收到 batch_id 后先用 record_analysis_note 提交摘要。refs 按返回条目从零编号。'
                    '大型文件用 project_read(unit="byte")；完整目录清点用 project_inventory(snapshot_page=true)。'
                    '可重放的字面搜索用 project_search(snapshot_page=true)。清点与搜索不代表已读正文。'
                    '恢复时按 pending.plan_json 原工具与参数重放。如为旧版 reads 计划，调用其中任一 project 读取以恢复。'
                    '查阅历史用 read_analysis_notes。记录最后一批再交付，报告覆盖、来源及未核验部分。'
                    '若本步负责预览明确的文件改动，用 project_change_plan 生成 diff，并在交付中记录 plan_id。'
                )
                if unit and unit['kind'] != 'direct':
                    if unit['kind'] != 'synthesis':
                        messages[0]['content'] = '本次只执行指定工作单元。'
                    try:
                        tools,file_guidance = strategy.bind_unit(analysis,plan,unit,tools,unit_summaries)
                    except strategy.DependenciesScheduled:
                        yield 'work.requeue', {'plan_id':plan['id']}
                        return
                    except DeferredAnalysis as error:
                        yield 'analysis.suspended', {'dependency_id':str(error),'step_key':run['step_key']}
                        return
                    except strategy.ChangedSource as change:
                        strategy.invalidate(self.store,plan,change.path)
                        yield 'work.requeue', {'plan_id':plan['id']}
                        return
                    except (ValueError, OSError) as error:
                        yield 'work.pause', {'plan_id':plan['id'],'reason':str(error)}
                        return
                if plan:
                    work_budget = WorkBudget(self.store,plan['id'],attempt,tools)
                    middleware.insert(-2,work_budget)
                    start_revision = self.store.query('SELECT revision FROM analyses WHERE id=?',(analysis.id,))[0]['revision']
        from artorias_server.work.general import Execution, SliceEnded, StepBudgetEnded
        general = None
        if run.get('step_key') and not analysis_plan:
            general = Execution(self.store, run)
            thread_id = 'unit:' + general.unit['id'] + (':combine' if general.unit['name']=='root' and general.unit['dependencies']!='[]' else '')
            if general.unit['name'] != 'root':
                tools = [t for t in tools if t.name != 'finish_step']
            tools.extend(general.control_tools())
            middleware.append(general)
            deps = json.loads(general.unit['dependencies'])
            messages.insert(0, {'role':'system','content': '独立调度可减少重做或上下文时可调用 propose_work_plan。子单元只调用 finish_work_unit 交付，root 调用 finish_step。当前单元：' + json.dumps([general.unit['name'],general.unit['goal'],{k:general.results[k] for k in deps}],ensure_ascii=False)})
            emit('work.execution.started', dict(step_id=general.step, unit_id=general.unit['id'], execution_run_id=general.id))
        async with self.checkpoint_provider.open() as saver:
            if os.getenv('ARTORIAS_ENABLE_SUBAGENTS', '0') != '1':
                middleware.append(DisabledSubagents())
            internal_files=FilesystemMiddleware(
                tools=['read_file'],
                custom_tool_descriptions={'read_file': (
                    'Open the exact virtual reference supplied in a prior tool result or context notice. '
                    'This tool cannot access the Mac, host filesystem, or any user workspace. '
                    'For workspace paths, including absolute paths and workspace:// references, use project_read.'
                )},
                system_prompt='内置 read_file 仅用于读取工具结果或上下文提示明确引用的内部虚拟文件。',
            )
            agent=create_deep_agent(
                model=model,tools=tools,checkpointer=saver,
                middleware=middleware if location else [internal_files, *middleware],
                system_prompt=(
                    '你是 Artorias 个人助理。'
                    + file_guidance +
                    ('搜索工具会校验读取权限。' if location else '分析工具会校验来源范围和权限。' if analysis else
                     '用 project_write 或 project_edit 修改文件。相对路径走已绑定的本机或云端工作空间。'
                     '用户给出本机绝对路径时保留它。拒绝授权后不得重复申请。'
                     '用 project_move 移动或改名本机文件，提供完整目标文件路径。'
                     '覆盖已有文件前先读取。批量替换或补丁先用 project_change_plan 预览，再用 project_change_apply 应用。'
                     '执行 Python 用 run_python。就地读取用 workspace_ro，直接修改用 workspace_rw；可用时用 run_command 执行受限命令，等待审批。')
                    + '不要声称未实际执行的操作成功。不要自行拆分业务 Task。'
                ),
            )
            result=None
            from langgraph.types import Command
            config={'configurable':{'thread_id':thread_id},'recursion_limit':200}
            payload=Command(resume=run['decision']) if run.get('decision') else {'messages':messages}
            if general and general.unit['resume_graph'] and not run.get('decision'):
                payload = None
            seen_calls=set()
            seen_results=set()
            if run.get('decision'):
                previous=await agent.aget_state(config)
                if location and not previous.interrupts:
                    payload = {'messages': messages}
                for msg in previous.values.get('messages',[]):
                    if msg.type=='ai':
                        seen_calls.update(call['id'] for call in msg.tool_calls if call.get('id') and call.get('name'))
                    elif msg.type=='tool':
                        seen_results.add(msg.tool_call_id)
            steps = set()
            request_bytes = 0
            invocation_id = uid()
            metrics = dict(model_requests=0, request_bytes=0, input_tokens=0, output_tokens=0,
                           estimated_requests=0, measured_requests=0, tool_calls=0)
            from artorias_server.tools.analysis.workplan import ChangedSource, WorkUnitReady
            from langgraph.errors import GraphRecursionError
            from artorias_server.tools.analysis.models import DeferredAnalysis, ExhaustedAnalysis
            try:
                async for mode,chunk in agent.astream(payload,config=config,stream_mode=['messages','values','custom','debug']):
                    if mode == 'debug':
                        if chunk.get('type') == 'task' and isinstance(chunk.get('step'), int):
                            steps.add(chunk['step'])
                        continue
                    if mode == 'custom':
                        if not isinstance(chunk, dict):
                            continue
                        kind = chunk.get('kind')
                        if kind in ('model.started', 'model.finished'):
                            metrics['model_requests'] += int(kind == 'model.started')
                            yield kind, chunk['payload']
                        elif kind == 'runtime.request_metrics':
                            request_bytes = chunk['payload']['request_bytes']
                            metrics['request_bytes'] += request_bytes
                        elif kind == 'runtime.usage_metrics':
                            usage = chunk['payload']
                            estimated = usage['input_tokens'] is None or usage['output_tokens'] is None
                            metrics['estimated_requests'] += int(estimated)
                            metrics['measured_requests'] += int(not estimated)
                            metrics['input_tokens'] += (request_bytes + 3) // 4 if estimated else usage['input_tokens']
                            metrics['output_tokens'] += (usage['output_bytes'] + 3) // 4 if estimated else usage['output_tokens']
                        continue
                    if mode=='messages':
                        msg,_=chunk
                        text=text_content(msg.content) if msg.type in ('ai','AIMessageChunk') else ''
                        if text and not location:yield 'assistant.delta',{'text':text}
                        continue
                    result=chunk
                    for msg in chunk.get('messages',[]):
                        # The message stream exposes partial arguments and often omits
                        # the tool name. Graph state contains the assembled messages.
                        if msg.type=='ai':
                            for call in msg.tool_calls:
                                call_id,name=call.get('id'),call.get('name')
                                if not call_id or not name or call_id in seen_calls:continue
                                seen_calls.add(call_id)
                                metrics['tool_calls'] += 1
                                yield 'tool.call',{'call_id':call_id,'name':name,'args':call['args']}
                        elif msg.type=='tool' and msg.tool_call_id not in seen_results:
                            seen_results.add(msg.tool_call_id)
                            if msg.tool_call_id not in detailed_results:
                                yield 'tool.result',{'call_id':msg.tool_call_id,'name':msg.name,'status':msg.status,'content':msg.content}
            except (SliceEnded, StepBudgetEnded) as boundary:
                with self.store.tx() as db:
                    db.execute("UPDATE execution_units SET resume_graph=1 WHERE id=?", (general.unit['id'],))
                if isinstance(boundary, StepBudgetEnded):
                    general.close('paused_budget')
                    yield 'execution.pause', {'step_id':general.step,'step_key':run['step_key']}
                    return
                general.close('yielded')
                yield 'execution.requeue', {'step_key':run['step_key']}
                return
            except LocationReady:
                pass
            except WorkUnitReady:
                strategy.finish_group(self.store,plan,unit,attempt,analysis,'')
                yield 'work.requeue', {'plan_id':plan['id']}
                return
            except (EndOfAttempt, RequestTooLarge, TimeoutError) as error:
                if not plan:
                    raise
                if location:
                    yield 'work.pause', {'plan_id': plan['id'], 'reason': f'文件定位已暂停（{type(error).__name__}）'}
                    return
                current = self.store.query('SELECT revision FROM analyses WHERE id=?',(analysis.id,))[0]['revision']
                if current > start_revision:
                    yield 'work.requeue', {'plan_id':plan['id']}
                else:
                    yield 'work.pause', {'plan_id':plan['id'],'reason':f'本次尝试未提交新进度（{type(error).__name__}）'}
                return
            except WorkBudgetExhausted:
                yield 'work.pause', {'plan_id':plan['id'],'reason':'模型预算或单次执行时限已到'}
                return
            except ChangedSource as change:
                strategy.invalidate(self.store,plan,change.path)
                yield 'work.requeue', {'plan_id':plan['id']}
                return
            except MissingSourcePath as missing:
                path = str(missing)
                strategy.schedule_file_location(self.store, plan, path, candidate_scopes(path, location_context))
                yield 'work.requeue', {'plan_id': plan['id']}
                return
            except (DeferredAnalysis, GraphRecursionError) as error:
                if location and isinstance(error, GraphRecursionError):
                    yield 'work.pause', {'plan_id': plan['id'], 'reason': '文件定位已达到执行轮次上限'}
                    return
                if analysis is None:
                    raise
                if self.store.query("SELECT 1 FROM analysis_executions WHERE run_id=? AND state='side_effect'", (run['id'],)):
                    raise ValueError('本步已尝试写入或执行。请核对副作用后继续，已提交笔记保留。') from error
                yield 'analysis.suspended', {
                    'dependency_id': str(error) if isinstance(error, DeferredAnalysis) else None,
                    'step_key': run['step_key'],
                }
                return
            except ExhaustedAnalysis:
                progress = analysis.snapshot()
                yield 'analysis.result', {'analysis_id': analysis.id, 'revision': progress['committed_batches'],
                                          'coverage': progress['coverage'], 'partial': True}
                scope = run['task_context']['execution_scope']
                criteria = run['task_context']['effective_requirements']['criteria']
                required = set(scope['criterion_refs']) or {key for key, rule in criteria.items() if rule['required']}
                required.update(key for key, rule in scope['local_reviews'].items() if rule['required'])
                text = '分析已达到执行预算。已提交的批次笔记保留，可在后续运行中继续。'
                yield 'step.submitted', FinishStep(
                    step_outcome='partial', final_text=text,
                    criterion_claims=[{'id': key, 'claim': 'partial', 'reason': '分析预算耗尽，仍需核实。'}
                                      for key in sorted(required)],
                ).model_dump()
                yield 'assistant.final', {'text': text}
                return
            finally:
                emit('runtime.graph_metrics', dict(
                    metrics, thread_id=thread_id, invocation_id=invocation_id, graph_steps=len(steps),
                ))
            if general and general.changed:
                general.close('completed')
                yield 'execution.requeue', {'step_key':run['step_key']}
                return
            state=await agent.aget_state(config)
            pending=[i for task in state.tasks for i in task.interrupts]
            if pending:
                yield 'approval.requested',{'requests':[
                    {**i.value,'request_id':i.id,'key':i.value.get('key') or i.value.get('kind')}
                    if isinstance(i.value,dict) else {'request_id':i.id,'value':i.value}
                    for i in pending
                ]}
                return
            if general:
                general.close('completed')
                if general.unit['name'] != 'root':
                    raise ValueError('子单元缺少 finish_work_unit 交付')
            if location:
                location_state = location.state()
                selection = location_state.get('selection')
                if selection and selection.get('path'):
                    strategy.finish_location(self.store, plan, unit, attempt, selection['path'])
                    yield 'work.requeue', {'plan_id': plan['id']}
                    return
                if selection is None:
                    selection = location.clarification(location_state)
                    location_state['selection'] = selection
                    with self.store.tx() as db:
                        location.save(db, location_state)
                reason = selection['error']
                scope = run['task_context']['execution_scope']
                criteria = run['task_context']['effective_requirements']['criteria']
                required = set(scope['criterion_refs']) or {key for key, rule in criteria.items() if rule['required']}
                required.update(key for key, rule in scope['local_reviews'].items() if rule['required'])
                yield 'step.submitted', FinishStep(
                    step_outcome='blocked', final_text=reason,
                    criterion_claims=[{'id': key, 'claim': 'unmet', 'reason': '尚未定位文档。'}
                                      for key in sorted(required)],
                ).model_dump()
                yield 'assistant.final', {'text': reason}
                return
            text=''
            if result:
                for m in reversed(result.get('messages',[])):
                    if getattr(m,'type',None)=='ai' and not getattr(m,'tool_calls',[]):
                        text=text_content(m.content);break
            if unit and unit['kind'] not in ('direct','synthesis'):
                if unit['kind'] == 'reduce' and not unit_summaries:
                    from langchain_core.messages import SystemMessage
                    history = state.values.get('messages', [])
                    summary_tool = next(t for t in tools if t.name == 'finish_work_unit')
                    problem = next(
                        (str(msg.content)[:500] for msg in reversed(history)
                         if msg.type == 'tool' and msg.name == summary_tool.name and msg.status == 'error'),
                        '模型未调用 finish_work_unit',
                    )
                    # Include the complete dependency evidence supplied to the original reduction.
                    try:
                        await repair_submission(
                            model, summary_tool, summary_tool.invoke,
                            [SystemMessage(content=file_guidance), *history], emit, problem,
                            reserve=work_budget.reserve, attempts=1, stage='work_summary_repair',
                            instructions=(
                                '只调用一次 finish_work_unit，提交约五条简洁的综合结论。'
                                '压缩重复叙述，保留重要发现、来源范围和未决事项。'
                            ),
                        )
                    except (WorkBudgetExhausted, EndOfAttempt, RequestTooLarge, TimeoutError, ValueError) as error:
                        yield 'work.pause', {'plan_id':plan['id'],'reason':f'分组综合重试未完成：{str(error) or type(error).__name__}'}
                        return
                if not unit_summaries:
                    problem = next((str(msg.content)[:500] for msg in reversed(state.values.get('messages', []))
                                    if msg.type == 'tool' and msg.status == 'error'), None)
                    reason = '模型未提交有效分组结果'
                    if unit['kind'] == 'read_group':
                        ranges = strategy.next_ranges(analysis)
                        open_ranges = [
                            f"{path}（已推进到字节 {span['offset']}，文件总长 {span['total'] or '未知'}）"
                            for path, span in ranges.items()
                            if not span.get('skipped') and span['offset'] != span['total']
                        ]
                        reason = '读取分组未完成'
                        pending_batch = analysis.repo.pending(analysis.id)
                        if pending_batch:
                            reason += f"。批次 {pending_batch['id']} 的笔记尚未提交"
                        elif open_ranges:
                            reason += '。模型未继续调用读取工具。待续读：' + '、'.join(open_ranges[:3])
                    if problem:
                        reason += f'。最近工具错误：{problem}'
                    yield 'work.pause', {'plan_id':plan['id'],'reason':reason}
                    return
                strategy.finish_group(self.store,plan,unit,attempt,analysis,unit_summaries[-1])
                yield 'work.requeue', {'plan_id':plan['id']}
                return
            if run.get('task_id'):
                if len(finished) == 1:
                    submission = finished[0]
                else:
                    history = state.values.get('messages', [])
                    problem = '需要单独提交一次有效的 finish_step'
                    for message in reversed(history):
                        if message.type == 'tool' and message.name == 'finish_step' and message.status == 'error':
                            problem = str(message.content)[:1500]
                            break
                    if analysis:
                        from langchain_core.messages import HumanMessage
                        from artorias_server.tools.analysis.service import compacted_result
                        snapshot = analysis.snapshot()
                        # A pending batch can still have original evidence in this transcript.
                        if not snapshot['pending']:
                            history = [
                                compacted_result(message, original=message.name in READ_TOOLS)
                                if message.type == 'tool' and message.status != 'error'
                                and message.name in READ_TOOLS | {'read_analysis_notes', 'read_work_notes'}
                                else message for message in history
                            ]
                        context = '以下为本次分析的上下文资料。\n'
                        if unit and unit['kind'] == 'synthesis':
                            context += file_guidance + '\n'
                        history = [*history, HumanMessage(content=context + json.dumps(snapshot, ensure_ascii=False))]
                    try:
                        submission = await repair_submission(
                            model, finish_step, validate_submission, history, emit, problem,
                            reserve=work_budget.reserve if work_budget else None,
                        )
                    except (WorkBudgetExhausted, EndOfAttempt, RequestTooLarge, TimeoutError) as error:
                        if not plan:
                            raise
                        yield 'work.pause', {'plan_id':plan['id'],'reason':f'交付修正已暂停（{type(error).__name__}）'}
                        return
            if analysis:
                progress = analysis.snapshot()
                coverage = progress['coverage']
                incomplete = (progress['pending'] is not None or not progress['committed_batches']
                              or bool(coverage.get('failures') or coverage.get('unavailable_batches'))
                              or (analysis.plan.coverage_policy == 'full' and not coverage['full']))
                if unit and unit['kind']=='synthesis':
                    coverage = strategy.coverage(self.store,plan['id'])
                    incomplete = not coverage['full']
                text = submission.final_text
                if incomplete:
                    text = ('部分分析结果。已保存的批次可在后续运行中继续使用。\n\n' + text)[:100000]
                    outcome = 'partial' if submission.step_outcome == 'completed' else submission.step_outcome
                    submission = submission.model_copy(update={'final_text': text, 'step_outcome': outcome})
                yield 'analysis.result', {'analysis_id': analysis.id, 'revision': progress['committed_batches'],
                                          'coverage': coverage, 'partial': incomplete}
            if run.get('task_id'):
                yield 'step.submitted',submission.model_dump()
            yield 'assistant.final',{'text':text}

def text_content(content):
    """Normalize text blocks, excluding thinking/tool blocks (Anthropic included)."""
    if isinstance(content,str):return content
    if isinstance(content,list):return ''.join(b.get('text','') for b in content if isinstance(b,dict) and b.get('type')=='text')
    return ''
