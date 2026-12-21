// 新旧版配置页共享的「一条龙」渠道子标签渲染器；后续新增一条龙子渠道只需添加 ONE_STOP_<NAME>_ 配置项与 choices。
const renderOneStopConfigFields = (() => {
  let active = '';
  let renderPanel;
  const root = document.getElementById('tab-config');

  function selectTab(value, focus = false) {
    if (!root) return;
    const tabs = root.querySelectorAll('[data-onestop-tab]');
    const selected = Array.from(tabs).find(tab => tab.dataset.onestopTab === value);
    if (!selected) return;
    if (active !== value) {
      active = value;
      for (const tab of tabs) {
        const on = tab === selected;
        tab.classList.toggle('active', on);
        tab.setAttribute('aria-selected', String(on));
        tab.tabIndex = on ? 0 : -1;
      }
      const panel = document.getElementById('oneStopConfigPanel');
      if (panel) {
        panel.setAttribute('aria-labelledby', selected.id);
        panel.innerHTML = renderPanel(value);
      }
    }
    if (focus) selected.focus();
  }

  if (root) {
    root.addEventListener('change', e => {
      if (e.target.dataset.key === 'ONE_STOP_PROVIDER') selectTab(e.target.value);
    });
    root.addEventListener('click', e => {
      const tab = e.target.closest('[data-onestop-tab]');
      if (tab) selectTab(tab.dataset.onestopTab);
    });
    root.addEventListener('keydown', e => {
      const tab = e.target.closest('[data-onestop-tab]');
      if (!tab || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
      e.preventDefault();
      const tabs = Array.from(root.querySelectorAll('[data-onestop-tab]'));
      let i = tabs.indexOf(tab) + (e.key === 'ArrowRight' ? 1 : -1);
      if (e.key === 'Home') i = 0;
      if (e.key === 'End') i = tabs.length - 1;
      selectTab(tabs[(i + tabs.length) % tabs.length].dataset.onestopTab, true);
    });
  }

  window.testOneStopProviderStatus = async function (btn, providerName) {
    const out = btn && btn.nextElementSibling;
    if (!out) return;
    btn.disabled = true;
    out.hidden = false;
    out.textContent = '正在查询远端余额与在途状态（请确保已先点击「保存」）…';
    try {
      const data = await api(`/api/one-stop/status?include_remote=1&provider=${encodeURIComponent(providerName || '')}`);
      if (data.remote_error) {
        out.textContent = '查询失败：' + data.remote_error;
        return;
      }
      const bal = data.remote_balance || {};
      const sum = data.remote_summary || {};
      const lines = [
        `渠道：${data.provider_label || data.provider || ''}（${data.api_version_label || data.api_version || ''}）`,
        `余额：${bal.display_text || '未知'}`,
        `远端在途：${sum.in_flight_count ?? 0}（等待提交 ${sum.stages?.waiting_submission ?? 0} / 提链 ${sum.stages?.extracting ?? 0} / 待扫码 ${sum.stages?.ready ?? 0} / 扫码中 ${sum.stages?.scanning ?? 0} / 待到账 ${sum.stages?.awaiting_credit ?? 0} / 确认中 ${sum.stages?.confirming ?? 0} / 结算中 ${sum.stages?.settling ?? 0}）`,
        `整卡累计：成功 ${sum.succeeded ?? 0} · 失败 ${sum.failed ?? 0} · 总计 ${sum.total ?? 0}`,
      ];
      out.textContent = lines.join('\n');
    } catch (err) {
      out.textContent = '查询异常：' + (err && err.message ? err.message : String(err));
    } finally {
      btn.disabled = false;
    }
  };

  return function (fields, renderField, modern = false) {
    const provider = fields.find(f => f.key === 'ONE_STOP_PROVIDER');
    const choices = provider?.choices || [];
    if (!choices.length) return fields.map(renderField).join('');
    const shared = [provider];
    const groups = new Map(choices.map(c => [c.value, []]));
    for (const f of fields) {
      if (f === provider) continue;
      const owner = choices.find(c => f.key.startsWith('ONE_STOP_' + c.value.toUpperCase() + '_'));
      if (!owner) shared.push(f);
      else groups.get(owner.value).push(f);
    }
    if (!groups.has(active)) {
      const value = CONFIG_PENDING_UPDATES.ONE_STOP_PROVIDER ?? provider.value;
      active = groups.has(value) ? value : choices[0].value;
    }
    renderPanel = value => {
      const body = (groups.get(value) || []).map(renderField).join('');
      const testTool = `<div style="grid-column:1/-1;margin-top:4px"><button type="button" class="btn" onclick="testOneStopProviderStatus(this, '${attrEsc(value)}')">测试连接 / 查询远端余额与在途（需先保存）</button><pre style="white-space:pre-wrap;margin-top:8px;padding:10px;border-radius:8px;background:var(--soft,#f7f9fc);border:1px solid var(--line,#d9e2ec);font-size:12px" hidden></pre></div>`;
      return body + testTool;
    };
    const grid = modern ? 'config-section-v2-body' : 'config-panel';
    return `
      <div class="${grid}" style="grid-column:1/-1">${shared.map(renderField).join('')}</div>
      <div class="${modern ? 'config-subtabs-v2' : 'config-subtabs'}" role="tablist" aria-label="一条龙渠道配置">
        ${choices.map(({value, label}) => `
          <button type="button" role="tab" id="onestop-tab-${attrEsc(value)}" data-onestop-tab="${attrEsc(value)}"
            class="${value === active ? 'active' : ''}" aria-selected="${value === active}"
            tabindex="${value === active ? 0 : -1}" aria-controls="oneStopConfigPanel">${esc(label)}</button>`).join('')}
      </div>
      <div class="${grid}" style="grid-column:1/-1" id="oneStopConfigPanel" role="tabpanel"
           aria-labelledby="onestop-tab-${attrEsc(active)}">${renderPanel(active)}</div>`;
  };
})();
