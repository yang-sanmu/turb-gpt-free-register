const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const dialogHtml = fs.readFileSync('webui/templates/account_sale_status_dialog.html', 'utf8');
const inspectionHtml = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');
const extractHtml = fs.readFileSync('webui/templates/extract_link_batch.html', 'utf8');
const otpDialogHtml = fs.readFileSync('webui/templates/otp_gateway_dialog.html', 'utf8');

// 1) Unified sale status dropdown markup: single dropdown, default strictly unlisted, autocomplete="off", NO empty option
const saleSelectMatch = indexHtml.match(/<select id="saleStatusFilterV2"[^>]*>([\s\S]*?)<\/select>/);
assert.ok(saleSelectMatch, 'saleStatusFilterV2 should exist');
assert.match(saleSelectMatch[0], /autocomplete="off"/);
assert.doesNotMatch(saleSelectMatch[1], /<option[^>]*value=""/);
assert.match(saleSelectMatch[1], /^\s*<option value="unlisted" selected>销售状态：未上架<\/option>/);
assert.match(saleSelectMatch[1], /<option value="listed">销售状态：已上架<\/option>/);
assert.match(saleSelectMatch[1], /<option value="unsold">销售状态：未售（含已上架）<\/option>/);
assert.match(saleSelectMatch[1], /<option value="sold">销售状态：已售<\/option>/);
assert.match(saleSelectMatch[1], /<option value="all">销售状态：全部<\/option>/);

// 2) Unified single column, colspan=14, toolbar buttons, template includes
assert.match(indexHtml, /<col class="col-sale-status">/);
assert.match(indexHtml, /<th class="col-sale-status">销售状态<\/th>/);
assert.match(indexHtml, /<td class="col-sale-status">\$\{typeof renderSaleStatusCellV2 === 'function'/);
assert.match(indexHtml, /colspan="14"/);
assert.match(indexHtml, /id="btnWzypAutoListV2"[^>]*disabled[^>]*>自动上架卡网<\/button>/);
assert.match(indexHtml, /id="btnMarkSelectedSoldV2"[^>]*disabled[^>]*>批量已售<\/button>/);
assert.match(indexHtml, /id="btnMarkSelectedListedV2"[^>]*disabled[^>]*>批量已上架<\/button>/);
assert.match(indexHtml, /id="btnPasteMarkSoldV2"[^>]*>粘贴标记已售<\/button>/);
assert.match(indexHtml, /id="btnPasteMarkListedV2"[^>]*>粘贴标记已上架<\/button>/);
assert.match(indexHtml, /\{% include 'account_sale_status_dialog\.html' %\}/);

// 3) Query forwarding in loadAccounts and pollAccountPlanStatuses
const saleUrlMatches = indexHtml.match(/&sale_status=\$\{encodeURIComponent\(saleStatus\)\}/g) || [];
assert.equal(saleUrlMatches.length, 2, 'loadAccounts and pollAccountPlanStatuses should both pass sale_status');

// 4) Companion template forwarding still supported via compat getters
for (const [name, src] of [
  ['account_inspections.html', inspectionHtml],
  ['extract_link_batch.html', extractHtml],
  ['otp_gateway_dialog.html', otpDialogHtml],
]) {
  assert.match(src, /getAccountsSoldFilter/, `${name} should forward sold_status`);
  assert.match(src, /getAccountsListedFilter/, `${name} should forward listed_status`);
}

// 5) Distinct dialogs, [hidden] guard & CSS regression checks
assert.match(dialogHtml, /<dialog id="saleStatusConfirmDialog"/);
assert.match(dialogHtml, /<dialog id="pasteMarkSoldDialog"/);
assert.match(dialogHtml, /<dialog id="pasteMarkListedDialog"/);
assert.match(dialogHtml, /\.ss-dialog \[hidden\]\s*\{\s*display:\s*none !important;\s*\}/);
assert.match(dialogHtml, /\.ss-check input\[type="checkbox"\]\s*\{[\s\S]*?width:\s*15px;[\s\S]*?min-height:\s*0;/);
assert.match(dialogHtml, /main\s*\{\s*grid-template-columns:\s*minmax\(0,\s*1fr\);\s*\}/);
assert.match(dialogHtml, /#tab-accounts\s*\{[^}]*min-width:\s*0;[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\);/);
assert.match(dialogHtml, /\.accounts-panel-v2\s*\{[^}]*min-width:\s*0;[^}]*max-width:\s*100%;/);
assert.match(dialogHtml, /\.accounts-table-v2-wrap\s*\{[^}]*overflow-x:\s*auto;[^}]*max-height:/);
assert.match(dialogHtml, /\.accounts-table-v2 td\.col-actions:has\(\.acc-v2-more\.open\)\s*\{\s*z-index:\s*5000;\s*\}/);
assert.match(dialogHtml, /accountsTopXScrollV2/);

// 6) Verify getAccountsSaleStatusFilter & backward-compatible getters
const getterFnMatch = indexHtml.match(/function getAccountsSaleStatusFilter\(\)[\s\S]*?\n\}\nfunction getAccountsSoldFilter\(\)[\s\S]*?\n\}\nfunction getAccountsListedFilter\(\)[\s\S]*?\n\}/);
assert.ok(getterFnMatch, 'unified & compat getter functions should exist in index.html');
{
  const domVals = { saleStatusFilterV2: '' };
  const gCtx = {
    document: { getElementById: id => (id in domVals ? { value: domVals[id] } : null) },
  };
  vm.runInNewContext(getterFnMatch[0], gCtx);
  assert.equal(gCtx.getAccountsSaleStatusFilter(), 'unlisted');
  assert.equal(gCtx.getAccountsSoldFilter(), 'unsold');
  assert.equal(gCtx.getAccountsListedFilter(), 'unlisted');

  domVals.saleStatusFilterV2 = 'listed';
  assert.equal(gCtx.getAccountsSoldFilter(), 'unsold');
  assert.equal(gCtx.getAccountsListedFilter(), 'listed');

  domVals.saleStatusFilterV2 = 'unsold';
  assert.equal(gCtx.getAccountsSoldFilter(), 'unsold');
  assert.equal(gCtx.getAccountsListedFilter(), 'all');

  domVals.saleStatusFilterV2 = 'sold';
  assert.equal(gCtx.getAccountsSoldFilter(), 'sold');
  assert.equal(gCtx.getAccountsListedFilter(), 'all');

  domVals.saleStatusFilterV2 = 'all';
  assert.equal(gCtx.getAccountsSoldFilter(), 'all');
  assert.equal(gCtx.getAccountsListedFilter(), 'all');

  domVals.saleStatusFilterV2 = 'bogus';
  assert.equal(gCtx.getAccountsSaleStatusFilter(), 'unlisted');
}

