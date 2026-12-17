const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const dialogHtml = fs.readFileSync('webui/templates/account_sale_status_dialog.html', 'utf8');
const inspectionHtml = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');
const extractHtml = fs.readFileSync('webui/templates/extract_link_batch.html', 'utf8');
const otpDialogHtml = fs.readFileSync('webui/templates/otp_gateway_dialog.html', 'utf8');

// 1) Filter dropdown markup: default strictly unsold / unlisted, autocomplete="off", NO empty option
const soldSelectMatch = indexHtml.match(/<select id="soldStatusFilterV2"[^>]*>([\s\S]*?)<\/select>/);
assert.ok(soldSelectMatch, 'soldStatusFilterV2 should exist');
assert.match(soldSelectMatch[0], /autocomplete="off"/);
assert.doesNotMatch(soldSelectMatch[1], /<option[^>]*value=""/);
assert.match(soldSelectMatch[1], /^\s*<option value="unsold" selected>售出：未售<\/option>/);
assert.match(soldSelectMatch[1], /<option value="sold">售出：已售<\/option>/);
assert.match(soldSelectMatch[1], /<option value="all">售出：全部<\/option>/);

const listedSelectMatch = indexHtml.match(/<select id="listedStatusFilterV2"[^>]*>([\s\S]*?)<\/select>/);
assert.ok(listedSelectMatch, 'listedStatusFilterV2 should exist');
assert.match(listedSelectMatch[0], /autocomplete="off"/);
assert.doesNotMatch(listedSelectMatch[1], /<option[^>]*value=""/);
assert.match(listedSelectMatch[1], /^\s*<option value="unlisted" selected>上架：未上架<\/option>/);
assert.match(listedSelectMatch[1], /<option value="listed">上架：已上架<\/option>/);
assert.match(listedSelectMatch[1], /<option value="all">上架：全部<\/option>/);

