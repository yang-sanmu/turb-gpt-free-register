const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }

function harness() {
  const elements = new Map(), requests = [], previews = [], toasts = [];
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      value: '4', open: false, disabled: false, hidden: false, checked: false,
      textContent: '', innerHTML: '', scrollTop: 0,
      querySelector() { return null; }, closest() { return this; },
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
    ACCOUNT_SELECTED: new Set([1, 2]),
    confirm() { return true; },
    setTimeout() { return 1; }, clearTimeout() {}, setInterval() {},
    showToast(msg) { toasts.push(msg); },
    loadAccounts() {}, loadSummary() {},
    esc(v) { return String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); },
    api(url, options) {
      if (url.endsWith('/preview')) {
        previews.push({ url, options });
        return Promise.resolve({ ok: true, total_count: 15, same_domain_excluded_count: 0 });
      }
      return new Promise((resolve, reject) => {
        requests.push({ url, options, resolve, reject });
      });
    },
  });
  const run = src => vm.runInContext(src, context);
  run(script);
  return {
    element, requests, previews, toasts, run,
    async resolve(i, val) { requests[i].resolve(val); await flush(); },
  };
}

(async () => {
  const h = harness();
  await h.resolve(0, {
    active: null,
    total: 2,
    items: [
      {
        id: 141, mode: 'email_change', archived: '0', status: 'completed', workers: 6,
        created_at: '2026-12-23T10:00:00', finished_at: '2026-12-23T10:45:00',
        total_count: 5530, processed_count: 5530, skipped_count: 1, deactivated_skipped_count: 0,
        same_domain_excluded_count: 0, failure_count: 3878, failure_details_available: true,
        email_change_success_count: 1651, email_change_failed_count: 3878,
        failure_category_counts: { cooldown_24h: 3725, other: 153 },
        selection: { scope: 'filtered', email_source: 'cloudmail', skip_same_domain: false, email_domains: [] },
      },
      {
        id: 123, mode: 'plan', archived: '0', status: 'completed', workers: 6,
        created_at: '2026-12-22T09:00:00', finished_at: '2026-12-22T09:08:00',
        total_count: 290, processed_count: 290, skipped_count: 0, deactivated_skipped_count: 0,
        failure_count: 32, failure_details_available: true,
        plan_success_count: 258, plan_failed_count: 32, no_promo_count: 120,
        promo_type_counts: { 'plus · 100%优惠': 98 },
        failure_category_counts: { at_invalid: 10, other: 22 },
        selection: { scope: 'all' },
      },
    ],
  });

  // 1. 卡片式布局渲染，包含换绑 24h 限制 / 其他失败 及查套餐 AT 失效 / 其他失败 的分类徽章和定向按钮
  const historyHtml = h.element('inspectionHistoryContent').innerHTML;
  assert.match(historyHtml, /inspection-card-list/);
  assert.doesNotMatch(historyHtml, /<table class="inspection-table">/);
  assert.match(historyHtml, /24小时限制 <strong>3725<\/strong>/);
  assert.match(historyHtml, /其他失败 <strong>153<\/strong>/);
  assert.match(historyHtml, /retryInspectionFailures\(141, 'email_change', '0', 'other', 'email_change'\)/);
  assert.match(historyHtml, /retryInspectionFailures\(141, 'email_change', '0', 'cooldown_24h', 'email_change'\)/);
  assert.match(historyHtml, /AT 失效 <strong>10<\/strong>/);
  assert.match(historyHtml, /其他失败 <strong>22<\/strong>/);
  assert.match(historyHtml, /retryInspectionFailures\(123, 'live', '0', 'at_invalid', 'plan'\)/);
  assert.match(historyHtml, /retryInspectionFailures\(123, 'plan', '0', 'other', 'plan'\)/);

  // 2. 点击换绑「重试其他失败」：在邮箱来源异步加载完成前，提示文本已立即更新（不残留旧提示）
  h.element('inspectionSelectionHint').textContent = '旧任务残留提示';
  h.run("retryInspectionFailures(141, 'email_change', '0', 'other', 'email_change')");
  assert.match(h.element('inspectionSelectionHint').textContent, /来源任务 #141 · 仅其他失败/);
  assert.equal(h.requests[1].url, '/api/accounts/email-change-options');
  await h.resolve(1, {
    default_source: 'cloudflare_domain',
    sources: [
      { value: 'cloudmail', label: 'CloudMail', domains: ['zhiaojiyun.com'] },
      { value: 'cloudflare_domain', label: 'CF', domains: ['other.test'] },
    ],
  });
  assert.equal(h.element('inspectionFailureCategoryWrap').hidden, false);
  assert.equal(h.element('inspectionFailureCategory').value, 'other');
  const emailPreviewBody = JSON.parse(h.previews.at(-1).options.body);
  assert.equal(emailPreviewBody.mode, 'email_change');
  assert.equal(emailPreviewBody.scope, 'history_failed');
  assert.equal(emailPreviewBody.source_inspection_id, 141);
  assert.equal(emailPreviewBody.failure_category, 'other');
  assert.equal(emailPreviewBody.email_source, 'cloudmail');

  // 3. 点击查套餐「刷新失效AT」：切到 mode=live + scope=history_failed + failure_category=at_invalid
  h.run("retryInspectionFailures(123, 'live', '0', 'at_invalid', 'plan')");
  await flush();
  assert.equal(h.element('inspectionStartTitle').textContent, '启动查活刷新 AT');
  assert.equal(h.element('inspectionSelectionScope').value, 'history_failed');
  assert.equal(h.element('inspectionFailureCategoryWrap').hidden, false);
  assert.equal(h.element('inspectionFailureCategory').value, 'at_invalid');
  assert.match(h.element('inspectionSelectionHint').textContent, /来源查套餐任务 #123（仅 AT 失效）/);
  const livePreviewBody = JSON.parse(h.previews.at(-1).options.body);
  assert.deepEqual(livePreviewBody, {
    archived: '0',
    mode: 'live',
    scope: 'history_failed',
    source_inspection_id: 123,
    failure_category: 'at_invalid',
  });

  // 提交启动查活刷新 AT
  const submit = h.run('submitAccountInspection({preventDefault(){}})');
  const startBody = JSON.parse(h.requests[2].options.body);
  assert.deepEqual(startBody, {
    workers: 4,
    archived: '0',
    mode: 'live',
    scope: 'history_failed',
    source_inspection_id: 123,
    failure_category: 'at_invalid',
  });
  await h.resolve(2, { ok: true, task: { id: 142, mode: 'live' } });
  await submit;
  await h.resolve(3, { active: null, total: 1, items: [{ id: 142, mode: 'live', status: 'completed', selection: { scope: 'history_failed', source_inspection_id: 123, failure_category: 'at_invalid' } }] });
  assert.match(h.element('inspectionHistoryContent').innerHTML, /来源 #123 · 仅 AT 失效/);

  // 4. 切回普通模式（all）不能残留 failure_category
  h.run("startAccountInspection('live')");
  await flush();
  assert.equal(h.element('inspectionFailureCategoryWrap').hidden, true);
  assert.equal(h.run('inspectionSelectionOptions().failure_category'), undefined);
  h.element('inspectionSelectionScope').value = 'failed';
  h.run('changeInspectionSelection()');
  await flush();
  assert.equal(h.element('inspectionFailureCategoryWrap').hidden, false);
  assert.equal(h.element('inspectionFailureCategory').value, '');
  assert.equal(h.run('inspectionSelectionOptions().failure_category'), undefined);
  h.element('inspectionFailureCategory').value = 'plan_at_invalid';
  h.run('changeInspectionSelection()');
  await flush();
  assert.equal(h.run('inspectionSelectionOptions().failure_category'), 'plan_at_invalid');

  // 5. 失败详情弹窗：分类过滤芯片、URL 参数、分类徽章与快捷操作按钮
  h.run("openInspectionFailures(123, 'at_invalid')");
  assert.equal(h.requests[4].url, '/api/accounts/inspections/123/failures?page=1&category=at_invalid');
  await h.resolve(4, {
    task: { id: 123, mode: 'plan', archived: '0', status: 'completed' },
    details_available: true,
    total: 10,
    unfiltered_total: 32,
    category: 'at_invalid',
    category_counts: [
      { key: 'at_invalid', label: 'AT 失效', count: 10 },
      { key: 'other', label: '其他失败', count: 22 },
    ],
    items: [
      {
        account_id: 10, email: 'expired@example.test', status: 'plan_failed',
        failure_category: 'at_invalid', failure_category_label: 'AT 失效',
        error: 'AT已过期/失效，请手动查活刷新', failed_at: '2026-12-22T09:05:00',
      },
    ],
  });
  const failHtml = h.element('inspectionFailuresContent').innerHTML;
  assert.match(failHtml, /全部 \(32\)/);
  assert.match(failHtml, /AT 失效 \(10\)/);
  assert.match(failHtml, /其他失败 \(22\)/);
  assert.match(failHtml, /单独刷新 AT \(10\)/);
  assert.match(failHtml, /重试其他失败 \(22\)/);
  assert.match(failHtml, /inspection-cat-badge--at_invalid/);

  // 切换分类回到全部时，不再带 category 参数，并重置到第 1 页
  h.run("selectInspectionFailuresCategory('all')");
  assert.equal(h.requests[5].url, '/api/accounts/inspections/123/failures?page=1');

  // 6. 恶意/未知 category key 不得注入 onclick 属性；全 0 分类栏在 all 视图下隐藏
  await h.resolve(5, {
    task: { id: 123, mode: 'plan', archived: '0', status: 'completed' },
    details_available: true,
    total: 1,
    unfiltered_total: 1,
    category: 'all',
    category_counts: [
      { key: "x');alert(1)//", label: 'evil', count: 5 },
      { key: 'at_invalid', label: 'AT 失效', count: 0 },
      { key: 'other', label: '其他失败', count: 0 },
    ],
    items: [
      {
        account_id: 11, email: 'a@example.test', status: 'failed',
        failure_category: "x');alert(1)//", failure_category_label: '<img src=x>',
        error: 'live failed', failed_at: '2026-12-22T09:05:00',
      },
    ],
  });
  const sanitizedHtml = h.element('inspectionFailuresContent').innerHTML;
  assert.doesNotMatch(sanitizedHtml, /alert\(1\)/);
  assert.doesNotMatch(sanitizedHtml, /inspection-cat-bar/);
  assert.doesNotMatch(sanitizedHtml, /inspection-cat-badge/);

  // 7. 并发线程数上限提升至 100（101 被拦截并提示 1–100，100 放行）
  h.run("startAccountInspection('plan')");
  await flush();
  h.element('inspectionWorkers').value = '101';
  await h.run('submitAccountInspection({preventDefault(){}})');
  assert.match(h.toasts.at(-1), /1–100/);
  assert.equal(h.requests.length, 6);
  h.element('inspectionWorkers').value = '100';
  const submit100 = h.run('submitAccountInspection({preventDefault(){}})');
  assert.equal(JSON.parse(h.requests[6].options.body).workers, 100);
  await h.resolve(6, { ok: true, task: { id: 143, mode: 'plan', workers: 100 } });
  await submit100;

  console.log('test_account_inspection_ext_ui.cjs OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
