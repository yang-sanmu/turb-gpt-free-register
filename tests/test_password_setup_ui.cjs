const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const inspHtml = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');
const inspScript = inspHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const legacyHtml = fs.readFileSync('webui/templates/index_legacy.html', 'utf8');

async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }

function harness() {
  const elements = new Map(), requests = [], previews = [], toasts = [], confirmations = [];
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      value: '3', open: false, disabled: false, hidden: false, textContent: '', innerHTML: '',
      scrollTop: 0, querySelector() { return null; }, closest() { return this; },
      classList: { hidden: false, contains() { return this.hidden; } },
      showModal() { this.open = true; }, close() { this.open = false; },
    });
    return elements.get(id);
  }
  const context = vm.createContext({
    document: { hidden: false, getElementById: element },
    SHOW_ARCHIVED_ACCOUNTS: false,
    AbortController,
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    ACCOUNT_SELECTED: new Set([10, 11]),
    confirm(msg) { confirmations.push(msg); return true; },
    setTimeout() { return 1; }, clearTimeout() {}, setInterval() {},
    showToast(msg) { toasts.push(msg); },
    loadAccounts() {}, loadSummary() {},
    esc(v) { return String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); },
    api(url, options) {
      if (url.endsWith('/preview')) {
        previews.push({ url, options });
        return Promise.resolve({ ok: true, total_count: 5 });
      }
      return new Promise((resolve, reject) => {
        requests.push({ url, options, resolve, reject });
      });
    },
  });
  const run = src => vm.runInContext(src, context);
  run(inspScript);
  return {
    element, requests, previews, toasts, confirmations, run,
    async resolve(i, val) { requests[i].resolve(val); await flush(); },
  };
}

