import { api } from './api.js';

export function setupCloudAccount() {
  const get = id => document.getElementById(id);
  const button = get('cloudAccount');
  if (!button) return;
  const dialog = get('cloudAccountDialog');
  const connectForm = get('cloudConnectForm');
  const notice = get('cloudAccountStatus');
  let view;
  let pairing;
  let busy = false;
  let poll;

  function render(current, fillAddresses = false) {
    view = current;
    if (fillAddresses) {
      connectForm.elements.api_url.value = current.api_url;
      connectForm.elements.gateway_url.value = current.gateway_url;
    }
    get('cloudDeviceActions').hidden = !current.user;
    get('cloudLogin').textContent = current.user ? '重新连接云端账号' : '到云端登录并连接此 Mac';
    get('cloudPathField').hidden = current.native_picker;
    get('cloudDeviceState').textContent = current.user
      ? current.user.username + ' · ' + (current.online ? '设备已连接' : current.running ? '正在连接 Gateway' : '设备连接已停止')
      : '';
    get('cloudDeviceError').textContent = current.error || '';
    get('cloudConnectionToggle').textContent = current.running ? '停止设备连接' : '启动设备连接';
    get('openCloudAgent').href = current.api_url;
    get('cloudWorkspaces').replaceChildren(...current.workspaces.map(workspace => {
      const item = document.createElement('li');
      item.textContent = workspace.name + ' · ' + (workspace.access === 'read' ? '只读' : '读写')
        + (workspace.published === false ? ' · 待同步' : '');
      item.title = workspace.root;
      return item;
    }));
    button.textContent = current.online ? '云端账户 · 已连接' : '云端账户';
  }

  async function run(action) {
    if (busy) return;
    busy = true;
    notice.textContent = '';
    try { await action(); } catch (error) { notice.textContent = error.message; } finally { busy = false; }
  }

  // Only a local app instance exposes this route.
  api('cloud-device').then(current => {
    render(current, true);
    button.hidden = false;
  }).catch(() => {});
  button.onclick = () => {
    render(view, true);
    dialog.showModal();
    poll = setInterval(() => {
      if (!busy) api('cloud-device').then(current => {
        if (!busy && dialog.open) render(current);
      }).catch(() => {});
    }, 1500);
  };
  dialog.addEventListener('close', () => clearInterval(poll));

  connectForm.onsubmit = event => {
    event.preventDefault();
    if (busy) return;
    const popup = window.open('about:blank', '_blank', 'popup,width=620,height=720');
    if (!popup) {
      notice.textContent = '浏览器拦截了云端登录窗口，请允许弹窗后重试。';
      return;
    }
    run(async () => {
      try {
        const result = await api('cloud-device/begin', Object.fromEntries(new FormData(connectForm)));
        pairing = { ...result, origin: new URL(result.url).origin, popup };
        popup.location.replace(result.url);
        notice.textContent = '请在云端页面登录并确认连接此设备。';
      } catch (error) {
        popup.close();
        throw error;
      }
    });
  };

  window.addEventListener('message', event => {
    if (!pairing || event.source !== pairing.popup || event.origin !== pairing.origin
        || event.data?.type !== 'artorias-device-link' || event.data.state !== pairing.state) return;
    run(async () => {
      try {
        render(await api('cloud-device/complete', { state: event.data.state, ticket: event.data.ticket }), true);
        notice.textContent = '设备已注册。现在可以选择要发布到云端的工作空间。';
      } finally {
        pairing = undefined;
      }
    });
  });

  get('cloudPublishForm').onsubmit = event => {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const root = values.get('root')?.trim();
    run(async () => {
      if (!view.native_picker && !root) throw Error('请填写本机目录');
      render(await api('cloud-device/workspace', { access: values.get('access'), root: root || null }));
    });
  };
  get('cloudConnectionToggle').onclick = () => run(async () => {
    render(await api('cloud-device/' + (view.running ? 'stop' : 'start'), {}));
  });
}
