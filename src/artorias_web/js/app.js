import { setupMemory } from './session-memory.js';
import { setupInlineSelects } from './inline-select.js';
import { loadSessionModels, restorePage } from './model-settings.js';
import { api, bootstrap, headers, isCloud } from './api.js';
import { setupAccount } from './cloud.js';
import { watch } from './events.js';
import { showReplyMarkdown } from './reply-markdown.js';
import { setupWorkspace, showWorkspace } from './workspace.js';

const $ = id => document.getElementById(id);
const report = error => { $('status').textContent = error.message; };
const handle = action => async (...args) => {
  try { await action(...args); } catch (error) { report(error); }
};

let sessions = [];
let sessionId, controller;
let olderBefore = null;
let fetchingOlder = false;
let nextTurnNumber = 1;
let lastTimelineTop = 0;
let liveCursor = 0;
const sessionEventSeqs = new Set();
let sending = false;
let composing = false;
const drafts = new Map();
const runs = new Map();
const turns = new Map();
const streams = new Map();
const approvals = new Map();
const approvalRows = new Map();
const approvalBatches = new Map();
const reviews = new Map();
const toolCards = new Map();
const workProgress = new Map();
const TERMINAL = new Set(['run.completed', 'run.failed', 'run.cancelled', 'run.interrupted']);
const EVENT_CARD_KINDS = /^(work|review|tool|approval|execution|file|task|workspace|device|timer|condition|cur)\./;
const EVENT_CARD_TERMINAL = new Set(['run.failed', 'run.cancelled', 'run.interrupted']);
const TURN_STATES = {
  'message.accepted': '已排队',
  'execution.pause': '等待继续', 'execution.resumed': '已排队',
  'run.started': '处理中',
  'cur.recovering': 'CUR 正在恢复', 'cur.paused': 'CUR 已暂停', 'cur.resumed': 'CUR 已继续',
  'cur.accepted': 'CUR 已受理', 'cur.waiting': 'CUR 排队中', 'cur.started': 'CUR 开始执行',
  'cur.model.started': 'CUR 正在决策', 'cur.model.finished': 'CUR 决策完成', 'cur.model.failed': 'CUR 决策失败',
  'cur.action.started': 'CUR 开始操作', 'cur.action.finished': 'CUR 操作回执',
  'cur.result': 'CUR 委派结果', 'cur.reconcile': 'CUR 结果待核对',
  'tool.call': '执行工具',
  'execution.started': '执行工具',
  'assistant.final': '正在收尾',
  'approval.requested': '等待审批',
  'approval.decided': '等待继续',
  'run.completed': '已完成',
  'run.failed': '失败',
  'run.cancelled': '已取消',
  'run.interrupted': '已中断',
};
const EVENT_LABELS = {
  'tool.call': '工具调用', 'tool.result': '工具结果',
  'approval.requested': '审批请求', 'approval.decided': '审批决定', 'approval.closed': '审批关闭',
  'run.started': '运行开始', 'run.completed': '运行完成', 'run.failed': '运行失败',
  'run.cancelled': '运行取消', 'run.interrupted': '运行中断',
  'task.plan': '任务计划', 'task.started': '任务开始', 'task.resumed': '任务恢复',
  'task.delivered': '任务交付', 'task.failed': '任务失败', 'task.interrupted': '任务中断',
  'task.submission_repair.failed': '补交失败',
  'work.plan.created': '工作计划', 'work.plan.updated': '工作计划已更新', 'work.unit.started': '步骤开始',
  'work.unit.completed': '步骤完成', 'work.unit.suspended': '步骤暂停', 'work.source.changed': '来源已变更', 'work.plan.waiting': '工作计划已暂停',
  'work.plan.resumed': '继续工作计划', 'work.idle': '等待继续',
  'work.execution.started': '工作单元开始', 'work.unit.failed': '工作单元失败',
  'timer.waiting': '等待重试', 'timer.resumed': '继续检查',
  'condition.waiting': '后台执行等待', 'condition.resumed': '检查后台回执',
  'execution.reconciled_by_user': '已人工核对',
  'execution.pause': '执行已暂停', 'execution.resumed': '继续执行',
  'work.plan.snapshot': '工作计划进度', 'work.plan.stopped': '工作计划已停止',
  'task.revised': '任务修订',
  'workspace.selected': '切换工作空间',
  'execution.started': '执行开始', 'execution.finished': '执行完成',
  'file.changed': '文件变更', 'file.deleted': '文件删除', 'file.reverted': '文件撤销',
};

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function format(value) {
  if (value === undefined || value === null || value === '') return '—';
  if (Array.isArray(value)) return value.length ? value.join(', ') : '—';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

function turnFor(run, snapshot) {
  if (turns.has(run)) return turns.get(run);
  const section = element('section', undefined, 'turn');
  const number = snapshot?.number ?? nextTurnNumber++;
  nextTurnNumber = Math.max(nextTurnNumber, number + 1);
  const heading = element('h2', `回合 ${number}`, 'turn-title');
  heading.id = `turn-${run}`;
  section.setAttribute('aria-labelledby', heading.id);
  section.dataset.turnNumber = number;
  if (snapshot?.first_seq) section.dataset.firstSeq = snapshot.first_seq;
  const state = element('span', '', 'turn-state');
  const header = element('header', undefined, 'turn-header');
  header.append(heading, state);
  const request = element('div', undefined, 'turn-request');
  const activity = element('div', undefined, 'turn-activity');
  activity.hidden = true;
  const steps = element('div', undefined, 'turn-steps');
  activity.append(element('h3', '处理过程', 'turn-stage'), steps);
  const reply = element('div', undefined, 'turn-reply');
  const loading = element('div', undefined, 'turn-loading');
  loading.hidden = true;
  const dots = element('span', undefined, 'turn-loading-dots');
  dots.setAttribute('aria-hidden', 'true');
  dots.append(...Array.from({length: 3}, () => element('i')));
  const loadingLabel = element('span');
  loading.append(dots, loadingLabel);
  section.append(header, request, activity, reply, loading);
  const later = [...$('log').children].find(node => snapshot?.first_seq
    ? Number(node.dataset.firstSeq) > snapshot.first_seq
    : Number(node.dataset.turnNumber) > number);
  if (later) later.before(section);
  else $('log').append(section);
  const turn = { section, request, activity, steps, reply, state, loading, loadingLabel, modelRequest: null };
  turns.set(run, turn);
  return turn;
}

function updateTurnLoading(turn, kind, payload) {
  if (kind === 'model.started') {
    turn.modelRequest = payload.request_id;
    turn.loadingLabel.textContent = payload.stage === 'planner' ? '正在规划' : '思考中';
    turn.loading.hidden = false;
    turn.state.textContent = '处理中';
  } else if (kind === 'model.finished') {
    if (turn.modelRequest !== payload.request_id) return;
    turn.modelRequest = null;
    turn.loading.hidden = true;
  } else if ((kind === 'assistant.delta' && payload.text) || Object.hasOwn(TURN_STATES, kind)) {
    turn.modelRequest = null;
    turn.loading.hidden = true;
    turn.state.textContent = kind === 'assistant.delta' ? '正在回复' : TURN_STATES[kind];
  }
}

function appendEntry(article, run, stage) {
  $('empty').hidden = true;
  if (!run) {
    $('log').append(article);
    return;
  }
  const turn = turnFor(run);
  if (stage === 'request') turn.request.append(article);
  else if (stage === 'reply') turn.reply.append(article);
  else {
    turn.activity.hidden = false;
    if (article.classList.contains('timeline-step')) {
      let segment = turn.steps.lastElementChild;
      if (!segment?.classList.contains('timeline-segment')) {
        segment = element('div', undefined, 'timeline-segment');
        const headings = element('div', undefined, 'step-columns');
        headings.setAttribute('aria-hidden', 'true');
        headings.append(...['步骤', '结果', '说明', ''].map(text => element('span', text)));
        segment.append(headings);
        turn.steps.append(segment);
      }
      segment.append(article);
    } else {
      turn.steps.append(article);
    }
  }
}

// A bubble is an entry with a head (label + sub-label) plus body content.
function bubble(kind, label, sub, run, stage, container) {
  const article = element('article', undefined, kind === 'event' ? 'timeline-step' : 'entry entry-' + kind);
  const head = element('header', undefined, 'entry-head');
  const labelEl = element('span', label, 'entry-label');
  const subEl = element('span', sub, 'entry-sub');
  head.append(labelEl, subEl);
  article.append(head);
  if (container) container.append(article);
  else appendEntry(article, run, stage);
  return { article, head, label: labelEl, sub: subEl };
}

function userBubble(run, text) {
  const entry = bubble('user', '你', '用户消息', run, 'request');
  entry.article.append(element('div', text, 'message-text'));
  return entry.article;
}

function assistantBubble(run, text) {
  const entry = bubble('assistant', 'Artorias', '最终回复', run, 'reply');
  const content = element('div', undefined, 'message-text');
  entry.article.append(content);
  renderDelivery(content, text);
  return entry.article;
}

// Model output starts as an intermediate streaming bubble; it is promoted to the
// final assistant bubble once the run completes (or assistant.final arrives).
function streamFor(run) {
  let stream = streams.get(run);
  if (!stream) {
    const entry = bubble('assistant-stream', '模型输出', '进行中', run);
    const content = element('div', '', 'message-text');
    entry.article.append(content);
    stream = { article: entry.article, label: entry.label, sub: entry.sub, content, text: '' };
    streams.set(run, stream);
  }
  return stream;
}

// Finalize a streaming bubble as a completed intermediate output (e.g. when the
// model pauses for a tool call or a task step delivers its result).
function sealStream(run) {
  const stream = streams.get(run);
  if (stream) {
    stream.sub.textContent = '中间输出';
    stream.article.classList.add('sealed');
    streams.delete(run);
  }
}

// Mark an interrupted stream without promoting it to the final answer.
function settleStream(run) {
  const stream = streams.get(run);
  if (stream) {
    stream.sub.textContent = '已停止';
    stream.article.classList.add('sealed');
    streams.delete(run);
  }
}

function promoteStream(run, text) {
  const stream = streams.get(run);
  if (stream) {
    streams.delete(run);
    stream.article.classList.remove('entry-assistant-stream');
    stream.article.classList.add('entry-assistant');
    stream.label.textContent = 'Artorias';
    stream.sub.textContent = '最终回复';
    if (run) {
      const turn = turnFor(run);
      turn.reply.append(stream.article);
      turn.activity.hidden = !turn.steps.childElementCount;
    }
    renderDelivery(stream.content, text ?? stream.text);
    return;
  }
  if (text) assistantBubble(run, text);
}

function addFields(container, fields) {
  const list = element('dl', undefined, 'event-fields');
  for (const [label, value] of fields) {
    list.append(element('dt', label), element('dd', format(value)));
  }
  container.append(list);
}

function addTextBlock(container, title, value) {
  if (value === undefined || value === null || value === '') return;
  const block = element('section', undefined, 'event-block');
  block.append(element('h4', title, 'event-block-title'));
  block.append(element('div', value, 'message-text'));
  container.append(block);
}

function addJson(container, payload, label = '详情 JSON') {
  if (!payload || !Object.keys(payload).length) return;
  const details = document.createElement('details');
  details.className = 'event-json';
  details.append(element('summary', label));
  revealJson(details, payload);
  container.append(details);
  return details;
}

function revealJson(details, payload) {
  details.addEventListener('toggle', () => {
    if (details.open && !details.querySelector(':scope > pre')) {
      details.append(element('pre', JSON.stringify(payload, null, 2)));
    }
  });
}

function stepDisclosure(entry, label, payload) {
  const details = element('details', undefined, 'event-json step-details');
  const summary = element('summary', undefined, 'step-summary');
  const link = element('span', label, 'step-link');
  const note = element('span', undefined, 'step-note');
  summary.append(entry.label, entry.sub, note, link);
  details.append(summary);
  entry.head.replaceWith(details);
  if (payload) revealJson(details, payload);
  return { details, note };
}

const STEP_STATUSES = {
  succeeded: '成功', success: '成功', completed: '已完成', delivered: '已交付',
  failed: '失败', error: '失败', timed_out: '超时', cancelled: '已取消',
  interrupted: '已中断', rejected: '已拒绝', partial: '部分完成',
  waiting: '等待继续', device_waiting: '等待设备', timer_waiting: '等待重试', waiting_for_approval: '等待审批', awaiting_review: '等待验收',
  candidate_done: '待主模型核验', needs_reconciliation: '待核对', returned: '已返回', not_executed: '未执行',
  blocked: '受阻', running: '进行中', pending: '待执行', suspended: '已暂停', unknown: '结果未知',
};
const EVENT_STATUSES = {
  'task.started': '进行中', 'task.resumed': '已恢复', 'task.delivered': '已交付',
  'task.failed': '失败', 'task.interrupted': '已中断', 'task.needs_replan': '待重规划',
  'task.awaiting_review': '等待验收', 'device.waiting': '等待设备', 'device.resumed': '设备已响应', 'execution.pause': '等待继续',
  'work.unit.started': '进行中', 'work.unit.completed': '已完成', 'work.unit.suspended': '已暂停',
  'run.failed': '失败', 'run.cancelled': '已取消', 'run.interrupted': '已中断',
  'cur.accepted': '已受理', 'cur.waiting': '排队中', 'cur.started': '进行中',
  'cur.model.started': '进行中', 'cur.model.finished': '已完成', 'cur.action.started': '进行中',
};

function setStepStatus(node, status, tone = '') {
  node.textContent = STEP_STATUSES[status] || status || '—';
  node.dataset.tone = tone || (
    ['failed', 'error', 'timed_out', '失败', '超时'].includes(status) ? 'error' :
    ['succeeded', 'success', 'completed', 'delivered', '已完成', '已交付'].includes(status) ? 'success' :
    ['partial', 'blocked', 'waiting', 'suspended', 'awaiting_review', 'unknown'].includes(status) ? 'warning' : ''
  );
}

function setStepNote(node, text, error = false) {
  node.textContent = text || '';
  node.title = node.textContent;
  node.dataset.tone = error ? 'error' : '';
}

function eventCategory(kind) {
  if (kind.startsWith('tool.')) return 'tool';
  if (kind.startsWith('cur.')) return 'execution';
  if (kind.startsWith('approval.')) return 'approval';
  if (kind.startsWith('run.')) return 'run';
  if (kind.startsWith('task.')) return 'task';
  if (kind.startsWith('workspace.')) return 'workspace';
  if (kind.startsWith('execution.')) return 'execution';
  if (kind.startsWith('file.')) return 'file';
  return 'misc';
}

function taskField(p) { return p.task_id ? [['Task ID', p.task_id]] : []; }

function prominentFields(kind, payload) {
  const p = payload || {};
  if (kind.startsWith('task.')) {
    const fields = [...taskField(p)];
    if (p.key) fields.push(['Key', p.key]);
    if (p.status) fields.push(['状态', p.status]);
    if (p.reason) fields.push(['原因', p.reason]);
    if (p.scope) fields.push(['Scope', p.scope]);
    if (p.base_revision !== undefined) fields.push(['基础版本', p.base_revision]);
    if (p.applied_revision !== undefined) fields.push(['生效版本', p.applied_revision]);
    return fields;
  }
  if (kind.startsWith('run.')) {
    const fields = [];
    if (p.error) fields.push(['错误', p.error]);
    if (p.reason) fields.push(['原因', p.reason]);
    return fields;
  }
  if (kind === 'workspace.selected') return [['原空间', p.previous_workspace_id], ['新空间', p.workspace_id], ['类型', p.kind]];
  if (kind.startsWith('file.')) {
    const fields = [['Change ID', p.change_id], ['路径', p.path], ['版本', p.version]];
    if (p.reverts) fields.push(['撤销', p.reverts]);
    return fields;
  }
  return [];
}

function renderDelivery(container, text) {
  const sid = sessionId;
  showReplyMarkdown(container, text);
  for (const anchor of container.querySelectorAll('a[href^="artifact:"]')) {
    const id = anchor.getAttribute('href').slice('artifact:'.length);
    anchor.removeAttribute('href');
    if (!/^[a-zA-Z0-9_-]{1,160}$/.test(id)) continue;
    const button = element('button', '下载 · ' + anchor.textContent);
    button.onclick = handle(() => downloadArtifact({session:sid}, {id, path:anchor.textContent}));
    anchor.replaceWith(button);
  }
}

async function downloadArtifact(event, artifact) {
  const base = `/api/sessions/${encodeURIComponent(event.session)}`;
  const url = event.payload?.execution_id
    ? `${base}/executions/${encodeURIComponent(event.payload.execution_id)}/artifacts/${encodeURIComponent(artifact.id)}`
    : `${base}/artifacts/${encodeURIComponent(artifact.id)}`;
  const response = await fetch(url, { headers: headers() });
  if (!response.ok) throw Error('产物下载失败：' + response.status);
  const objectUrl = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = objectUrl;
  const name = response.headers.get('Content-Disposition')?.match(/filename\*=UTF-8''([^;]+)/i);
  link.download = name ? decodeURIComponent(name[1]) : artifact.path.split('/').pop();
  link.click();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

function addArtifactActions(container, event) {
  const artifacts = (event.payload.artifacts || []).filter(item => item.action === 'write');
  if (event.payload.artifact_id && event.payload.path) {
    artifacts.push({id:event.payload.artifact_id, path:event.payload.path});
  }
  if (!artifacts.length) return;
  const actions = element('div', undefined, 'event-actions');
  for (const artifact of artifacts) {
    const button = element('button', '下载：' + artifact.path);
    button.onclick = handle(() => downloadArtifact(event, artifact));
    actions.append(button);
  }
  container.append(actions);
}

function closeApproval(run) {
  for (const [key, controls] of approvals) {
    if (JSON.parse(key)[0] !== run) continue;
    for (const control of controls) control.remove();
    approvals.delete(key);
  }
}

function approvalEvent(event) {
  const { run, kind, seq, payload } = event;
  const requested = kind === 'approval.requested';
  const batchSeq = requested ? seq : payload.request_seq ?? seq;
  const ids = new Set([
    ...(payload.requests || []).map(request => request.request_id),
    ...(payload.request_ids || []), ...Object.keys(payload.decisions || {}),
  ]);
  ids.delete(undefined);
  ids.delete(null);
  const batchKey = JSON.stringify([run, batchSeq]);
  if (!ids.size) for (const id of approvalBatches.get(batchKey) || [null]) ids.add(id);
  if (requested) approvalBatches.set(batchKey, ids);
  for (const control of approvals.get(batchKey) || []) control.remove();
  approvals.delete(batchKey);
  const actions = [];
  const buttons = [];
  const choices = new Map();
  let submitting = false;

  async function choose(id, choice) {
    if (submitting) return;
    choices.set(id, choice);
    if (ids.size > 1) {
      for (const control of buttons) {
        if (control.id === id) control.button.setAttribute('aria-pressed', String(control.choice === choice));
      }
    }
    if (choices.size < ids.size) return;
    submitting = true;
    for (const { button } of buttons) button.disabled = true;
    try {
      await api(`runs/${run}/decision`, {
        decisions: Object.fromEntries(choices), request_seq: seq,
      });
      for (const action of actions) action.remove();
    } finally {
      submitting = false;
      for (const { button } of buttons) button.disabled = false;
    }
  }

  for (const id of ids) {
    const key = JSON.stringify([run, batchSeq, id]);
    const request = (payload.requests || []).find(item => item.request_id === id);
    let row = approvalRows.get(key);
    if (!row) {
      const entry = bubble('event', '审批', '', run);
      entry.article.classList.add('entry-event-approval');
      const history = [event];
      const { details, note } = stepDisclosure(entry, '详情', history);
      row = { ...entry, history, details, note };
      approvalRows.set(key, row);
    } else {
      row.history.push(event);
      const json = row.details.querySelector('pre');
      if (json) json.textContent = JSON.stringify(row.history, null, 2);
    }
    const subject = request?.tool || request?.path || request?.key || request?.kind;
    if (subject && (requested || !row.subject)) row.subject = subject;
    const choice = payload.decisions?.[id] || payload.decision;
    setStepStatus(row.sub, requested ? '等待审批' : kind === 'approval.closed' ? '已关闭' :
      ({approve:'已批准', remember:'已批准并记住', reject:'已拒绝'})[choice] || '已处理',
    requested || choice === 'reject' ? 'warning' : choice ? 'success' : '');
    setStepNote(row.note, kind === 'approval.closed' && payload.reason ?
      [row.subject, payload.reason].filter(Boolean).join(' · ') : row.subject);

    if (!requested || !request || !id) continue;
    const action = element('div', undefined, 'approval-controls');
    if (request.tool && request.kind === 'code_execution') {
      action.append(element('p', [request.execution_location, request.working_directory,
        request.mode, request.sandbox?.backend, request.notice].filter(Boolean).join(' · ')));
      action.append(element('pre', request.argv ? JSON.stringify(request.argv) : request.code || request.path));
      if (request.script_sha256) action.append(element('pre', 'sha256 ' + request.script_sha256));
      if (request.dependencies?.length) action.append(element('p', '依赖 · ' + request.dependencies.join(', ')));
    }
    if (request.kind === 'command_authorization') {
      action.append(element('p', [request.mode, request.working_directory,
        request.sandbox?.backend, request.sandbox?.enforcement].filter(Boolean).join(' · ')));
      action.append(element('pre', request.command || ''));
      action.append(element('pre', [request.executable,
        request.executable_sha256 && 'sha256 ' + request.executable_sha256].filter(Boolean).join('\n')));
    }
    if (request.kind === 'code_execution' || request.kind === 'command_authorization') {
      if (request.artifact_paths?.length) action.append(element('pre', '发布文件 · ' + request.artifact_paths.join(', ')));
      const writes = new Set(request.write_roots || []);
      const scopes = [
        ...(request.read_roots || []).filter(path => !writes.has(path)).map(path => '只读 · ' + path),
        ...Array.from(writes, path => '读写 · ' + path),
      ];
      if (scopes.length) action.append(element('pre', scopes.join('\n')));
    }
    if (request.kind === 'browser_action' || request.kind === 'browser_handoff') {
      action.append(element('p', request.notice || '核对网页目标与操作参数'));
      if (request.target) action.append(element('pre', JSON.stringify(request.target, null, 2)));
      if (request.arguments) action.append(element('pre', JSON.stringify(request.arguments, null, 2)));
      if (request.path) action.append(element('pre', [request.path, request.sha256].filter(Boolean).join('\n')));
    }
    if (request.kind === 'file_access' && request.directory_access?.length) {
      action.append(element('pre', request.path));
    }
    if (ids.size > 1 && !actions.length) {
      action.append(element('p', '逐项选择，选完自动提交', 'approval-batch-hint'));
    }
    const options = element('div', undefined, 'approval-buttons');
    options.setAttribute('role', 'group');
    options.setAttribute('aria-label', '审批决定：' + (row.subject || row.label.textContent));
    const decisions = [
      ['reject', '拒绝'],
      ['approve', request.approve_scope === 'task' ? '允许本任务操作此站点' : request.approve_scope === 'run' ? '允许本轮' : '允许本次'],
    ];
    if (request.allow_remember) decisions.push(['remember', '在此会话记住']);
    for (const [choice, label] of decisions) {
      const button = element('button', label, choice === 'approve' ? 'approval-allow' : undefined);
      button.type = 'button';
      if (ids.size > 1) button.setAttribute('aria-pressed', 'false');
      button.onclick = handle(() => choose(id, choice));
      buttons.push({ id, choice, button });
      options.append(button);
    }
    action.append(options);
    actions.push(action);
    row.article.append(action);
  }
  if (actions.length) approvals.set(batchKey, actions);
}

function toolEventCard(event) {
  const { kind, run, payload, seq } = event;
  const key = payload.call_id ? JSON.stringify([run, payload.unit_id ?? null, payload.call_id]) : null;
  let card = key ? toolCards.get(key) : null;
  if (!card) {
    const entry = bubble('event', '工具执行', '执行中', run);
    const { article, label, sub } = entry;
    article.classList.add('entry-event-tool');
    const { details, note } = stepDisclosure(entry, '详情');
    details.classList.add('tool-details');
    const identifiers = element('div');
    details.append(identifiers);
    card = { article, label, sub, note, details, identifiers };
    if (key) toolCards.set(key, card);
  }

  const isResult = kind === 'tool.result';
  const section = element('section', undefined, 'event-block');
  addJson(section, event, EVENT_LABELS[kind] + ' · seq ' + seq + ' · 完整事件');
  card.details.append(section);

  card.label.textContent = payload.name || card.name || '工具执行';
  card.name = card.label.textContent;
  card.taskId = payload.task_id || card.taskId;
  card.identifiers.replaceChildren();
  addFields(card.identifiers, [['Task ID', card.taskId], ['工具', card.name], ['Call ID', payload.call_id]]);
  if (!isResult) return;
  setStepStatus(card.sub, payload.execution_status || payload.status || '已返回');
  const error = payload.error || payload.reason ||
    (payload.status === 'error' ? payload.content : '');
  const notes = [];
  if (typeof error === 'string' && error.trim()) notes.push(error.trim().split(/\r?\n/, 1)[0]);
  if (payload.effects === 'workspace_may_have_changed') notes.push('原目录可能已有修改');
  setStepNote(card.note, notes.join(' · '), Boolean(error));
  addArtifactActions(card.article, event);
  if (payload.screenshot_ref && !card.screenshot) {
    const button = element('button', '查看浏览器截图');
    card.screenshot = button;
    button.onclick = handle(async () => {
      const endpoint = payload.artifact_id ? 'artifacts' : 'browser-screenshots';
      const response = await fetch(`/api/sessions/${encodeURIComponent(event.session)}/${endpoint}/${encodeURIComponent(payload.screenshot_ref)}`, {headers:headers()});
      if (!response.ok) throw Error('截图读取失败');
      const url = URL.createObjectURL(await response.blob());
      const img = element('img');
      img.alt = '浏览器截图';
      img.style.maxWidth = '100%';
      img.onload = () => URL.revokeObjectURL(url);
      img.src = url;
      card.article.append(img);
      button.disabled = true;
    });
    card.article.append(button);
  }
  if (!isCloud() && payload.execution_status === 'unknown' && payload.execution_id && !card.reconcile) {
    const button = element('button', '已核对原进程，释放执行资源');
    card.reconcile = button;
    button.addEventListener('click', handle(async () => {
      if (!window.confirm('请确认原进程已经停止，并检查实际文件或外部效果。释放资源不会确认成功，也不会自动重试。')) return;
      await api(`sessions/${encodeURIComponent(event.session)}/executions/${encodeURIComponent(payload.execution_id)}/acknowledge-unknown`, {confirmed_process_stopped:true});
      button.disabled = true;
      button.textContent = '已核对，效果仍需确认';
    }));
    card.article.append(button);
  }
}

const WORK_STEP_NAMES = {
  locate_file: '定位文件', inventory: '清点文件', read_group: '阅读文件',
  reduce: '汇总分组', synthesis: '综合交付', direct: '执行任务',
};

function workStepName(step) {
  return step.goal || WORK_STEP_NAMES[step.kind] || '执行工作';
}

function workProgressCard(event) {
  const { run, kind, payload, seq } = event;
  const steps = payload.steps;
  const current = steps.find(step => step.id === payload.unit_id);
  const label = kind === 'work.unit.completed' && current ?
    workStepName(current) : EVENT_LABELS[kind] || '工作计划进度';
  const completed = steps.filter(step => step.status === 'completed').length;
  const entry = bubble('event', label, '', run);
  const { details, note } = stepDisclosure(entry, '查看步骤');
  const state = payload.outcome || EVENT_STATUSES[kind] || payload.status ||
    (kind === 'work.plan.created' ? '已规划' : kind === 'work.plan.snapshot' ? '' : '已更新');
  setStepStatus(entry.sub, state);
  setStepNote(note, `${completed}/${steps.length} 步已完成`);

  const list = element('ol', undefined, 'work-progress-steps');
  for (const step of steps) {
    const row = element('li');
    const content = element('div', undefined, 'work-progress-step');
    const text = element('div');
    text.append(element('div', workStepName(step), 'work-progress-goal'));
    const scope = step.target_count > 2 ? `${step.target} 等 ${step.target_count} 个文件` : step.target;
    const extra = [scope, step.start ? `从字节 ${step.start} 续读` : '', step.output].filter(Boolean);
    if (extra.length) text.append(element('div', extra.join(' · '), 'work-progress-target'));
    const status = element('span', undefined, 'work-progress-state');
    setStepStatus(status, step.status);
    content.append(text, status);
    row.append(content);
    list.append(row);
  }
  details.append(list);
  if (seq) addJson(details, event, '完整事件 JSON · seq ' + seq);
  if (kind === 'execution.pause') addExecutionResume(entry.article, event);
  else if (!isCloud() && payload.step_id && steps.some(step => ['pending','running','timer_waiting'].includes(step.status))) {
    const pause = element('button', '暂停后续步骤');
    pause.onclick = handle(async () => {
      await api(`sessions/${event.session}/execution-steps/${payload.step_id}/pause`, {});
      pause.disabled = true;
    });
    entry.article.append(pause);
  }

  if (!workProgress.has(run)) workProgress.set(run, new Map());
  const cards = workProgress.get(run);
  const previous = cards.get(payload.plan_id);
  if (previous?.autoOpen) previous.details.open = false;
  details.open = true;
  const card = {details, autoOpen: true};
  details.querySelector('summary').addEventListener('click', () => { card.autoOpen = false; });
  cards.set(payload.plan_id, card);
}

function workEvent(event) {
  const { kind, payload } = event;
  if (kind === 'work.unit.started') {
    const step = payload.steps?.find(item => item.id === payload.unit_id);
    const name = step ? workStepName(step) : WORK_STEP_NAMES[payload.kind_name];
    eventCard(event, undefined, name);
  } else if (payload.steps?.length) {
    workProgressCard(event);
  } else {
    eventCard(event);
  }
}

function taskPlanBubble(event) {
  const goals = (event.payload.items || []).map(item => item.step_spec?.goal).filter(Boolean);
  if (!goals.length) {
    eventCard(event);
    return;
  }
  const { article } = bubble('assistant-stream', 'Artorias', '任务计划', event.run);
  article.classList.add('sealed');
  const list = element('ol', undefined, 'plan-goals');
  for (const goal of goals) list.append(element('li', goal, 'message-text'));
  article.append(list);
  addJson(article, event, '查看计划详情 · seq ' + event.seq);
}

function addExecutionResume(article, event) {
  const { payload } = event;
  const button = element('button', '追加 80 次模型调用并继续');
  button.dataset.workStep = payload.step_id;
  const key = crypto.randomUUID();
  button.onclick = handle(async () => {
    await api('sessions/' + event.session + '/execution-steps/' + payload.step_id + '/resume', {
      generation: payload.generation, request_key: key, additional_calls: 80,
    });
    button.disabled = true;
  });
  article.append(button);
}

function curEventNote(kind, payload) {
  if (kind === 'cur.model.started') return `第 ${payload.decision} 次决策`;
  if (kind === 'cur.model.finished') {
    const decision = {act: '执行动作', done: '提交候选结果', blocked: '受阻', handoff: '请求接管'};
    return [`第 ${payload.decision} 次决策`, decision[payload.decision_kind],
      Number.isFinite(payload.latency_ms) ? `${(payload.latency_ms / 1000).toFixed(1)} 秒` : '', payload.reason]
      .filter(Boolean).join(' · ');
  }
  if (kind === 'cur.action.started') {
    return [Number.isFinite(payload.duration_ms) && `等待 ${payload.duration_ms} ms`,
      payload.element_ref && `控件 ${payload.element_ref}`, payload.mode && `观察模式 ${payload.mode}`,
      Number.isFinite(payload.amount) ? `滚动 ${payload.amount} px` : ''].filter(Boolean).join(' · ');
  }
  if (kind === 'cur.action.finished') {
    return [payload.observation_id && '已更新页面观察', payload.artifact_ids?.length && `产物 ${payload.artifact_ids.length} 件`,
      payload.effect === 'unknown' && '操作影响待核对'].filter(Boolean).join(' · ');
  }
  if ((kind === 'cur.result' || kind === 'cur.reconcile') && Number.isFinite(payload.actions)) {
    return `${payload.decisions} 次决策 · ${payload.actions} 步操作 · ${payload.artifact_ids?.length || 0} 件产物`;
  }
  return '';
}

function eventCard(event, container, labelOverride) {
  const { kind, run, payload } = event;
  const title = EVENT_LABELS[kind] || kind;
  const label = labelOverride || (kind.startsWith('cur.action.') && payload.action ?
    `${title} · 第 ${payload.step} 步 · ${payload.action}` : title);
  const entry = bubble('event', label, kind, run, undefined, container);
  entry.article.classList.add('entry-event-' + eventCategory(kind));
  if (run) entry.article.dataset.run = run;
  else if (event.seq) {
    entry.article.dataset.firstSeq = event.seq;
    const later = [...$('log').children].find(node => Number(node.dataset.firstSeq) > event.seq);
    if (later) later.before(entry.article);
  }

  setStepStatus(entry.sub, payload.step_outcome || payload.status || EVENT_STATUSES[kind]);
  const fields = kind.startsWith('task.') && !payload.reason ? [] : prominentFields(kind, payload);
  const { details, note } = stepDisclosure(entry, '详情', event);
  const issue = kind === 'cur.model.failed' ? payload.issues?.[0] : undefined;
  const problem = payload.error || (issue && `${issue.path} · ${issue.message}`) || (kind.endsWith('.failed') && payload.reason);
  const reason = kind === 'cur.model.finished' ? curEventNote(kind, payload) :
    problem || payload.reason || payload.error_type || payload.key || curEventNote(kind, payload);
  setStepNote(note, typeof reason === 'string' ? reason : '', Boolean(problem));
  if (fields.length) addFields(details, fields);

  if (kind === 'execution.pause') addExecutionResume(entry.article, event);
  if (kind.startsWith('review.')) {
    reviews.get(payload.id)?.remove();
    reviews.delete(payload.id);
    if (kind === 'review.requested') {
      const actions = element('div', undefined, 'event-actions review-actions');
      const sid = sessionId;
      actions.append(element('p', payload.question), element('p', payload.preview));
      const inspect = element('button','查看完整交付');
      inspect.onclick = handle(async () => {
        const response = await fetch(`/api/sessions/${sid}/reviews/${payload.id}/evidence`, {headers:headers()});
        if (!response.ok) throw Error('读取交付失败');
        if (payload.evidence?.artifact_id === 'response') {
          addTextBlock(entry.article, '交付正文', await response.text());
        } else {
          const url = URL.createObjectURL(await response.blob());
          const link = element('a');
          link.href = url;
          link.download = payload.evidence?.path?.split('/').pop() || 'artifact';
          link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        }
      });
      actions.append(inspect);
      const feedback = document.createElement('input');
      feedback.placeholder = '修改意见（可选）';
      actions.append(feedback);
      for (const [decision, label] of [['accept','通过'],['request_changes','需要修改']]) {
        const button = element('button', label);
        const key = crypto.randomUUID();
        button.onclick = handle(async () => {
          await api(`sessions/${sid}/reviews/${payload.id}/decision`, {
            decision, decision_key:key, feedback:feedback.value,
            criterion_version:payload.criterion_version, evidence_version:payload.evidence_version
          });
          actions.remove();
        });
        actions.append(button);
      }
      reviews.set(payload.id, actions);
      entry.article.append(actions);
    }
  }

}

function sessionTitle(session) {
  return session?.title?.trim() || '新会话';
}

function renderSessions() {
  $('sessions').replaceChildren();
  for (const session of sessions) {
    const title = sessionTitle(session);
    const button = element('button', title, 'session');
    button.type = 'button';
    button.title = title + ' · ' + session.id;
    if (session.id === sessionId) button.setAttribute('aria-current', 'true');
    button.onclick = handle(() => selectSession(session.id));
    $('sessions').append(button);
  }
  $('sessionTitle').textContent = sessionTitle(sessions.find(session => session.id === sessionId));
}

function activeRun() {
  for (const [id, state] of runs) if (state === 'running' || state === 'waiting') return id;
  return runs.keys().next().value;
}

function updateComposer() {
  $('send').disabled = !sessionId || sending || !$('input').value.trim();
  $('cancel').hidden = !activeRun();
}

function renderEvent(event, replay = false) {
  const { kind, run, payload } = event;
  if (kind === 'task.plan' && payload.kind === 'chat') return;
  const timeline = $('timeline');
  const follow = !replay && timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 80;
  if (!run) {
    if (sessionEventSeqs.has(event.seq)) return;
    sessionEventSeqs.add(event.seq);
  }
  if (kind === 'message.accepted') {
    const turn = turnFor(run);
    if (!turn.section.dataset.firstSeq) turn.section.dataset.firstSeq = event.seq;
    userBubble(run, payload.text);
    if (!runs.has(run)) runs.set(run, 'queued');
    const session = sessions.find(item => item.id === sessionId);
    if (session && !session.title) {
      session.title = payload.text.slice(0, 80);
      renderSessions();
    }
  } else if (kind === 'assistant.delta') {
    if (payload.text) {
      const stream = streamFor(run);
      stream.text += payload.text;
      stream.content.append(document.createTextNode(payload.text));
    }
  } else if (kind === 'assistant.final') {
    promoteStream(run, payload.text);
  } else {
    if (kind === 'run.started' || kind === 'work.execution.started' || kind === 'work.unit.started') runs.set(run, 'running');
    if (kind === 'execution.pause') runs.set(run, 'waiting');
    if (kind === 'timer.waiting' || kind === 'condition.waiting') runs.set(run, 'timer_waiting');
    if (kind === 'timer.resumed' || kind === 'condition.resumed') runs.set(run, 'queued');
    if (kind === 'execution.resumed' || TERMINAL.has(kind)) {
      turnFor(run).section.querySelectorAll('button[data-work-step]').forEach(button => {
        if (TERMINAL.has(kind) || button.dataset.workStep === payload.step_id) button.disabled = true;
      });
      if (kind === 'execution.resumed') runs.set(run, 'queued');
    }
    if (kind === 'task.awaiting_review') runs.delete(run);
    if (kind === 'approval.requested') runs.set(run, 'waiting');
    if (kind === 'approval.decided') runs.set(run, 'queued');
    if (kind === 'run.completed') promoteStream(run, null);
    // A tool call or a new task step finalizes the current model output bubble.
    if (kind === 'tool.call' || kind === 'approval.requested' || kind === 'task.started' || kind === 'task.resumed' || kind === 'task.delivered') {
      sealStream(run);
    }
    if (TERMINAL.has(kind)) {
      if (kind !== 'run.completed') settleStream(run);
      runs.delete(run);
      sealStream(run);
      closeApproval(run);
    }
    if (kind === 'tool.call' || kind === 'tool.result') toolEventCard(event);
    else if (kind.startsWith('approval.')) approvalEvent(event);
    else if (kind === 'task.plan' && payload.kind === 'tasks') taskPlanBubble(event);
    else if (kind.startsWith('work.') || (kind === 'execution.pause' && payload.steps)) workEvent(event);
    else if (EVENT_CARD_KINDS.test(kind) || EVENT_CARD_TERMINAL.has(kind)) eventCard(event);
  }
  if (run && (turns.has(run) || kind === 'model.started')) {
    updateTurnLoading(turnFor(run), kind, payload);
  }
  if (replay) return;
  if (kind === 'run.failed') $('status').textContent = payload.error || '运行失败';
  else if (kind === 'approval.requested') $('status').textContent = '等待审批';
  else if (kind === 'execution.pause') $('status').textContent = '执行预算已耗尽，等待继续';
  else if (kind === 'run.started') $('status').textContent = '处理中…';
  else if (TERMINAL.has(kind) && !activeRun()) $('status').textContent = '';
  updateComposer();
  if (follow) timeline.scrollTop = timeline.scrollHeight;
  updateLatestButton();
}

const SNAPSHOT_STATES = {
  queued: ['已排队', 'queued'], running: ['处理中', 'running'], waiting: ['等待审批', 'waiting'],
  work_waiting: ['等待继续', 'waiting'], device_waiting: ['等待设备', 'waiting'], timer_waiting: ['等待重试', 'waiting'], awaiting_review: ['等待验收'],
  work_active: ['执行中', 'running'], completed: ['已完成'],
  failed: ['失败'], cancelled: ['已取消'], interrupted: ['已中断'],
};

function fillSnapshot(snapshot, cursor) {
  if (turns.has(snapshot.id)) return;
  const turn = turnFor(snapshot.id, snapshot);
  userBubble(snapshot.id, snapshot.input);
  for (const event of snapshot.events) renderEvent(event, true);
  for (const event of snapshot.historical_work || []) workProgressCard(event);
  if (snapshot.reply && !turn.reply.childElementCount) assistantBubble(snapshot.id, snapshot.reply);
  const [label, active] = SNAPSHOT_STATES[snapshot.status] || [snapshot.status];
  turn.state.textContent = label;
  if (active) runs.set(snapshot.id, active);
  else runs.delete(snapshot.id);
  turn.history = { cursor, snapshot };
  const progress = element('div', undefined, 'history-process');
  progress.setAttribute('role', 'status');
  turn.activity.prepend(progress);
  turn.activity.hidden = false;
  return { run: snapshot.id, turn, progress };
}

function fillTimelinePage(page) {
  const inserted = page.turns.map(snapshot => fillSnapshot(snapshot, page.cursor)).filter(Boolean);
  for (const event of page.events) renderEvent(event, true);
  return inserted;
}

function hydrateTimelinePage(inserted, followLatest = false) {
  return Promise.all(inserted.map(item => loadProcess(item, followLatest)));
}

function clearTurnReplay(run, events) {
  closeApproval(run);
  streams.delete(run);
  workProgress.delete(run);
  for (const state of [toolCards, approvalRows, approvalBatches]) {
    for (const key of state.keys()) if (JSON.parse(key)[0] === run) state.delete(key);
  }
  for (const event of events) {
    if (event.kind.startsWith('review.')) reviews.delete(event.payload.id);
  }
}

async function loadProcess(item, followLatest) {
  const { run, turn, progress } = item;
  const id = sessionId;
  const signal = controller.signal;
  const { cursor, snapshot } = turn.history;
  const through = Math.max(cursor, liveCursor);
  const live = [];
  turn.history.loading = { through, live };
  progress.textContent = '正在加载处理过程…';
  try {
    const events = [];
    let after = 0;
    do {
      const path = `sessions/${id}/timeline/${run}/events?through=${through}&after=${after}&limit=500`;
      const page = await api(path, undefined, signal);
      if (signal.aborted) return;
      events.push(...page.events);
      after = page.after;
    } while (after !== null);

    const timeline = $('timeline');
    const savedScroll = timeline.scrollTop;
    const next = turn.section;
    const keepBottom = followLatest && timeline.scrollHeight - savedScroll - timeline.clientHeight < 80;
    const bounds = next.getBoundingClientRect();
    const aboveViewport = bounds.bottom <= timeline.getBoundingClientRect().top;
    const active = runs.get(run);
    const label = turn.state.textContent;
    clearTurnReplay(run, [...events, ...live]);
    turns.delete(run);
    const rebuilt = turnFor(run, snapshot);
    next.replaceWith(rebuilt.section);
    if (!events.some(event => event.kind === 'message.accepted')) userBubble(run, snapshot.input);
    for (const event of events) renderEvent(event, true);
    for (const event of snapshot.historical_work || []) {
      if (!workProgress.get(run)?.has(event.payload.plan_id)) workProgressCard(event);
    }
    if (!rebuilt.reply.childElementCount && snapshot.reply) assistantBubble(run, snapshot.reply);
    for (const event of live) renderEvent(event, true);
    rebuilt.state.textContent = label;
    if (active) runs.set(run, active);
    else runs.delete(run);
    const addedHeight = aboveViewport ? rebuilt.section.getBoundingClientRect().height - bounds.height : 0;
    timeline.scrollTop = keepBottom ? timeline.scrollHeight : savedScroll + addedHeight;
    lastTimelineTop = timeline.scrollTop;
    updateComposer();
    updateLatestButton();
  } catch (error) {
    if (signal.aborted) return;
    progress.textContent = '';
    const retry = element('button', '处理过程加载失败，重试');
    retry.type = 'button';
    retry.title = error.message;
    retry.onclick = () => { void loadProcess(item, followLatest); };
    progress.append(retry);
  } finally {
    turn.history.loading = null;
  }
}

function updateLatestButton() {
  const timeline = $('timeline');
  $('backToLatest').hidden = timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 80;
  $('pendingTurn').hidden = !pendingAction();
}

function pendingAction() {
  return $('log').querySelector('.approval-buttons, .review-actions, button[data-work-step]:not(:disabled)');
}

async function loadOlder() {
  if (olderBefore === null || fetchingOlder || !controller) return;
  const id = sessionId;
  const signal = controller.signal;
  const button = $('loadOlder');
  fetchingOlder = true;
  button.disabled = true;
  button.textContent = '正在加载…';
  try {
    const page = await api(`sessions/${id}/timeline?before=${olderBefore}&limit=3`, undefined, signal);
    if (signal.aborted) return;
    const timeline = $('timeline');
    const top = timeline.getBoundingClientRect().top;
    const anchor = [...$('log').children].find(node => node.getBoundingClientRect().bottom > top);
    const previous = anchor?.getBoundingClientRect().top;
    const inserted = fillTimelinePage(page);
    olderBefore = page.next_before;
    button.hidden = olderBefore === null;
    if (anchor) timeline.scrollTop += anchor.getBoundingClientRect().top - previous;
    lastTimelineTop = timeline.scrollTop;
    updateComposer();
    updateLatestButton();
    await hydrateTimelinePage(inserted);
  } catch (error) {
    if (!signal.aborted) throw error;
  } finally {
    if (!signal.aborted) {
      fetchingOlder = false;
      button.disabled = false;
      button.textContent = '加载更早的回合';
    }
  }
}

async function selectSession(id) {
  if (id === sessionId) return;
  controller?.abort();
  sessionId = id;
  loadSessionModels(id).catch(report);
  input.value = drafts.get(id) || '';
  localStorage[sessionStorageKey] = id;
  streams.clear();
  turns.clear();
  runs.clear();
  approvals.clear();
  approvalRows.clear();
  approvalBatches.clear();
  reviews.clear();
  toolCards.clear();
  workProgress.clear();
  sessionEventSeqs.clear();
  olderBefore = null;
  fetchingOlder = false;
  nextTurnNumber = 1;
  liveCursor = 0;
  $('loadOlder').hidden = true;
  $('loadOlder').disabled = false;
  $('loadOlder').textContent = '加载更早的回合';
  $('backToLatest').hidden = true;
  $('pendingTurn').hidden = true;
  $('log').replaceChildren();
  $('empty').hidden = false;
  $('status').textContent = '';
  $('workspace').disabled = true;
  $('workspace').textContent = '选择工作空间';
  renderSessions();
  updateComposer();
  const { signal } = controller = new AbortController();
  try {
    void showWorkspace(id, () => signal.aborted ? undefined : sessionId)
      .catch(error => { if (!signal.aborted) report(error); });
    const page = await api(`sessions/${id}/timeline`, undefined, signal);
    if (signal.aborted) return;
    const inserted = fillTimelinePage(page);
    olderBefore = page.next_before;
    $('loadOlder').hidden = olderBefore === null;
    updateComposer();
    $('timeline').scrollTop = $('timeline').scrollHeight;
    lastTimelineTop = $('timeline').scrollTop;
    updateLatestButton();
    liveCursor = page.cursor;
    void watch(id, signal, event => {
      liveCursor = event.seq;
      const history = turns.get(event.run)?.history;
      if (history?.loading && event.seq > history.loading.through) history.loading.live.push(event);
      if (!history || event.seq > history.cursor) renderEvent(event);
    }, () => {
      $('status').textContent = '正在重新连接';
    }, page.cursor);
    void hydrateTimelinePage(inserted, true);
  } catch (error) {
    if (!signal.aborted) {
      sessionId = undefined;
      renderSessions();
      updateComposer();
      throw error;
    }
  }
}

$('loadOlder').onclick = handle(loadOlder);
$('backToLatest').onclick = () => { $('timeline').scrollTop = $('timeline').scrollHeight; };
$('pendingTurn').onclick = () => pendingAction()?.scrollIntoView({ block: 'center' });
$('timeline').addEventListener('scroll', handle(async () => {
  const top = $('timeline').scrollTop;
  const goingUp = top < lastTimelineTop;
  lastTimelineTop = top;
  updateLatestButton();
  if (goingUp && top < 64) await loadOlder();
}), { passive: true });
$('timeline').addEventListener('wheel', handle(async event => {
  if (event.deltaY < 0 && $('timeline').scrollTop < 8) await loadOlder();
}), { passive: true });

$('new').onclick = handle(async () => {
  $('new').disabled = true;
  try {
    const session = await api('sessions', {});
    sessions.unshift(session);
    await selectSession(session.id);
    $('input').focus();
  } finally {
    $('new').disabled = false;
  }
});

const input = $('input');
input.addEventListener('input', () => {
  if (sessionId) drafts.set(sessionId, input.value);
  updateComposer();
});
input.addEventListener('compositionstart', () => { composing = true; });
input.addEventListener('compositionend', () => { composing = false; });
input.addEventListener('keydown', event => {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing || composing || event.keyCode === 229) return;
  event.preventDefault();
  if (!event.repeat) $('composer').requestSubmit();
});
$('composer').onsubmit = handle(async event => {
  event.preventDefault();
  const text = input.value;
  if (!sessionId || sending || composing || !text.trim()) return;
  const selected = sessionId;
  sending = true;
  updateComposer();
  try {
    await api(`sessions/${selected}/messages`, { text, request_key: crypto.randomUUID() });
    if (drafts.get(selected) === text) drafts.delete(selected);
    if (selected === sessionId) {
      if (input.value === text) input.value = '';
      $('timeline').scrollTop = $('timeline').scrollHeight;
    }
  } finally {
    sending = false;
    updateComposer();
  }
});
$('cancel').onclick = handle(async () => {
  const run = activeRun();
  if (run) await api(`runs/${run}/cancel`, {});
});
let sessionStorageKey = 'artoriasSession';
(async () => {
  setupInlineSelects();
  const settings = await bootstrap();
  const automationsLink = document.getElementById('automationsSettings');
  if (automationsLink) {
    automationsLink.hidden = false;
    automationsLink.onclick = () => window.location.assign('/automations');
  }
  const chooseWorkspaceToPublish = setupWorkspace(() => sessionId, handle, settings.native_folder_picker);
  const user = await setupAccount(chooseWorkspaceToPublish);
  if (isCloud()) sessionStorageKey = 'artoriasCloudSession:' + user.id;
  window.addEventListener('hashchange', handle(restorePage));
  void handle(restorePage)();
  sessions = await api('sessions');
  const id = sessions.find(session => session.id === localStorage[sessionStorageKey])?.id ?? sessions[0]?.id;
  if (id) await selectSession(id);
  else await $('new').onclick();
})().catch(report);
setupMemory(() => sessionId, api);
