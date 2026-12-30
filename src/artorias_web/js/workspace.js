import { api, isCloud } from './api.js';
import { syncInlineSelects } from './inline-select.js';

const $ = id => document.getElementById(id);

export async function showWorkspace(sessionId, current) {
  const workspace = await api(`sessions/${sessionId}/workspace`);
  if (sessionId !== current()) return;
  const button = $('workspace');
  const location = workspace.kind === 'device_fs' ? (isCloud() ? '设备' : '本机') : '云端';
  button.textContent = `工作空间 · ${location} · ${isCloud() ? workspace.name : workspace.root}`;
  button.title = button.textContent;
  button.disabled = false;
}

export function setupWorkspace(current, handle, nativePicker) {
  const dialog = $('workspaceDialog');
  const kind = $('spaceKind');
  const local = $('localRoot');
  const manual = $('manualRoot');
  const cloud = $('cloudRoot');
  const published = $('publishedWorkspace');
  let spaces, sessionId, publishDirectory;
  let useManual = !nativePicker;
  let devices = [];
  let busy = false;
  $('localWorkspaceFields').hidden = isCloud();
  $('publishedWorkspaceFields').hidden = !isCloud();
  const directoryInput = () => useManual ? manual : local;

  function updateDialog() {
    if (isCloud()) {
      const selected = spaces.find(item => item.id === published.value);
      const device = devices.find(item => item.device_id === selected?.location_id);
      const scope = device?.workspaces.find(item => item.id === selected?.id);
      $('workspaceHint').textContent = device
        ? `${device.online ? '设备在线' : '设备离线'} · ${scope?.access === 'write' ? '读写' : '只读'}`
        : '在本地 Artorias 的「设置 → 设备管理」绑定设备并发布工作空间。';
      $('saveWorkspace').disabled = busy || !selected;
      syncInlineSelects();
      return;
    }
    const isLocal = kind.value === 'device_fs';
    $('localDirectory').hidden = !isLocal || useManual;
    manual.hidden = !isLocal || !useManual;
    $('toggleWorkspacePath').hidden = !isLocal || !nativePicker;
    $('toggleWorkspacePath').textContent = useManual ? '返回目录列表' : '输入路径';
    cloud.hidden = isLocal;
    $('spaceRootLabel').htmlFor = isLocal ? directoryInput().id : 'cloudRoot';
    $('workspaceHint').textContent = isLocal
      ? (useManual ? '输入本机文件夹的绝对路径。' : '选择已有目录，或点击「浏览…」选择本机文件夹。')
      : '输入云端逻辑目录，例如 personal/reports。';
    syncInlineSelects();
    $('saveWorkspace').disabled = busy || !(isLocal ? directoryInput().value.trim() : cloud.value.trim());
  }

  function showError(message) {
    $('workspaceError').textContent = message;
    $('workspaceError').hidden = !message;
  }

  async function withDialogAction(action) {
    if (busy) return;
    busy = true;
    const controls = [local, manual, cloud, published, $('workspaceAccess'), $('pickFolder'), $('toggleWorkspacePath'), $('closeWorkspace')];
    kind.disabled = true;
    for (const control of controls) control.disabled = true;
    updateDialog();
    showError('');
    try {
      await action();
    } catch (error) {
      showError(error.message);
    } finally {
      busy = false;
      for (const control of controls) control.disabled = false;
      kind.disabled = Boolean(publishDirectory);
      updateDialog();
    }
  }

  function fillDirectories(available) {
    spaces = available;
    useManual = !nativePicker;
    local.replaceChildren(new Option('请选择文件夹', ''));
    $('localRoots').replaceChildren();
    $('cloudRoots').replaceChildren();
    for (const workspace of spaces) {
      if (workspace.kind === 'device_fs') {
        local.add(new Option(workspace.root, workspace.root));
        $('localRoots').append(new Option(workspace.root, workspace.root));
      } else $('cloudRoots').append(new Option(workspace.root, workspace.root));
    }
    manual.value = '';
    cloud.value = '';
  }

  $('workspace').onclick = handle(async () => {
    const id = current();
    const [available, selected, registered] = await Promise.all([
      api('workspaces'), api(`sessions/${id}/workspace`), isCloud() ? api('devices') : [],
    ]);
    if (id !== current() || dialog.open) return;
    sessionId = id;
    spaces = available;
    publishDirectory = undefined;
    $('workspaceTitle').textContent = '选择工作空间';
    $('saveWorkspace').textContent = '使用此目录';
    $('workspaceAccessLabel').textContent = '此会话的目录权限';
    kind.disabled = false;
    if (isCloud()) {
      devices = registered;
      published.replaceChildren(...spaces.map(space => {
        const label = devices.find(item => item.device_id === space.location_id)?.name || '云端';
        return new Option(`${label} / ${space.name}`, space.id);
      }));
      published.value = selected.id;
      showError('');
      updateDialog();
      dialog.showModal();
      return;
    }
    fillDirectories(available);
    kind.value = selected.kind;
    $('workspaceAccess').value = selected.access || 'write';
    directoryInput().value = selected.kind === 'device_fs' ? selected.root : '';
    cloud.value = selected.kind === 'cloud_storage' ? selected.root : '';
    showError('');
    updateDialog();
    dialog.showModal();
  });

  kind.onchange = local.onchange = manual.oninput = cloud.oninput = updateDialog;
  published.onchange = updateDialog;
  $('closeWorkspace').onclick = () => dialog.close();
  dialog.oncancel = event => { if (busy) event.preventDefault(); };
  $('toggleWorkspacePath').onclick = () => {
    if (useManual) {
      if ([...local.options].some(option => option.value === manual.value)) local.value = manual.value;
    } else {
      manual.value = local.value;
    }
    useManual = !useManual;
    showError('');
    updateDialog();
    if (useManual) manual.focus();
  };
  $('pickFolder').onclick = () => withDialogAction(async () => {
    let root;
    try {
      ({ root } = await api('workspaces/pick-folder', {}));
    } catch (error) {
      manual.value = local.value;
      useManual = true;
      throw error;
    }
    if (!root) return;
    if (![...local.options].some(option => option.value === root)) local.add(new Option(root, root));
    local.value = root;
  });
  $('workspaceForm').onsubmit = event => {
    event.preventDefault();
    void withDialogAction(async () => {
      let workspaceId = published.value;
      if (!isCloud()) {
        const isLocal = kind.value === 'device_fs';
        const root = isLocal ? (useManual ? manual.value.trim() : local.value) : cloud.value.trim().replace(/^\/+|\/+$/g, '');
        if (isLocal && !root.startsWith('/')) throw Error('请选择或输入本机绝对路径');
        if (!root) throw Error('请选择或输入文件夹');
        if (publishDirectory) {
          await publishDirectory({ root, access: $('workspaceAccess').value });
          dialog.close();
          return;
        }
        const existing = spaces.find(space => space.kind === kind.value && space.root === root);
        const workspace = existing ?? await api('workspaces', {
          kind: kind.value, root, persistent: false, name: root.split('/').filter(Boolean).pop() || root,
        });
        workspaceId = workspace.id;
      }
      const binding = { workspace_id: workspaceId };
      if (!isCloud()) binding.access = $('workspaceAccess').value;
      await api(`sessions/${sessionId}/workspace`, binding);
      await showWorkspace(sessionId, current);
      dialog.close();
    });
  };

  function openPanel(title, empty) {
    $('projectTitle').textContent = title;
    $('panel').replaceChildren();
    if (empty) $('panel').textContent = empty;
    if (!$('projectDialog').open) $('projectDialog').showModal();
  }

  $('files').onclick = handle(async () => {
    const id = current();
    if (!id) return;
    const files = await api(`sessions/${id}/files`);
    if (id !== current()) return;
    openPanel('项目文件', files.length ? '' : '工作空间内暂无文件。');
    const pre = document.createElement('pre');
    for (const file of files) {
      const button = document.createElement('button');
      button.textContent = file.path;
      button.onclick = handle(async () => {
        const result = await api(`sessions/${id}/file?path=${encodeURIComponent(file.path)}`);
        if (id === current()) pre.textContent = result.content;
      });
      $('panel').append(button);
    }
    $('panel').append(pre);
  });
  $('permissions').onclick = handle(async () => {
    const id = current();
    if (!id) return;
    const grants = await api(`sessions/${id}/permissions`);
    if (id !== current()) return;
    openPanel('会话权限', grants.length ? '' : '此会话暂无单独授权。');
    for (const grant of grants) {
      const row = document.createElement('p');
      const command = grant.rule_json ? JSON.parse(grant.rule_json).request : null;
      const target = command ? [command.path, ...command.args].join(' ') : grant.root;
      row.textContent = grant.resource_kind === 'browser'
        ? `浏览器 · ${target} · 任务 ${grant.source_task_id} `
        : `${grant.action} · ${target} `;
      const button = document.createElement('button');
      button.textContent = '撤销';
      button.onclick = handle(async () => {
        await api(`sessions/${id}/permissions/${grant.id}/revoke`, {});
        row.remove();
      });
      row.append(button);
      $('panel').append(row);
    }
  });

  $('changes').onclick = handle(async () => {
    const id = current();
    if (!id) return;
    const changes = await api(`sessions/${id}/changes`);
    if (id !== current()) return;
    openPanel('变更记录', changes.length ? '' : '暂无变更。');
    for (const change of changes) {
      const paragraph = document.createElement('p');
      paragraph.textContent = `${change.path} ${change.id.slice(0, 8)} `;
      const button = document.createElement('button');
      button.textContent = '撤销';
      button.onclick = handle(async () => {
        await api(`sessions/${id}/changes/${change.id}/revert`, {});
        button.disabled = true;
      });
      paragraph.append(button);
      $('panel').append(paragraph);
    }
  });

  return async onPublish => {
    const available = await api('workspaces');
    if (dialog.open) return;
    publishDirectory = onPublish;
    fillDirectories(available);
    kind.value = 'device_fs';
    kind.disabled = true;
    $('workspaceTitle').textContent = '发布本机工作空间';
    $('workspaceAccessLabel').textContent = '发布权限';
    $('workspaceAccess').value = 'read';
    $('saveWorkspace').textContent = '发布目录';
    showError('');
    updateDialog();
    dialog.showModal();
  };
}
