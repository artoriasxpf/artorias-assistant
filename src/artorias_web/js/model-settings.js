import { api, isCloud } from './api.js';
import { canManageModelCatalog, renderDevices } from './cloud.js';
import { addCells, table } from './catalog-table.js';
import { syncInlineSelects } from './inline-select.js';

const $ = id => document.getElementById(id);
const pf = $('providerForm'), mf = $('modelForm');
let providers = [], provider, currentModel, staged = [], staging, session, selection = {};
const expanded = new Set();
const levels = ['none','minimal','low','medium','high','xhigh','max'];
function node(tag, text) {
  const el = document.createElement(tag);
  el.textContent = text;
  return el;
}
function guarded(action) {
  return async event => {
    event?.preventDefault();
    try { await action(); } catch (error) { window.alert(error.message); }
  };
}
function button(text, action) {
  const el = node('button',text);
  el.type = 'button';
  el.onclick = guarded(action);
  return el;
}
async function refresh() {
  providers = await api('providers');
  renderList();
  renderSelection();
}
export async function loadSessionModels(id) {
  session = id;
  selection = {};
  $('sessionModelButton').disabled = true;
  const [row] = await Promise.all([api('sessions/'+id+'/model'), refresh()]);
  if (session !== id) return;
  selection = row;
  $('sessionModelButton').disabled = false;
  renderSelection();
}
const effortLabel = level => level === 'none' ? '关闭思考' : level || '默认思考';
function findModel(id) {
  for (const p of providers) {
    const model = p.models.find(m => m.model_id === id);
    if (model && !modelBlockers(p, model).length) return model;
  }
}
function modelBlockers(provider, model) {
  const blockers = [];
  if (!(isCloud() ? provider.configured : provider.masked_key))
    blockers.push(isCloud() ? '缺少个人 Provider API Key' : '缺少 Provider API Key');
  if (!provider.base_url) blockers.push('缺少 Provider Base URL');
  if (!model.context_window_tokens || !model.max_output_tokens) blockers.push('缺少上下文窗口或最大输出配置');
  if (isCloud() && !['json_object', 'json_schema'].includes(model.body_mode))
    blockers.push('模型未启用云端规划所需的结构化输出');
  return blockers;
}
function renderSelection() {
  const active = findModel(selection.selected_model || selection.default_model);
  if (!active) {
    $('sessionModelButton').textContent = '配置会话模型';
    return;
  }
  $('sessionModelButton').textContent = (active?.model || selection.default_name || '默认模型')
    + ' · ' + effortLabel(active?.reasoning_levels.includes(selection.reasoning_level) ? selection.reasoning_level : null);
}
function updateEffort(level = '') {
  const active = findModel($('sessionModel').value || selection.default_model);
  const effort = $('sessionEffort');
  effort.replaceChildren(new Option('默认思考',''));
  if (active?.supports_reasoning) for (const value of active.reasoning_levels) {
    effort.add(new Option(effortLabel(value),value));
  }
  effort.value = active?.reasoning_levels.includes(level) ? level : '';
  $('sessionEffortField').hidden = effort.options.length === 1;
  syncInlineSelects();
}
const sessionDialog = $('sessionModelDialog');
let editingSession;
$('sessionModelButton').onclick = guarded(async () => {
  const id = session;
  await loadSessionModels(id);
  if (id !== session) return;
  editingSession = id;
  const model = $('sessionModel');
  const options = [];
  const blockers = new Set();
  for (const p of providers) for (const m of p.models) {
    const reasons = modelBlockers(p, m);
    if (reasons.length) reasons.forEach(reason => blockers.add(reason));
    else options.push(new Option(p.name+' / '+m.model,m.model_id));
  }
  const hasModels = options.length > 0;
  const defaultModel = findModel(selection.default_model);
  model.replaceChildren(...options);
  if (defaultModel || !hasModels)
    model.prepend(new Option(defaultModel ? '默认模型 · ' + defaultModel.model : '暂无可选模型', ''));
  const selected = options.some(option => option.value === selection.selected_model);
  model.value = selected ? selection.selected_model : model.options[0].value;
  model.disabled = !hasModels;
  $('sessionModelSave').disabled = !hasModels;
  $('sessionModelSettings').hidden = hasModels;
  $('sessionModelHint').textContent = hasModels
    ? selection.selected_model && !selected
      ? '当前模型已不可用，请重新选择。'
      : '设置仅用于当前会话，从下一次 agent loop 开始生效。'
    : blockers.size ? '待完善的配置：' + [...blockers].join('、') + '。' : '模型目录中还没有可选模型。';
  updateEffort(selected ? selection.reasoning_level : '');
  sessionDialog.showModal();
});
$('sessionModelSettings').onclick = guarded(async () => {
  sessionDialog.close();
  await openPage('models');
});
$('sessionModel').onchange = () => updateEffort();
$('sessionModelForm').onsubmit = guarded(async () => {
  const id = editingSession;
  const level = $('sessionEffort').value || null;
  const mid = $('sessionModel').value || (level ? selection.default_model : null);
  const save = $('sessionModelSave');
  if (save.disabled) return;
  save.disabled = true;
  try {
    await api('sessions/'+id+'/model',{model_id:mid,reasoning_level:level}, undefined, isCloud() ? 'PUT' : 'POST');
    if (id === session) {
      Object.assign(selection,{selected_model:mid,reasoning_level:level});
      renderSelection();
    }
    sessionDialog.close();
  } finally {
    save.disabled = false;
  }
});
function currentPage() {
  const page = location.hash.slice(1);
  return page === 'models' || page === 'devices' ? page : 'home';
}

