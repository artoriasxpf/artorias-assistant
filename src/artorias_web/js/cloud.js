import { api, setAccountToken } from './api.js';

const $ = id => document.getElementById(id);
const accountToken = 'artoriasCloudAccount';
const loopback = new Set(['127.0.0.1', 'localhost', '[::1]']);

function display(id, message) {
  const node = $(id);
  node.textContent = message;
  node.hidden = !message;
}

function signOut() {
  sessionStorage.removeItem(accountToken);
  setAccountToken(null);
  location.reload();
}

async function login() {
  const dialog = $('cloudAuthDialog');
  const form = $('cloudAuthForm');
  let register = false;
  dialog.addEventListener('cancel', event => event.preventDefault());
  $('cloudAuthMode').onclick = () => {
    register = !register;
    $('cloudAuthTitle').textContent = register ? '创建 Artorias Cloud 账户' : '登录 Artorias Cloud';
    $('cloudIdentifierLabel').textContent = register ? '用户名' : '用户名或邮箱';
    $('cloudEmailField').hidden = !register;
    form.elements.email.required = register;
    if (!register) form.elements.email.value = '';
    form.elements.password.autocomplete = register ? 'new-password' : 'current-password';
    $('cloudAuthMode').textContent = register ? '返回登录' : '创建账户';
    $('cloudAuthSubmit').textContent = register ? '创建账户' : '登录';
    display('cloudAuthStatus', '');
  };
  dialog.showModal();
  return new Promise(resolve => {
    form.onsubmit = async event => {
      event.preventDefault();
      const submit = $('cloudAuthSubmit');
      if (submit.disabled) return;
      const fields = new FormData(form);
      const identifier = fields.get('identifier');
      const password = fields.get('password');
      submit.disabled = $('cloudAuthMode').disabled = true;
      display('cloudAuthStatus', '');
      try {
        const account = await api('auth/' + (register ? 'register' : 'login'), register
          ? { username: identifier, email: fields.get('email'), password } : { identifier, password });
        sessionStorage.setItem(accountToken, account.access_token);
        setAccountToken(account.access_token);
        form.reset();
        dialog.close();
        resolve(account.user);
      } catch (error) {
        display('cloudAuthStatus', error.message);
      } finally {
        submit.disabled = $('cloudAuthMode').disabled = false;
      }
    };
  });
}

function offerDeviceLink() {
  const params = new URLSearchParams(location.search);
  const rawOrigin = params.get('device_link_origin');
  const challenge = params.get('device_link_challenge');
  const state = params.get('device_link_state');
  const opener = window.opener;
  if (!rawOrigin || !opener || !/^[a-f0-9]{64}$/.test(challenge || '') || !/^[\w-]{20,128}$/.test(state || '')) return;
  let origin;
  try { origin = new URL(rawOrigin); } catch { return; }
  if (origin.origin !== rawOrigin || !loopback.has(origin.hostname) || !['http:', 'https:'].includes(origin.protocol)) return;
  const dialog = $('cloudLinkDialog');
  const button = $('confirmCloudLink');
  $('cloudLinkOrigin').textContent = '将设备连接到当前账户。请求来自本地应用 ' + origin.origin;
  dialog.addEventListener('close', () => {
    history.replaceState(null, '', location.pathname);
    window.opener = null;
  }, { once: true });
  dialog.showModal();
  button.onclick = async () => {
    button.disabled = true;
    try {
      if (opener.closed) throw Error('请从本地 Artorias 重新发起连接');
      const { ticket } = await api('devices/link', { challenge });
      opener.postMessage({ type: 'artorias-device-link', state, ticket }, origin.origin);
      display('cloudLinkStatus', '连接授权已发送，请回到本地应用选择工作空间。');
      $('cloudLinkDialog').querySelector('[method=dialog] button').textContent = '关闭';
    } catch (error) {
      display('cloudLinkStatus', error.message);
      button.disabled = false;
    }
  };
}

export async function setupCloud() {
  document.body.dataset.cloudAuth = '';
  document.title = 'Artorias Cloud';
  let user;
  const stored = sessionStorage.getItem(accountToken);
  if (stored) {
    setAccountToken(stored);
    try {
      user = await api('auth/me');
    } catch {
      sessionStorage.removeItem(accountToken);
      setAccountToken(null);
    }
  }
  user ??= await login();
  delete document.body.dataset.cloudAuth;
  $('cloudBadge').hidden = false;
  $('deviceSettings').hidden = false;
  $('cloudLogout').hidden = false;
  $('cloudLogout').title = user.username;
  $('cloudLogout').onclick = signOut;
  window.addEventListener('artorias-account-expired', signOut, { once: true });
  offerDeviceLink();
  return user;
}

export async function renderDevices() {
  const container = $('deviceList');
  const devices = await api('devices');
  if (!devices.length) {
    container.textContent = '暂无设备。在本地 Artorias 的「云端账户」连接设备并发布工作空间。';
    return;
  }
  container.replaceChildren(...devices.map(device => {
    const row = document.createElement('article');
    row.className = 'device-entry';
    const header = document.createElement('header');
    const name = document.createElement('strong');
    name.textContent = device.name;
    const status = document.createElement('span');
    status.textContent = device.online ? '在线' : '离线';
    if (device.online) status.className = 'device-online';
    header.append(name, status);
    row.append(header);
    if (device.workspaces.length) {
      const list = document.createElement('ul');
      for (const workspace of device.workspaces) {
        const item = document.createElement('li');
        item.textContent = workspace.name + ' · ' + (workspace.access === 'write' ? '读写' : '只读');
        list.append(item);
      }
      row.append(list);
    } else {
      const empty = document.createElement('p');
      empty.textContent = '尚未发布工作空间';
      row.append(empty);
    }
    return row;
  }));
}
