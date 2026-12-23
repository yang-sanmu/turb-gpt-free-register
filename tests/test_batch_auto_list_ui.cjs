const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const legacyHtml = fs.readFileSync('webui/templates/index_legacy.html', 'utf8');
const balHtml = fs.readFileSync('webui/templates/batch_auto_list_dialog.html', 'utf8');
const extractHtml = fs.readFileSync('webui/templates/extract_link_batch.html', 'utf8');
const oneStopHtml = fs.readFileSync('webui/templates/one_stop_dialog.html', 'utf8');

// 1) Template includes and UI entry hooks
assert.match(indexHtml, /\{% include 'batch_auto_list_dialog\.html' %\}/);
assert.match(legacyHtml, /\{% include 'batch_auto_list_dialog\.html' %\}/);
assert.match(extractHtml, /id="ebBtnWzypAutoList"/);
assert.match(extractHtml, /id="ebWzypListBar"/);
assert.match(extractHtml, /openBatchExtractWzypAutoList/);
assert.match(extractHtml, /hasActiveWzypList/);
assert.match(oneStopHtml, /id="osAutoListEnabled"/);
assert.match(oneStopHtml, /id="osAutoListGoodsSelect"/);
assert.match(oneStopHtml, /id="osAutoListUnitCost"/);
assert.match(oneStopHtml, /id="osAutoListVerifyMode"/);
assert.match(oneStopHtml, /id="osAutoListPresetQuota"/);
assert.match(oneStopHtml, /id="osAutoListEmailParams"/);
assert.match(oneStopHtml, /id="osBtnWzypAutoList"/);
assert.match(oneStopHtml, /id="osWzypListBar"/);
assert.match(extractHtml, /id="ebAutoListBox"/);
assert.match(extractHtml, /id="ebAutoListEnabled"/);
assert.match(extractHtml, /id="ebAutoListVerifyMode"/);
assert.match(extractHtml, /id="ebAutoListPresetQuota"/);
assert.match(extractHtml, /id="ebAutoListEmailParams"/);
assert.match(balHtml, /id="balVerifyMode"/);
assert.match(balHtml, /id="balPresetQuotaType"/);
assert.match(balHtml, /id="balEmailParamsWrap"/);

// 2) Script syntax validation
const balScript = balHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(balScript, { filename: 'batch_auto_list_dialog.html' });

// 3) Functional VM check: dynamic cost placeholder, never hardcoding default_cost into input value
function makeHarness() {
  const els = new Map();
  const requests = [];
  const toasts = [];
  const storage = new Map();
  const localStorage = {
    getItem(k) { return storage.has(k) ? storage.get(k) : null; },
    setItem(k, v) { storage.set(k, String(v)); },
    removeItem(k) { storage.delete(k); },
  };
  const defaults = {
    balVerifyMode: 'refresh_at',
    balPresetQuotaType: '',
    balEmailInitialDelay: '30',
    balEmailRetryInterval: '60',
    balEmailMaxRetries: '3',
    balRefreshWorkers: '2',
    balMaxRetries: '3',
    balRetryBaseDelay: '30',
    balFreeRecheckDelay: '60',
  };
  function getEl(id) {
    if (!els.has(id)) {
      els.set(id, {
        id,
        value: Object.prototype.hasOwnProperty.call(defaults, id) ? defaults[id] : '',
        checked: id === 'balAutoGenOtp' || id === 'balRemoveRepeat',
        placeholder: '',
        hidden: false,
        disabled: false,
        open: false,
        textContent: '',
        innerHTML: '',
        className: '',
        dataset: {},
        listeners: {},
        addEventListener(ev, fn) { this.listeners[ev] = fn; },
        showModal() { this.open = true; },
        close() { this.open = false; },
      });
    }
    return els.get(id);
  }
  const ctx = vm.createContext({
    window: {},
    localStorage,
    document: {
      getElementById: getEl,
      querySelectorAll: () => [],
    },
    showToast(m) { toasts.push(m); },
    esc(v) { return String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); },
    async api(url, opts) {
      requests.push({ url, opts });
      if (url === '/api/wzyp/goods') {
        return { ok: true, goods: [{ goods_id: 1001, name: 'Plus月卡', price: 18, stock_count: 5, remote_status: 1, default_cost: 4.5 }] };
      }
      if (url === '/api/wzyp/batch-list/preview') {
        const body = opts && opts.body ? JSON.parse(opts.body) : {};
        const isEmptyPix = body.source_type === 'extract_link' && body.source_run_id === 777;
        return {
          ok: true,
          wzyp_configured: true,
          otp_gateway_ready: true,
          cloudmail_configured: true,
          source_is_pix: body.source_run_id !== 888,
          verify_mode: body.verify_mode || 'refresh_at',
          preset_quota_type: body.preset_quota_type || '',
          requested_count: isEmptyPix ? 2 : 2,
          eligible_count: isEmptyPix ? 0 : 2,
          will_refresh_count: isEmptyPix ? 0 : 2,
          will_fast_list_count: 0,
          will_direct_plus_count: isEmptyPix ? 0 : (body.verify_mode === 'direct_plus' ? 2 : 0),
          will_email_confirm_count: isEmptyPix ? 0 : (body.verify_mode === 'email_confirm' ? 2 : 0),
          need_otp_count: 0,
          skipped_count: isEmptyPix ? 2 : 0,
          will_refresh_sample: isEmptyPix ? [] : [{ id: 1, email: 'a@test.com', needs_otp: false }],
          will_fast_list_sample: [],
          skipped_sample: [],
          existing_job: null,
        };
      }
      if (url === '/api/wzyp/batch-list/start') {
        return { ok: true, job: { id: 9, status: 'active' }, enqueue_stats: { enqueued: 2, skipped: 0 } };
      }
      if (url === '/api/wzyp/batch-list/jobs/9/retry-failed') {
        return { ok: true, retried_count: 1 };
      }
      if (url === '/api/wzyp/batch-list/jobs/9/confirm-plus') {
        return { ok: true, confirmed_count: 1 };
      }
      return { ok: true };
    },
  });
  vm.runInContext(balScript, ctx);
  return { ctx, els, requests, toasts, getEl, storage };
}

