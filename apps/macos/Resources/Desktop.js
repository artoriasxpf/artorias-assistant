// Runs in the local main frame. Route actions through the existing event handlers.
const byId = id => document.getElementById(id);
const style = document.createElement('style');
style.textContent = desktopCSS;
document.head.append(style);

const sessionButtons = () => [...byId('sessions').querySelectorAll('button.session')];
const sessionID = button => button.title.split(' · ').at(-1);
const avatar = byId('accountAvatar');
const login = document.createElement('button');
login.textContent = '登录云端账户';
login.className = 'primary desktop-login';
login.onclick = () => avatar.click();
byId('deviceList').after(login);

function currentPage() {
  if (byId('catalogPage').hidden) return 'home';
  return byId('devicePage').hidden ? 'models' : 'devices';
}

function publish() {
  const signedIn = !byId('accountInitial').hidden;
  login.hidden = avatar.hidden || signedIn;
  const accountName = signedIn ? avatar.title.replace(/ · 账户$/, '') : '';
  window.webkit.messageHandlers.desktop.postMessage({
    sessions: sessionButtons().map(button => ({
      id: sessionID(button), title: button.textContent,
      active: button.getAttribute('aria-current') === 'true',
    })),
    page: currentPage(),
    accountName,
    accountReady: !avatar.hidden,
    busy: !byId('cancel').hidden,
  });
}
const observer = new MutationObserver(publish);
observer.observe(byId('sessions'), { childList: true, subtree: true, attributes: true });
for (const id of ['catalogPage', 'devicePage', 'cancel', 'accountInitial']) {
  observer.observe(byId(id), { attributes: true, attributeFilter: ['hidden'] });
}

observer.observe(avatar, { attributes: true, attributeFilter: ['hidden', 'title'] });

window.artoriasAction = (action, id) => {
  if (document.querySelector('dialog[open]')) return;
  if (action === 'account') {
    if (!avatar.hidden) avatar.click();
    return;
  }
  if (action === 'devices') return byId('deviceSettings').click();
  if (action === 'models') return byId('modelSettings').click();
  byId('homeTab').click();
  if (action === 'select') sessionButtons().find(button => sessionID(button) === id)?.click();
  if (['new', 'files', 'permissions', 'changes'].includes(action)) byId(action).click();
  if (['focus', 'select', 'new'].includes(action)) byId('input').focus();
};

const empty = byId('empty');
empty.replaceChildren();
const heading = document.createElement('strong');
heading.textContent = '今天想完成什么？';
empty.append(heading);
for (const [label, prompt] of [
  ['了解项目', '请梳理当前工作区的目录结构和主要内容，先给我一份概览。'],
  ['整理文件', '请分析当前工作区的文件，给出整理建议，等我确认后再修改。'],
  ['检查代码', '请检查当前项目的代码，列出潜在问题和对应的文件位置。'],
]) {
  const button = document.createElement('button');
  button.textContent = label;
  button.onclick = () => {
    const input = byId('input');
    if (!input.value.trim()) {
      input.value = prompt;
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    input.focus();
  };
  empty.append(button);
}
byId('send').setAttribute('aria-label', '发送');
byId('send').textContent = '↑';
byId('input').rows = 2;
publish();
