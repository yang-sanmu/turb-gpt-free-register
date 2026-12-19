const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const inspectionHtml = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');

// 1) Markup & query wiring checks
assert.match(indexHtml, /id="btnPaidDateFilterAccountsV2"/);
assert.match(indexHtml, /id="paidFromAccountsV2"/);
assert.match(indexHtml, /id="paidToAccountsV2"/);
assert.match(indexHtml, /&paid_from=\$\{encodeURIComponent\(paidFrom\)\}&paid_to=\$\{encodeURIComponent\(paidTo\)\}/);

// 2) Verify bindDateFilterPanel supports range, open-start, revert-on-outside-click, and clear
const bindFnSource = indexHtml.match(/function bindDateFilterPanel\([\s\S]*?\n\}\n\nfunction copySelectedAccountEmails/)[0]
  .replace(/\n\nfunction copySelectedAccountEmails$/, '');

function makeButton(attrs = {}) {
  const listeners = new Map();
  const cls = new Set();
  return {
    dataset: { ...attrs },
    textContent: '',
    value: '',
    classList: {
      add: c => cls.add(c),
      remove: c => cls.delete(c),
      toggle: (c, on) => (on ? cls.add(c) : cls.delete(c)),
      contains: c => cls.has(c),
    },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    trigger(ev, eventObj = { stopPropagation() {} }) {
      for (const fn of listeners.get(ev) || []) fn(eventObj);
    },
  };
}

function createPanelHarness(options = {}) {
  const wrapCls = new Set();
  const wrap = {
    classList: {
      add: c => wrapCls.add(c),
      remove: c => wrapCls.delete(c),
      contains: c => wrapCls.has(c),
    },
  };
  const btn = makeButton();
  const fromInput = { value: '' };
  const toInput = { value: '' };
  const docListeners = [];
  let dateButtons = [];
  let quickButtons = [];

  const panel = {
    _html: '',
    closest: sel => (sel === '.acc-v2-date-select' ? wrap : null),
    set innerHTML(html) {
      this._html = html;
      dateButtons = [...html.matchAll(/data-date="(\d{4}-\d{2}-\d{2})" data-other="(\d)"/g)]
        .map(m => makeButton({ date: m[1], other: m[2] }));
      quickButtons = [...html.matchAll(/data-quick-date="([^"]+)"/g)]
        .map(m => makeButton({ quickDate: m[1] }));
    },
    get innerHTML() { return this._html; },
    querySelectorAll(sel) {
      if (sel === '[data-date]') return dateButtons;
      if (sel === '[data-quick-date]') return quickButtons;
      return [];
    },
  };

  const elements = {
    btnPaid: btn,
    panelPaid: panel,
    fromPaid: fromInput,
    toPaid: toInput,
  };
  const applied = [];
  const ctx = vm.createContext({
    document: {
      getElementById: id => elements[id] || null,
      querySelectorAll: () => [],
      addEventListener: (ev, fn) => { if (ev === 'click') docListeners.push(fn); },
    },
  });
  vm.runInContext(bindFnSource, ctx);
  const ctrl = ctx.bindDateFilterPanel({
    btnId: 'btnPaid',
    panelId: 'panelPaid',
    fromId: 'fromPaid',
    toId: 'toPaid',
    onApply: () => applied.push({ from: fromInput.value, to: toInput.value }),
    ...options,
  });

  return {
    btn, panel, fromInput, toInput, wrap, applied, ctrl,
    findDate: ds => dateButtons.find(b => b.dataset.date === ds && b.dataset.other === '0'),
    findQuick: key => quickButtons.find(b => b.dataset.quickDate === key),
    clickOutside: () => docListeners.forEach(fn => fn({ target: { closest: () => null } })),
  };
}

const h = createPanelHarness({
  defaultLabel: '💳 支付日期',
  icon: '💳',
  allowOpenStart: true,
  beforeDays: [3, 5],
});
assert.equal(h.btn.textContent, '💳 支付日期');
assert.equal(h.btn.classList.contains('is-active'), false);