(async () => {
  const h = makeHarness();
  await h.ctx.window.openBatchAutoListDialog({ sourceType: 'extract_link', sourceRunId: 12, label: '提链 #12' });

  // Leaving cost blank must keep input value empty and show inherited default cost in placeholder
  assert.equal(h.getEl('balUnitCost').value, '');
  assert.match(h.getEl('balUnitCost').placeholder, /4\.50/);

  // Simulate selecting goods and submitting without setting cost -> unit_cost must be null
  h.getEl('balGoodsSelect').value = '1001';
  h.getEl('balSubmitBtn').listeners.click();
  await new Promise(r => setTimeout(r, 10));
  const startReq = h.requests.find(r => r.url === '/api/wzyp/batch-list/start');
  assert.ok(startReq, 'start request should be sent');
  const sentBody = JSON.parse(startReq.opts.body);
  assert.equal(sentBody.goods_id, 1001);
  assert.equal(sentBody.unit_cost, null);
  assert.equal(sentBody.skip_confirmed_plus, false);

  // Render bar & cell helpers
  const barHtml = h.ctx.window.renderBatchAutoListBarHtml({
    id: 9,
    source_type: 'one_stop',
    source_run_id: 5,
    mode: 'auto_stream',
    status: 'paused',
    goods_id: 1001,
    goods_name: 'Plus月卡',
    inherit_goods_cost: true,
    goods_default_cost: 4.5,
    listed_count: 3,
    inflight_count: 1,
    waiting_delay_count: 1,
    not_plus_count: 0,
    failed_count: 2,
    skipped_count: 0,
    pause_reason: '频率校验',
  }, { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' });
  assert.match(barHtml, /一键重试失败 \(2\)/);
  assert.match(barHtml, /继续上架/);
  assert.match(barHtml, /频率校验/);
  assert.match(barHtml, /继承商品默认/);
  assert.match(barHtml, /mode:\s*'auto_stream'/);

  // Switching to a new run without existing_job must reset stale form values
  h.getEl('balRefreshWorkers').value = '6';
  h.getEl('balFirstPriority').checked = true;
  await h.ctx.window.openBatchAutoListDialog({ sourceType: 'extract_link', sourceRunId: 99, label: '新提链 #99' });
  assert.equal(h.getEl('balRefreshWorkers').value, '2');
  assert.equal(h.getEl('balFirstPriority').checked, false);

  const cellFailed = h.ctx.window.renderBatchAutoListCellHtml(
    { account_id: 42, wzyp_list_item: { status: 'failed', last_error: 'proxy timeout' } },
    { id: 9 },
    { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' },
  );
  assert.match(cellFailed, /一键上架/);
  assert.match(cellFailed, /proxy timeout/);

  const cellWait = h.ctx.window.renderBatchAutoListCellHtml(
    { account_id: 43, wzyp_list_item: { status: 'waiting_delay', next_action: 'recheck_free_plan', wait_seconds: 55 } },
    { id: 9 },
    { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' },
  );
  assert.match(cellWait, /复查Plus 55s/);

  // P0-01: Single-row trigger on one-stop without existing job MUST pass explicit mode='manual' and account_ids=[aid]
  h.requests.length = 0;
  await h.ctx.window.triggerBatchAutoListSingle('one_stop', 88, 77, 0, 'refreshOneStopProgress');
  h.getEl('balGoodsSelect').value = '1001';
  h.getEl('balSubmitBtn').listeners.click();
  await new Promise(r => setTimeout(r, 10));
  const singleStart = h.requests.find(r => r.url === '/api/wzyp/batch-list/start');
  assert.ok(singleStart, 'single-row start request should be sent');
  const singleBody = JSON.parse(singleStart.opts.body);
  assert.equal(singleBody.mode, 'manual');
  assert.deepEqual(singleBody.account_ids, [77]);

  // 强P1-01: Empty filter array [] MUST NOT collapse to null or expand to entire batch
  h.requests.length = 0;
  await h.ctx.window.openBatchAutoListDialog({ sourceType: 'extract_link', sourceRunId: 12, accountIds: [], label: '当前筛选 0 个' });
  assert.equal(h.requests.filter(r => r.url === '/api/wzyp/batch-list/preview').length, 0);
  assert.equal(h.getEl('balSubmitBtn').disabled, true);
  h.getEl('balGoodsSelect').value = '1001';
  h.getEl('balSubmitBtn').listeners.click();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(h.requests.filter(r => r.url === '/api/wzyp/batch-list/start').length, 0);

  // 强P1-01 & 强P1-06 & 强P1-10 template guards
  assert.match(extractHtml, /当前筛选结果为空，暂无可上架账号/);
  assert.match(barHtml, /disabled title="当前任务已暂停/);
  assert.match(oneStopHtml, /if \(!osAutoListConfigured\)/);

  // 4) Mode 0 (refresh_at) MUST include standard manual「确认Plus上架」both in bar and failed/not_plus rows
  const barAt = h.ctx.window.renderBatchAutoListBarHtml({
    id: 9,
    source_type: 'one_stop',
    source_run_id: 5,
    mode: 'auto_stream',
    verify_mode: 'refresh_at',
    status: 'active',
    goods_id: 1001,
    goods_name: 'Plus月卡',
    inherit_goods_cost: true,
    listed_count: 1,
    inflight_count: 0,
    not_plus_count: 1,
    failed_count: 2,
    confirmable_plus_count: 3,
    skipped_count: 0,
  }, { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' });
  assert.match(barAt, /id="balBarQuota_9"/);
  assert.match(barAt, /确认Plus上架 \(3\)/);
  assert.match(cellFailed, /确认Plus上架/);

  const cellNotPlus = h.ctx.window.renderBatchAutoListCellHtml(
    { account_id: 44, wzyp_list_item: { status: 'not_plus', plan_detected: 'free' } },
    { id: 9 },
    { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' },
  );
  assert.match(cellNotPlus, /确认Plus上架/);

  // 5) Mode 2 (email_confirm) cell badges & timeout fallback buttons (确认Plus上架 / 刷AT上架 / 重查邮件)
  const cellEmailWait = h.ctx.window.renderBatchAutoListCellHtml(
    { account_id: 45, wzyp_list_item: { status: 'waiting_delay', next_action: 'confirm_email', wait_seconds: 25, attempt_count: 0 } },
    { id: 9 },
    { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' },
  );
  assert.match(cellEmailWait, /首查邮箱 25s/);

  const cellEmailTimeout = h.ctx.window.renderBatchAutoListCellHtml(
    { account_id: 46, wzyp_list_item: { status: 'failed', next_action: 'confirm_email', skip_code: 'email_confirm_timeout', last_error: '未查到邮件' } },
    { id: 9 },
    { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' },
  );
  assert.match(cellEmailTimeout, /确认Plus上架/);
  assert.match(cellEmailTimeout, /刷AT上架/);
  assert.match(cellEmailTimeout, /重查邮件/);

  // 6) batchAutoListConfirmPlus sends selected quota from #balBarQuota_9 to /confirm-plus
  h.requests.length = 0;
  h.getEl('balBarQuota_9').value = '5h_weekly';
  await h.ctx.window.batchAutoListConfirmPlus(9, [42], 'refreshOneStopProgress');
  const cpReq = h.requests.find(r => r.url === '/api/wzyp/batch-list/jobs/9/confirm-plus');
  assert.ok(cpReq, 'confirm-plus request should be sent');
  const cpBody = JSON.parse(cpReq.opts.body);
  assert.deepEqual(cpBody.account_ids, [42]);
  assert.equal(cpBody.preset_quota_type, '5h_weekly');

  // 7) Preference persistence across dialog opens + email_confirm submit payload + PIX empty-listen vs non-PIX block
  h.ctx.window.saveWzypAutoListPrefs({
    verify_mode: 'email_confirm',
    preset_quota_type: 'weekly',
    email_initial_delay_sec: 45,
    email_retry_interval_sec: 90,
    email_max_retries: 4,
  });
  h.requests.length = 0;
  await h.ctx.window.openBatchAutoListDialog({ sourceType: 'extract_link', sourceRunId: 777, sourceIsPix: true, label: 'PIX提链 #777' });
  assert.equal(h.getEl('balVerifyMode').value, 'email_confirm');
  assert.equal(h.getEl('balPresetQuotaType').value, 'weekly');
  assert.equal(h.getEl('balEmailInitialDelay').value, '45');
  assert.equal(h.getEl('balEmailRetryInterval').value, '90');
  assert.equal(h.getEl('balEmailMaxRetries').value, '4');
  // PIX extract_link with 0 currently-paid items must stay enabled to listen for PIX payment checks
  h.getEl('balGoodsSelect').value = '1001';
  h.getEl('balGoodsSelect').listeners.change({ target: h.getEl('balGoodsSelect') });
  assert.equal(h.getEl('balSubmitBtn').disabled, false);
  assert.match(h.getEl('balSubmitBtn').textContent, /监听PIX查支付/);

  h.getEl('balSubmitBtn').listeners.click();
  await new Promise(r => setTimeout(r, 10));
  const emailStart = h.requests.find(r => r.url === '/api/wzyp/batch-list/start');
  assert.ok(emailStart, 'email_confirm start request should be sent');
  const emailBody = JSON.parse(emailStart.opts.body);
  assert.equal(emailBody.verify_mode, 'email_confirm');
  assert.equal(emailBody.preset_quota_type, 'weekly');
  assert.equal(emailBody.email_initial_delay_sec, 45);
  assert.equal(emailBody.email_retry_interval_sec, 90);
  assert.equal(emailBody.email_max_retries, 4);

  // Non-PIX extract_link MUST block non-refresh_at mode (auto-falls back to refresh_at on open, blocks if changed)
  await h.ctx.window.openBatchAutoListDialog({ sourceType: 'extract_link', sourceRunId: 888, sourceIsPix: false, label: 'iDEAL提链 #888' });
  assert.equal(h.getEl('balVerifyMode').value, 'refresh_at');
  h.getEl('balVerifyMode').value = 'direct_plus';
  h.getEl('balVerifyMode').listeners.change();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(h.getEl('balSubmitBtn').disabled, true);

  // 8) Review fixes: bar quota override survives polling, paused cell buttons disabled, only_email_failed on 转刷AT上架, non-PIX open without sourceIsPix hint auto-falls back without clobbering saved prefs
  h.ctx.window.onBatchAutoListBarQuotaChange(9, '5h_weekly');
  const barPolled = h.ctx.window.renderBatchAutoListBarHtml({
    id: 9,
    source_type: 'one_stop',
    source_run_id: 5,
    mode: 'auto_stream',
    verify_mode: 'email_confirm',
    preset_quota_type: 'weekly',
    status: 'active',
    goods_id: 1001,
    goods_name: 'Plus月卡',
    inherit_goods_cost: true,
    listed_count: 0,
    inflight_count: 0,
    not_plus_count: 0,
    failed_count: 2,
    email_failed_count: 1,
    confirmable_plus_count: 2,
    skipped_count: 0,
  }, { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' });
  assert.match(barPolled, /value="5h_weekly" selected/);
  assert.match(barPolled, /only_email_failed:\s*true/);

  const cellPaused = h.ctx.window.renderBatchAutoListCellHtml(
    { account_id: 49, wzyp_list_item: { status: 'failed', last_error: 'err' } },
    { id: 9, status: 'paused' },
    { sourceType: 'one_stop', sourceRunId: 5, refreshFnName: 'refreshOneStopProgress' },
  );
  assert.match(cellPaused, /disabled title="当前任务已暂停/);

  h.ctx.window.saveWzypAutoListPrefs({ verify_mode: 'direct_plus' });
  await h.ctx.window.openBatchAutoListDialog({ sourceType: 'extract_link', sourceRunId: 888, label: '未知非PIX提链 #888' });
  assert.equal(h.getEl('balVerifyMode').value, 'refresh_at');
  assert.equal(h.ctx.window.getWzypAutoListPrefs().verify_mode, 'direct_plus');

  console.log('test_batch_auto_list_ui.cjs OK');
})();
