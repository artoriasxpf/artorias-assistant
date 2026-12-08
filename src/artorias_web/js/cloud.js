import { api, isCloud, setAccountToken } from './api.js';
import { addCells, table } from './catalog-table.js';
import { syncInlineSelects } from './inline-select.js';

const $ = id => document.getElementById(id);
const accountTokenKey = 'artoriasCloudAccount';
const expanded = new Set();
let user;
let localDevice;
let renderRequest = 0;

function display(id, message) {
  const element = $(id);
  element.textContent = message || '';
  element.hidden = !message;
}

function showAvatar() {
  const avatar = $('accountAvatar');
  const label = user ? user.username + ' · 账户' : '登录云端账户';
  avatar.title = label;
  avatar.setAttribute('aria-label', label);
  const initial = Array.from(user?.username || user?.id || '')[0];
  $('accountInitial').textContent = initial?.toLocaleUpperCase() || '';
  $('accountInitial').hidden = !user;
  $('accountIcon').hidden = Boolean(user);
}

function setUser(account) {
  user = account;
  renderRequest++;
  expanded.clear();
  localDevice = undefined;
  $('deviceList').replaceChildren();
  showAvatar();
}

function clearCloudSession() {
  sessionStorage.removeItem(accountTokenKey);
  setAccountToken(null);
  location.reload();
}

function setupLogout() {
  const dialog = $('accountLogoutDialog');
  const button = $('confirmAccountLogout');
  button.onclick = async () => {
    if (button.disabled) return;
    button.disabled = true;
    try {
      if (isCloud()) {
        clearCloudSession();
        return;
      }
      await api('cloud-account/logout', {});
      setUser(null);
      dialog.close();
      if (!$('devicePage').hidden) await renderDevices();
    } catch (error) {
      display('accountLogoutStatus', error.message);
    } finally {
      button.disabled = false;
    }
  };
  return () => {
    $('accountLogoutMessage').textContent = '退出 ' + user.username + ' 的云端账户？';
    display('accountLogoutStatus', '');
    dialog.showModal();
  };
}

function setupAuthForm(cloud, onLogin) {
  const form = $('cloudAuthForm');
  const submit = $('cloudAuthSubmit');
  const toggle = $('cloudAuthMode');
  const cancel = $('cloudAuthCancel');
  const dialog = $('localAuthDialog');
  let register = false;

  function update(mode) {
    register = mode;
    form.reset();
    $('cloudAuthTitle').textContent = mode ? '注册账户' : cloud ? '登录' : '登录云端账户';
    $('cloudIdentifierLabel').textContent = mode ? '用户名' : cloud ? '邮箱' : '用户名或邮箱';
    form.elements.identifier.type = cloud && !mode ? 'email' : 'text';
    $('cloudEmailField').hidden = !mode;
    form.elements.email.required = mode;
    form.elements.password.autocomplete = mode ? 'new-password' : 'current-password';
    toggle.textContent = mode ? '返回登录' : '注册';
    submit.textContent = mode ? '注册' : '登录';
    display('cloudAuthStatus', '');
  }

  if (!cloud) {
    dialog.append(form);
    cancel.hidden = false;
    cancel.onclick = () => dialog.close();
    dialog.addEventListener('cancel', event => { if (submit.disabled) event.preventDefault(); });
  }
  toggle.onclick = () => update(!register);
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const fields = new FormData(form);
    const identifier = fields.get('identifier').trim();
    const password = fields.get('password');
    const email = fields.get('email')?.trim();
    submit.disabled = toggle.disabled = cancel.disabled = true;
    display('cloudAuthStatus', '');
    try {
      const action = register ? 'register' : 'login';
      const account = await api((cloud ? 'auth/' : 'cloud-account/') + action, register
        ? { username: identifier, email, password } : { identifier, password });
      if (register && !cloud) {
        update(false);
        form.elements.identifier.value = email;
        form.elements.password.focus();
        display('cloudAuthStatus', '注册成功，请登录。');
        return;
      }
      form.reset();
      if (!cloud) dialog.close();
      onLogin(account);
    } catch (error) {
      display('cloudAuthStatus', error.message);
    } finally {
      submit.disabled = toggle.disabled = cancel.disabled = false;
    }
  };
  update(false);
  return () => {
    update(false);
    dialog.showModal();
  };
}

export async function setupAccount() {
  const cloud = isCloud();
  const avatar = $('accountAvatar');
  const openLogout = setupLogout();
  let signedIn;
  const cloudLogin = new Promise(resolve => { signedIn = resolve; });
  const openLogin = setupAuthForm(cloud, account => {
    setUser(account.user);
    if (cloud) {
      sessionStorage.setItem(accountTokenKey, account.access_token);
      setAccountToken(account.access_token);
      signedIn(user);
    } else if (!$('devicePage').hidden) {
      void renderDevices();
    }
  });
  avatar.onclick = () => { if (user) openLogout(); else if (!cloud) openLogin(); };

  if (cloud) {
    document.body.dataset.cloudAuth = '';
    document.title = 'Artorias Cloud';
    const token = sessionStorage.getItem(accountTokenKey);
    if (token) {
      setAccountToken(token);
      try {
        setUser(await api('auth/me'));
      } catch {
        sessionStorage.removeItem(accountTokenKey);
        setAccountToken(null);
      }
    }
    if (!user) {
      $('cloudAuthPage').hidden = false;
      await cloudLogin;
      $('cloudAuthPage').hidden = true;
    }
    delete document.body.dataset.cloudAuth;
    $('cloudBadge').hidden = false;
    window.addEventListener('artorias-account-expired', clearCloudSession, { once: true });
  } else {
    try {
      setUser((await api('cloud-account')).user);
    } catch {
      setUser(null);
    }
    setupLocalDeviceActions();
  }
  avatar.hidden = false;
  showAvatar();
  return user;
}