export function restorePage() {
  return showPage(currentPage());
}

function openPage(page) {
  const target = page === 'home' ? location.pathname + location.search : '#' + page;
  history.replaceState(null, '', target);
  return showPage(page);
}

function showPage(page) {
  const settings = page !== 'home';
  const devices = page === 'devices';
  $('catalogPage').hidden = $('settingsMenu').hidden = !settings;
  $('conversation').hidden = $('homeMenu').hidden = settings;
  $('homeTab').setAttribute('aria-pressed',String(!settings));
  $('settingsTab').setAttribute('aria-pressed',String(settings));
  $('settingsTitle').textContent = devices ? '设备管理' : '模型设置';
  $('providerList').hidden = devices;
  $('devicePage').hidden = $('refreshDevices').hidden = !devices;
  $('addProvider').hidden = !canManageModelCatalog() || devices;
  $('modelSettings').setAttribute('aria-current', devices ? 'false' : 'page');
  $('deviceSettings').setAttribute('aria-current', devices ? 'page' : 'false');
  if (devices) return renderDevices();
  if (settings) return refresh();
}
$('settingsTab').onclick = $('modelSettings').onclick = guarded(() => openPage('models'));
$('homeTab').onclick = guarded(() => openPage('home'));
$('deviceSettings').onclick = guarded(() => openPage('devices'));
$('refreshDevices').onclick = guarded(renderDevices);
const protocols = {
  chat_completions: 'OpenAI Chat Completions',
  responses: 'OpenAI Responses',
  anthropic_messages: 'Anthropic Messages',
};
function actions(edit, remove) {
  const group = node('div', '');
  group.className = 'catalog-actions';
  const removeButton = button('删除', remove);
  removeButton.className = 'danger';
  group.append(button('编辑', edit), removeButton);
  return group;
}
function modelTable(models, controls) {
  const headers = ['模型 ID','接口协议','上下文窗口','最大输出','支持推理','推理档位','正文结构化','工具参数约束'];
  if (controls) headers.push('操作');
  const grid = table(headers);
  const body = grid.createTBody();
  for (const m of models) {
    const values = [m.model, protocols[m.protocol], m.context_window_tokens, m.max_output_tokens,
      m.supports_reasoning ? '是' : '否', m.reasoning_levels.map(effortLabel).join('、') || '—',
      m.body_mode === 'none' ? '不支持' : m.body_mode, m.tool_mode === 'none' ? '不支持' : m.tool_mode];
    if (controls) values.push(controls(m));
    addCells(body.insertRow(), values);
  }
  return grid;
}
function renderList() {
  const list = $('providerList');
  const grid = table(['Provider','Base URL','API Key','操作']);
  grid.className = 'provider-table';
  const body = grid.createTBody();
  const canManage = canManageModelCatalog();
  for (const p of providers) {
    const row = body.insertRow();
    const detail = body.insertRow();
    const detailCell = detail.insertCell();
    detailCell.colSpan = 4;
    detailCell.className = 'provider-detail';
    const marker = node('span', '');
    marker.className = 'provider-marker';
    marker.setAttribute('aria-hidden','true');
    const toggle = button('', () => {
      if (expanded.has(p.id)) expanded.delete(p.id); else expanded.add(p.id);
      updateExpansion();
    });
    toggle.append(marker, document.createTextNode(p.name));
    toggle.className = 'provider-name';
    detail.id = 'provider-models-' + p.id;
    toggle.setAttribute('aria-controls', detail.id);
    function updateExpansion() {
      const open = expanded.has(p.id);
      detail.hidden = !open;
      marker.textContent = open ? '▾' : '▸';
      toggle.setAttribute('aria-expanded',String(open));
    }
    row.className = 'provider-row';
    row.onclick = event => {
      if (!event.target.closest('button') && !window.getSelection()?.toString()) toggle.click();
    };
    let controls;
    if (canManage) {
      controls = actions(() => openProvider(p), async () => {
        if (!confirm('删除 '+p.name+' 及其全部模型？')) return;
        await api('providers/'+p.id+'/delete',{});
        expanded.delete(p.id);
        if (session) await loadSessionModels(session); else await refresh();
      });
    }
    if (isCloud()) {
      const keyButton = button(p.configured ? '更新 Key' : '配置 Key', () => openCloudCredential(p));
      if (controls) controls.prepend(keyButton);
      else controls = keyButton;
    }
    addCells(row, [toggle, p.base_url, isCloud() ? (p.configured ? '已配置' : '未配置') : p.masked_key || '—',
      controls]);
    const children = node('div','');
    children.className = 'provider-models model-table-scroll';
    const add = button('＋ 添加模型', () => openModel(p,null,false));
    add.className = 'dashed';
    if (!canManage) children.append(modelTable(p.models));
    else children.append(add, modelTable(p.models, m => actions(() => openModel(p,m,false), async () => {
      if (!confirm('删除模型 '+m.model+'？')) return;
      await api('models/'+m.model_id+'/delete',{});
      if (session) await loadSessionModels(session); else await refresh();
    })));
    detailCell.append(children);
    updateExpansion();
  }
  list.replaceChildren(grid);
}
const credentialForm = $('cloudCredentialForm');
const credentialDialog = $('cloudCredentialDialog');
let credentialProvider;
function openCloudCredential(current) {
  credentialProvider = current;
  credentialForm.reset();
  $('cloudCredentialTitle').textContent = current.name + ' API Key';
  $('cloudCredentialUrl').textContent = current.base_url;
  $('cloudCredentialStatus').hidden = true;
  credentialDialog.showModal();
}
credentialForm.onsubmit = async event => {
  event.preventDefault();
  const submit = credentialForm.querySelector('[type=submit]');
  if (submit.disabled) return;
  submit.disabled = true;
  try {
    await api('model-providers/' + encodeURIComponent(credentialProvider.id) + '/credential',
      { api_key: credentialForm.elements.api_key.value, base_url: credentialProvider.base_url }, undefined, 'PUT');
    credentialForm.reset();
    credentialDialog.close();
    if (session) await loadSessionModels(session); else await refresh();
  } catch (error) {
    $('cloudCredentialStatus').textContent = error.message;
    $('cloudCredentialStatus').hidden = false;
  } finally {
    submit.disabled = false;
  }
};
function openProvider(p) {
  provider=p; staged=[]; pf.reset();
  pf.elements.name.value=p?.name || ''; pf.elements.base_url.value=p?.base_url || '';
  $('providerKeyField').hidden = pf.elements.api_key.disabled = isCloud();
  pf.elements.api_key.placeholder=p?'留空保留现有密钥':'';
  $('draftModels').hidden=Boolean(p); $('draftList').replaceChildren();
  $('providerDialog').showModal();
}
$('addProvider').onclick=()=>openProvider(null);
$('stageModel').onclick=()=>openModel(null,null,true);
pf.onsubmit=guarded(async()=>{
  const data=Object.fromEntries(new FormData(pf));
  if (isCloud() && provider && data.base_url !== provider.base_url
      && !confirm('更改 Base URL 会清除该 Provider 下已保存的个人 API Key，用户需要重新配置。继续保存？')) return;
  if (!data.api_key && provider) delete data.api_key;
  if (!provider) data.models=staged;
  const saved=await api(provider?'providers/'+provider.id:'providers',data);
  if(saved.id) expanded.add(saved.id);
  $('providerDialog').close();
  if (session) await loadSessionModels(session); else await refresh();
});
function choices(selected) {
  const group=$('effortChoices');
  group.querySelectorAll('label').forEach(el=>el.remove());
  group.hidden=!mf.elements.supports_reasoning.checked;
  const allowed=mf.elements.model.value.startsWith('deepseek-')?['none','low','high','max']:
    levels.filter(l=>mf.elements.protocol.value!=='anthropic_messages'||l!=='minimal');
  for (const l of allowed) {
    const label=node('label',''), input=document.createElement('input');
    input.type='checkbox'; input.name='level'; input.value=l; input.checked=selected.includes(l);
    label.append(input,l); group.append(label);
  }
}
function openModel(p,m,draft) {
  provider=p; currentModel=m; staging=draft; mf.reset();
  if(m) for(const [key,value] of Object.entries(m)) {
    const field=mf.elements.namedItem(key);
    if(field?.type==='checkbox') field.checked=Boolean(value);
    else if(field) field.value=value;
  }
  choices(m?.reasoning_levels || []);
  syncInlineSelects();
  $('modelDialog').showModal();
}
for(const field of ['supports_reasoning','protocol','model']) mf.elements[field].onchange=()=>choices(new FormData(mf).getAll('level'));
mf.onsubmit=guarded(async()=>{
  const data=new FormData(mf), m=Object.fromEntries(data);
  delete m.level;
  m.supports_reasoning=mf.elements.supports_reasoning.checked;
  m.reasoning_levels=m.supports_reasoning?data.getAll('level'):[];
  if(staging) {
    staged.push(m);
    $('draftList').replaceChildren(modelTable(staged));
  } else {
    await api(currentModel?'models/'+currentModel.model_id:'providers/'+provider.id+'/models',m);
    if (session) await loadSessionModels(session); else await refresh();
  }
  $('modelDialog').close();
});
document.querySelectorAll('[data-close]').forEach(el=>el.onclick=()=>el.closest('dialog').close());
