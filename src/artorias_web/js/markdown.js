import MarkdownIt from './vendor/markdown-it-15.0.3.mjs';
import footnotes from './vendor/markdown-it-footnote-4.0.0.mjs';

// Model output is untrusted. Escape raw HTML and avoid automatic image requests.
const markdown = new MarkdownIt({ html: false, breaks: true }).use(footnotes).disable('image');
let replyNumber = 0;

markdown.renderer.rules.table_open = () => '<div class="markdown-table"><table>\n';
markdown.renderer.rules.table_close = () => '</table></div>\n';
markdown.renderer.rules.task_checkbox = (tokens, index) => tokens[index].meta.checked
  ? '<input class="task-checkbox" type="checkbox" aria-label="已完成" disabled checked> '
  : '<input class="task-checkbox" type="checkbox" aria-label="未完成" disabled> ';

markdown.core.ruler.after('inline', 'task_checkboxes', state => {
  const tokens = state.tokens;
  for (let index = 0; index < tokens.length - 2; index++) {
    if (tokens[index].type !== 'list_item_open' || tokens[index + 1].type !== 'paragraph_open') continue;
    const inline = tokens[index + 2];
    if (inline.type !== 'inline' || inline.children?.[0]?.type !== 'text') continue;
    const marker = /^\[([ xX])\][ \t]+/.exec(inline.content);
    if (!marker) continue;
    const checkbox = new state.Token('task_checkbox', '', 0);
    checkbox.meta = { checked: marker[1] !== ' ' };
    tokens[index].attrJoin('class', 'task-list-item');
    inline.children[0].content = inline.children[0].content.slice(marker[0].length);
    inline.children.unshift(checkbox);
  }
});

export function renderMarkdown(text) {
  return markdown.render(text, { docId: 'reply-' + ++replyNumber });
}
