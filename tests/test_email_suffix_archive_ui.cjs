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
assert.match(indexHtml, /id="emailSuffixFilterV2"/);
assert.match(indexHtml, /id="btnOneClickArchiveAccountsV2"/);
assert.match(indexHtml, /id="oneClickArchiveModalV2"/);
assert.match(indexHtml, /id="oneClickArchiveDateFromV2"/);
assert.match(indexHtml, /id="oneClickArchiveDateToV2"/);
assert.match(
  indexHtml,
  /&paid_from=\$\{encodeURIComponent\(paidFrom\)\}&paid_to=\$\{encodeURIComponent\(paidTo\)\}&email_suffix=\$\{encodeURIComponent\(emailSuffix\)\}/
);

// 2) Extract & test email suffix loader + one-click archive modal logic in VM
const blockMatch = indexHtml.match(
  /\/\/ ---------- 邮箱后缀筛选 & 一键归档 ----------[\s\S]*?\}\)\(\);\n\nasync function deleteSelectedAccounts/
);
assert.ok(blockMatch, 'one-click archive JS block should exist in index.html');
const ocaScript = blockMatch[0].replace(/\n\nasync function deleteSelectedAccounts$/, '');

function makeEl(id, extra = {}) {
  const listeners = new Map();
  const cls = new Set(extra.classes || []);
  return {
    id,
    value: extra.value || '',
    textContent: '',
    innerHTML: '',
    className: '',
    disabled: false,
    dataset: {},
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
    trigger(ev, eventObj = {}) {
      for (const fn of listeners.get(ev) || []) fn(eventObj);
    },
  };
}

function createOcaHarness() {
  const els = {
    emailSuffixFilterV2: makeEl('emailSuffixFilterV2'),
    dateFromAccountsV2: makeEl('dateFromAccountsV2'),
    dateToAccountsV2: makeEl('dateToAccountsV2'),
    oneClickArchiveModalV2: makeEl('oneClickArchiveModalV2', { classes: ['hidden'] }),
    oneClickArchiveTitleV2: makeEl('oneClickArchiveTitleV2'),
    oneClickArchiveHintV2: makeEl('oneClickArchiveHintV2'),
    oneClickArchiveSuffixListV2: makeEl('oneClickArchiveSuffixListV2'),
    oneClickArchiveDateFromV2: makeEl('oneClickArchiveDateFromV2'),
    oneClickArchiveDateToV2: makeEl('oneClickArchiveDateToV2'),
    oneClickArchiveQuickDatesV2: makeEl('oneClickArchiveQuickDatesV2'),
    oneClickArchivePreviewV2: makeEl('oneClickArchivePreviewV2'),
    btnCloseOneClickArchiveV2: makeEl('btnCloseOneClickArchiveV2'),
    btnCancelOneClickArchiveV2: makeEl('btnCancelOneClickArchiveV2'),
    btnSubmitOneClickArchiveV2: makeEl('btnSubmitOneClickArchiveV2'),
    btnClearOneClickArchiveSuffixV2: makeEl('btnClearOneClickArchiveSuffixV2'),
    btnClearOneClickArchiveDateV2: makeEl('btnClearOneClickArchiveDateV2'),
  };

  const calls = [];
  const pendingPreviews = [];
  const pendingSubmits = [];
  const toasts = [];
  let loadAccountsCalls = 0;
  let loadAccountsFailOnce = false;
  let loadSummaryCalls = 0;
  let pollCalls = 0;
  let scrollLocks = 0;

  const ctx = vm.createContext({
    document: { getElementById: id => els[id] || null },
    SHOW_ARCHIVED_ACCOUNTS: false,
    ACCOUNT_SELECTED: new Set([101, 102]),
    PAGERS: { accounts: { page: 3, size: 20 } },
    planStatusRevision: 'rev-1',
    esc: v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
    getAccountsEmailSuffixFilter: () => (els.emailSuffixFilterV2.value || '').trim(),
    updateModalScrollLock: () => { scrollLocks++; },
    showToast: msg => toasts.push(msg),
    loadAccounts: async () => {
      loadAccountsCalls++;
      if (loadAccountsFailOnce) {
        loadAccountsFailOnce = false;
        throw new Error('reload timeout');
      }
    },
    loadSummary: () => { loadSummaryCalls++; },
    pollAccountPlanStatuses: async () => { pollCalls++; },
    api(url, opts = {}) {
      const body = opts.body ? JSON.parse(opts.body) : null;
      calls.push({ url, method: opts.method || 'GET', body });
      if (url.startsWith('/api/accounts/email-suffixes')) {
        return Promise.resolve({
          ok: true,
          items: [
            { suffix: '522eeff.tech', count: 1401 },
            { suffix: 'zhiaojiyun.com', count: 714 },
            { suffix: 'icloud.com', count: 476 },
          ],
        });
      }
      if (url === '/api/accounts/archive-one-click/preview') {
        return new Promise((resolve, reject) => {
          pendingPreviews.push({ body, resolve, reject });
        });
      }
      if (url === '/api/accounts/archive-one-click') {
        return new Promise((resolve, reject) => {
          pendingSubmits.push({ body, resolve, reject });
        });
      }
      throw new Error('Unexpected URL: ' + url);
    },
  });

  vm.runInContext(ocaScript, ctx);
  return {
    els, calls, pendingPreviews, pendingSubmits, toasts, ctx,
    failNextLoadAccounts: () => { loadAccountsFailOnce = true; },
    stats: () => ({ loadAccountsCalls, loadSummaryCalls, pollCalls, scrollLocks }),
  };
}

