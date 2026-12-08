import { watch } from './events.js';

const byId = id => document.getElementById(id);
let token = '';
let registerMode = false;
let stream;
let bindingGeneration = 0;
const headers = () => ({ Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' });
const status = text => { byId('status').textContent = text; };

async function api(path, method = 'GET', body) {
  const response = await fetch('/api/' + path, { method, headers: headers(), body: JSON.stringify(body) });
  const value = await response.json();
  if (!response.ok) {
    const reason = typeof value.detail === 'string' ? value.detail : '请求参数错误';
    throw Error(reason);
  }
  return value;
}

function handle(node, event, action) {
  node.addEventListener(event, async e => {
    e.preventDefault();
    try { await action(e); } catch (error) { status(error.message); }
  });
}

function populate(id, items, label, first = '请选择') {
  const select = byId(id);
  select.replaceChildren(new Option(first, ''));
  for (const item of items) select.add(new Option(label(item), item.id));
}

function setupDeviceLink() {
  const params = new URLSearchParams(location.search);
  const rawOrigin = params.get('device_link_origin');
  const challenge = params.get('device_link_challenge');
  const state = params.get('device_link_state');
  if (!rawOrigin || !challenge || !state || !window.opener) return;
  let origin;
  try { origin = new URL(rawOrigin); } catch { return; }
  if (origin.origin !== rawOrigin || !['127.0.0.1', 'localhost', '[::1]'].includes(origin.hostname)
      || !['http:', 'https:'].includes(origin.protocol) || !/^[a-f0-9]{64}$/.test(challenge)) return;
  byId('device-link').hidden = false;
  byId('device-link-origin').textContent = '将本机设备连接到当前云端账户。发起连接的本地应用为 ' + origin.origin;
  handle(byId('confirm-device-link'), 'click', async ({ currentTarget: button }) => {
    const opener = window.opener;
    if (!opener || opener.closed) throw Error('请从本地应用重新发起连接');
    button.disabled = true;
    try {
      const result = await api('devices/link', 'POST', { challenge });
      opener.postMessage({ type: 'artorias-device-link', state, ticket: result.ticket }, origin.origin);
      byId('device-link-origin').textContent = '连接授权已发送，请在本地应用查看状态和选择工作空间。';
      history.replaceState(null, '', location.pathname);
      window.opener = null;
    } catch (error) {
      button.disabled = false;
      throw error;
    }
  });
}

async function refresh() {
  const [providers, models, workspaces, devices] = await Promise.all([
    api('model-providers'), api('models'), api('workspaces'), api('devices'),
  ]);
  populate('provider', providers, p => p.name + (p.configured ? ' · 已配置' : ''));
  populate('models', models.map(m => ({ ...m, id: m.model_id })), m => m.model, '自动选择');
  populate('workspaces', workspaces, w => w.name);
  byId('devices').textContent = devices.length ? devices.map(device => device.name).join('、') : '尚无已注册设备';
  if (byId('sessions').value) await showBinding(byId('sessions').value);
}

function append(text, css) {
  const item = document.createElement('article');
  item.className = css;
  item.textContent = text;
  byId('timeline').append(item);
  return item;
}

function render(event) {
  const payload = typeof event.payload === 'string' ? JSON.parse(event.payload) : event.payload;
  if (event.kind === 'message.accepted') append(payload.text, 'user');
  if (event.kind === 'assistant.final') {
    append(payload.text, 'assistant');
    status('已完成');
  }
  if (event.kind === 'device.waiting') status('等待设备执行');
  if (event.kind === 'run.failed') status(payload.error || '执行失败');
  if (event.kind === 'approval.requested') {
    const item = append('需要确认以下操作\n' + JSON.stringify(payload.requests || payload, null, 2), '');
    for (const [choice, text] of [['approve', '允许本次'], ['reject', '拒绝']]) {
      const button = document.createElement('button');
      button.textContent = text;
      handle(button, 'click', async () => {
        const decisions = Object.fromEntries((payload.requests || []).filter(request => request.request_id)
          .map(request => [request.request_id, choice]));
        await api('runs/' + event.run + '/decision', 'POST', Object.keys(decisions).length
          ? { decisions, request_seq: event.seq } : { decision: choice });
        item.replaceChildren(document.createTextNode('已提交审批'));
        status('审批已提交');
      });
      item.append(button);
    }
  }
}

async function showBinding(sid) {
  const [workspace, model] = await Promise.all([
    api('sessions/' + sid + '/workspace'), api('sessions/' + sid + '/model'),
  ]);
  if (byId('sessions').value !== sid) return;
  byId('workspaces').value = workspace.id;
  byId('models').value = model.model_id || '';
}

async function openSession() {
  stream?.abort();
  const generation = ++bindingGeneration;
  byId('timeline').replaceChildren();
  const sid = byId('sessions').value;
  if (!sid) return;
  await showBinding(sid);
  if (generation !== bindingGeneration) return;
  stream = new AbortController();
  watch(sid, stream.signal, render, () => status('正在重连会话事件'), 0, headers);
}

async function loadSessions(selected) {
  populate('sessions', await api('sessions'), s => s.id.slice(0, 8));
  if (selected) byId('sessions').value = selected;
  await openSession();
}

handle(byId('auth-mode'), 'click', () => {
  registerMode = !registerMode;
  byId('email-label').hidden = !registerMode;
  byId('identifier-label').textContent = registerMode ? '用户名' : '用户名或邮箱';
  byId('auth').elements.email.required = registerMode;
  byId('auth').querySelector('h1').textContent = registerMode ? '创建云端账号' : '登录云端';
  byId('auth-mode').textContent = registerMode ? '已有账号' : '创建账号';
});

handle(byId('auth'), 'submit', async ({ currentTarget: form }) => {
  const fields = new FormData(form);
  const password = fields.get('password');
  const identifier = fields.get('identifier');
  const account = await api('auth/' + (registerMode ? 'register' : 'login'), 'POST', registerMode
    ? { username: identifier, email: fields.get('email'), password } : { identifier, password });
  token = account.access_token;
  form.reset();
  form.hidden = true;
  byId('account').textContent = account.user.username;
  byId('workspace-app').hidden = false;
  setupDeviceLink();
  await refresh();
  await loadSessions();
});

handle(byId('credential-form'), 'submit', async ({ currentTarget: form }) => {
  await api('model-providers/' + byId('provider').value + '/credential', 'PUT', {
    api_key: new FormData(form).get('api_key'),
  });
  form.reset();
  await refresh();
  status('凭证已保存');
});
handle(byId('copy-token'), 'click', async () => {
  await navigator.clipboard.writeText(token);
  status('已复制账户令牌，请粘贴到 Device 注册提示');
});
handle(byId('refresh'), 'click', refresh);
handle(byId('create-session'), 'click', async () => loadSessions((await api('sessions', 'POST')).id));
handle(byId('sessions'), 'change', openSession);
handle(byId('workspaces'), 'change', async () => {
  const sid = byId('sessions').value;
  if (!sid) throw Error('请先创建会话');
  await api('sessions/' + sid + '/workspace', 'POST', { workspace_id: byId('workspaces').value });
  status('工作空间已绑定');
});
handle(byId('models'), 'change', async () => {
  const sid = byId('sessions').value;
  if (!sid) throw Error('请先创建会话');
  await api('sessions/' + sid + '/model', 'PUT', { model_id: byId('models').value || null });
  status('模型已设置');
});
handle(byId('message-form'), 'submit', async ({ currentTarget: form }) => {
  const sid = byId('sessions').value;
  if (!sid) throw Error('请先创建会话');
  await api('sessions/' + sid + '/messages', 'POST', {
    text: new FormData(form).get('text'), request_key: crypto.randomUUID(),
  });
  form.reset();
  status('已提交');
});
