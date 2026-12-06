import { api } from './api.js';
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
  return providers.flatMap(p => p.models).find(m => m.model_id === id);
}
function renderSelection() {
  const active = findModel(selection.selected_model) || findModel(selection.default_model);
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
  model.replaceChildren(new Option('默认模型' + (selection.default_name ? ' · ' + selection.default_name : ''),''));
  for (const p of providers) for (const m of p.models) model.add(new Option(p.name+' / '+m.model,m.model_id));
  model.value = findModel(selection.selected_model) ? selection.selected_model : '';
  updateEffort(selection.reasoning_level);
  sessionDialog.showModal();
});
$('sessionModel').onchange = () => updateEffort();
$('sessionModelForm').onsubmit = guarded(async () => {
  const id = editingSession;
  const level = $('sessionEffort').value || null;
  const mid = $('sessionModel').value || (level ? selection.default_model : null);
  const save = $('sessionModelForm').querySelector('[type=submit], .primary');
  if (save.disabled) return;
  save.disabled = true;
  try {
    await api('sessions/'+id+'/model',{model_id:mid,reasoning_level:level});
    if (id === session) {
      Object.assign(selection,{selected_model:mid,reasoning_level:level});
      renderSelection();
    }
    sessionDialog.close();
  } finally {
    save.disabled = false;
  }
});
function tab(settings) {
  $('catalogPage').hidden = $('settingsMenu').hidden = !settings;
  $('conversation').hidden = $('homeMenu').hidden = settings;
  $('homeTab').setAttribute('aria-pressed',String(!settings));
  $('settingsTab').setAttribute('aria-pressed',String(settings));
  return refresh();
}
$('settingsTab').onclick = $('modelSettings').onclick = guarded(() => tab(true));
$('homeTab').onclick = guarded(() => tab(false));
function table(headers) {
  const grid = node('table', '');
  const head = grid.createTHead().insertRow();
  for (const label of headers) {
    const cell = node('th', label);
    cell.scope = 'col';
    head.append(cell);
  }
  return grid;
}
const protocols = {
  chat_completions: 'OpenAI Chat Completions',
  responses: 'OpenAI Responses',
  anthropic_messages: 'Anthropic Messages',
};
function addCells(row, values) {
  for (const value of values) {
    const cell = row.insertCell();
    cell.append(value instanceof Node ? value : String(value ?? '—'));
  }
}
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
    addCells(row,[toggle,p.base_url,p.masked_key || '—',
      actions(() => openProvider(p), async () => {
        if (!confirm('删除 '+p.name+' 及其全部模型？')) return;
        await api('providers/'+p.id+'/delete',{});
        expanded.delete(p.id);
        if (session) await loadSessionModels(session); else await refresh();
      })]);
    const children = node('div','');
    children.className = 'provider-models model-table-scroll';
    const add = button('＋ 添加模型', () => openModel(p,null,false));
    add.className = 'dashed';
    children.append(add, modelTable(p.models, m => actions(() => openModel(p,m,false), async () => {
      if (!confirm('删除模型 '+m.model+'？')) return;
      await api('models/'+m.model_id+'/delete',{});
      if (session) await loadSessionModels(session); else await refresh();
    })));
    detailCell.append(children);
    updateExpansion();
  }
  list.replaceChildren(grid);
}
function openProvider(p) {
  provider=p; staged=[]; pf.reset();
  pf.elements.name.value=p?.name || ''; pf.elements.base_url.value=p?.base_url || '';
  pf.elements.api_key.placeholder=p?'留空保留现有密钥':'';
  $('draftModels').hidden=Boolean(p); $('draftList').replaceChildren();
  $('providerDialog').showModal();
}
$('addProvider').onclick=()=>openProvider(null);
$('stageModel').onclick=()=>openModel(null,null,true);
pf.onsubmit=guarded(async()=>{
  const data=Object.fromEntries(new FormData(pf));
  if (!data.api_key && provider) delete data.api_key;
  if (!provider) data.models=staged;
  const saved=await api(provider?'providers/'+provider.id:'providers',data);
  if(saved.id) expanded.add(saved.id);
  $('providerDialog').close(); await refresh();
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
    await refresh();
  }
  $('modelDialog').close();
});
document.querySelectorAll('[data-close]').forEach(el=>el.onclick=()=>el.closest('dialog').close());
