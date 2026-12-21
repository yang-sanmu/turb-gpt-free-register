const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('webui/templates/extract_link_batch.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

async function flush() {
  for (let i = 0; i < 16; i++) await Promise.resolve();
}

function createHarness() {
  const elements = new Map();
  const requests = [];
  const toasts = [];
  const copied = [];
  const execCopyAppendedTo = [];
  let execCopyResult = true;
  let accountsReloaded = 0;
  let inspectionHistoryOpened = 0;
  const startedInspections = [];
  let startedRun = false;
  let deferStatusResolve = null;
  const deferredDetailResolvers = new Map();

  function makeEl(id) {
    if (!elements.has(id)) {
      const attrs = new Map();
      elements.set(id, {
        id,
        value: id === 'ebScopeSelect' ? 'all' : (id === 'ebGenericWorkers' ? '3' : ''),
        checked: id === 'ebSkipSucceeded',
        open: false,
        hidden: false,
        disabled: false,
        textContent: '',
        innerHTML: '',
        className: '',
        style: {},
        dataset: {},
        classList: {
          _set: new Set(),
          toggle(c, f) { if (f) this._set.add(c); else this._set.delete(c); },
          contains(c) { return this._set.has(c); },
        },
        listeners: {},
        addEventListener(ev, fn) { this.listeners[ev] = fn; },
        appendChild(node) { execCopyAppendedTo.push({ host: id, value: node.value }); },
        setAttribute(k, v) { attrs.set(k, v); },
        getAttribute(k) { return attrs.get(k); },
        showModal() { this.open = true; },
        close() { this.open = false; },
      });
    }
    return elements.get(id);
  }

  const radioAll = { value: 'all', checked: true };
  const radioTrial = { value: 'plus_trial', checked: false };
  const tabs = ['succeeded', 'active', 'failed', 'skipped_canceled', 'history'].map(name => ({
    dataset: { ebTab: name },
    classList: {
      _active: name === 'succeeded',
      toggle(c, f) { if (c === 'is-active') this._active = !!f; },
    },
  }));

  const context = vm.createContext({
    window: {},
    document: {
      hidden: false,
      getElementById: makeEl,
      querySelector(sel) {
        if (sel === 'input[name="ebEligibility"]:checked') return radioTrial.checked ? radioTrial : radioAll;
        return null;
      },
      querySelectorAll(sel) {
        if (sel === 'input[name="ebEligibility"]') return [radioAll, radioTrial];
        if (sel === '[data-eb-tab]') return tabs;
        return [];
      },
      createElement() {
        return { style: {}, value: '', setAttribute() {}, focus() {}, select() {}, click() {}, remove() {} };
      },
      body: { appendChild(node) { execCopyAppendedTo.push({ host: 'body', value: node.value }); } },
      execCommand() { return execCopyResult; },
    },
    navigator: {
      clipboard: {
        async writeText(text) { copied.push(text); },
      },
    },
    localStorage: {
      _m: new Map(),
      getItem(k) { return this._m.get(k) || null; },
      setItem(k, v) { this._m.set(k, v); },
      removeItem(k) { this._m.delete(k); },
    },
    SHOW_ARCHIVED_ACCOUNTS: false,
    ACCOUNT_SELECTED: new Set([1, 2]),
    confirm() { return true; },
    setTimeout() { return 1; },
    clearTimeout() {},
    setInterval() { return 1; },
    showToast(msg) { toasts.push(msg); },
    loadAccounts() { accountsReloaded++; },
    loadSummary() {},
    openInspectionHistory() { inspectionHistoryOpened++; },
    startAccountInspection(mode, opts) { startedInspections.push({ mode, opts }); },
    esc(v) {
      return String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    },
    api(url, opts) {
      requests.push({ url, opts });
      if (url.startsWith('/api/extract-link/lumen-flow/status')) {
        const resp = {
          ok: true,
          provider: 'lumen_flow',
          provider_label: 'Lumen Flow',
          link_type: 'ideal',
          has_cdk: true,
          lumen_options: {
            payment_method: 'IDEAL',
            plan_name: 'chatgptplusplan',
            processing_mode: 'auto',
            checkout_country: 'DE',
            apply_promotion: 'auto',
            promotion_campaign_id: '',
            promo_code: '',
            max_amount_cents: 0,
            max_concurrent: 0,
          },
          service_status: {
            acceptingTasks: true,
            acceptUserProxy: false,
            strictModePaymentMethods: ['IDEAL'],
            blockedEmailDomains: {},
            paypalMarkets: [],
          },
          cdk_info: {
            valid: true,
            remainingUses: 8,
            reservedUses: 2,
            allowedPlans: ['chatgptplusplan'],
            defaultConcurrent: 3,
            maxConcurrent: 5,
            maxActiveTasks: 100,
          },
        };
        if (deferStatusResolve === 'pending') {
          return new Promise(resolve => { deferStatusResolve = () => resolve(resp); });
        }
        return Promise.resolve(resp);
      }
      if (url === '/api/accounts/extract-link-batch/preview') {
        const body = JSON.parse(opts.body);
        const cnt = body.eligibility === 'plus_trial' ? 2 : 5;
        return Promise.resolve({ ok: true, total_count: cnt, skipped_subscribed_count: 3, skipped_succeeded_count: 1, busy_excluded_count: 0 });
      }
      if (url === '/api/accounts/extract-link-batch' && opts?.method === 'POST') {
        startedRun = true;
        return Promise.resolve({
          ok: true,
          run: { id: 42, status: 'running', total_count: 5, succeeded_count: 0 },
        });
      }
      if (url.startsWith('/api/accounts/extract-link-batch?page=')) {
        if (!startedRun) {
          return Promise.resolve({ ok: true, active: null, items: [], total: 0 });
        }
        const page = Number(url.split('page=')[1] || 1);
        return Promise.resolve({
          ok: true,
          active: page === 1 ? { id: 42, status: 'running', total_count: 5, succeeded_count: 1 } : null,
          items: [{ id: page === 2 ? 21 : 42, status: 'completed', total_count: 5, succeeded_count: 1, failed_count: 1, skipped_count: 1, canceled_count: 2, processed_count: 5, provider: 'lumen_flow', provider_label: 'Lumen Flow', link_type: 'paypal', eligibility: 'plus_trial', scope: 'all', archived: '0', lumen_options: { payment_method: 'PAYPAL', plan_name: 'chatgptgoplan', processing_mode: 'STANDARD', checkout_country: 'US', apply_promotion: 'false', promotion_campaign_id: '', promo_code: 'GO1', max_amount_cents: -1, max_concurrent: 2 }, service_status: { resolvedProcessingMode: 'STRICT' } }],
          total: 25,
        });
      }
      const basePath = url.split('?')[0];
      if (basePath === '/api/accounts/extract-link-batch/42' || basePath === '/api/accounts/extract-link-batch/21' || basePath === '/api/accounts/extract-link-batch/77' || basePath === '/api/accounts/extract-link-batch/88') {
        const rid = basePath.endsWith('/21') ? 21 : (basePath.endsWith('/77') ? 77 : (basePath.endsWith('/88') ? 88 : 42));
        if (rid === 88) {
          const qs = url.includes('?') ? new URLSearchParams(url.split('?')[1]) : null;
          const catFilter = qs && qs.get('failed_categories') ? qs.get('failed_categories').split(',').filter(Boolean) : [];
          const allFailed = [
            { id: 801, account_id: 81, email: 'fail81@example.test', status: 'failed', failure_code: 'PIX_INELIGIBLE', failure_category: 'ineligible', failure_category_label: '资格不符', error: 'PIX ineligible 今日应付非 0', remote_task_id: 'b88', completed_at: '2026-12-15T22:00:00' },
            { id: 805, account_id: 85, email: 'net85@example.test', status: 'failed', failure_code: 'PIX_ERROR', failure_category: 'upstream_network', failure_category_label: '上游 / 网络异常', error: 'PIX error payment_pages/init [400]', remote_task_id: 'b88', completed_at: '2026-12-15T22:01:00' },
            { id: 806, account_id: 86, email: 'dead86@example.test', status: 'failed', failure_code: 'PIX_TOKEN_DEAD', failure_category: 'token_dead', failure_category_label: 'AT 失效', error: 'PIX token_dead AT 已失效', remote_task_id: 'b88', completed_at: '2026-12-15T22:02:00' },
          ];
          const shownFailed = catFilter.length ? allFailed.filter(it => catFilter.includes(it.failure_category)) : allFailed;
          return Promise.resolve({
            ok: true,
            run: {
              id: 88, status: 'stopped', provider: 'pix', provider_label: 'Colorarr PIX', link_type: 'pix',
              eligibility: 'all', scope: 'all', archived: '0', created_at: '2026-12-15T21:47:43',
              finished_at: '2026-12-15T22:03:19',
              total_count: 7, processed_count: 7, succeeded_count: 1, active_count: 0, pending_count: 0,
              failed_count: 3, skipped_count: 1, canceled_count: 1, unknown_count: 1,
              can_stop: false, can_force_cancel: false, can_resume_canceled: true,
            },
            succeeded_total: 1,
            succeeded: [],
            active_items: [],
            failed_total: 3,
            failed_filtered_total: shownFailed.length,
            failed_categories: [
              { key: 'ineligible', label: '资格不符', count: 1 },
              { key: 'token_dead', label: 'AT 失效', count: 1 },
              { key: 'upstream_network', label: '上游 / 网络异常', count: 1 },
            ],
            failed: shownFailed,
            skipped_canceled_total: 3,
            skipped_canceled: [
              { id: 804, account_id: 84, email: 'unk84@example.test', status: 'result_unknown', message: '等待超时待确认', remote_task_id: 'b88', completed_at: '2026-12-15T22:03:19' },
              { id: 803, account_id: 83, email: 'cancel83@example.test', status: 'canceled', message: '用户已停止排队', remote_task_id: '', completed_at: '2026-12-15T22:03:19' },
              { id: 802, account_id: 82, email: 'skip82@example.test', status: 'skipped', message: '账号已开通套餐，自动跳过', remote_task_id: '', completed_at: '2026-12-15T22:01:00' },
            ],
          });
        }
        const isPixRun = rid === 77;
        const payload = {
          ok: true,
          run: {
            id: rid, status: rid === 42 ? 'running' : 'completed',
            provider: isPixRun ? 'pix' : 'lumen_flow',
            provider_label: isPixRun ? 'Colorarr PIX' : 'Lumen Flow',
            link_type: isPixRun ? 'pix' : 'ideal',
            eligibility: 'all', scope: 'all', archived: '0', created_at: '2026-12-04T10:00:00',
            total_count: 5, processed_count: 1, succeeded_count: 1, active_count: rid === 42 ? 4 : 0, pending_count: 0,
            failed_count: 0, skipped_count: 0, canceled_count: 0, unknown_count: 0,
            skipped_subscribed_excluded_count: rid === 42 ? 2 : 0,
            can_stop: rid === 42, can_force_cancel: false,
            cdk_info: isPixRun ? {} : { remainingUses: 7, reservedUses: 3 },
            service_status: isPixRun ? {} : { resolvedProcessingMode: 'STRICT' },
          },
          succeeded_total: isPixRun ? 2 : 1,
          succeeded: isPixRun ? [
            {
              id: 701,
              account_id: 71,
              email: 'pix1@example.test',
              link_type: 'pix',
              long_url: 'https://payments.stripe.com/qr/instructions/CDQQ_UI_TEST_1',
              payment_status: 'requires_action',
              payment_status_checked_at: '',
              payment_status_detail: '',
              expires_at: '1797390000',
              completed_at: '2026-12-15T20:41:00.000',
            },
            {
              id: 702,
              account_id: 72,
              email: 'pix2@example.test',
              link_type: 'pix',
              long_url: 'https://payments.stripe.com/qr/instructions/CDQQ_UI_TEST_2',
              payment_status: '',
              payment_status_checked_at: '',
              payment_status_detail: '',
              expires_at: '1797390000',
              completed_at: '2026-12-15T20:42:00.000',
            },
          ] : [
            {
              id: rid === 21 ? 201 : 101,
              account_id: 7,
              email: rid === 21 ? 'old21@example.test' : 'fast<script>@example.test',
              link_type: 'ideal',
              long_url: rid === 21 ? 'https://pay.int31.space/live/201' : 'https://pay.int31.space/live/101',
              image_url_png: 'https://qr.int31.space/101.png',
              expires_at: '2026-12-05T10:00:00Z',
              completed_at: '2026-12-04T10:00:08.120',
            },
          ],
          active_items: [
            { id: 102, account_id: 8, email: 'wait@example.test', status: 'running', progress_percent: 58, current_step: 'CREATE_PAYMENT_METHOD', message: 'Lumen Flow: CREATE_PAYMENT_METHOD (58%)', remote_task_id: 'uuid-8' },
          ],
          failed_total: 0,
          failed: [],
          skipped_canceled_total: 0,
          skipped_canceled: [],
        };
        if (deferredDetailResolvers.get(rid) === 'pending') {
          return new Promise(resolve => { deferredDetailResolvers.set(rid, () => resolve(payload)); });
        }
        return Promise.resolve(payload);
      }
      if (url === '/api/accounts/extract-link-batch/77/check-payment-status') {
        const body = JSON.parse(opts?.body || '{}');
        const ids = Array.isArray(body.item_ids) ? body.item_ids : [701, 702];
        const items = ids.map(id => id === 701
          ? {
              id: 701, account_id: 71, email: 'pix1@example.test', ok: true,
              payment_status: 'succeeded', payment_status_label: '已支付',
              payment_status_checked_at: '2026-12-15T21:20:00',
              payment_status_detail: 'Stripe 状态: succeeded',
            }
          : {
              id: 702, account_id: 72, email: 'pix2@example.test', ok: true,
              payment_status: 'requires_action', payment_status_label: '待支付',
              payment_status_checked_at: '2026-12-15T21:20:01',
              payment_status_detail: 'Stripe 状态: requires_action',
            }
        );
        return Promise.resolve({
          ok: true,
          checked_count: items.length,
          paid_count: items.filter(x => x.payment_status === 'succeeded').length,
          unpaid_count: items.filter(x => x.payment_status === 'requires_action').length,
          processing_count: 0, expired_count: 0, canceled_count: 0, failed_count: 0, unsupported_count: 0,
          items,
        });
      }
      if (url.startsWith('/api/accounts/extract-link-batch/42/export')) {
        if (url.includes('format=tokens')) {
          return Promise.resolve({ ok: true, count: 1, text: 'eyJ-tok-7\n' });
        }
        if (url.includes('format=login_credentials')) {
          return Promise.resolve({ ok: true, count: 1, text: 'u7@example.test---pwd7---TOTP7\n' });
        }
        return Promise.resolve({ ok: true, count: 1, text: 'https://pay.int31.space/live/101\n' });
      }
      if (url === '/api/accounts/7/secret?field=access_token') {
        return Promise.resolve({ ok: true, id: 7, field: 'access_token', value: 'eyJ-tok-7' });
      }
      if (url === '/api/accounts/7/secret?field=login_credentials') {
        return Promise.resolve({ ok: true, id: 7, field: 'login_credentials', value: 'u7@example.test---pwd7---TOTP7' });
      }
      if (url === '/api/accounts/check-quota') {
        return Promise.resolve({ ok: true, started: true, accepted: true, account_id: 7, status: 'queued' });
      }
      if (url.startsWith('/api/accounts/extract-link-batch/21/account-ids')) {
        return Promise.resolve({ ok: true, run_id: 21, tab: 'succeeded', account_ids: [7, 8], count: 2 });
      }
      if (url === '/api/accounts/extract-link-batch/21/check-quota' || url === '/api/accounts/extract-link-batch/42/check-quota') {
        return Promise.resolve({ ok: true, started: [{ id: 7 }], started_count: 1, busy_count: 0, skipped_count: 0, failed_count: 0 });
      }
      if (url.startsWith('/api/accounts/quota-status')) {
        return Promise.resolve({
          ok: true,
          active_count: 0,
          items: {
            '7': {
              account_id: 7,
              quota_check_status: 'success',
              quota_check_ok: true,
              quota_plan_type: 'plus',
              quota_type: '5h_weekly',
              quota_type_label: '5小时+周限',
              quota_window_summary: '主窗口: 5小时 / 已用0%；次窗口: 7天(周) / 已用0%',
              quota_checked_at: '2026-12-08T15:10:00',
            },
          },
        });
      }
      if (url === '/api/accounts/71/check-payment-status') {
        return Promise.resolve({ ok: true, account_id: 71, payment_status: 'succeeded', payment_status_label: '已支付' });
      }
      if (url === '/api/accounts/extract-link-batch/88/refresh-failed-at/preview') {
        const body = JSON.parse(opts.body);
        return Promise.resolve({
          ok: true,
          run_id: 88,
          failure_categories: body.failure_categories || ['token_dead'],
          matched_count: 1,
          eligible_count: 1,
          skipped_succeeded_count: 0,
          extract_busy_count: 0,
          excluded_deactivated_or_busy_count: 0,
        });
      }
      if (url === '/api/accounts/extract-link-batch/88/refresh-failed-at') {
        return Promise.resolve({
          ok: true,
          task: { id: 501, status: 'queued', mode: 'live', total_count: 1 },
        });
      }
      if (url === '/api/accounts/extract-link-batch/42/stop') {
        return Promise.resolve({ ok: true, force: false });
      }
      return Promise.resolve({ ok: true });
    },
  });
  context.window = context;
  context.isSecureContext = true;

  vm.runInContext(script, context);
  return {
    context, makeEl, requests, toasts, copied, execCopyAppendedTo, radioAll, radioTrial, startedInspections,
    setDeferStatus(v) { deferStatusResolve = v; },
    resolveDeferredStatus() { if (typeof deferStatusResolve === 'function') { const fn = deferStatusResolve; deferStatusResolve = null; fn(); } },
    deferDetail(rid) { deferredDetailResolvers.set(rid, 'pending'); },
    resolveDetail(rid) { const fn = deferredDetailResolvers.get(rid); deferredDetailResolvers.delete(rid); if (typeof fn === 'function') fn(); },
    setExecCopyResult(v) { execCopyResult = v; },
    setStartedRun(v) { startedRun = v; },
    get accountsReloaded() { return accountsReloaded; },
    get inspectionHistoryOpened() { return inspectionHistoryOpened; },
  };
}

(async () => {
  const h = createHarness();
  await flush();

  // 1. 打开启动弹窗
  await h.context.openBatchExtractDialog();
  await flush();
  assert.equal(h.makeEl('extractBatchStartDialog').open, true);
  assert.match(h.makeEl('ebProviderBadge').textContent, /Lumen Flow/);
  assert.match(h.makeEl('ebServiceStatusBox').innerHTML, /CDK 可用 8 次/);
  assert.match(h.makeEl('ebServiceStatusBox').innerHTML, /STRICT/);
  assert.match(html, /自动跳过已开通套餐/);
  assert.match(h.makeEl('ebPreviewText').innerHTML, /5/);
  assert.match(h.makeEl('ebPreviewText').innerHTML, /已跳过已开通套餐 3 个/);

  // F9: 切到 PAYPAL 并清空国家，仍显式传递 checkout_country: ""
  h.makeEl('ebLumenPaymentMethod').value = 'PAYPAL';
  h.makeEl('ebLumenCheckoutCountry').value = '';
  h.context.onBatchExtractLumenChange();
  await flush();
  const lastPreview = [...h.requests].reverse().find(r => r.url === '/api/accounts/extract-link-batch/preview');
  assert.equal(JSON.parse(lastPreview.opts.body).lumen_options.checkout_country, '');
  h.makeEl('ebLumenPaymentMethod').value = 'IDEAL';

  // F7 & F20: 关闭再重开弹窗时，在 /status 返回前即使手动点“重新统计”也不能启用确认按钮或提交旧参数
  h.makeEl('extractBatchStartDialog').close();
  h.setDeferStatus('pending');
  const reopenPromise = h.context.openBatchExtractDialog();
  assert.equal(h.makeEl('ebBtnConfirmStart').disabled, true);
  await h.context.previewBatchExtract();
  assert.equal(h.makeEl('ebBtnConfirmStart').disabled, true);
  const reqCountBefore = h.requests.length;
  await h.context.submitBatchExtract({ preventDefault() {} });
  assert.equal(h.requests.length, reqCountBefore); // 不能放行提交
  h.resolveDeferredStatus();
  await reopenPromise;
  await flush();
  assert.equal(h.makeEl('ebBtnConfirmStart').disabled, false);

  // 2. 切换到「仅可 Plus 试用」范围并重新统计
  h.radioAll.checked = false;
  h.radioTrial.checked = true;
  h.context.changeBatchExtractSelection();
  await flush();
  assert.match(h.makeEl('ebPreviewText').innerHTML, /2/);

  // 3. 提交启动，立刻打开进度弹窗并展示实时成功项（含 XSS 转义 & 新行高亮）
  await h.context.submitBatchExtract({ preventDefault() {} });
  await flush();
  assert.equal(h.makeEl('extractBatchStartDialog').open, false);
  assert.equal(h.makeEl('extractBatchProgressDialog').open, true);
  assert.equal(h.makeEl('ebPanelSucceeded').hidden, false);
  assert.equal(h.makeEl('ebKpiSucceeded').textContent, '1');
  assert.match(h.makeEl('ebProgressMeta').textContent, /启动前已跳过已开通套餐 2 个/);
  const succHtml = h.makeEl('ebSucceededContent').innerHTML;
  assert.match(succHtml, /https:\/\/pay\.int31\.space\/live\/101/);
  assert.match(succHtml, /data-eb-copy-token="7"/);
  assert.match(succHtml, /data-eb-copy-secret="login_credentials" data-eb-account-id="7"/);
  assert.match(succHtml, /eb-row--new/);
  assert.match(succHtml, /fast&lt;script&gt;@example\.test/);
  assert.doesNotMatch(succHtml, /<script>/);
  assert.match(h.makeEl('btnBatchExtractLinks').textContent, /1\/5/);

  // F10: 筛选无匹配后清空关键词必须能恢复表格
  h.makeEl('ebSucceededFilter').value = 'no-such-email-xyz';
  h.context.renderBatchExtractSucceededTable();
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /没有匹配的成功记录/);
  h.makeEl('ebSucceededFilter').value = '';
  h.context.renderBatchExtractSucceededTable();
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /https:\/\/pay\.int31\.space\/live\/101/);

  // 4. 复制全部成功链接、复制全部 Token、单行按需复制 Token（安全上下文）
  await h.context.copyAllBatchExtractLinks('links');
  await flush();
  assert.deepEqual(h.copied, ['https://pay.int31.space/live/101']);

  await h.context.copyAllBatchExtractLinks('tokens');
  await flush();
  assert.equal(h.copied[h.copied.length - 1], 'eyJ-tok-7');

  const fakeTokBtn = { dataset: { ebCopyToken: '7' }, disabled: false };
  h.makeEl('extractBatchProgressDialog').listeners.click({
    target: { closest(sel) { return sel.includes('[data-eb-copy-token]') ? fakeTokBtn : null; } },
  });
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/7/secret?field=access_token'));
  assert.equal(h.copied[h.copied.length - 1], 'eyJ-tok-7');
  assert.equal(fakeTokBtn.disabled, false);

  await h.context.copyAllBatchExtractLinks('login_credentials');
  await flush();
  assert.equal(h.copied[h.copied.length - 1], 'u7@example.test---pwd7---TOTP7');

  const fakeCredBtn = { dataset: { ebCopySecret: 'login_credentials', ebAccountId: '7' }, disabled: false };
  h.makeEl('extractBatchProgressDialog').listeners.click({
    target: { closest(sel) { return sel.includes('[data-eb-copy-secret]') ? fakeCredBtn : null; } },
  });
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/7/secret?field=login_credentials'));
  assert.equal(h.copied[h.copied.length - 1], 'u7@example.test---pwd7---TOTP7');
  assert.equal(fakeCredBtn.disabled, false);

  // F11: 非 HTTPS 局域网回退复制挂载在打开的 dialog 内，且检查 execCommand 返回值
  h.context.isSecureContext = false;
  await h.context.copyAllBatchExtractLinks('links');
  await flush();
  assert.equal(h.execCopyAppendedTo[h.execCopyAppendedTo.length - 1].host, 'extractBatchProgressDialog');
  h.setExecCopyResult(false);
  await h.context.copyAllBatchExtractLinks('links');
  await flush();
  assert.match(h.toasts[h.toasts.length - 1], /复制失败/);
  h.context.isSecureContext = true;

  // F12: 历史翻页（共 25 条时支持翻到第 2 页） + F8: 历史失败重试回填来源任务参数
  h.context.switchBatchExtractTab('history');
  await flush();
  assert.match(h.makeEl('ebHistoryContent').innerHTML, /第 1 \/ 2 页/);
  h.context.changeBatchExtractHistoryPage(1);
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/extract-link-batch?page=2'));
  assert.match(h.makeEl('ebHistoryContent').innerHTML, /#21/);

  // F8 & F20: 切历史重试 #21 时，上一次弹窗迟到的 /status 响应不得覆盖已回填的 PAYPAL/US/chatgptgoplan/STRICT
  h.setDeferStatus('pending');
  const firstOpen = h.context.openBatchExtractDialog();
  h.context.retryBatchExtractRun(21, '0', 'plus_trial');
  await flush();
  // 现在迟到的第一次 /status 返回，不应覆盖表单
  h.resolveDeferredStatus();
  await firstOpen;
  await flush();
  assert.equal(h.makeEl('ebLumenPaymentMethod').value, 'PAYPAL');
  assert.equal(h.makeEl('ebLumenPlanName').value, 'chatgptgoplan');
  assert.equal(h.makeEl('ebLumenCheckoutCountry').value, 'US');
  assert.equal(h.makeEl('ebLumenProcessingMode').value, 'STRICT');
  assert.equal(h.makeEl('ebLumenPromoCode').value, 'GO1');

  // F21: 快速从 #42 切到 #21 时，#42 迟到响应必须被丢弃且补刷 #21，不得出现显示 #42 却复制 #21
  h.deferDetail(42);
  h.context.openBatchExtractProgress(42, 'succeeded');
  await flush();
  h.context.openBatchExtractProgress(21, 'succeeded');
  assert.equal(h.makeEl('ebBtnCopyAllLinks').disabled, true);
  h.resolveDetail(42);
  await flush();
  assert.equal(h.makeEl('ebProgressTitleText').textContent, '一键提链 #21');
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /old21@example\.test/);

  // 5. 提链成功页：单行查限额 + 顶部批量查限额 + 套餐/限额类型实时渲染
  const fakeQuotaBtn = { dataset: { ebCheckQuota: '7' }, disabled: false, textContent: '查限额' };
  h.makeEl('extractBatchProgressDialog').listeners.click({
    target: { closest(sel) { return sel === '[data-eb-check-quota]' ? fakeQuotaBtn : null; } },
  });
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/check-quota'));
  assert.ok(h.requests.some(r => r.url.startsWith('/api/accounts/quota-status?account_ids=7')));
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /plus/);
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /5小时\+周限/);

  await h.context.startBatchExtractInspection('quota');
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/extract-link-batch/21/account-ids?tab=succeeded'));
  assert.equal(h.startedInspections.length, 1);
  assert.equal(h.startedInspections[0].mode, 'quota');
  assert.deepEqual(h.startedInspections[0].opts.accountIds, [7, 8]);
  assert.equal(h.startedInspections[0].opts.scope, 'selected');
  assert.match(h.startedInspections[0].opts.label, /一键提链 #21 · 实时成功/);

  // 限额任务始终为 running，查活状态变化也要刷新表格。
  const originalApi = h.context.api;
  const snapshot = { quota_check_status: 'running' };
  h.context.api = async () => ({ items: { 7: snapshot } });
  await h.context.pollBatchExtractQuotaStatuses();
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /查询中…/);
  snapshot.live_check_status = 'running';
  await h.context.pollBatchExtractQuotaStatuses();
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /查活中…/);
  snapshot.quota_check_status = 'failed';
  snapshot.live_check_status = 'deactivated';
  await h.context.pollBatchExtractQuotaStatuses();
  assert.match(h.makeEl('ebSucceededContent').innerHTML, />已废</);
  h.context.api = originalApi;

  // 6. 停止排队调用 /stop
  await h.context.stopBatchExtractRun(false);
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/extract-link-batch/21/stop'));

  // 7. PIX 支付状态检查：非 PIX 任务禁用顶部按钮且不显示单行查支付；PIX 任务支持单行与批量检查并可按状态筛选
  assert.equal(h.makeEl('ebBtnCheckAllPaymentStatus').disabled, true);
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /暂仅 PIX/);
  assert.doesNotMatch(h.makeEl('ebSucceededContent').innerHTML, /data-eb-check-payment=/);

  h.context.openBatchExtractProgress(77, 'succeeded');
  await flush();
  assert.equal(h.makeEl('ebBtnCheckAllPaymentStatus').disabled, false);
  // 即使提取时存了 requires_action，但未检查过(payment_status_checked_at为空)仍显示“未查”
  assert.match(h.makeEl('ebSucceededContent').innerHTML, />未查</);
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /data-eb-check-payment="701"/);

  // 单行查支付
  const fakePayBtn = { dataset: { ebCheckPayment: '701' } };
  h.makeEl('extractBatchProgressDialog').listeners.click({
    target: { closest(sel) { return sel === '[data-eb-check-payment]' ? fakePayBtn : null; } },
  });
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/extract-link-batch/77/check-payment-status'));
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /eb-pill--pay-paid[^>]*>已支付</);

  // 批量检查支付状态
  await h.context.checkBatchExtractPaymentStatusBulk();
  await flush();
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /eb-pill--pay-paid[^>]*>已支付</);
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /eb-pill--pay-unpaid[^>]*>待支付</);
  assert.match(h.toasts[h.toasts.length - 1], /已支付 1，待支付 1/);

  // 按支付状态关键词筛选
  h.makeEl('ebSucceededFilter').value = '已支付';
  h.context.renderBatchExtractSucceededTable();
  assert.match(h.makeEl('ebSucceededContent').innerHTML, /pix1@example\.test/);
  assert.doesNotMatch(h.makeEl('ebSucceededContent').innerHTML, /pix2@example\.test/);
  h.makeEl('ebSucceededFilter').value = '';
  h.context.renderBatchExtractSucceededTable();

  // 8. 账号列表外置钩子：PIX 行渲染查支付按钮与状态，非 PIX 行不渲染查支付按钮
  const accPixHtml = h.context.renderAccountPixPaymentHtml({
    id: 71,
    extract_link_type: 'pix',
    extract_link_long_url: 'https://payments.stripe.com/qr/instructions/CDQQ_UI_TEST_1',
    extract_link_payment_status: 'succeeded',
    extract_link_payment_checked_at: '2026-12-15T21:20:00',
  });
  assert.match(accPixHtml, /已支付/);
  assert.match(accPixHtml, /data-check-payment-status="71"/);
  const accIdealHtml = h.context.renderAccountPixPaymentHtml({
    id: 72,
    extract_link_type: 'ideal',
    extract_link_long_url: 'https://pay.int31.space/live/72',
  });
  assert.equal(accIdealHtml, '');
  const fakeAccPayBtn = { disabled: false, textContent: '查支付' };
  await h.context.checkOneAccountPixPaymentStatus(71, fakeAccPayBtn);
  assert.ok(h.requests.some(r => r.url === '/api/accounts/71/check-payment-status'));
  assert.equal(fakeAccPayBtn.disabled, false);
  assert.equal(fakeAccPayBtn.textContent, '查支付');

  // 9. 失败与跳过/取消拆分为两个独立标签页，且支持失败分类筛选、指定分类重试、一键查活刷新 AT、以及独立的“重试跳过/取消项”
  h.setStartedRun(false); // 确保无活跃任务，展示历史重试按钮
  h.context.openBatchExtractProgress(88, 'failed');
  await flush();
  assert.equal(h.makeEl('ebTabCountFailed').textContent, '3');
  assert.equal(h.makeEl('ebTabCountSkippedCanceled').textContent, '3');
  assert.equal(h.makeEl('ebPanelFailed').hidden, false);
  assert.equal(h.makeEl('ebPanelSkippedCanceled').hidden, true);
  assert.match(h.makeEl('ebFailedContent').innerHTML, /fail81@example\.test/);
  assert.match(h.makeEl('ebFailedContent').innerHTML, /net85@example\.test/);
  assert.match(h.makeEl('ebFailedContent').innerHTML, /dead86@example\.test/);
  assert.match(h.makeEl('ebFailedContent').innerHTML, /资格不符 \(1\)/);
  assert.match(h.makeEl('ebFailedContent').innerHTML, /AT 失效 \(1\)/);
  assert.match(h.makeEl('ebFailedContent').innerHTML, /上游 \/ 网络异常 \(1\)/);
  assert.match(h.makeEl('ebFailedContent').innerHTML, /查活刷新 AT 失效 \(1\)/);
  assert.doesNotMatch(h.makeEl('ebFailedContent').innerHTML, /cancel83@example\.test/);
  assert.equal(h.makeEl('ebBtnRetryFailed').hidden, false);
  assert.equal(h.makeEl('ebBtnResumeCanceled').hidden, false);
  assert.equal(h.makeEl('ebBtnRetrySkippedCanceled').hidden, false);

  // 一键查活刷新 AT 失效弹窗：统计预览并启动批量查活后打开账号任务进度
  h.makeEl('inspectionWorkers').value = '5';
  await h.context.openBatchExtractRefreshAtDialog(['token_dead']);
  await flush();
  assert.equal(h.makeEl('extractBatchRefreshAtDialog').open, true);
  assert.equal(h.makeEl('ebRefreshAtWorkers').value, '5');
  assert.match(h.makeEl('ebRefreshAtTargetBox').textContent, /AT 失效/);
  assert.match(h.makeEl('ebRefreshAtPreviewText').textContent, /预计查活刷新 1 个账号/);
  assert.equal(h.makeEl('ebBtnConfirmRefreshAt').disabled, false);
  const prevOpenHist = h.inspectionHistoryOpened;
  await h.context.submitBatchExtractRefreshAt({ preventDefault() {} });
  await flush();
  const refreshStartReq = [...h.requests].reverse().find(r => r.url === '/api/accounts/extract-link-batch/88/refresh-failed-at');
  assert.deepEqual(JSON.parse(refreshStartReq.opts.body), {
    failure_categories: ['token_dead'],
    workers: 5,
    skip_succeeded: true,
  });
  assert.equal(h.makeEl('extractBatchRefreshAtDialog').open, false);
  assert.equal(h.makeEl('extractBatchProgressDialog').open, false);
  assert.equal(h.inspectionHistoryOpened, prevOpenHist + 1);
  // 重新打开任务 #88 继续后续断言
  h.context.openBatchExtractProgress(88, 'failed');
  await flush();

  // 勾选“上游 / 网络异常”分类芯片：列表只显示该分类，并展示“重试所选失败类型”
  h.context.toggleBatchExtractFailureCategory('upstream_network');
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/extract-link-batch/88?failed_categories=upstream_network'));
  const filteredFailHtml = h.makeEl('ebFailedContent').innerHTML;
  assert.match(filteredFailHtml, /net85@example\.test/);
  assert.doesNotMatch(filteredFailHtml, /fail81@example\.test/);
  assert.match(filteredFailHtml, /重试所选失败类型 \(1\)/);

  // 点击“重试所选失败类型”打开启动弹窗并传递 failure_categories
  h.context.retryBatchExtractFailedCategories();
  await flush();
  assert.equal(h.makeEl('extractBatchStartDialog').open, true);
  assert.equal(h.makeEl('ebScopeSelect').value, 'history_failed');
  assert.equal(h.makeEl('ebRetryCategoriesHint').hidden, false);
  assert.match(h.makeEl('ebRetryCategoriesHint').innerHTML, /上游 \/ 网络异常/);
  const catPreviewReq = [...h.requests].reverse().find(r => r.url === '/api/accounts/extract-link-batch/preview');
  const catPreviewBody = JSON.parse(catPreviewReq.opts.body);
  assert.equal(catPreviewBody.scope, 'history_failed');
  assert.equal(catPreviewBody.source_run_id, 88);
  assert.deepEqual(catPreviewBody.failure_categories, ['upstream_network']);
  // 在启动弹窗中可一键清除分类限定，改为重试全部失败
  h.context.clearBatchExtractRetryCategories();
  await flush();
  assert.equal(h.makeEl('ebRetryCategoriesHint').hidden, true);
  const allFailPreviewReq = [...h.requests].reverse().find(r => r.url === '/api/accounts/extract-link-batch/preview');
  const allFailPreviewBody = JSON.parse(allFailPreviewReq.opts.body);
  assert.equal(allFailPreviewBody.scope, 'history_failed');
  assert.equal(allFailPreviewBody.failure_categories, undefined);
  h.makeEl('extractBatchStartDialog').close();
  h.context.clearBatchExtractFailureCategories();
  await flush();

  h.context.switchBatchExtractTab('skipped_canceled');
  await flush();
  assert.equal(h.makeEl('ebPanelFailed').hidden, true);
  assert.equal(h.makeEl('ebPanelSkippedCanceled').hidden, false);
  const skipHtml = h.makeEl('ebSkippedCanceledContent').innerHTML;
  assert.match(skipHtml, /unk84@example\.test/);
  assert.match(skipHtml, /cancel83@example\.test/);
  assert.match(skipHtml, /skip82@example\.test/);
  assert.match(skipHtml, /不会随「重试跳过\/取消项」重提/);
  assert.doesNotMatch(skipHtml, /fail81@example\.test/);

  // 点击“继续取消项”在当前窗口原地调用 /resume-canceled，不关闭进度弹窗
  h.context.openBatchExtractProgress(88, 'skipped_canceled');
  await flush();
  assert.equal(h.makeEl('extractBatchProgressDialog').open, true);
  const origApiResume = h.context.api;
  h.context.api = (url, opts) => {
    h.requests.push({ url, opts });
    if (url === '/api/accounts/extract-link-batch/88/resume-canceled') {
      return Promise.resolve({
        ok: true,
        resumed_count: 1,
        run: { id: 88, status: 'queued', total_count: 7, pending_count: 1, succeeded_count: 1, canceled_count: 0, resume_count: 1 },
      });
    }
    return origApiResume(url, opts);
  };
  await h.context.resumeBatchExtractCanceled();
  await flush();
  assert.ok(h.requests.some(r => r.url === '/api/accounts/extract-link-batch/88/resume-canceled'));
  assert.equal(h.makeEl('extractBatchProgressDialog').open, true);
  assert.match(h.toasts[h.toasts.length - 1], /已恢复继续执行 1 条取消项/);
  h.context.api = origApiResume;
  h.setStartedRun(false);

  // 点击“重试跳过/取消项”打开启动弹窗并选中 history_skipped_canceled
  h.context.retryBatchExtractSkippedCanceled();
  await flush();
  assert.equal(h.makeEl('extractBatchStartDialog').open, true);
  assert.equal(h.makeEl('ebHistorySkippedCanceledOption').hidden, false);
  assert.equal(h.makeEl('ebScopeSelect').value, 'history_skipped_canceled');
  const skipPreviewReq = [...h.requests].reverse().find(r => r.url === '/api/accounts/extract-link-batch/preview');
  const skipPreviewBody = JSON.parse(skipPreviewReq.opts.body);
  assert.equal(skipPreviewBody.scope, 'history_skipped_canceled');
  assert.equal(skipPreviewBody.source_run_id, 88);

  // 历史任务列表在无活跃任务时同时展示“重试失败”和“重试跳过/取消”
  h.setStartedRun(true);
  const origApiHist = h.context.api;
  h.context.api = (url, opts) => {
    if (url.startsWith('/api/accounts/extract-link-batch?page=')) {
      return Promise.resolve({
        ok: true,
        active: null,
        total: 1,
        items: [{
          id: 88, status: 'stopped', total_count: 5, succeeded_count: 1, failed_count: 1,
          skipped_count: 1, canceled_count: 1, processed_count: 5,
          provider: 'pix', provider_label: 'Colorarr PIX', link_type: 'pix',
          eligibility: 'all', scope: 'all', archived: '0', created_at: '2026-12-15T21:47:43',
        }],
      });
    }
    return origApiHist(url, opts);
  };
  h.context.switchBatchExtractTab('history');
  await flush();
  const histHtml = h.makeEl('ebHistoryContent').innerHTML;
  assert.match(histHtml, /重试失败/);
  assert.match(histHtml, /重试跳过\/取消/);
  assert.match(histHtml, /history_skipped_canceled/);
  h.context.api = origApiHist;

  console.log('test_extract_link_batch_ui.cjs OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