// 7) Evaluate dialog script inside VM sandbox
const scriptMatch = dialogHtml.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(scriptMatch, 'account_sale_status_dialog.html should contain a script block');

const elements = new Map();
const openDialogs = [];
const apiCalls = [];
const toasts = [];
const copied = [];
let reloadCount = 0;
let nextApiImpl = async () => ({ ok: true });

function makeClassList(initial = '') {
  const set = new Set(initial.split(/\s+/).filter(Boolean));
  return {
    add: (...cs) => cs.forEach(c => set.add(c)),
    remove: (...cs) => cs.forEach(c => set.delete(c)),
    toggle: (c, force) => {
      if (force === undefined) { if (set.has(c)) set.delete(c); else set.add(c); }
      else if (force) set.add(c); else set.delete(c);
    },
    contains: c => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  if (!elements.has(id)) {
    const listeners = new Map();
    const el = {
      id,
      value: '',
      checked: false,
      disabled: false,
      hidden: false,
      textContent: '',
      innerHTML: '',
      className: '',
      dataset: {},
      classList: makeClassList(),
      style: {},
      children: [],
      parentNode: null,
      open: false,
      addEventListener(ev, fn) {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      dispatch(ev, payload = {}) {
        const event = { target: el, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...payload };
        for (const fn of listeners.get(ev) || []) fn(event);
        return event;
      },
      appendChild(child) { child.parentNode = el; el.children.push(child); },
      remove() { if (el.parentNode) el.parentNode = null; },
      focus() {},
      select() {},
      showModal() {
        if (el.open) throw new Error('InvalidStateError: dialog already open');
        el.open = true;
        if (!openDialogs.includes(el)) openDialogs.push(el);
      },
      close() {
        el.open = false;
        const idx = openDialogs.indexOf(el);
        if (idx >= 0) openDialogs.splice(idx, 1);
      },
      ...extra,
    };
    elements.set(id, el);
  }
  return elements.get(id);
}

[
  'saleStatusFilterV2',
  'btnMarkSelectedSoldV2', 'btnMarkSelectedListedV2',
  'saleStatusConfirmDialog', 'ssConfirmHeader', 'ssConfirmTitleText', 'ssConfirmBadge',
  'ssConfirmSub', 'ssConfirmNotice', 'ssConfirmErr', 'ssConfirmListTitle', 'ssConfirmList',
  'ssConfirmCloseBtn', 'ssConfirmCancelBtn', 'ssConfirmSubmitBtn',
  'ssConfirmUpdateCost', 'ssConfirmCostInput',
  ...['ssSold', 'ssListed'].flatMap(p => [
    'Textarea', 'IncludeArchived', 'CostInput', 'LocalHint', 'ClearBtn', 'PreviewBtn', 'Banner',
    'PreviewWrap', 'KpiUpdate', 'KpiAlready', 'KpiNotFound', 'KpiInvalid', 'KpiDup',
    'TabUpdate', 'TabNotFound', 'TabInvalid', 'TabAlready', 'TabArchived',
    'CopyNotFoundBtn', 'DetailList', 'FooterHint', 'CloseBtn', 'CancelBtn', 'SubmitBtn',
  ].map(s => p + s)),
  'pasteMarkSoldDialog', 'pasteMarkListedDialog',
].forEach(id => makeEl(id));

const segBtns = [
  makeEl('__seg_unlisted', { dataset: { status: 'unlisted' } }),
  makeEl('__seg_listed', { dataset: { status: 'listed' } }),
  makeEl('__seg_sold', { dataset: { status: 'sold' } }),
];

makeEl('saleStatusFilterV2').value = 'unlisted';
makeEl('ssSoldIncludeArchived').checked = true;
makeEl('ssListedIncludeArchived').checked = true;

const winListeners = new Map();
const win = {
  isSecureContext: true,
  addEventListener(ev, fn) {
    if (!winListeners.has(ev)) winListeners.set(ev, []);
    winListeners.get(ev).push(fn);
  },
  dispatch(ev, payload = {}) {
    for (const fn of winListeners.get(ev) || []) fn(payload);
  },
};

const ctx = {
  window: win,
  console,
  setTimeout,
  clearTimeout,
  ACCOUNT_SELECTED: new Set(),
  ACCOUNTS: [
    { id: 1, email: 'a@example.com', sale_status: 'unlisted', sold: false, listed: false },
    { id: 2, email: 'b@example.com', sale_status: 'listed', sold: false, listed: true, sale_cost: 2.5 },
    { id: 3, email: 'c@example.com', sale_status: 'sold', sold: true, listed: false, sale_cost: 2.5, sale_net_income: 9.0, sale_profit: 6.5 },
  ],
  getAccountsSaleStatusFilter: () => makeEl('saleStatusFilterV2').value || 'unlisted',
  showToast: msg => toasts.push(msg),
  loadAccounts: async () => { reloadCount += 1; },
  api: async (url, opts) => {
    apiCalls.push({ url, opts });
    return await nextApiImpl(url, opts);
  },
  navigator: { clipboard: { writeText: async text => { copied.push(text); } } },
  document: {
    getElementById: id => elements.get(id) || null,
    querySelectorAll: sel => {
      if (sel === 'dialog[open]') return openDialogs.slice();
      if (sel === '#ssConfirmStatusSeg .ss-seg-btn') return segBtns;
      return [];
    },
    querySelector: sel => (sel === 'dialog[open]' ? (openDialogs[openDialogs.length - 1] || null) : null),
    createElement: tag => makeEl(`__dyn_${tag}_${elements.size}`),
    body: makeEl('__body'),
  },
};
vm.runInNewContext(scriptMatch[1], ctx);

// Unified cell renderer
assert.match(win.renderSaleStatusCellV2(ctx.ACCOUNTS[0]), />未上架</);
assert.match(win.renderSaleStatusCellV2(ctx.ACCOUNTS[1]), />已上架</);
assert.match(win.renderSaleStatusCellV2(ctx.ACCOUNTS[1]), /本 ¥2\.50/);
assert.match(win.renderSaleStatusCellV2(ctx.ACCOUNTS[2]), />已售</);
assert.match(win.renderSaleStatusCellV2(ctx.ACCOUNTS[2]), /利 \+¥6\.50/);

// Toolbar button label sync
assert.equal(makeEl('btnMarkSelectedSoldV2').textContent, '批量已售');
assert.equal(makeEl('btnMarkSelectedListedV2').textContent, '批量已上架');
makeEl('saleStatusFilterV2').value = 'sold';
win.syncSaleStatusToolbarButtons();
assert.equal(makeEl('btnMarkSelectedSoldV2').textContent, '批量改未上架');
makeEl('saleStatusFilterV2').value = 'listed';
win.syncSaleStatusToolbarButtons();
assert.equal(makeEl('btnMarkSelectedListedV2').textContent, '批量改未上架');
makeEl('saleStatusFilterV2').value = 'unlisted';
win.syncSaleStatusToolbarButtons();

const flush = () => new Promise(r => setTimeout(r, 20));

(async () => {
  // Unified confirm modal: switch status & optionally set cost
  ctx.ACCOUNT_SELECTED = new Set([1, 2]);
  win.openBulkSaleStatusConfirm('sold');
  assert.equal(makeEl('saleStatusConfirmDialog').open, true);
  makeEl('ssConfirmUpdateCost').checked = true;
  makeEl('ssConfirmUpdateCost').dispatch('change');
  assert.equal(makeEl('ssConfirmCostInput').disabled, false);
  makeEl('ssConfirmCostInput').value = '3.2';

  nextApiImpl = async (url, opts) => {
    assert.equal(url, '/api/accounts/sale-status/bulk');
    const body = JSON.parse(opts.body);
    assert.deepEqual(body, { status: 'sold', account_ids: [1, 2], sale_cost: 3.2 });
    return { ok: true, updated_count: 2, updated_ids: [1, 2], already_target_count: 0, already_target_ids: [], not_found_count: 0, not_found_ids: [] };
  };
  makeEl('ssConfirmSubmitBtn').dispatch('click');
  await flush();
  assert.equal(makeEl('saleStatusConfirmDialog').open, false);
  assert.equal(ctx.ACCOUNT_SELECTED.size, 0);
  assert.equal(reloadCount, 1);

  // Paste mark sold sends unified status='sold'
  win.openPasteMarkSoldDialog();
  makeEl('ssSoldTextarea').value = 'a@example.com---pw---2fa---https://otp.test/view?sig=x\nmissing@example.com';
  nextApiImpl = async (url, opts) => {
    const body = JSON.parse(opts.body);
    if (url === '/api/accounts/sale-status/preview-by-text') {
      assert.equal(body.status, 'sold');
      return {
        ok: true, non_empty_lines: 2, unique_email_count: 2, duplicate_count: 0,
        will_update_ids: [1], will_update_expected_emails: { '1': 'a@example.com' }, will_update_count: 1,
        will_update_sample: [{ id: 1, email: 'a@example.com', archived: false, current_status: 'unlisted' }],
        already_target_count: 0, already_target_sample: [],
        not_found_count: 1, not_found: ['missing@example.com'],
        invalid_count: 0, invalid_lines: [], archived_matched_count: 0, archived_excluded_count: 0, archived_excluded: [],
      };
    }
    if (url === '/api/accounts/sale-status/bulk') {
      assert.equal(body.status, 'sold');
      return { ok: true, updated_count: 1, updated_ids: [1], already_target_count: 0, already_target_ids: [], not_found_count: 0, not_found_ids: [] };
    }
    throw new Error('unexpected ' + url);
  };
  makeEl('ssSoldPreviewBtn').dispatch('click');
  await flush();
  assert.equal(makeEl('ssSoldSubmitBtn').disabled, false);
  makeEl('ssSoldSubmitBtn').dispatch('click');
  await flush();
  assert.match(makeEl('ssSoldBanner').textContent, /已成功将 1 个账号流转为「已售」/);
  makeEl('ssSoldCloseBtn').dispatch('click');

  // pageshow resets empty dropdown back to unlisted
  makeEl('saleStatusFilterV2').value = '';
  win.dispatch('pageshow', { persisted: true });
  assert.equal(makeEl('saleStatusFilterV2').value, 'unlisted');

  console.log('test_account_sale_status_ui.cjs: ALL PASSED');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
