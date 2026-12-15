export function setupMemory(session, api) {
  const get = id => document.getElementById(id);
  const dialog = get('memoryDialog');
  const status = dialog.querySelector('p');
  const list = get('memoryTopics');
  let path, generation = 0;
  const node = (parent, tag, text = '') => {
    const el = document.createElement(tag);
    el.textContent = text;
    parent.append(el);
    return el;
  };
  const safe = fn => async () => {
    try { await fn(); } catch (error) { status.textContent = error.message; }
  };
  function button(parent, text, fn) {
    node(parent, 'button', text).onclick = safe(fn);
  }
  function sources(parent, ids) {
    if (!ids?.length) return;
    const details = node(parent, 'details');
    node(details, 'summary', '关联原文 · ' + ids.length);
    const output = document.createElement('pre');
    ids.forEach((id, i) => button(details, '消息 ' + (i + 1), async () => {
      const row = await api(path + '/messages/' + encodeURIComponent(id));
      output.textContent = [row.role, row.created_at, row.content].join('\n');
    }));
    details.append(output);
  }
  function draw(summary) {
    list.replaceChildren();
    status.textContent = summary ? '版本 ' + summary.version + ' · 已覆盖 ' + summary.covered_ordinal + ' 轮' :
      '暂无摘要。近期对话和未达到提取阈值的消息仍保留在历史中。';
    for (const item of summary?.session_constraints || summary?.entries || []) {
      node(list, 'p', item.text);
      sources(list, item.message_ids);
    }
    const topics = summary?.topics || [];
    for (const t of [...topics].reverse()) {
      const card = node(list, 'article');
      const edit = async (action, fields = {}) => {
        const current = ++generation;
        const result = await api(path + '/edit', {action, version:summary.version, topic_id:t.topic_id, ...fields});
        if (current === generation) draw(result.summary);
      };
      node(card, 'h3', t.title);
      node(card, 'small', [t.started_at, t.updated_at].map(v => v ? new Date(v).toLocaleString() : '时间未知').join(' — '));
      node(card, 'p', t.overview);
      sources(card, t.message_ids);
      button(card, '编辑话题', () => {
        const title = prompt('标题', t.title)?.trim();
        const overview = title && prompt('概述', t.overview)?.trim();
        if (overview) return edit('edit_topic', {title, overview});
      });
      button(card, '删除话题', () => confirm('删除此话题及所有条目？原始对话会保留。') && edit('delete_topic'));
      if (topics.length > 1) {
        const select = node(card, 'select');
        select.setAttribute('aria-label', '选择要并入的话题');
        node(select, 'option', '选择要并入的话题').value = '';
        for (const other of topics) if (other !== t) node(select, 'option', other.title).value = other.topic_id;
        button(card, '并入当前话题', () => select.value && confirm('保留当前标题和概述，合并条目和证据？') &&
          edit('merge_topic', {source_id:select.value}));
      }
      for (const item of t.items) {
        node(card, 'p', item.text);
        node(card, 'small', item.kind + ' · ' + item.status);
        button(card, '编辑条目', () => {
          const text = prompt('条目内容', item.text)?.trim();
          if (text) return edit('edit_item', {item_id:item.item_id, text});
        });
        button(card, '删除条目', () => confirm('删除这条记录？') && edit('delete_item', {item_id:item.item_id}));
        sources(card, item.message_ids);
      }
    }
  }
  async function refresh() {
    const current = ++generation;
    list.replaceChildren();
    status.textContent = '读取中…';
    const result = await api(path);
    if (current === generation) draw(result.summary);
  }
  get('memoryOpen').onclick = get('memorySettings').onclick = safe(async () => {
    dialog.showModal();
    list.replaceChildren();
    get('memoryRebuild').disabled = get('memoryRefresh').disabled = !session();
    if (!session()) { status.textContent = '请先选择会话。'; return; }
    path = 'sessions/' + encodeURIComponent(session()) + '/memory';
    await refresh();
  });
  get('memoryRefresh').onclick = safe(refresh);
  get('memoryClose').onclick = () => dialog.close();
  get('memoryRebuild').onclick = safe(async () => {
    if (!confirm('重建会清空现有摘要和手动编辑，并从已提交的对话重新提取。确认继续？')) return;
    await api(path + '/rebuild', {});
    generation++;
    list.replaceChildren();
    status.textContent = '重建已排队，请稍后刷新。';
  });
}