// 2) Columns, colspan, toolbar buttons, template include
assert.match(indexHtml, /<col class="col-sold"><col class="col-listed">/);
assert.match(indexHtml, /<th class="col-sold">售出<\/th>/);
assert.match(indexHtml, /<th class="col-listed">上架<\/th>/);
assert.match(indexHtml, /<td class="col-sold">\$\{typeof renderSoldCellV2 === 'function'/);
assert.match(indexHtml, /<td class="col-listed">\$\{typeof renderListedCellV2 === 'function'/);
assert.match(indexHtml, /colspan="15"/);
assert.match(indexHtml, /id="btnMarkSelectedSoldV2"[^>]*disabled[^>]*>批量已售<\/button>/);
assert.match(indexHtml, /id="btnMarkSelectedListedV2"[^>]*disabled[^>]*>批量已上架<\/button>/);
assert.match(indexHtml, /id="btnPasteMarkSoldV2"[^>]*>粘贴标记已售<\/button>/);
assert.match(indexHtml, /id="btnPasteMarkListedV2"[^>]*>粘贴标记已上架<\/button>/);
assert.match(indexHtml, /\{% include 'account_sale_status_dialog\.html' %\}/);

// 3) Query forwarding in loadAccounts and pollAccountPlanStatuses
const soldUrlMatches = indexHtml.match(/&sold_status=\$\{encodeURIComponent\(soldStatus\)\}/g) || [];
const listedUrlMatches = indexHtml.match(/&listed_status=\$\{encodeURIComponent\(listedStatus\)\}/g) || [];
assert.equal(soldUrlMatches.length, 2, 'loadAccounts and pollAccountPlanStatuses should both pass sold_status');
assert.equal(listedUrlMatches.length, 2, 'loadAccounts and pollAccountPlanStatuses should both pass listed_status');

// 4) Companion template forwarding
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
assert.match(dialogHtml, /\.jobs-toolbar-v2 \.jobs-tb-btn\.ss-tb-btn--sold:hover:not\(:disabled\)\s*\{[^}]*color:\s*#/);
assert.match(dialogHtml, /\.jobs-toolbar-v2 \.jobs-tb-btn\.ss-tb-btn--sold:disabled\s*\{/);
assert.match(dialogHtml, /\.jobs-toolbar-v2 \.jobs-tb-btn\.ss-tb-btn--listed:disabled\s*\{/);
assert.match(dialogHtml, /main\s*\{\s*grid-template-columns:\s*minmax\(0,\s*1fr\);\s*\}/);
assert.match(dialogHtml, /#tab-accounts\s*\{[^}]*min-width:\s*0;[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\);/);
assert.match(dialogHtml, /\.accounts-panel-v2\s*\{[^}]*min-width:\s*0;[^}]*max-width:\s*100%;/);
assert.match(dialogHtml, /\.accounts-table-v2-wrap\s*\{[^}]*overflow-x:\s*auto;[^}]*max-height:/);
assert.match(dialogHtml, /\.accounts-table-v2 td\.col-actions:has\(\.acc-v2-more\.open\)\s*\{\s*z-index:\s*5000;\s*\}/);
assert.match(dialogHtml, /\.ss-top-xscroll\s*\{[^}]*overflow-x:\s*auto;/);
assert.match(dialogHtml, /accountsTopXScrollV2/);

// 6) Verify getAccountsSoldFilter / getAccountsListedFilter default to unsold / unlisted even when empty
const getterFnMatch = indexHtml.match(/function getAccountsSoldFilter\(\)[\s\S]*?\n\}\nfunction getAccountsListedFilter\(\)[\s\S]*?\n\}/);
assert.ok(getterFnMatch, 'getter functions should exist in index.html');
{
  const domVals = { soldStatusFilterV2: '', listedStatusFilterV2: '' };
  const gCtx = {
    document: { getElementById: id => (id in domVals ? { value: domVals[id] } : null) },
  };
  vm.runInNewContext(getterFnMatch[0], gCtx);
  assert.equal(gCtx.getAccountsSoldFilter(), 'unsold');
  assert.equal(gCtx.getAccountsListedFilter(), 'unlisted');
  domVals.soldStatusFilterV2 = 'sold';
  domVals.listedStatusFilterV2 = 'all';
  assert.equal(gCtx.getAccountsSoldFilter(), 'sold');
  assert.equal(gCtx.getAccountsListedFilter(), 'all');
  domVals.soldStatusFilterV2 = 'bogus';
  assert.equal(gCtx.getAccountsSoldFilter(), 'unsold');
  delete domVals.soldStatusFilterV2;
  assert.equal(gCtx.getAccountsSoldFilter(), 'unsold');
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
      if (force === undefined) {
        if (set.has(c)) set.delete(c); else set.add(c);
      } else if (force) set.add(c); else set.delete(c);
    },
    contains: c => set.has(c),
  };
}

function makeEl(id) {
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
      appendChild(child) {
        child.parentNode = el;
        el.children.push(child);
      },
      remove() {
        if (el.parentNode) {
          el.parentNode.children = el.parentNode.children.filter(c => c !== el);
          el.parentNode = null;
        }
      },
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
    };
    elements.set(id, el);
  }
  return elements.get(id);
}

// Pre-create elements wired at init
[
  'soldStatusFilterV2', 'listedStatusFilterV2',
  'btnMarkSelectedSoldV2', 'btnMarkSelectedListedV2',
  'saleStatusConfirmDialog', 'ssConfirmHeader', 'ssConfirmTitleText', 'ssConfirmBadge',
  'ssConfirmSub', 'ssConfirmNotice', 'ssConfirmErr', 'ssConfirmListTitle', 'ssConfirmList',
  'ssConfirmCloseBtn', 'ssConfirmCancelBtn', 'ssConfirmSubmitBtn',
  ...['ssSold', 'ssListed'].flatMap(p => [
    'Textarea', 'IncludeArchived', 'LocalHint', 'ClearBtn', 'PreviewBtn', 'Banner',
    'PreviewWrap', 'KpiUpdate', 'KpiAlready', 'KpiNotFound', 'KpiInvalid', 'KpiDup',
    'TabUpdate', 'TabNotFound', 'TabInvalid', 'TabAlready', 'TabArchived',
    'CopyNotFoundBtn', 'DetailList', 'FooterHint', 'CloseBtn', 'CancelBtn', 'SubmitBtn',
  ].map(s => p + s)),
  'pasteMarkSoldDialog', 'pasteMarkListedDialog',
].forEach(makeEl);

