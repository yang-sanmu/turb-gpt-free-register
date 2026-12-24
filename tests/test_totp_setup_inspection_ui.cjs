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
        return Promise.resolve({ ok: true, total_count: 6 });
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
  // 1. 新旧账号页工具栏均存在「一键开2FA」入口
  assert.match(indexHtml, /id="btnSetupAllTotp"[^>]*startAccountInspection\('totp_setup'\)/);
  assert.match(legacyHtml, /id="btnSetupAllTotp"[^>]*startAccountInspection\('totp_setup'\)/);
  assert.match(inspHtml, /一键开2FA/);

  // 2. 启动弹窗与预览参数校验
  const h = harness();
  await h.resolve(0, { active: null, total: 0, items: [] });

  h.run("startAccountInspection('totp_setup')");
  await flush();
  assert.equal(h.element('inspectionStartTitle').textContent, '启动开启2FA');
  assert.equal(h.element('btnConfirmInspection').textContent, '开始开启2FA');
  assert.equal(h.element('inspectionEmailOptions').hidden, true);
  assert.equal(h.element('inspectionPasswordOptions').hidden, true);
  assert.equal(h.element('inspectionFailedOption').textContent, '最近一次开启2FA失败');
  assert.deepEqual(JSON.parse(h.previews[0].options.body), {
    archived: '0', mode: 'totp_setup', scope: 'all',
  });

  // 3. 提交并验证运行态提示、停止排队与 2FA结果 列
  const submit = h.run('submitAccountInspection({preventDefault(){}})');
  assert.deepEqual(JSON.parse(h.requests[1].options.body), {
    workers: 3, archived: '0', mode: 'totp_setup', scope: 'all',
  });
  await h.resolve(1, { ok: true });
  await submit;

  await h.resolve(2, {
    active: { id: 21, mode: 'totp_setup', status: 'running', can_stop: true, stop_requested: false, running_count: 2 },
    total: 1,
    items: [{
      id: 21, mode: 'totp_setup', archived: '0', status: 'running', workers: 3,
      created_at: '2026-12-15T09:10:00', total_count: 6, checked_count: 3, skipped_count: 1,
      processed_count: 4, failure_count: 1,
      totp_setup_success_count: 2, totp_setup_failed_count: 1,
      selection: { scope: 'all' },
      failure_details_available: true,
    }],
  });
  assert.equal(h.element('inspectionRunningCount').textContent, '正在开启2FA 2 个');
  assert.equal(h.element('inspectionStopQueue').hidden, false);
  assert.equal(h.element('btnSetupAllTotp').textContent, '一键开2FA · 查看进度');
  assert.match(h.element('inspectionHistoryContent').innerHTML, /2FA结果/);

  // 4. 停止排队确认文案与接口
  const stopping = h.run('stopInspectionQueue()');
  assert.match(h.confirmations[0], /2FA设置/);
  assert.equal(h.requests[3].url, '/api/accounts/inspections/21/stop-queue');
  await h.resolve(3, { ok: true });
  await stopping;

  // 5. 任务完成后显示「重试2FA失败项」并可进入 history_failed 重试
  await h.resolve(4, {
    active: null,
    total: 1,
    items: [{
      id: 21, mode: 'totp_setup', archived: '0', status: 'completed', workers: 3,
      created_at: '2026-12-15T09:10:00', finished_at: '2026-12-15T09:12:00',
      total_count: 6, checked_count: 5, skipped_count: 1, processed_count: 6, failure_count: 1,
      totp_setup_success_count: 4, totp_setup_failed_count: 1,
      selection: { scope: 'all' },
      failure_details_available: true,
    }],
  });
  const historyMarkup = h.element('inspectionHistoryContent').innerHTML;
  assert.match(historyMarkup, /openInspectionContinueDialog\(21, 'retry_failed'\)/);
  assert.match(historyMarkup, /重试2FA失败项/);

  h.run("retryInspectionFailures(21, 'totp_setup', '0')");
  await flush();
  assert.equal(h.element('inspectionSelectionScope').value, 'history_failed');
  assert.equal(h.run('inspectionSelectionOptions().source_inspection_id'), 21);

  // 6. 失败详情弹窗显示「开启2FA失败」状态
  h.run('openInspectionFailures(21)');
  await h.resolve(5, {
    task: { mode: 'totp_setup', archived: '0' },
    total: 1,
    details_available: true,
    items: [
      { account_id: 2, email: 'user2@beta.test', status: 'totp_setup_failed', error: '邮箱验证码超时', failed_at: '2026-12-15T09:11:00' },
    ],
  });
  const failMarkup = h.element('inspectionFailuresContent').innerHTML;
  assert.match(failMarkup, /开启2FA失败/);
  assert.match(failMarkup, /邮箱验证码超时/);

  console.log('test_totp_setup_inspection_ui.cjs OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