// Open & pick a closed range
h.btn.trigger('click');
assert.equal(h.wrap.classList.contains('open'), true);
const allDates = [...h.panel.innerHTML.matchAll(/data-date="(\d{4}-\d{2}-\d{2})" data-other="0"/g)].map(m => m[1]);
const d1 = allDates[4];
const d2 = allDates[8];
h.findDate(d1).trigger('click');
assert.ok(h.findQuick('from-start'), 'single selection should expose 仅起始日起 button');
h.findDate(d2).trigger('click');
assert.equal(h.fromInput.value, d1);
assert.equal(h.toInput.value, d2);
assert.equal(h.btn.textContent, `💳 ${d1} ~ ${d2}`);
assert.equal(h.btn.classList.contains('is-active'), true);
assert.deepEqual(h.applied, [{ from: d1, to: d2 }]);

// Open & pick start only, verify hidden inputs stay at previous committed range before confirm, click outside -> reverts without applying
h.btn.trigger('click');
h.findDate(allDates[10]).trigger('click');
assert.equal(h.fromInput.value, d1);
assert.equal(h.toInput.value, d2);
h.clickOutside();
assert.equal(h.fromInput.value, d1);
assert.equal(h.toInput.value, d2);
assert.equal(h.applied.length, 1);

// Open & pick start only, click 仅起始日起 -> applies open-ended start filter
h.btn.trigger('click');
const d3 = allDates[6];
h.findDate(d3).trigger('click');
h.findQuick('from-start').trigger('click');
assert.equal(h.fromInput.value, d3);
assert.equal(h.toInput.value, '');
assert.equal(h.btn.textContent, `💳 ${d3} 起`);
assert.deepEqual(h.applied[1], { from: d3, to: '' });

// Click 3天前 / 5天前 -> sets paid_from='', paid_to=today-N (<= N days ago)
const fmtLocal = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
for (const days of [3, 5]) {
  const expectedEnd = new Date();
  expectedEnd.setDate(expectedEnd.getDate() - days);
  const expStr = fmtLocal(expectedEnd);
  h.btn.trigger('click');
  const qb = h.findQuick(`before-${days}`);
  assert.ok(qb, `before-${days} quick button should exist`);
  qb.trigger('click');
  assert.equal(h.fromInput.value, '');
  assert.equal(h.toInput.value, expStr);
  assert.equal(h.btn.textContent, `💳 截至 ${expStr}`);
  assert.equal(h.btn.classList.contains('is-active'), true);
}

// Click 清空 -> clears filter
h.btn.trigger('click');
h.findQuick('clear').trigger('click');
assert.equal(h.fromInput.value, '');
assert.equal(h.toInput.value, '');
assert.equal(h.btn.textContent, '💳 支付日期');
assert.equal(h.btn.classList.contains('is-active'), false);
assert.deepEqual(h.applied[h.applied.length - 1], { from: '', to: '' });

// 2b) Default bindDateFilterPanel (used by accounts & codex 日期筛选) exposes 3天前 / 5天前
for (const btnId of ['btnDateFilterAccountsV2', 'btnDateFilterCodexV2']) {
  const m = indexHtml.match(new RegExp(`bindDateFilterPanel\\(\\{\\s*btnId:\\s*'${btnId}'[\\s\\S]*?\\n\\s*\\}\\);`));
  assert.ok(m, `${btnId} should be bound via bindDateFilterPanel`);
  assert.doesNotMatch(m[0], /beforeDays\s*:\s*\[\s*\]/, `${btnId} should inherit default beforeDays`);
}
const dh = createPanelHarness();
assert.equal(dh.btn.textContent, '📅 日期筛选');
let lastExpStr = '';
for (const days of [3, 5]) {
  const expectedEnd = new Date();
  expectedEnd.setDate(expectedEnd.getDate() - days);
  lastExpStr = fmtLocal(expectedEnd);
  dh.btn.trigger('click');
  assert.match(dh.panel.innerHTML, new RegExp(`data-quick-date="before-${days}"[^>]*>${days}天前</button>`));
  const qb = dh.findQuick(`before-${days}`);
  assert.ok(qb, `default panel should expose before-${days}`);
  qb.trigger('click');
  assert.equal(dh.fromInput.value, '');
  assert.equal(dh.toInput.value, lastExpStr);
  assert.equal(dh.btn.textContent, `📅 截至 ${lastExpStr}`);
  assert.equal(dh.btn.classList.contains('is-active'), true);
}
assert.equal(dh.applied.length, 2);
// Partial click followed by outside click restores the open-ended cutoff
dh.btn.trigger('click');
dh.findDate(allDates[10]).trigger('click');
assert.equal(dh.findQuick('from-start'), undefined, 'default panel should not expose 仅起始日起');
dh.clickOutside();
assert.equal(dh.fromInput.value, '');
assert.equal(dh.toInput.value, lastExpStr);
assert.equal(dh.btn.textContent, `📅 截至 ${lastExpStr}`);
assert.equal(dh.applied.length, 2);
// Clear resets default panel
dh.btn.trigger('click');
dh.findQuick('clear').trigger('click');
assert.equal(dh.fromInput.value, '');
assert.equal(dh.toInput.value, '');
assert.equal(dh.btn.textContent, '📅 日期筛选');
assert.equal(dh.btn.classList.contains('is-active'), false);
// Explicit empty beforeDays still disables those buttons
const noBefore = createPanelHarness({ beforeDays: [] });
noBefore.btn.trigger('click');
assert.equal(noBefore.findQuick('before-3'), undefined);
assert.equal(noBefore.findQuick('before-5'), undefined);