makeEl('soldStatusFilterV2').value = 'unsold';
makeEl('listedStatusFilterV2').value = 'unlisted';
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
    { id: 1, email: 'a@example.com', sold: false, listed: false },
    { id: 2, email: 'b@example.com', sold: true, sold_at: '2026-12-01T00:00:00', listed: true, listed_at: '2026-12-01T00:00:00' },
  ],
  getAccountsSoldFilter: () => makeEl('soldStatusFilterV2').value || 'unsold',
  getAccountsListedFilter: () => makeEl('listedStatusFilterV2').value || 'unlisted',
  showToast: msg => toasts.push(msg),
  loadAccounts: async () => { reloadCount += 1; },
  api: async (url, opts) => {
    apiCalls.push({ url, opts });
    return await nextApiImpl(url, opts);
  },
  navigator: {
    clipboard: {
      writeText: async text => { copied.push(text); },
    },
  },
  document: {
    getElementById: id => elements.get(id) || null,
    querySelectorAll: sel => (sel === 'dialog[open]' ? openDialogs.slice() : []),
    querySelector: sel => (sel === 'dialog[open]' ? (openDialogs[openDialogs.length - 1] || null) : null),
    createElement: tag => makeEl(`__dyn_${tag}_${elements.size}`),
    body: makeEl('__body'),
  },
};
vm.runInNewContext(scriptMatch[1], ctx);

// Cell renderers
const soldFalseHtml = win.renderSoldCellV2(ctx.ACCOUNTS[0]);
assert.match(soldFalseHtml, />未售</);
assert.match(soldFalseHtml, /openSingleSaleStatusConfirm\(1, 'sold', true\)/);
const soldTrueHtml = win.renderSoldCellV2(ctx.ACCOUNTS[1]);
assert.match(soldTrueHtml, />已售</);
assert.match(soldTrueHtml, /ss-pill--sold/);
assert.match(soldTrueHtml, /openSingleSaleStatusConfirm\(2, 'sold', false\)/);

const listedFalseHtml = win.renderListedCellV2(ctx.ACCOUNTS[0]);
assert.match(listedFalseHtml, />未上架</);
assert.match(listedFalseHtml, /openSingleSaleStatusConfirm\(1, 'listed', true\)/);
const listedTrueHtml = win.renderListedCellV2(ctx.ACCOUNTS[1]);
assert.match(listedTrueHtml, />已上架</);
assert.match(listedTrueHtml, /ss-pill--listed/);

// Toolbar button label sync
assert.equal(makeEl('btnMarkSelectedSoldV2').textContent, '批量已售');
assert.equal(makeEl('btnMarkSelectedListedV2').textContent, '批量已上架');
makeEl('soldStatusFilterV2').value = 'sold';
makeEl('listedStatusFilterV2').value = 'listed';
win.syncSaleStatusToolbarButtons();
assert.equal(makeEl('btnMarkSelectedSoldV2').textContent, '批量取消已售');
assert.equal(makeEl('btnMarkSelectedListedV2').textContent, '批量取消已上架');
makeEl('soldStatusFilterV2').value = 'unsold';
makeEl('listedStatusFilterV2').value = 'unlisted';
win.syncSaleStatusToolbarButtons();

const flush = () => new Promise(r => setTimeout(r, 20));

