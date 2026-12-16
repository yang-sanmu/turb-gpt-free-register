const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const inspectionHtml = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');
const extractHtml = fs.readFileSync('webui/templates/extract_link_batch.html', 'utf8');

async function flush() {
  for (let i = 0; i < 16; i++) await Promise.resolve();
}

// 1) Markup & query wiring checks
assert.match(indexHtml, /id="showUnsubscribedAccountsOnlyV2"[^>]*>未开通套餐<\/button>/);
assert.match(indexHtml, /id="showExtractSucceededOnlyV2"[^>]*>提链成功<\/button>/);
assert.match(
  indexHtml,
  /&email_suffix=\$\{encodeURIComponent\(emailSuffix\)\}&extract_link_status=\$\{encodeURIComponent\(extractLinkStatus\)\}/
);

// 2) Extract toggle functions & getters and test mutual-exclusivity / combinability in VM
const gettersMatch = indexHtml.match(
  /function getAccountsExtractLinkFilter\(\) \{[\s\S]*?function getAccountsPlanFilter\(\) \{[\s\S]*?\n\}/
);
assert.ok(gettersMatch, 'filter getters should exist in index.html');

const toggleBlockMatch = indexHtml.match(
  /function setAccountsFilterToggle\([\s\S]*?async function applyAccountsExtractSucceededFilter\([\s\S]*?\n\}/
);
assert.ok(toggleBlockMatch, 'account filter toggle handlers should exist in index.html');

function makeBtn(id) {
  const cls = new Set();
  const attrs = { 'aria-pressed': 'false' };
  const listeners = new Map();
  return {
    id,
    value: '',
    classList: {
      toggle: (c, on) => (on ? cls.add(c) : cls.delete(c)),
      contains: c => cls.has(c),
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    click() {
      for (const fn of listeners.get('click') || []) fn();
    },
  };
}

(async () => {
  const els = {
    showArchivedAccountsV2: makeBtn('showArchivedAccountsV2'),
    showPlusAccountsOnlyV2: makeBtn('showPlusAccountsOnlyV2'),
    showUnsubscribedAccountsOnlyV2: makeBtn('showUnsubscribedAccountsOnlyV2'),
    showPlusTrialAccountsOnlyV2: makeBtn('showPlusTrialAccountsOnlyV2'),
    showFreeAccountsOnlyV2: makeBtn('showFreeAccountsOnlyV2'),
    showExtractSucceededOnlyV2: makeBtn('showExtractSucceededOnlyV2'),
    promoTypeFilterV2: makeBtn('promoTypeFilterV2'),
    promoDiscountFilterV2: makeBtn('promoDiscountFilterV2'),
    paidFromAccountsV2: makeBtn('paidFromAccountsV2'),
    paidToAccountsV2: makeBtn('paidToAccountsV2'),
  };

  const calls = [];
  const ctx = vm.createContext({
    document: { getElementById: id => els[id] || null },
    $: sel => (sel.startsWith('#') ? els[sel.slice(1)] || null : null),
    SHOW_ARCHIVED_ACCOUNTS: false,
    SHOW_PLUS_ACCOUNTS_ONLY: false,
    SHOW_UNSUBSCRIBED_ACCOUNTS_ONLY: false,
    SHOW_PLUS_TRIAL_ACCOUNTS_ONLY: false,
    SHOW_FREE_ACCOUNTS_ONLY: false,
    SHOW_EXTRACT_SUCCEEDED_ONLY: false,
    ACCOUNT_SELECTED: new Set([1, 2]),
    PAGERS: { accounts: { page: 4, size: 20 } },
    updateAccountSelectionUi() {},
    loadAccountEmailSuffixes() {},
    async loadAccounts() {
      calls.push({
        type: 'load',
        plan: ctx.getAccountsPlanFilter(),
        extract_link_status: ctx.getAccountsExtractLinkFilter(),
        page: ctx.PAGERS.accounts.page,
        selected: ctx.ACCOUNT_SELECTED.size,
      });
    },
    async pollAccountPlanStatuses() {
      calls.push({
        type: 'poll',
        plan: ctx.getAccountsPlanFilter(),
        extract_link_status: ctx.getAccountsExtractLinkFilter(),
      });
    },
  });

  vm.runInContext(gettersMatch[0] + '\n' + toggleBlockMatch[0], ctx);

  // Set paid date before activating 未开通套餐 to verify it gets cleared
  els.paidFromAccountsV2.value = '2026-12-01';
  els.paidToAccountsV2.value = '2026-12-15';

  // 2a) 开启「未开通套餐」
  await ctx.applyAccountsUnsubscribedFilter(true);
  assert.equal(ctx.getAccountsPlanFilter(), 'unsubscribed');
  assert.equal(ctx.getAccountsExtractLinkFilter(), '');
  assert.equal(els.showUnsubscribedAccountsOnlyV2.getAttribute('aria-pressed'), 'true');
  assert.equal(els.showUnsubscribedAccountsOnlyV2.classList.contains('is-active'), true);
  assert.equal(els.paidFromAccountsV2.value, '');
  assert.equal(els.paidToAccountsV2.value, '');
  assert.equal(calls[0].page, 1);
  assert.equal(calls[0].selected, 0);

  // 2b) 叠加开启「提链成功」—— 两者可同时激活
  await ctx.applyAccountsExtractSucceededFilter(true);
  assert.equal(ctx.getAccountsPlanFilter(), 'unsubscribed');
  assert.equal(ctx.getAccountsExtractLinkFilter(), 'success');
  assert.equal(els.showUnsubscribedAccountsOnlyV2.getAttribute('aria-pressed'), 'true');
  assert.equal(els.showExtractSucceededOnlyV2.getAttribute('aria-pressed'), 'true');

  // 2c) 切换到「已开通套餐」—— 取消「未开通套餐」，但保留「提链成功」
  await ctx.applyAccountsPlusFilter(true);
  assert.equal(ctx.getAccountsPlanFilter(), 'plus');
  assert.equal(ctx.getAccountsExtractLinkFilter(), 'success');
  assert.equal(els.showUnsubscribedAccountsOnlyV2.getAttribute('aria-pressed'), 'false');
  assert.equal(els.showPlusAccountsOnlyV2.getAttribute('aria-pressed'), 'true');
  assert.equal(els.showExtractSucceededOnlyV2.getAttribute('aria-pressed'), 'true');

  // 2d) 切换到「未开通套餐」后再切换到「有套餐优惠」和「free不可试用套餐」—— 互斥关闭「未开通套餐」，保留「提链成功」
  await ctx.applyAccountsUnsubscribedFilter(true);
  assert.equal(ctx.getAccountsPlanFilter(), 'unsubscribed');
  await ctx.applyAccountsPlusTrialFilter(true);
  assert.equal(ctx.getAccountsPlanFilter(), 'promo');
  assert.equal(els.showUnsubscribedAccountsOnlyV2.getAttribute('aria-pressed'), 'false');
  assert.equal(ctx.getAccountsExtractLinkFilter(), 'success');

  await ctx.applyAccountsUnsubscribedFilter(true);
  await ctx.applyAccountsFreeFilter(true);
  assert.equal(ctx.getAccountsPlanFilter(), 'free_no_trial');
  assert.equal(els.showUnsubscribedAccountsOnlyV2.getAttribute('aria-pressed'), 'false');
  assert.equal(ctx.getAccountsExtractLinkFilter(), 'success');

  // 2e) 关闭「提链成功」不影响当前套餐过滤
  await ctx.applyAccountsExtractSucceededFilter(false);
  assert.equal(ctx.getAccountsPlanFilter(), 'free_no_trial');
  assert.equal(ctx.getAccountsExtractLinkFilter(), '');
  assert.equal(els.showExtractSucceededOnlyV2.getAttribute('aria-pressed'), 'false');

  // 2f) 开启再关闭「未开通套餐」回到空筛选
  await ctx.applyAccountsUnsubscribedFilter(true);
  assert.equal(ctx.getAccountsPlanFilter(), 'unsubscribed');
  await ctx.applyAccountsUnsubscribedFilter(false);
  assert.equal(ctx.getAccountsPlanFilter(), '');

  // 3) Verify account_inspections.html forwards plan=unsubscribed & extract_link_status=success
  const inspScript = inspectionHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
  const inspEls = new Map();
  const getInspEl = id => {
    if (!inspEls.has(id)) {
      inspEls.set(id, {
        id,
        value: '',
        textContent: '',
        innerHTML: '',
        hidden: false,
        disabled: false,
        open: false,
        showModal() { this.open = true; },
        close() { this.open = false; },
      });
    }
    return inspEls.get(id);
  };
  let curExt = 'success';
  const inspCtx = vm.createContext({
    document: { getElementById: getInspEl },
    SHOW_ARCHIVED_ACCOUNTS: false,
    ACCOUNT_SELECTED: new Set(),
    getAccountsQuery: () => '',
    getAccountsPlanFilter: () => 'unsubscribed',
    getAccountsCodexFilter: () => '',
    getAccountsTotpFilter: () => '',
    getAccountsPaidDateFilter: () => ({ paid_from: '', paid_to: '' }),
    getAccountsEmailSuffixFilter: () => '',
    getAccountsExtractLinkFilter: () => curExt,
    api: () => Promise.resolve({ ok: true, active: null, items: [], total: 0, total_count: 2 }),
    loadAccounts: () => {},
    loadSummary: () => {},
    showToast: () => {},
    esc: s => String(s ?? ''),
    setInterval: () => 0,
    clearInterval: () => {},
  });
  vm.runInContext(inspScript, inspCtx);
  inspCtx.startAccountInspection('plan');
  await flush();
  getInspEl('inspectionSelectionScope').value = 'filtered';
  const inspOpts = JSON.parse(vm.runInContext('JSON.stringify(inspectionSelectionOptions())', inspCtx));
  assert.equal(inspOpts.filters.plan, 'unsubscribed');
  assert.equal(inspOpts.filters.extract_link_status, 'success');

  // When extract_link_status is empty, it should not pollute inspectionFilters
  curExt = '';
  inspCtx.startAccountInspection('plan');
  await flush();
  getInspEl('inspectionSelectionScope').value = 'filtered';
  const inspOptsOff = JSON.parse(vm.runInContext('JSON.stringify(inspectionSelectionOptions())', inspCtx));
  assert.equal(inspOptsOff.filters.plan, 'unsubscribed');
  assert.equal('extract_link_status' in inspOptsOff.filters, false);

  // 4) Verify extract_link_batch.html forwards plan=unsubscribed & extract_link_status=success
  const ebScript = extractHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
  const ebEls = new Map();
  const getEbEl = id => {
    if (!ebEls.has(id)) {
      ebEls.set(id, {
        id,
        value: '',
        textContent: '',
        innerHTML: '',
        hidden: false,
        disabled: false,
        checked: false,
        open: false,
        classList: { add() {}, remove() {}, toggle() {} },
        addEventListener() {},
        showModal() { this.open = true; },
        close() { this.open = false; },
      });
    }
    return ebEls.get(id);
  };
  let ebExt = 'success';
  const ebPreviewPayloads = [];
  const ebCtx = vm.createContext({
    window: {},
    document: {
      getElementById: getEbEl,
      querySelector: () => ({ value: 'all', checked: true }),
      querySelectorAll: () => [],
    },
    SHOW_ARCHIVED_ACCOUNTS: false,
    ACCOUNT_SELECTED: new Set(),
    getAccountsQuery: () => '',
    getAccountsPlanFilter: () => 'unsubscribed',
    getAccountsCodexFilter: () => '',
    getAccountsTotpFilter: () => '',
    getAccountsEmailSuffixFilter: () => '',
    getAccountsExtractLinkFilter: () => ebExt,
    api(url, opts = {}) {
      if (url === '/api/accounts/extract-link-batch/preview') {
        ebPreviewPayloads.push(JSON.parse(opts.body));
        return Promise.resolve({ ok: true, total_count: 0, skipped_succeeded_count: 2 });
      }
      if (url.startsWith('/api/accounts/extract-link-batch/provider-status')) {
        return Promise.resolve({ ok: true, provider: 'cdk', provider_label: 'CDK', link_type: 'pix', default_workers: 3 });
      }
      return Promise.resolve({ ok: true, active: null, items: [], total: 0 });
    },
    loadAccounts: () => {},
    loadSummary: () => {},
    showToast: () => {},
    esc: s => String(s ?? ''),
    setInterval: () => 0,
    clearInterval: () => {},
    setTimeout: fn => { fn(); return 0; },
    clearTimeout: () => {},
  });
  ebCtx.window = ebCtx;
  vm.runInContext(ebScript, ebCtx);
  await ebCtx.openBatchExtractDialog();
  await flush();
  getEbEl('ebScopeSelect').value = 'filtered';
  await ebCtx.changeBatchExtractSelection();
  await flush();
  assert.ok(ebPreviewPayloads.length >= 1, 'batch extract preview should be called');
  const lastPreview = ebPreviewPayloads[ebPreviewPayloads.length - 1];
  assert.equal(lastPreview.scope, 'filtered');
  assert.equal(lastPreview.filters.plan, 'unsubscribed');
  assert.equal(lastPreview.filters.extract_link_status, 'success');

  ebExt = '';
  await ebCtx.openBatchExtractDialog();
  await flush();
  getEbEl('ebScopeSelect').value = 'filtered';
  await ebCtx.changeBatchExtractSelection();
  await flush();
  const lastPreviewOff = ebPreviewPayloads[ebPreviewPayloads.length - 1];
  assert.equal(lastPreviewOff.filters.plan, 'unsubscribed');
  assert.equal('extract_link_status' in lastPreviewOff.filters, false);

  console.log('快捷过滤按钮 UI 测试全部通过：未开通套餐、提链成功、组合/互斥切换及巡检/一键提链透传。');
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
