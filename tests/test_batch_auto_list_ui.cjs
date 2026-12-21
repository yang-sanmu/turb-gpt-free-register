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
assert.match(oneStopHtml, /id="osBtnWzypAutoList"/);
assert.match(oneStopHtml, /id="osWzypListBar"/);

// 2) Script syntax validation
const balScript = balHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(balScript, { filename: 'batch_auto_list_dialog.html' });

// 3) Functional VM check: dynamic cost placeholder, never hardcoding default_cost into input value
function makeHarness() {
  const els = new Map();
  const requests = [];
  const toasts = [];
  function getEl(id) {
    if (!els.has(id)) {
      els.set(id, {
        id,
        value: id === 'balRefreshWorkers' ? '2' : (id === 'balMaxRetries' ? '3' : (id === 'balRetryBaseDelay' ? '30' : (id === 'balFreeRecheckDelay' ? '60' : ''))),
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
        return {
          ok: true,
          wzyp_configured: true,
          otp_gateway_ready: true,
          requested_count: 2,
          eligible_count: 2,
          will_refresh_count: 2,
          will_fast_list_count: 0,
          need_otp_count: 0,
          skipped_count: 0,
          will_refresh_sample: [{ id: 1, email: 'a@test.com', needs_otp: false }],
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
      return { ok: true };
    },
  });
  vm.runInContext(balScript, ctx);
  return { ctx, els, requests, toasts, getEl };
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

  console.log('test_batch_auto_list_ui.cjs OK');
})();