(async () => {
  // All-already-target selection disables confirm submit button & re-opening open dialog doesn't throw
  makeEl('soldStatusFilterV2').value = 'all';
  ctx.ACCOUNT_SELECTED = new Set([2]);
  win.openBulkSaleStatusConfirm('sold');
  assert.equal(makeEl('ssConfirmSubmitBtn').disabled, true);
  assert.match(makeEl('ssConfirmSubmitBtn').textContent, /无需修改/);
  win.openBulkSaleStatusConfirm('sold'); // should not throw InvalidStateError
  makeEl('ssConfirmCloseBtn').dispatch('click');
  makeEl('soldStatusFilterV2').value = 'unsold';

  // Bulk confirm modal with cross-page selection
  ctx.ACCOUNT_SELECTED = new Set([1, 99]);
  win.openBulkSaleStatusConfirm('sold');
  assert.equal(makeEl('saleStatusConfirmDialog').open, true);
  assert.match(makeEl('ssConfirmTitleText').textContent, /确认批量标记为已售/);
  assert.match(makeEl('ssConfirmList').innerHTML, /a@example\.com/);
  assert.match(makeEl('ssConfirmList').innerHTML, /其他页另有 1 个/);

  nextApiImpl = async (url, opts) => {
    assert.equal(url, '/api/accounts/sale-status/bulk');
    const body = JSON.parse(opts.body);
    assert.deepEqual(body, { field: 'sold', value: true, account_ids: [1, 99] });
    return { ok: true, updated_count: 1, updated_ids: [1], already_target_count: 0, already_target_ids: [], not_found_count: 1, not_found_ids: [99] };
  };
  makeEl('ssConfirmSubmitBtn').dispatch('click');
  await flush();
  assert.equal(makeEl('saleStatusConfirmDialog').open, false);
  assert.equal(ctx.ACCOUNT_SELECTED.size, 0);
  assert.equal(reloadCount, 1);
  assert.match(toasts[toasts.length - 1], /已将 1 个账号标记为「已售」/);

  // Paste mark sold modal: preview -> edit invalidates submit -> re-preview -> submit -> post-refresh
  win.openPasteMarkSoldDialog();
  assert.equal(makeEl('pasteMarkSoldDialog').open, true);
  assert.equal(makeEl('pasteMarkListedDialog').open, false);
  assert.equal(makeEl('ssSoldSubmitBtn').disabled, true);

  makeEl('ssSoldTextarea').value = 'a@example.com---pw---2fa---https://otp.test/view?sig=x\nmissing@example.com';
  nextApiImpl = async (url, opts) => {
    if (url === '/api/accounts/sale-status/preview-by-text') {
      const body = JSON.parse(opts.body);
      assert.equal(body.field, 'sold');
      assert.equal(body.value, true);
      return {
        ok: true,
        non_empty_lines: 2,
        unique_email_count: 2,
        duplicate_count: 0,
        will_update_ids: [1],
        will_update_expected_emails: { '1': 'a@example.com' },
        will_update_count: 1,
        will_update_sample: [{ id: 1, email: 'a@example.com', archived: false }],
        already_target_count: 0,
        already_target_sample: [],
        not_found_count: 1,
        not_found: ['missing@example.com'],
        invalid_count: 0,
        invalid_lines: [],
        archived_matched_count: 0,
        archived_excluded_count: 0,
        archived_excluded: [],
      };
    }
    throw new Error('unexpected ' + url);
  };
  makeEl('ssSoldPreviewBtn').dispatch('click');
  await flush();
  assert.equal(makeEl('ssSoldSubmitBtn').disabled, false);
  assert.equal(makeEl('ssSoldSubmitBtn').textContent, '确认标记为已售 (1)');
  assert.equal(makeEl('ssSoldCopyNotFoundBtn').hidden, false);

  // Editing textarea immediately invalidates preview and disables submit
  makeEl('ssSoldTextarea').value += '\nc@example.com';
  makeEl('ssSoldTextarea').dispatch('input');
  assert.equal(makeEl('ssSoldSubmitBtn').disabled, true);

  // Re-preview & submit
  let postPreviewCalled = false;
  nextApiImpl = async (url, opts) => {
    const body = JSON.parse(opts.body);
    if (url === '/api/accounts/sale-status/preview-by-text') {
      if (postPreviewCalled) {
        return {
          ok: true,
          non_empty_lines: 3,
          unique_email_count: 3,
          duplicate_count: 0,
          will_update_ids: [],
          will_update_count: 0,
          will_update_sample: [],
          already_target_count: 1,
          already_target_sample: [{ id: 1, email: 'a@example.com', archived: false }],
          not_found_count: 1,
          not_found: ['missing@example.com'],
          invalid_count: 0,
          invalid_lines: [],
          archived_matched_count: 0,
          archived_excluded_count: 0,
          archived_excluded: [],
        };
      }
      return {
        ok: true,
        non_empty_lines: 3,
        unique_email_count: 3,
        duplicate_count: 0,
        will_update_ids: [1],
        will_update_expected_emails: { '1': 'a@example.com' },
        will_update_count: 1,
        will_update_sample: [{ id: 1, email: 'a@example.com', archived: false }],
        already_target_count: 0,
        already_target_sample: [],
        not_found_count: 1,
        not_found: ['missing@example.com'],
        invalid_count: 0,
        invalid_lines: [],
        archived_matched_count: 0,
        archived_excluded_count: 0,
        archived_excluded: [],
      };
    }
    if (url === '/api/accounts/sale-status/bulk') {
      assert.deepEqual(body, {
        field: 'sold',
        value: true,
        account_ids: [1],
        expected_emails: { '1': 'a@example.com' },
        exclude_archived: false,
      });
      postPreviewCalled = true;
      return { ok: true, updated_count: 1, updated_ids: [1], already_target_count: 0, already_target_ids: [], not_found_count: 0, not_found_ids: [], email_changed_count: 0, archived_skipped_count: 0 };
    }
    throw new Error('unexpected ' + url);
  };
  makeEl('ssSoldPreviewBtn').dispatch('click');
  await flush();
  makeEl('ssSoldSubmitBtn').dispatch('click');
  await flush();
  assert.equal(reloadCount, 2);
  assert.match(makeEl('ssSoldBanner').textContent, /已成功将 1 个账号标记为「已售」/);
  assert.equal(makeEl('ssSoldSubmitBtn').disabled, true, 'after submit, button disables to prevent double submit');

  // Copy not-found emails
  makeEl('ssSoldCopyNotFoundBtn').dispatch('click');
  await flush();
  assert.equal(copied[copied.length - 1], 'missing@example.com');
  makeEl('ssSoldCloseBtn').dispatch('click');
  assert.equal(makeEl('pasteMarkSoldDialog').open, false);

  // Paste mark listed modal is independent and sends field='listed'
  win.openPasteMarkListedDialog();
  assert.equal(makeEl('pasteMarkListedDialog').open, true);
  assert.equal(makeEl('ssListedTextarea').value, '');
  makeEl('ssListedTextarea').value = 'a@example.com---pw---2fa';
  nextApiImpl = async (url, opts) => {
    const body = JSON.parse(opts.body);
    assert.equal(body.field, 'listed');
    assert.equal(body.value, true);
    return {
      ok: true,
      non_empty_lines: 1,
      unique_email_count: 1,
      duplicate_count: 0,
      will_update_ids: [1],
      will_update_count: 1,
      will_update_sample: [{ id: 1, email: 'a@example.com', archived: false }],
      already_target_count: 0,
      already_target_sample: [],
      not_found_count: 0,
      not_found: [],
      invalid_count: 0,
      invalid_lines: [],
      archived_matched_count: 0,
      archived_excluded_count: 0,
      archived_excluded: [],
    };
  };
  makeEl('ssListedPreviewBtn').dispatch('click');
  await flush();
  assert.equal(makeEl('ssListedSubmitBtn').disabled, false);
  assert.equal(makeEl('ssListedSubmitBtn').textContent, '确认标记为已上架 (1)');

  // Cancel is blocked during submitting
  let resolveBulk;
  nextApiImpl = (url) => {
    if (url === '/api/accounts/sale-status/bulk') {
      return new Promise(r => { resolveBulk = r; });
    }
    return Promise.resolve({
      ok: true, non_empty_lines: 1, unique_email_count: 1, duplicate_count: 0,
      will_update_ids: [], will_update_count: 0, will_update_sample: [],
      already_target_count: 1, already_target_sample: [], not_found_count: 0, not_found: [],
      invalid_count: 0, invalid_lines: [], archived_matched_count: 0, archived_excluded_count: 0, archived_excluded: [],
    });
  };
  makeEl('ssListedSubmitBtn').dispatch('click');
  const cancelEv = makeEl('pasteMarkListedDialog').dispatch('cancel');
  assert.equal(cancelEv.defaultPrevented, true, 'ESC cancel must be prevented while submitting');
  resolveBulk({ ok: true, updated_count: 1, updated_ids: [1], already_target_count: 0, already_target_ids: [], not_found_count: 0, not_found_ids: [] });
  await flush();
  assert.match(makeEl('ssListedBanner').textContent, /已成功将 1 个账号标记为「已上架」/);
  makeEl('ssListedCloseBtn').dispatch('click');

  // Paste modal warn banner when concurrent email change skips update (updated_count === 0)
  win.openPasteMarkSoldDialog();
  makeEl('ssSoldIncludeArchived').checked = false;
  makeEl('ssSoldTextarea').value = 'a@example.com';
  nextApiImpl = async (url, opts) => {
    const body = JSON.parse(opts.body);
    if (url === '/api/accounts/sale-status/preview-by-text') {
      return {
        ok: true, non_empty_lines: 1, unique_email_count: 1, duplicate_count: 0,
        will_update_ids: [1], will_update_expected_emails: { '1': 'a@example.com' }, will_update_count: 1,
        will_update_sample: [{ id: 1, email: 'a@example.com', archived: false }],
        already_target_count: 0, already_target_sample: [], not_found_count: 0, not_found: [],
        invalid_count: 0, invalid_lines: [], archived_matched_count: 0, archived_excluded_count: 0, archived_excluded: [],
      };
    }
    if (url === '/api/accounts/sale-status/bulk') {
      assert.equal(body.exclude_archived, true);
      assert.deepEqual(body.expected_emails, { '1': 'a@example.com' });
      return {
        ok: true, updated_count: 0, updated_ids: [], already_target_count: 0, already_target_ids: [],
        not_found_count: 0, not_found_ids: [], email_changed_count: 1, email_changed_ids: [1],
        archived_skipped_count: 0, archived_skipped_ids: [],
      };
    }
    throw new Error('unexpected ' + url);
  };
  makeEl('ssSoldPreviewBtn').dispatch('click');
  await flush();
  makeEl('ssSoldSubmitBtn').dispatch('click');
  await flush();
  assert.match(makeEl('ssSoldBanner').className, /ss-notice--warn/);
  assert.match(makeEl('ssSoldBanner').textContent, /期间换绑邮箱跳过 1 个/);

  // Closing dialog via ESC ('close' event) cancels pending debounced preview
  const callsBeforeClose = apiCalls.length;
  makeEl('ssSoldTextarea').value = 'x@example.com';
  makeEl('ssSoldTextarea').dispatch('input');
  makeEl('pasteMarkSoldDialog').open = false;
  makeEl('pasteMarkSoldDialog').dispatch('close');
  await new Promise(r => setTimeout(r, 360));
  assert.equal(apiCalls.length, callsBeforeClose, 'pending preview debounce should be cancelled on dialog close');

  // pageshow (bfcache) resets empty dropdown values back to unsold/unlisted
  makeEl('soldStatusFilterV2').value = '';
  makeEl('listedStatusFilterV2').value = '';
  win.dispatch('pageshow', { persisted: true });
  assert.equal(makeEl('soldStatusFilterV2').value, 'unsold');
  assert.equal(makeEl('listedStatusFilterV2').value, 'unlisted');

  console.log('test_account_sale_status_ui.cjs: ALL PASSED');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
