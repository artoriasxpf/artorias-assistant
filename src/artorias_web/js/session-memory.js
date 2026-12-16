export function setupMemory(session, api) {
  const get = id => document.getElementById(id);
  const dialog = get('memoryDialog');
  const status = dialog.querySelector('p');
  const list = get('memoryTopics');
  const pageSize = 20;
  let path, offset = 0, generation = 0, mergeSource = null;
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
  function draw({summary, next_offset: nextOffset}) {
    list.replaceChildren();
    status.textContent = summary ? '版本 ' + summary.version + ' · 已覆盖 ' + summary.covered_ordinal + ' 轮' :
      '暂无摘要。近期对话和未达到提取阈值的消息仍保留在历史中。';
    for (const item of summary?.session_constraints || summary?.entries || []) {
      node(list, 'p', item.text);
      sources(list, item.message_ids);
    }
    const topics = summary?.topics || [];
    if (mergeSource) {
      const selection = node(list, 'p', '待并入话题 · ' + mergeSource.title);
      button(selection, '取消选择', () => { mergeSource = null; draw({summary, next_offset: nextOffset}); });
    }
    for (const t of topics) {
      const card = node(list, 'article');
      const edit = async (action, fields = {}) => {
        const current = ++generation;
        await api(path + '/edit', {
          action, version:summary.version, topic_id:t.topic_id, ack_only:true, ...fields,
        });
        if (current === generation) {
          if (action === 'merge_topic' || (action === 'delete_topic' && mergeSource?.id === t.topic_id)) mergeSource = null;
          await refresh();
        }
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
      button(card, '选为待并入话题', () => {
        mergeSource = {id:t.topic_id, title:t.title};
        draw({summary, next_offset: nextOffset});
      });
      if (mergeSource && mergeSource.id !== t.topic_id) {
        button(card, '并入当前话题', () => confirm('保留当前标题和概述，合并条目和证据？') &&
          edit('merge_topic', {source_id:mergeSource.id}));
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
    if (offset || nextOffset != null) {
      const controls = node(list, 'nav');
      controls.setAttribute('aria-label', '话题分页');
      if (offset) button(controls, '上一页', () => refresh(Math.max(0, offset - pageSize)));
      node(controls, 'span', '第 ' + (Math.floor(offset / pageSize) + 1) + ' 页');
      if (nextOffset != null) button(controls, '下一页', () => refresh(nextOffset));
    }
  }
  async function refresh(position = offset) {
    const current = ++generation;
    list.replaceChildren();
    status.textContent = '读取中…';
    const result = await api(path + '?offset=' + position + '&limit=' + pageSize);
    if (current !== generation) return;
    offset = position;
    if (offset && !result.summary?.topics?.length) return refresh(Math.max(0, offset - pageSize));
    draw(result);
  }
  get('memoryOpen').onclick = get('memorySettings').onclick = safe(async () => {
    dialog.showModal();
    list.replaceChildren();
    get('memoryRebuild').disabled = get('memoryRefresh').disabled = !session();
    if (!session()) { status.textContent = '请先选择会话。'; return; }
    path = 'sessions/' + encodeURIComponent(session()) + '/memory';
    mergeSource = null;
    await refresh(0);
  });
  get('memoryRefresh').onclick = safe(refresh);
  get('memoryClose').onclick = () => dialog.close();
  get('memoryRebuild').onclick = safe(async () => {
    if (!confirm('重建会清空现有摘要和手动编辑，并从已提交的对话重新提取。确认继续？')) return;
    await api(path + '/rebuild', {});
    generation++;
    offset = 0;
    mergeSource = null;
    list.replaceChildren();
    status.textContent = '重建已排队，请稍后刷新。';
  });
}
