// Keep the select as the form's value source. The options expand below its trigger.
const controls = new Map();

export function syncInlineSelects() {
  for (const sync of controls.values()) sync();
}

export function setupInlineSelects() {
  for (const select of document.querySelectorAll('select')) {
    const field = document.createElement('div');
    const trigger = document.createElement('button');
    const options = document.createElement('div');
    field.className = 'inline-field';
    trigger.type = 'button';
    trigger.className = 'inline-trigger';
    options.className = 'inline-options';
    options.id = select.id + '-options';
    trigger.setAttribute('aria-controls', options.id);
    const label = select.labels[0];
    const labelText = label?.textContent.trim() || select.getAttribute('aria-label');
    function sync() {
      trigger.disabled = select.disabled;
      trigger.textContent = select.selectedOptions[0]?.textContent || '请选择';
      if (labelText) trigger.setAttribute('aria-label', labelText + ' · ' + trigger.textContent);
      if (select.disabled) close();
    }
    function close() {
      options.hidden = true;
      trigger.setAttribute('aria-expanded', 'false');
    }
    close();
    const renderOptions = () => {
      options.replaceChildren(...Array.from(select.options, option => {
        const choice = document.createElement('button');
        choice.type = 'button';
        choice.disabled = option.disabled;
        choice.textContent = option.textContent;
        choice.setAttribute('aria-pressed', String(option.selected));
        choice.onclick = () => {
          select.value = option.value;
          select.dispatchEvent(new Event('change', { bubbles: true }));
          close();
          sync();
          trigger.focus();
        };
        return choice;
      }));
    };
    trigger.onclick = () => {
      if (!options.hidden) return close();
      renderOptions();
      options.hidden = false;
      trigger.setAttribute('aria-expanded', 'true');
    };
    field.addEventListener('focusout', event => {
      if (!field.contains(event.relatedTarget)) close();
    });
    field.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !options.hidden) {
        event.preventDefault();
        event.stopPropagation();
        close();
        trigger.focus();
      }
    });
    select.before(field);
    field.append(select, trigger, options);
    select.hidden = true;
    controls.set(select, sync);
    new MutationObserver(sync).observe(select, { childList: true, attributes: true, attributeFilter: ['disabled'] });
    select.addEventListener('change', sync);
    select.form?.addEventListener('reset', () => queueMicrotask(sync));
    sync();
  }

  for (const input of document.querySelectorAll('input[list]')) {
    const source = input.list;
    input.removeAttribute('list');
    const options = document.createElement('div');
    options.className = 'inline-options';
    options.hidden = true;
    const field = document.createElement('div');
    field.className = 'inline-field';
    input.before(field);
    field.append(input, options);
    function sync() {
      field.hidden = input.hidden;
      if (input.hidden || input.disabled) options.hidden = true;
    }
    controls.set(input, sync);
    sync();
    function suggest() {
      const value = input.value.toLowerCase();
      const matches = [...source.options].filter(option => option.value.toLowerCase().includes(value));
      options.replaceChildren(...matches.map(option => {
        const choice = document.createElement('button');
        choice.type = 'button';
        choice.textContent = option.value;
        choice.onclick = () => {
          input.value = option.value;
          input.dispatchEvent(new Event('input', { bubbles: true }));
          input.focus();
          options.hidden = true;
        };
        return choice;
      }));
      options.hidden = matches.length === 0;
    }
    input.addEventListener('focus', suggest);
    input.addEventListener('input', suggest);
    field.addEventListener('focusout', event => {
      if (!field.contains(event.relatedTarget)) options.hidden = true;
    });
    field.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !options.hidden) {
        event.preventDefault();
        event.stopPropagation();
        options.hidden = true;
      }
    });
  }
}
