import { renderMarkdown } from './markdown.js';

const diagramFrames = new WeakMap();
window.addEventListener('message', event => {
  if (event.origin !== 'null' || event.data?.type !== 'artorias-diagram-result') return;
  diagramFrames.get(event.source)?.(event.data);
});

function codeToolbar(language, source) {
  const toolbar = document.createElement('div');
  toolbar.className = 'reply-code-toolbar';
  const label = document.createElement('span');
  label.textContent = language || '纯文本';
  const copy = document.createElement('button');
  copy.type = 'button';
  copy.textContent = '复制';
  copy.setAttribute('aria-label', '复制' + (language ? ' ' + language : '') + '代码');
  let reset;
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(source);
      copy.textContent = '已复制';
    } catch {
      copy.textContent = '复制失败';
    }
    clearTimeout(reset);
    reset = setTimeout(() => { copy.textContent = '复制'; }, 1800);
  });
  toolbar.append(label, copy);
  return toolbar;
}

async function highlightCode(code, source, language) {
  if (!language || source.length > 20000) return;
  try {
    const { default: highlighter } = await import('./vendor/highlight-11.12.0.mjs');
    if (highlighter.getLanguage(language)) {
      code.innerHTML = highlighter.highlight(source, { language, ignoreIllegals: true }).value;
    }
  } catch {
    // Keep the original escaped text when the highlighter cannot render it.
  }
}

function showDiagram(block, pre, source) {
  const note = document.createElement('p');
  note.className = 'reply-diagram-note';
  note.setAttribute('role', 'status');
  note.textContent = '正在绘制图表…';
  const details = document.createElement('details');
  details.className = 'reply-diagram-source';
  const summary = document.createElement('summary');
  summary.textContent = '查看 Mermaid 源码';
  details.append(summary, pre);

  const frame = document.createElement('iframe');
  frame.className = 'reply-diagram-frame';
  frame.title = 'Mermaid 图表';
  frame.loading = 'lazy';
  frame.setAttribute('sandbox', 'allow-scripts');
  frame.src = '/static/diagrams/mermaid.html';
  frame.addEventListener('load', () => {
    const renderer = frame.contentWindow;
    const failed = () => {
      diagramFrames.delete(renderer);
      frame.remove();
      note.textContent = '图表无法显示，已展开源码。';
      details.open = true;
    };
    const timeout = setTimeout(failed, 12000);
    diagramFrames.set(renderer, result => {
      clearTimeout(timeout);
      if (!Number.isFinite(result.height) || result.height <= 0) {
        failed();
        return;
      }
      frame.style.height = Math.min(result.height, 520) + 'px';
      note.hidden = true;
    });
    renderer.postMessage({ type: 'artorias-render-diagram', source }, '*');
  }, { once: true });
  block.append(note, frame, details);
}

export function showReplyMarkdown(container, text) {
  container.innerHTML = renderMarkdown(text);
  for (const code of container.querySelectorAll('pre > code')) {
    const pre = code.parentElement;
    const language = Array.from(code.classList).find(name => name.startsWith('language-'))?.slice(9);
    const source = code.textContent;
    const block = document.createElement('div');
    block.className = 'reply-code';
    block.append(codeToolbar(language, source));
    pre.replaceWith(block);
    if (language?.toLowerCase() === 'mermaid') {
      showDiagram(block, pre, source);
    } else {
      block.append(pre);
      highlightCode(code, source, language?.toLowerCase());
    }
  }
}
