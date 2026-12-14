// 两版配置页共享。服务选择决定执行方式，标签只控制当前编辑的字段。
const renderLinkConfigFields = (() => {
  let active = '';
  let renderPanel;
  const root = document.getElementById('tab-config');

  function selectTab(value, focus = false) {
    const tabs = root.querySelectorAll('[data-link-tab]');
    const selected = Array.from(tabs).find(tab => tab.dataset.linkTab === value);
    if (!selected) return;
    if (active !== value) {
      active = value;
      for (const tab of tabs) {
        const on = tab === selected;
        tab.classList.toggle('active', on);
        tab.setAttribute('aria-selected', String(on));
        tab.tabIndex = on ? 0 : -1;
      }
      const panel = document.getElementById('linkConfigPanel');
      panel.setAttribute('aria-labelledby', selected.id);
      panel.innerHTML = renderPanel(value);
    }
    if (focus) selected.focus();
  }

  root.addEventListener('change', e => {
    if (e.target.dataset.key === 'LINK_PROVIDER') selectTab(e.target.value);
  });
  root.addEventListener('click', e => {
    const tab = e.target.closest('[data-link-tab]');
    if (tab) selectTab(tab.dataset.linkTab);
  });
  root.addEventListener('keydown', e => {
    const tab = e.target.closest('[data-link-tab]');
    if (!tab || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
    e.preventDefault();
    const tabs = Array.from(root.querySelectorAll('[data-link-tab]'));
    let i = tabs.indexOf(tab) + (e.key === 'ArrowRight' ? 1 : -1);
    if (e.key === 'Home') i = 0;
    if (e.key === 'End') i = tabs.length - 1;
    selectTab(tabs[(i + tabs.length) % tabs.length].dataset.linkTab, true);
  });

  return function (fields, renderField, modern = false) {
    const provider = fields.find(f => f.key === 'LINK_PROVIDER');
    const choices = provider?.choices || [];
    if (!choices.length) return fields.map(renderField).join('');
    const shared = [provider];
    const groups = new Map(choices.map(c => [c.value, []]));
    for (const f of fields) {
      if (f === provider) continue;
      const owner = choices.find(c => f.key.startsWith(c.value === 'cdk' ? 'EXTRACT_LINK_' : c.value.toUpperCase() + '_'));
      if (f.key === 'EXTRACT_LINK_WORKERS' || !owner) shared.push(f);
      else groups.get(owner.value).push(f);
    }
    if (!groups.has(active)) {
      const value = CONFIG_PENDING_UPDATES.LINK_PROVIDER ?? provider.value;
      active = groups.has(value) ? value : choices[0].value;
    }
    // 两版表单的 renderField 都优先使用 CONFIG_PENDING_UPDATES，切换标签保留草稿。
    renderPanel = value => groups.get(value).map(renderField).join('');
    const grid = modern ? 'config-section-v2-body' : 'config-panel';
    return `
      <div class="${grid}" style="grid-column:1/-1">${shared.map(renderField).join('')}</div>
      <div class="${modern ? 'config-subtabs-v2' : 'config-subtabs'}" role="tablist" aria-label="提链服务配置">
        ${choices.map(({value, label}) => `
          <button type="button" role="tab" id="link-tab-${attrEsc(value)}" data-link-tab="${attrEsc(value)}"
            class="${value === active ? 'active' : ''}" aria-selected="${value === active}"
            tabindex="${value === active ? 0 : -1}" aria-controls="linkConfigPanel">${esc(label)}</button>`).join('')}
      </div>
      <div class="${grid}" style="grid-column:1/-1" id="linkConfigPanel" role="tabpanel"
           aria-labelledby="link-tab-${attrEsc(active)}">${renderPanel(active)}</div>`;
  };
})();