function deviceTable(devices) {
  const grid = table(['设备', '绑定状态', '连接状态']);
  grid.className = 'provider-table device-table';
  const body = grid.createTBody();
  for (const device of devices) {
    const row = body.insertRow();
    row.className = 'provider-row';
    const detail = body.insertRow();
    detail.id = 'device-workspaces-' + device.device_id;
    const contents = detail.insertCell();
    contents.colSpan = 3;
    contents.className = 'provider-detail';
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'provider-name';
    toggle.setAttribute('aria-controls', detail.id);
    const marker = document.createElement('span');
    marker.className = 'provider-marker';
    marker.setAttribute('aria-hidden', 'true');
    toggle.append(marker, document.createTextNode(device.name));
    function reflect() {
      const open = expanded.has(device.device_id);
      marker.textContent = open ? '▾' : '▸';
      toggle.setAttribute('aria-expanded', String(open));
      detail.hidden = !open;
    }
    toggle.onclick = () => {
      if (expanded.has(device.device_id)) expanded.delete(device.device_id); else expanded.add(device.device_id);
      reflect();
    };
    row.onclick = event => {
      if (!event.target.closest('button') && !window.getSelection()?.toString()) toggle.click();
    };
    const online = document.createElement('span');
    online.className = device.online ? 'device-online' : 'device-offline';
    online.textContent = device.online ? '在线' : '离线';
    addCells(row, [toggle, device.device_id === localDevice?.location_id ? '已绑定 · 此设备' : '已绑定', online]);
    const inner = document.createElement('div');
    inner.className = 'provider-models model-table-scroll';
    if (device.workspaces.length) {
      const workspaces = table(['工作空间', '发布权限']);
      const records = workspaces.createTBody();
      for (const workspace of device.workspaces) {
        addCells(records.insertRow(), [workspace.name, workspace.access === 'write' ? '读写' : '只读']);
      }
      inner.append(workspaces);
    } else {
      inner.textContent = '尚未发布工作空间';
    }
    contents.append(inner);
    reflect();
  }
  return grid;
}

function localControls() {
  const controls = $('localDeviceControls');
  controls.hidden = isCloud() || !user;
  if (controls.hidden) return;
  const status = localDevice || {};
  $('bindLocalDevice').hidden = Boolean(status.location_id);
  $('publishLocalWorkspace').hidden = $('localDeviceConnection').hidden = !status.location_id;
  $('localDeviceConnection').textContent = status.running ? '停止设备连接' : '启动设备连接';
  $('localDeviceState').textContent = !status.location_id
    ? '此设备尚未绑定'
    : status.online ? '此设备已绑定 · 在线' : status.running ? '此设备已绑定 · 正在连接' : '此设备已绑定 · 离线';
}

export async function renderDevices() {
  const target = $('deviceList');
  const request = ++renderRequest;
  localControls();
  display('deviceStatus', '');
  if (!user) {
    target.textContent = '登录云端账户后可查看已绑定设备。';
    return;
  }
  try {
    const response = await api(isCloud() ? 'devices' : 'cloud-account/devices');
    if (request !== renderRequest) return;
    localDevice = response.local;
    localControls();
    const devices = isCloud() ? response : response.devices;
    if (devices.length) target.replaceChildren(deviceTable(devices));
    else target.textContent = '此账户还没有绑定设备。';
    display('deviceStatus', localDevice?.error);
  } catch (error) {
    if (request !== renderRequest) return;
    if (!isCloud() && error.status === 401) {
      setUser(null);
      return renderDevices();
    }
    display('deviceStatus', error.message);
  }
}

function setupLocalDeviceActions() {
  const form = $('cloudPublishForm');
  const dialog = $('publishWorkspaceDialog');
  function action(button, path, body = {}) {
    return async () => {
      if (button.disabled) return;
      button.disabled = true;
      try {
        await api('cloud-account/devices/' + path, body);
        await renderDevices();
      } catch (error) {
        if (error.status === 401) {
          setUser(null);
          await renderDevices();
        } else {
          display('deviceStatus', error.message);
        }
      } finally {
        button.disabled = false;
      }
    };
  }
  const bind = $('bindLocalDevice');
  bind.onclick = action(bind, 'bind');
  const connection = $('localDeviceConnection');
  connection.onclick = () => action(connection, localDevice?.running ? 'stop' : 'start')();
  $('publishLocalWorkspace').onclick = () => {
    form.reset();
    $('cloudPathField').hidden = localDevice.native_picker;
    form.elements.root.required = !localDevice.native_picker;
    display('publishWorkspaceStatus', '');
    syncInlineSelects();
    dialog.showModal();
  };
  const publish = form.querySelector('[type=submit]');
  dialog.addEventListener('cancel', event => { if (publish.disabled) event.preventDefault(); });
  form.onsubmit = async event => {
    event.preventDefault();
    if (publish.disabled) return;
    publish.disabled = true;
    const cancel = form.querySelector('[data-close]');
    cancel.disabled = true;
    const values = new FormData(form);
    try {
      await api('cloud-account/devices/workspace', { access: values.get('access'), root: values.get('root')?.trim() || null });
      dialog.close();
      await renderDevices();
    } catch (error) {
      if (error.status === 401) {
        dialog.close();
        setUser(null);
        await renderDevices();
      } else {
        display('publishWorkspaceStatus', error.message);
      }
    } finally {
      publish.disabled = cancel.disabled = false;
    }
  };
}