// 3) Verify _planCell displays estimated payment time and source tooltip
const planHelpersSource = indexHtml.match(/function _fmtPlanTime\([\s\S]*?\nfunction _planAction\(/)[0]
  .replace(/\nfunction _planAction\($/, '');
const planCtx = vm.createContext({
  esc: v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
});
vm.runInContext(planHelpersSource, planCtx);

const paidHtml = planCtx._planCell({
  current_plan_type: 'plus',
  billing_period: 'monthly',
  plan_expires_at: '2027-01-13T20:45:47+00:00',
  plan_renews_at: '2027-01-13T14:45:47+00:00',
  plan_paid_at: '2026-12-13T22:45:47',
  plan_paid_at_source: 'billing_cycle',
});
assert.match(paidHtml, /支付 2026-12-13 22:45/);
assert.match(paidHtml, /推算支付: 2026-12-13 22:45（周期反推）/);

const extractPaidHtml = planCtx._planCell({
  current_plan_type: 'plus',
  plan_paid_at: '2026-12-11T18:30:00',
  plan_paid_at_source: 'extract_link',
});
assert.match(extractPaidHtml, /推算支付: 2026-12-11 18:30（提链时间）/);

// 4) Verify account_inspections.html passes paid_from/paid_to when set
const inspScript = inspectionHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
const elements = new Map();
function el(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', open: false, disabled: false, textContent: '', innerHTML: '',
    querySelector() { return null; }, closest() { return this; },
    classList: { contains() { return false; } }, showModal() {}, close() {},
  });
  return elements.get(id);
}
const inspCtx = vm.createContext({
  document: { hidden: false, getElementById: el },
  SHOW_ARCHIVED_ACCOUNTS: false,
  AbortController,
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  ACCOUNT_SELECTED: new Set(),
  setTimeout() { return 1; }, clearTimeout() {}, setInterval() {},
  showToast() {}, loadAccounts() {}, loadSummary() {},
  esc: v => String(v ?? ''),
  getAccountsQuery: () => '',
  getAccountsPlanFilter: () => 'plus',
  getAccountsCodexFilter: () => '',
  getAccountsTotpFilter: () => '',
  getAccountsPaidDateFilter: () => ({ paid_from: '2026-12-08', paid_to: '2026-12-14' }),
  api: () => Promise.resolve({ ok: true, active: null, total: 0, items: [], total_count: 2 }),
});
vm.runInContext(inspScript, inspCtx);
el('inspectionWorkers').value = '4';
vm.runInContext("startAccountInspection('plan')", inspCtx);
el('inspectionSelectionScope').value = 'filtered';
const opts = JSON.parse(vm.runInContext('JSON.stringify(inspectionSelectionOptions())', inspCtx));
assert.equal(opts.filters.paid_from, '2026-12-08');
assert.equal(opts.filters.paid_to, '2026-12-14');

console.log('支付日期筛选 UI 测试全部通过：范围选择、仅起始日起、清空、取消还原、套餐列展示及巡检透传。');
