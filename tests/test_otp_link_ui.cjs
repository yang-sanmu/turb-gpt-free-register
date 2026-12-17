const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const dialogHtml = fs.readFileSync('webui/templates/otp_gateway_dialog.html', 'utf8');
const pageHtml = fs.readFileSync('webui/templates/otp_gateway_page.html', 'utf8');
const inspectionHtml = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');
const extractHtml = fs.readFileSync('webui/templates/extract_link_batch.html', 'utf8');

// 1) Markup & CSS [hidden] checks
assert.match(indexHtml, /id="otpLinkStatusFilterV2"/);
assert.match(indexHtml, /<option value="set">取码链接：已设<\/option>/);
assert.match(indexHtml, /<option value="unset">取码链接：未设<\/option>/);
assert.match(indexHtml, /id="btnCopySelectedLoginCredentialsWithOtpV2"[^>]*>复制登录凭据\(含取码链接\)<\/button>/);
assert.match(indexHtml, /data-account-copy-secret="login_credentials_with_otp"/);
assert.match(indexHtml, /<col class="col-otp-link">/);
assert.match(indexHtml, /<th class="col-otp-link">取码链接<\/th>/);
assert.match(indexHtml, /<td class="col-otp-link">\$\{typeof renderOtpLinkCellV2 === 'function'/);
assert.match(indexHtml, /colspan="15"/);
assert.match(indexHtml, /'btnCopySelectedLoginCredentialsWithOtpV2'/);
assert.match(dialogHtml, /\.og-dialog \[hidden\]\s*\{\s*display:\s*none !important;\s*\}/);
assert.match(pageHtml, /\[hidden\]\s*\{\s*display:\s*none !important;\s*\}/);

// Both /api/accounts and /api/accounts/plan-check-status forward otp_link_status
const urlMatches = indexHtml.match(/&otp_link_status=\$\{encodeURIComponent\(otpLinkStatus\)\}/g) || [];
assert.equal(urlMatches.length, 2, 'loadAccounts and pollAccountPlanStatuses should both pass otp_link_status');

// Ensure otp_gateway_page.html does not leak shouldRefreshPreview into btnSaveCfg / btnTestHealth
const srpMatches = pageHtml.match(/shouldRefreshPreview/g) || [];
assert.equal(srpMatches.length, 3, 'shouldRefreshPreview should only appear in btnGenerate (let, assign, finally)');

// 2) Forwarding checks in companion templates
assert.match(dialogHtml, /getAccountsOtpLinkFilter/);
assert.match(dialogHtml, /id="ogSingleCopyCredWithOtp"/);
assert.match(dialogHtml, /id="ogSingleClearBtn"/);
assert.match(pageHtml, /id="genOtpLink"/);
assert.match(inspectionHtml, /otpLinkStatus = getAccountsOtpLinkFilter\(\)/);
assert.match(extractHtml, /otpLinkStatus = getAccountsOtpLinkFilter\(\)/);
assert.match(extractHtml, /id="ebBtnCopyAllCredentialsWithOtp"/);
assert.match(extractHtml, /data-eb-copy-secret="login_credentials_with_otp"/);
assert.match(extractHtml, /未设取码链接已留空/);

// 3) Evaluate helper functions from otp_gateway_dialog.html inside a VM sandbox
const scriptMatch = dialogHtml.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(scriptMatch, 'otp_gateway_dialog.html should contain a script block');

const toasts = [];
const copied = [];
const apiCalls = [];
const elements = new Map();
let openDialogs = [];
let execCommandResult = true;
let lastTextareaHost = null;
let clipboardFail = false;
let nextApiImpl = async () => ({});

function makeEl(id) {
  if (!elements.has(id)) {
    const attrs = new Map();
    const listeners = new Map();
    const el = {
      id,
      value: '',
      hidden: false,
      disabled: false,
      textContent: '',
      innerHTML: '',
      className: '',
      href: '',
      checked: false,
      options: [],
      dataset: {},
      style: {},
      parentNode: null,
      children: [],
      setAttribute(k, v) { attrs.set(k, String(v)); },
      removeAttribute(k) { attrs.delete(k); if (k === 'href') el.href = ''; },
      hasAttribute(k) { return attrs.has(k); },
      addEventListener(ev, fn) {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      dispatch(ev) {
        for (const fn of listeners.get(ev) || []) fn({});
      },
      appendChild(child) {
        child.parentNode = el;
        el.children.push(child);
        if (child._isTextarea) lastTextareaHost = el;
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
        if (!openDialogs.includes(el)) openDialogs.push(el);
      },
      close() {
        openDialogs = openDialogs.filter(d => d !== el);
        el.dispatch('close');
      },
    };
    elements.set(id, el);
  }
  return elements.get(id);
}

const bodyEl = makeEl('__body__');
const win = { isSecureContext: true };
let mockLines = [];
const ctx = vm.createContext({
  window: win,
  navigator: {
    clipboard: {
      writeText: async text => {
        if (clipboardFail) throw new Error('denied');
        copied.push(text);
      },
    },
  },
  document: {
    getElementById: id => (id === 'ogDialogToast' ? (elements.get(id) || null) : makeEl(id)),
    querySelector: sel => (sel.includes('dialog') ? (openDialogs[0] || null) : null),
    querySelectorAll: sel => (sel.includes('dialog') ? [...openDialogs] : []),
    createElement: tag => {
      const el = makeEl(`__dyn_${tag}_${elements.size}`);
      if (tag === 'textarea') el._isTextarea = true;
      return el;
    },
    execCommand: () => execCommandResult,
    body: bodyEl,
  },
  ACCOUNT_SELECTED: new Set([1, 2]),
  showToast: msg => toasts.push(msg),
  fetchAccountSecrets: async (ids, field) => {
    assert.deepEqual(ids, [1, 2]);
    assert.equal(field, 'login_credentials_with_otp');
    return mockLines;
  },
  api: async (url, opts) => {
    apiCalls.push({ url, opts });
    return nextApiImpl(url, opts);
  },
  esc: s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  URL: { createObjectURL: () => 'blob:x', revokeObjectURL() {} },
  Blob: class {},
  setTimeout,
  clearTimeout,
  confirm: () => true,
  Number,
  String,
  Array,
  Object,
  Set,
  Date,
  Math,
  Error,
  JSON,
  encodeURIComponent,
});

vm.runInContext(scriptMatch[1], ctx);

// isOtpLinkMissingInLine tests (including permanent sig ending in '---')
assert.equal(win.isOtpLinkMissingInLine('a@x.com---p---t---'), true);
assert.equal(win.isOtpLinkMissingInLine('a@x.com---------'), true);
assert.equal(win.isOtpLinkMissingInLine('a@x.com---p---t'), true);
assert.equal(win.isOtpLinkMissingInLine('a@x.com---p---t---https://gw.example/view?sig=abc'), false);
assert.equal(win.isOtpLinkMissingInLine('a@x.com---p---t---https://gw.example/view?sig=abc---'), false);

// renderOtpLinkCellV2 tests
assert.match(win.renderOtpLinkCellV2({ id: 0 }), /acc-v2-muted/);
assert.match(win.renderOtpLinkCellV2({ id: -3 }), /acc-v2-muted/);
assert.match(win.renderOtpLinkCellV2({ id: 'bad' }), /acc-v2-muted/);

const htmlUnset = win.renderOtpLinkCellV2({ id: 7, otp_link_set: false });
assert.match(htmlUnset, /status-used/);
assert.match(htmlUnset, />未设</);
assert.match(htmlUnset, /openOtpGatewaySingleDialog\(7\)/);

const htmlSet = win.renderOtpLinkCellV2({
  id: 8,
  otp_link_set: true,
  otp_link_expired: false,
  otp_link_endpoint: 'view',
  otp_link_expires_at: '2099-01-01 00:00:00',
});
assert.match(htmlSet, /status-success/);
assert.match(htmlSet, />已设</);
assert.match(htmlSet, /2099-01-01 00:00:00/);
assert.doesNotMatch(htmlSet, /已过期/);

const htmlExpired = win.renderOtpLinkCellV2({
  id: 9,
  otp_link_set: true,
  otp_link_expired: true,
  otp_link_endpoint: 'code',
  otp_link_expires_at: '2020-01-01 00:00:00',
});
assert.match(htmlExpired, /status-running/);
assert.match(htmlExpired, />已设</);
assert.match(htmlExpired, /已过期/);

(async () => {
  // Bulk copy with 1 missing
  mockLines = [
    'a@example.com---p1---t1---https://gw.example/view?email=a&sig=1',
    'b@example.com---p2---t2---',
  ];
  await win.copySelectedAccountLoginCredentialsWithOtp();
  assert.equal(copied.length, 1);
  assert.equal(copied[0], mockLines.join('\n'));
  assert.match(toasts[toasts.length - 1], /其中 1 个未设取码链接已留空/);
  assert.equal(makeEl('btnCopySelectedLoginCredentialsWithOtpV2').disabled, false);

  // Bulk copy with none missing (including sig ending in '---')
  mockLines = [
    'a@example.com---p1---t1---https://gw.example/view?email=a&sig=1---',
    'b@example.com---p2---t2---https://gw.example/view?email=b&sig=2',
  ];
  await win.copySelectedAccountLoginCredentialsWithOtp();
  assert.equal(copied.length, 2);
  assert.doesNotMatch(toasts[toasts.length - 1], /留空/);

  // Fallback copy inside open dialog mounts textarea on dialog (not body), and reports failure when execCommand returns false
  clipboardFail = true;
  const dlg = makeEl('otpGatewaySingleDialog');
  openDialogs = [dlg];
  execCommandResult = false;
  await win.copySelectedAccountLoginCredentialsWithOtp();
  assert.equal(lastTextareaHost, dlg);
  // Inline toast shown inside dialog with failure message (never success)
  const toastInsideDlg = dlg.children.find(c => c.id === 'ogDialogToast');
  assert.ok(toastInsideDlg, 'toast should be rendered inside open dialog');
  assert.match(toastInsideDlg.textContent, /复制失败/);
  clipboardFail = false;
  execCommandResult = true;
  openDialogs = [];

  // openOtpGatewaySingleDialog: resets stale disabled buttons and does NOT call POST when GET fails
  makeEl('ogSingleRegenBtn').disabled = true;
  makeEl('ogSingleClearBtn').disabled = true;
  apiCalls.length = 0;
  nextApiImpl = async url => {
    if (url === '/api/otp-gateway/status') return { configured: true, default_ttl_seconds: 604800, require_exp: true };
    if (url === '/api/accounts/55/otp-link') throw new Error('HTTP 500');
    throw new Error('unexpected call: ' + url);
  };
  await win.openOtpGatewaySingleDialog(55);
  assert.equal(makeEl('ogSingleRegenBtn').disabled, false);
  assert.equal(makeEl('ogSingleClearBtn').disabled, false);
  assert.equal(apiCalls.filter(c => (c.opts?.method || 'GET') === 'POST').length, 0);
  assert.equal(makeEl('ogSingleMode').textContent, '读取失败');
  assert.equal(makeEl('ogSingleBanner').hidden, false);

  // openOtpGatewaySingleDialog: strips unsafe javascript: href and keeps clearBtn visible when saved
  apiCalls.length = 0;
  nextApiImpl = async url => {
    if (url === '/api/otp-gateway/status') return { configured: true, default_ttl_seconds: 604800, require_exp: true };
    if (url === '/api/accounts/56/otp-link') {
      return {
        is_set: true,
        saved: true,
        email: 'u@example.com',
        mode: 'direct',
        view_url: 'javascript:alert(1)',
        code_url: '',
        expired: false,
      };
    }
    throw new Error('unexpected call: ' + url);
  };
  await win.openOtpGatewaySingleDialog(56);
  assert.equal(makeEl('ogSingleOpenView').hidden, true);
  assert.equal(makeEl('ogSingleOpenView').href, '');
  assert.equal(makeEl('ogSingleClearBtn').hidden, false);

  console.log('test_otp_link_ui.cjs OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