(async () => {
  const h = createOcaHarness();

  // 2a) Dropdown loads & preserves selected suffix even if absent (0 count)
  h.els.emailSuffixFilterV2.value = 'old.example';
  await h.ctx.loadAccountEmailSuffixes();
  assert.match(h.els.emailSuffixFilterV2.innerHTML, /@522eeff\.tech \(1401\)/);
  assert.match(h.els.emailSuffixFilterV2.innerHTML, /@old\.example \(0\)/);
  assert.equal(h.els.emailSuffixFilterV2.value, 'old.example');

  // 2b) Open One-Click Archive with pre-filled filter bar values, then verify stale preview race guard
  h.els.emailSuffixFilterV2.value = 'zhiaojiyun.com';
  h.els.dateFromAccountsV2.value = '2026-10-01';
  h.els.dateToAccountsV2.value = '2026-10-15';
  const openPromise = h.ctx.openOneClickArchiveModal();
  await flush();
  assert.equal(h.els.oneClickArchiveModalV2.classList.contains('hidden'), false);
  assert.equal(h.els.oneClickArchiveTitleV2.textContent, '一键归档');
  assert.equal(h.els.btnSubmitOneClickArchiveV2.disabled, true);
  assert.equal(h.pendingPreviews.length, 1);
  assert.deepEqual(h.pendingPreviews[0].body, {
    archived: true,
    email_suffixes: ['zhiaojiyun.com'],
    date_from: '2026-10-01',
    date_to: '2026-10-15',
  });

  // Trigger a second preview by clicking clear suffix + clear date (all optional -> empty conditions!)
  h.els.btnClearOneClickArchiveSuffixV2.trigger('click');
  h.els.btnClearOneClickArchiveDateV2.trigger('click');
  await flush();
  assert.equal(h.pendingPreviews.length, 3);
  assert.deepEqual(h.pendingPreviews[2].body, {
    archived: true,
    email_suffixes: [],
    date_from: '',
    date_to: '',
  });

  // Resolve latest preview first, then resolve stale preview #0 -> stale response must NOT overwrite!
  h.pendingPreviews[2].resolve({
    ok: true,
    total_count: 2591,
    has_conditions: false,
    suffix_breakdown: [{ suffix: '522eeff.tech', count: 1401 }],
  });
  await flush();
  h.pendingPreviews[0].resolve({ ok: true, total_count: 10, has_conditions: true, suffix_breakdown: [] });
  await openPromise;
  await flush();
  assert.equal(h.els.btnSubmitOneClickArchiveV2.disabled, false);
  assert.equal(h.els.btnSubmitOneClickArchiveV2.textContent, '确认归档 (2591)');
  assert.match(h.els.oneClickArchivePreviewV2.className, /oca-preview--warn/);

  // 2c) Client-side date_from > date_to validation rejects without sending preview request
  const prevLenBeforeInvalid = h.pendingPreviews.length;
  h.els.oneClickArchiveDateFromV2.value = '2026-10-20';
  h.els.oneClickArchiveDateToV2.value = '2026-10-10';
  h.els.oneClickArchiveDateToV2.trigger('change');
  await flush();
  assert.equal(h.pendingPreviews.length, prevLenBeforeInvalid);
  assert.equal(h.els.btnSubmitOneClickArchiveV2.disabled, true);
  assert.match(h.els.oneClickArchivePreviewV2.textContent, /起始日期不能晚于截止日期/);

  // 2d) Quick date before-3 + multi-select suffix chip + submit
  h.els.oneClickArchiveQuickDatesV2.trigger('click', {
    target: { closest: sel => (sel === '[data-oca-quick]' ? { dataset: { ocaQuick: 'before-3' } } : null) },
  });
  assert.equal(h.els.oneClickArchiveDateFromV2.value, '');
  assert.match(h.els.oneClickArchiveDateToV2.value, /^\d{4}-\d{2}-\d{2}$/);
  h.els.oneClickArchiveSuffixListV2.trigger('click', {
    target: { closest: sel => (sel === '[data-oca-suffix]' ? { dataset: { ocaSuffix: 'zhiaojiyun.com' } } : null) },
  });
  await flush();
  const lastPrev = h.pendingPreviews[h.pendingPreviews.length - 1];
  assert.deepEqual(lastPrev.body.email_suffixes, ['zhiaojiyun.com']);
  lastPrev.resolve({
    ok: true,
    total_count: 714,
    has_conditions: true,
    suffix_breakdown: [{ suffix: 'zhiaojiyun.com', count: 714 }],
  });
  await flush();
  assert.equal(h.els.btnSubmitOneClickArchiveV2.disabled, false);
  assert.equal(h.els.btnSubmitOneClickArchiveV2.textContent, '确认归档 (714)');

  // Submit in-flight locks controls and blocks chip/quick-date/preview mutations; post-success reload error does not emit false failure toast
  h.failNextLoadAccounts();
  const prevCountDuringSubmit = h.pendingPreviews.length;
  const submitPromise = h.ctx.submitOneClickArchiveModal();
  await flush();
  assert.equal(h.els.btnCancelOneClickArchiveV2.disabled, true);
  assert.equal(h.els.oneClickArchiveDateFromV2.disabled, true);
  h.els.btnClearOneClickArchiveSuffixV2.trigger('click');
  h.els.oneClickArchiveQuickDatesV2.trigger('click', {
    target: { closest: sel => (sel === '[data-oca-quick]' ? { dataset: { ocaQuick: 'today' } } : null) },
  });
  await flush();
  assert.equal(h.pendingPreviews.length, prevCountDuringSubmit, 'no preview requests allowed while submitting');
  h.pendingSubmits[0].resolve({ ok: true, updated_count: 714 });
  await submitPromise;
  const execCall = h.calls.find(c => c.url === '/api/accounts/archive-one-click');
  assert.ok(execCall, 'should POST /api/accounts/archive-one-click');
  assert.equal(execCall.body.archived, true);
  assert.deepEqual(execCall.body.email_suffixes, ['zhiaojiyun.com']);
  assert.equal(h.els.oneClickArchiveModalV2.classList.contains('hidden'), true);
  assert.equal(h.els.btnCancelOneClickArchiveV2.disabled, false);
  assert.equal(h.els.oneClickArchiveDateFromV2.disabled, false);
  assert.equal(h.ctx.ACCOUNT_SELECTED.size, 0);
  assert.equal(h.ctx.PAGERS.accounts.page, 1);
  assert.equal(h.stats().loadAccountsCalls, 1);
  assert.equal(h.toasts.length, 1, 'post-success reload error must not emit a second error toast');
  assert.match(h.toasts[0], /已一键归档 714 个账号/);

  // 2e) Archived view switches modal to 一键恢复 (archived: false)
  h.ctx.SHOW_ARCHIVED_ACCOUNTS = true;
  h.els.emailSuffixFilterV2.value = '';
  h.els.dateFromAccountsV2.value = '';
  h.els.dateToAccountsV2.value = '';
  const openRestore = h.ctx.openOneClickArchiveModal();
  await flush();
  assert.equal(h.els.oneClickArchiveTitleV2.textContent, '一键恢复');
  const restorePrev = h.pendingPreviews[h.pendingPreviews.length - 1];
  assert.equal(restorePrev.body.archived, false);
  restorePrev.resolve({ ok: true, total_count: 0, has_conditions: false, suffix_breakdown: [] });
  await openRestore;
  await flush();
  assert.equal(h.els.btnSubmitOneClickArchiveV2.disabled, true);
  assert.equal(h.els.btnSubmitOneClickArchiveV2.textContent, '确认恢复');

  // 3) Verify account_inspections.html passes email_suffix in filtered scope
  const inspScript = inspectionHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
  const inspEls = new Map();
  function inspEl(id) {
    if (!inspEls.has(id)) {
      inspEls.set(id, {
        value: '', open: false, disabled: false, textContent: '', innerHTML: '',
        querySelector() { return null; }, closest() { return this; },
        classList: { contains() { return false; } }, showModal() {}, close() {},
      });
    }
    return inspEls.get(id);
  }
  const inspCtx = vm.createContext({
    document: { hidden: false, getElementById: inspEl },
    SHOW_ARCHIVED_ACCOUNTS: false,
    AbortController,
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    ACCOUNT_SELECTED: new Set(),
    setTimeout() { return 1; }, clearTimeout() {}, setInterval() {},
    showToast() {}, loadAccounts() {}, loadSummary() {},
    esc: v => String(v ?? ''),
    getAccountsQuery: () => '',
    getAccountsPlanFilter: () => '',
    getAccountsCodexFilter: () => '',
    getAccountsTotpFilter: () => '',
    getAccountsPaidDateFilter: () => ({ paid_from: '', paid_to: '' }),
    getAccountsEmailSuffixFilter: () => '522eeff.tech',
    api: () => Promise.resolve({ ok: true, active: null, total: 0, items: [], total_count: 2 }),
  });
  vm.runInContext(inspScript, inspCtx);
  inspEl('inspectionWorkers').value = '4';
  vm.runInContext("startAccountInspection('plan')", inspCtx);
  inspEl('inspectionSelectionScope').value = 'filtered';
  const inspOpts = JSON.parse(vm.runInContext('JSON.stringify(inspectionSelectionOptions())', inspCtx));
  assert.equal(inspOpts.filters.email_suffix, '522eeff.tech');

  // 4) Verify extract_link_batch.html passes email_suffix in filtered scope
  assert.match(extractHtml, /if \(typeof getAccountsEmailSuffixFilter === 'function'\)/);
  assert.match(extractHtml, /ebFilters\.email_suffix = emailSuffix/);

  console.log('邮箱后缀筛选与一键归档 UI 测试全部通过：后缀下拉、竞态保护、全可选条件、一键归档/恢复及巡检/提链透传。');
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