(async () => {
  // 1. 验证新旧页面均存在「一键设密码」入口，新版存在批量按钮、设密选项弹窗与日志面板
  assert.match(indexHtml, /id="btnSetupAllPasswords"[^>]*startAccountInspection\('password_setup'\)/);
  assert.match(legacyHtml, /id="btnSetupAllPasswords"[^>]*startAccountInspection\('password_setup'\)/);
  assert.match(indexHtml, /id="btnSetupSelectedPasswordsV2"/);
  assert.match(indexHtml, /id="passwordSetupLogPanel"/);
  assert.match(indexHtml, /id="passwordSetupModalV2"/);
  assert.match(indexHtml, /id="passwordSetupResetIfExistsV2"/);
  assert.match(indexHtml, /若存在密码则重设密码/);
  assert.match(inspHtml, /id="inspectionPasswordOptions"/);
  assert.match(inspHtml, /id="inspectionResetIfExists"/);
  assert.match(inspHtml, /若存在密码则重设密码/);

  // 2. 验证 account_inspections.html 中 password_setup 模式启动、预览、reset_if_exists 选项、进度列、停止排队和失败重试
  const h = harness();
  await h.resolve(0, { active: null, total: 0, items: [] });

  h.run("startAccountInspection('password_setup')");
  await flush();
  assert.equal(h.element('inspectionStartTitle').textContent, '启动设置密码');
  assert.equal(h.element('btnConfirmInspection').textContent, '开始设置密码');
  assert.equal(h.element('inspectionEmailOptions').hidden, true);
  assert.equal(h.element('inspectionPasswordOptions').hidden, false);
  assert.equal(h.element('inspectionResetIfExists').checked, false);
  assert.equal(h.element('inspectionFailedOption').textContent, '最近一次设置密码失败');
  assert.deepEqual(JSON.parse(h.previews[0].options.body), {
    archived: '0', mode: 'password_setup', scope: 'all', reset_if_exists: false,
  });

  // 勾选「若存在密码则重设密码」后提交，载荷携带 reset_if_exists: true
  h.element('inspectionResetIfExists').checked = true;
  const submit = h.run('submitAccountInspection({preventDefault(){}})');
  assert.deepEqual(JSON.parse(h.requests[1].options.body), {
    workers: 3, archived: '0', mode: 'password_setup', scope: 'all', reset_if_exists: true,
  });
  await h.resolve(1, { ok: true });
  await submit;

  // 运行态支持停止排队与“正在设密码 N 个”提示
  await h.resolve(2, {
    active: { id: 12, mode: 'password_setup', status: 'running', can_stop: true, stop_requested: false, running_count: 2 },
    total: 1,
    items: [{
      id: 12, mode: 'password_setup', archived: '0', status: 'running', workers: 3,
      created_at: '2026-12-14T15:50:00', total_count: 5, checked_count: 2, skipped_count: 1,
      processed_count: 3, failure_count: 1,
      password_setup_success_count: 1, password_setup_failed_count: 1,
      selection: { scope: 'all', reset_if_exists: true },
      failure_details_available: true,
    }],
  });
  assert.equal(h.element('inspectionRunningCount').textContent, '正在设密码 2 个');
  assert.equal(h.element('inspectionStopQueue').hidden, false);
  assert.match(h.element('btnSetupAllPasswords').textContent, /一键设密码 · 查看进度/);
  assert.match(h.element('inspectionHistoryContent').innerHTML, /设密结果/);
  assert.match(h.element('inspectionHistoryContent').innerHTML, /若存在密码则重设/);

  // 完成后显示「重试设密失败项」按钮，重试时恢复 reset_if_exists 勾选状态
  h.run('refreshInspectionHistory()');
  await h.resolve(3, {
    active: null,
    total: 1,
    items: [{
      id: 12, mode: 'password_setup', archived: '0', status: 'completed', workers: 3,
      created_at: '2026-12-14T15:50:00', finished_at: '2026-12-14T15:52:00',
      total_count: 5, checked_count: 4, skipped_count: 1, processed_count: 5, failure_count: 2,
      password_setup_success_count: 3, password_setup_failed_count: 1,
      selection: { scope: 'all', reset_if_exists: true },
      failure_details_available: true,
    }],
  });
  const historyMarkup = h.element('inspectionHistoryContent').innerHTML;
  assert.match(historyMarkup, /retryInspectionFailures\(12, 'password_setup', '0'\)/);
  assert.match(historyMarkup, /重试设密失败项/);

  h.run("retryInspectionFailures(12, 'password_setup', '0')");
  await flush();
  assert.equal(h.element('inspectionPasswordOptions').hidden, false);
  assert.equal(h.element('inspectionResetIfExists').checked, true);

  // 切换至非 password_setup 模式时隐藏密码选项且不携带 reset_if_exists
  h.run("startAccountInspection('live')");
  await flush();
  assert.equal(h.element('inspectionPasswordOptions').hidden, true);
  assert.equal(h.run('inspectionSelectionOptions().reset_if_exists'), undefined);

  h.run('openInspectionFailures(12)');
  await h.resolve(4, {
    task: { mode: 'password_setup', archived: '0' },
    total: 2,
    details_available: true,
    items: [
      { account_id: 1, email: 'fail@example.test', status: 'password_setup_failed', error: 'OTP 超时', failed_at: '2026-12-14T15:51:00' },
      { account_id: 2, email: 'skip@example.test', status: 'password_already_set', error: '服务端已有密码', failed_at: '2026-12-14T15:51:10' },
    ],
  });
  const failMarkup = h.element('inspectionFailuresContent').innerHTML;
  assert.match(failMarkup, /设置密码失败/);
  assert.match(failMarkup, /已有密码跳过/);

  // 3. 验证 index.html 的 _passwordCellV2 渲染规则（仅无密码且非废账号显示“设密码”按钮）
  const fnMatch = indexHtml.match(/function _passwordCellV2\(r\)\s*\{[\s\S]*?\n\}\nfunction _totpCellV2/);
  assert.ok(fnMatch, '_passwordCellV2 function not found in index.html');
  const cellCtx = vm.createContext({
    esc(v) { return String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); },
    short(s, n) { return String(s || '').length > n ? String(s).slice(0, n) + '…' : String(s || ''); },
  });
  vm.runInContext(fnMatch[0].replace(/\nfunction _totpCellV2$/, ''), cellCtx);

  const hasPwHtml = cellCtx._passwordCellV2({ id: 1, password: 'SecretPassword!123' });
  assert.match(hasPwHtml, /SecretPassword!123/);
  assert.doesNotMatch(hasPwHtml, /data-account-password-setup/);

  const noPwHtml = cellCtx._passwordCellV2({ id: 2, password: '', live_check_status: 'live' });
  assert.match(noPwHtml, /data-account-password-setup="2"/);
  assert.match(noPwHtml, /设密码/);

  const runningHtml = cellCtx._passwordCellV2({ id: 3, password: '', password_setup_status: 'running' });
  assert.match(runningHtml, /设密中/);
  assert.doesNotMatch(runningHtml, /data-account-password-setup/);

  const deadHtml = cellCtx._passwordCellV2({ id: 4, password: '', live_check_status: 'deactivated' });
  assert.doesNotMatch(deadHtml, /data-account-password-setup/);

  // 4. 验证 index.html 的单个与批量「设置密码」弹窗逻辑及 reset_if_exists 透传
  const modalMatch = indexHtml.match(/let PASSWORD_SETUP_MODAL_STATE[\s\S]*?async function setupSelectedPasswords\(\) \{[\s\S]*?\n\}/);
  assert.ok(modalMatch, 'password setup modal script not found in index.html');
  const modalEls = new Map();
  const modalApiCalls = [];
  const modalToasts = [];
  function modalEl(sel) {
    const id = sel.startsWith('#') ? sel.slice(1) : sel;
    if (!modalEls.has(id)) modalEls.set(id, {
      textContent: '', checked: false, disabled: false,
      classList: {
        hidden: true,
        add(c) { if (c === 'hidden') this.hidden = true; },
        remove(c) { if (c === 'hidden') this.hidden = false; },
        contains(c) { return c === 'hidden' ? this.hidden : false; },
      },
      addEventListener() {},
    });
    return modalEls.get(id);
  }
  const keydownListeners = [];
  const modalCtx = vm.createContext({
    $: modalEl,
    document: {
      getElementById: id => modalEl(id),
      addEventListener(ev, fn) { if (ev === 'keydown') keydownListeners.push(fn); },
    },
    ACCOUNTS: [{ id: 101, email: 'single@example.test' }, { id: 102, email: 'bulk@example.test' }],
    ACCOUNT_SELECTED: new Set([101, 102]),
    planStatusRevision: 'v1',
    updateModalScrollLock() {},
    updateAccountSelectionUi() {},
    closePasswordSetupLog() {},
    showToast(msg) { modalToasts.push(msg); },
    async loadAccounts() {},
    async pollAccountPlanStatuses() {},
    scheduleQuotaFastPollIfNeeded() {},
    async api(url, options) {
      modalApiCalls.push({ url, body: JSON.parse(options.body) });
      if (url.endsWith('/password-setup-bulk')) {
        return { ok: true, started: [{ id: 101 }], started_count: 1, skipped_count: 1 };
      }
      return { ok: true, message: '设置密码任务已入队' };
    },
  });
  vm.runInContext(modalMatch[0], modalCtx);

  // Escape 键可关闭弹窗
  await modalCtx.setupAccountPassword(101, null);
  assert.equal(modalEl('passwordSetupModalV2').classList.hidden, false);
  keydownListeners.forEach(fn => fn({ key: 'Escape' }));
  assert.equal(modalEl('passwordSetupModalV2').classList.hidden, true);

  // 单个设置密码：默认未勾选，勾选后提交 reset_if_exists: true
  await modalCtx.setupAccountPassword(101, null);
  assert.equal(modalEl('passwordSetupModalV2').classList.hidden, false);
  assert.equal(modalEl('passwordSetupTitleV2').textContent, '设置密码');
  assert.equal(modalEl('passwordSetupResetIfExistsV2').checked, false);
  modalEl('passwordSetupResetIfExistsV2').checked = true;
  await modalCtx.submitPasswordSetupModal();
  assert.equal(modalEl('passwordSetupModalV2').classList.hidden, true);
  assert.deepEqual(modalApiCalls[0], {
    url: '/api/accounts/101/password-setup',
    body: { reset_if_exists: true },
  });

  // 批量设置密码：打开后重置为未勾选，勾选后批量提交 reset_if_exists: true
  await modalCtx.setupSelectedPasswords();
  assert.equal(modalEl('passwordSetupModalV2').classList.hidden, false);
  assert.equal(modalEl('passwordSetupTitleV2').textContent, '批量设置密码');
  assert.equal(modalEl('passwordSetupResetIfExistsV2').checked, false);
  modalEl('passwordSetupResetIfExistsV2').checked = true;
  await modalCtx.submitPasswordSetupModal();
  assert.deepEqual(modalApiCalls[1], {
    url: '/api/accounts/password-setup-bulk',
    body: { account_ids: [101, 102], reset_if_exists: true },
  });

  console.log('test_password_setup_ui.cjs OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
