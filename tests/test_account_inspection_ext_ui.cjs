const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }

function harness() {
  const elements = new Map(), requests = [], previews = [], continuePreviews = [], toasts = [];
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
      if (url.endsWith('/continue/preview')) {
        continuePreviews.push({ url, options });
        const body = JSON.parse(options.body || '{}');
        return Promise.resolve({
          ok: true,
          total_count: body.action === 'resume_pending' ? 120 : 12,
          executable_count: body.action === 'resume_pending' ? 118 : 9,
          external_resolved_count: body.action === 'resume_pending' ? 0 : 2,
          deactivated_count: 1,
          skipped_count: 0,
          busy_count: 0,
          default_workers: body.action === 'at_refresh' ? 10 : 25,
        });
      }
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
    element, requests, previews, continuePreviews, toasts, run,
    async resolve(i, val) { requests[i].resolve(val); await flush(); },
  };
}

(async () => {
  const h = harness();
  await h.resolve(0, {
    active: null,
    total: 3,
    items: [
      {
        id: 141, mode: 'email_change', archived: '0', status: 'stopped', workers: 25,
        created_at: '2026-12-23T10:00:00', finished_at: '2026-12-23T10:45:00',
        last_continued_at: '2026-12-23T11:00:00', continue_rounds_count: 2,
        total_count: 5530, processed_count: 5410, skipped_count: 1, deactivated_skipped_count: 0,
        cancelled_count: 120, pending_count: 120, can_resume_pending: true,
        same_domain_excluded_count: 0, failure_count: 3878, failure_details_available: true,
        email_change_success_count: 1531, email_change_failed_count: 3878,
        failure_category_counts: { cooldown_24h: 3725, other: 153 },
        retryable_counts: { total: 3878, cooldown_24h: 3725, other: 153 },
        selection: { scope: 'filtered', email_source: 'cloudmail', skip_same_domain: false, email_domains: [] },
      },
      {
        id: 123, mode: 'plan', archived: '0', status: 'completed', workers: 30,
        created_at: '2026-12-22T09:00:00', finished_at: '2026-12-22T09:08:00',
        total_count: 290, processed_count: 290, skipped_count: 0, deactivated_skipped_count: 0,
        failure_count: 36, failure_details_available: true,
        plan_success_count: 254, plan_failed_count: 32, no_promo_count: 120,
        deactivated_found_count: 4,
        promo_type_counts: { 'plus · 100%优惠': 98 },
        failure_category_counts: { at_invalid: 8, at_refresh_failed: 2, other: 22 },
        retryable_counts: { total: 32, at_invalid: 8, at_refresh_failed: 2, at_continue: 10, other: 22 },
        current_round: { action: 'at_refresh', label: '以查询AT继续', total: 20, processed: 20, succeeded: 6, failed: 10, deactivated: 4, reclassified_other: 8, failure_categories: { at_invalid: 0, at_refresh_failed: 2, other: 8 }, status: 'completed' },
        selection: { scope: 'all' },
      },
      {
        id: 120, mode: 'quota', archived: '0', status: 'completed', workers: 20,
        created_at: '2026-12-21T08:00:00', finished_at: '2026-12-21T08:05:00',
        total_count: 100, processed_count: 100, skipped_count: 0, deactivated_skipped_count: 0,
        failure_count: 15, failure_details_available: true,
        quota_success_count: 85, quota_failed_count: 14, deactivated_found_count: 1,
        failure_category_counts: { at_invalid: 5, other: 9 },
        retryable_counts: { total: 14, at_invalid: 5, at_refresh_failed: 0, at_continue: 5, other: 9 },
        selection: { scope: 'all' },
      },
    ],
  });

  // 1. 卡片展示：继续剩余项、原任务重试、查AT失败、已废单独计数、本轮进度条、查限额 AT 失效支持以查询AT继续
  const historyHtml = h.element('inspectionHistoryContent').innerHTML;
  assert.match(historyHtml, /inspection-card-list/);
  assert.doesNotMatch(historyHtml, /<table class="inspection-table">/);
  assert.match(historyHtml, /继续执行（剩余 120）/);
  assert.match(historyHtml, /openInspectionContinueDialog\(141, 'resume_pending'\)/);
  assert.match(historyHtml, /最近续跑：2026-12-23 11:00:00（第 2 轮）/);
  assert.match(historyHtml, /24小时限制 <strong>3725<\/strong>/);
  assert.match(historyHtml, /其他失败 <strong>153<\/strong>/);
  assert.match(historyHtml, /openInspectionContinueDialog\(141, 'retry_failed', \{failureCategory:'other'\}\)/);
  assert.match(historyHtml, /openInspectionContinueDialog\(141, 'retry_failed', \{failureCategory:'cooldown_24h'\}\)/);
  assert.match(historyHtml, /AT 失效 <strong>8<\/strong>/);
  assert.match(historyHtml, /查AT失败 <strong>2<\/strong>/);
  assert.match(historyHtml, /其他失败 <strong>22<\/strong>/);
  assert.match(historyHtml, /已废 <strong>4<\/strong>/);
  assert.match(historyHtml, /本轮「以查询AT继续」· 本轮已完成/);
  assert.match(historyHtml, /本轮成功 <strong class="inspection-number">6<\/strong>/);
  assert.match(historyHtml, /本轮失败 <strong class="inspection-number">10<\/strong>/);
  assert.match(historyHtml, /查AT失败 <strong class="inspection-number">2<\/strong>/);
  assert.match(historyHtml, /其他失败 <strong class="inspection-number">8<\/strong>/);
  assert.match(historyHtml, /已废 <strong class="inspection-number">4<\/strong>/);
  assert.match(historyHtml, /openInspectionContinueDialog\(123, 'at_refresh', \{failureCategory:'at_continue'\}\)/);
  assert.match(historyHtml, /openInspectionContinueDialog\(123, 'retry_failed', \{failureCategory:'other'\}\)/);
  // 查限额卡片同样具备 AT 失效分类与以查询AT继续按钮
  assert.match(historyHtml, /openInspectionContinueDialog\(120, 'at_refresh', \{failureCategory:'at_continue'\}\)/);
  assert.match(historyHtml, /openInspectionContinueDialog\(120, 'retry_failed', \{failureCategory:'other'\}\)/);

  // 2. 点击查套餐「以查询AT继续」：打开原任务轻量确认弹窗，默认线程自动限制 <=10，提交 POST /continue
  h.run("openInspectionContinueDialog(123, 'at_refresh', {failureCategory:'at_continue'})");
  await flush();
  assert.equal(h.element('inspectionContinueDialog').open, true);
  assert.equal(h.element('inspectionContinueTitle').textContent, '原任务 #123 · 以查询AT继续');
  assert.equal(h.element('inspectionContinueEmailOptions').hidden, true);
  assert.equal(h.element('inspectionContinueWorkers').value, '10');
  assert.match(h.element('inspectionContinueSummary').innerHTML, /外部已成功直接转正 2 个/);
  assert.equal(h.continuePreviews.at(-1).url, '/api/accounts/inspections/123/continue/preview');
  assert.deepEqual(JSON.parse(h.continuePreviews.at(-1).options.body), {
    action: 'at_refresh',
    failure_category: 'at_continue',
  });

  h.element('inspectionContinueWorkers').value = '8';
  const submitAt = h.run('submitInspectionContinue({preventDefault(){}})');
  assert.equal(h.requests[1].url, '/api/accounts/inspections/123/continue');
  assert.deepEqual(JSON.parse(h.requests[1].options.body), {
    workers: 8,
    action: 'at_refresh',
    failure_category: 'at_continue',
  });
  await h.resolve(1, { ok: true, task: { id: 123, mode: 'plan', status: 'running' } });
  await submitAt;
  assert.equal(h.element('inspectionContinueDialog').open, false);

  // 运行中卡片标题栏直接显示「停止排队」与实时处理进度（不再误显 100%，且弹窗底栏不放停止排队）
  assert.doesNotMatch(html.split('<script>')[0], /id="inspectionStopQueue"/);
  await h.resolve(2, {
    active: { id: 123, mode: 'plan', status: 'running', can_stop: true, running_count: 5, current_round: { action: 'at_refresh', label: '以查询AT继续', total: 10, processed: 4, status: 'running' } },
    total: 1,
    items: [{
      id: 123, mode: 'plan', archived: '0', status: 'running', workers: 8,
      total_count: 290, processed_count: 290, plan_success_count: 258, plan_failed_count: 28,
      current_round: { action: 'at_refresh', label: '以查询AT继续', total: 10, processed: 4, succeeded: 3, failed: 1, failure_categories: { at_invalid: 0, at_refresh_failed: 1, other: 0 }, status: 'running' },
    }],
  });
  assert.equal(h.element('inspectionRunningCount').textContent, '正在查AT 5 个');
  const activeCardHtml = h.element('inspectionHistoryContent').innerHTML;
  assert.match(activeCardHtml, /class="inspection-card-meta"[\s\S]*?id="inspectionStopQueue"[\s\S]*?停止排队/);
  assert.match(activeCardHtml, /本轮「以查询AT继续」· 进行中/);
  assert.match(activeCardHtml, /剩余排队 <strong class="inspection-number">6<\/strong>/);
  assert.match(activeCardHtml, /本轮成功 <strong class="inspection-number">3<\/strong>/);
  assert.match(activeCardHtml, /本轮失败 <strong class="inspection-number">1<\/strong>/);
  assert.match(activeCardHtml, /AT 失效 <strong class="inspection-number">0<\/strong>/);
  assert.match(activeCardHtml, /查AT失败 <strong class="inspection-number">1<\/strong>/);
  assert.match(activeCardHtml, /284 \/ 290 · 97%/);
  assert.match(activeCardHtml, /本轮剩余 6 个/);
  assert.doesNotMatch(activeCardHtml, /290 \/ 290 · 100%/);

  // 结束运行后，测试换绑邮箱「继续剩余项」支持修改邮箱来源与线程数
  h.run('refreshInspectionHistory()');
  await h.resolve(3, {
    active: null,
    total: 1,
    items: [{
      id: 141, mode: 'email_change', archived: '0', status: 'stopped', workers: 25,
      total_count: 5530, processed_count: 5410, pending_count: 120, can_resume_pending: true,
      selection: { scope: 'filtered', email_source: 'cloudmail', skip_same_domain: false, email_domains: [] },
    }],
  });
  h.run("openInspectionContinueDialog(141, 'resume_pending')");
  assert.equal(h.element('inspectionContinueEmailOptions').hidden, false);
  assert.equal(h.requests[4].url, '/api/accounts/email-change-options');
  await h.resolve(4, {
    default_source: 'cloudflare_domain',
    sources: [
      { value: 'cloudmail', label: 'CloudMail', domains: ['zhiaojiyun.com'] },
      { value: 'cloudflare_domain', label: 'CF', domains: ['other.test'] },
    ],
  });
  assert.equal(h.element('inspectionContinueEmailSource').value, 'cloudmail');
  h.element('inspectionContinueEmailSource').value = 'cloudflare_domain';
  h.run('changeInspectionContinueEmailSource()');
  await flush();
  assert.equal(h.element('inspectionContinueEmailDomains').value, 'other.test');
  const submitResume = h.run('submitInspectionContinue({preventDefault(){}})');
  assert.equal(h.requests[5].url, '/api/accounts/inspections/141/continue');
  assert.deepEqual(JSON.parse(h.requests[5].options.body), {
    workers: 25,
    action: 'resume_pending',
    email_source: 'cloudflare_domain',
    skip_same_domain: false,
    email_domains: ['other.test'],
  });
  await h.resolve(5, { ok: true, task: { id: 141, mode: 'email_change', status: 'running' } });
  await submitResume;
  await h.resolve(6, { active: null, total: 0, items: [] });

  // 3. 失败详情弹窗：支持 at_refresh_failed 和 deactivated 过滤芯片，以及原任务操作按钮
  h.run("openInspectionFailures(123, 'at_refresh_failed')");
  assert.equal(h.requests[7].url, '/api/accounts/inspections/123/failures?page=1&category=at_refresh_failed');
  await h.resolve(7, {
    task: { id: 123, mode: 'plan', archived: '0', status: 'completed' },
    details_available: true,
    total: 2,
    unfiltered_total: 36,
    category: 'at_refresh_failed',
    category_counts: [
      { key: 'at_invalid', label: 'AT 失效', count: 8 },
      { key: 'at_refresh_failed', label: '查AT失败', count: 2 },
      { key: 'other', label: '其他失败', count: 22 },
      { key: 'deactivated', label: '已废账号', count: 4 },
    ],
    items: [
      {
        account_id: 10, email: 'otp@example.test', status: 'at_refresh_failed',
        failure_category: 'at_refresh_failed', failure_category_label: '查AT失败',
        error: 'OTP 超时', failed_at: '2026-12-22T09:05:00',
      },
    ],
  });
  const failHtml = h.element('inspectionFailuresContent').innerHTML;
  assert.match(failHtml, /全部 \(36\)/);
  assert.match(failHtml, /AT 失效 \(8\)/);
  assert.match(failHtml, /查AT失败 \(2\)/);
  assert.match(failHtml, /其他失败 \(22\)/);
  assert.match(failHtml, /已废账号 \(4\)/);
  assert.match(failHtml, /仅重试查AT失败 \(2\)/);
  assert.match(failHtml, /以查询AT继续 \(10\)/);
  assert.match(failHtml, /重试其他失败 \(22\)/);
  assert.match(failHtml, /inspection-cat-badge--at_refresh_failed/);

  // 4. 恶意/未知 category key 不得注入 onclick 属性；全 0 分类栏在 all 视图下隐藏
  h.run("selectInspectionFailuresCategory('all')");
  assert.equal(h.requests[8].url, '/api/accounts/inspections/123/failures?page=1');
  await h.resolve(8, {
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

  // 5. 并发线程数上限校验 + 预览返回不得覆盖用户已手改的线程数 + plan_check 不重复渲染两个查活按钮
  h.run("startAccountInspection('quota')");
  await flush();
  h.element('inspectionSelectionScope').value = 'failed';
  h.run('changeInspectionSelection()');
  await flush();
  assert.equal(h.element('inspectionFailureCategoryWrap').hidden, false);
  h.element('inspectionWorkers').value = '101';
  await h.run('submitAccountInspection({preventDefault(){}})');
  assert.match(h.toasts.at(-1), /1–100/);
  assert.equal(h.requests.length, 9);

  // 用户在预览返回前手改线程数时，不得被异步预览 default_workers 覆盖
  h.run("openInspectionContinueDialog(123, 'at_refresh', {failureCategory:'at_continue'})");
  h.element('inspectionContinueWorkers').value = '27';
  h.run('inspectionContinueWorkersTouched = true');
  await flush();
  assert.equal(h.element('inspectionContinueWorkers').value, '27');

  // plan_check 有 live_failed 且 at_continue 已覆盖时，不重复展示「重试查活失败项」按钮
  h.run('refreshInspectionHistory()');
  await h.resolve(9, {
    active: null,
    total: 1,
    items: [{
      id: 150, mode: 'plan_check', archived: '0', status: 'completed', workers: 5,
      total_count: 10, processed_count: 10, live_success_count: 7, live_failed_count: 3,
      plan_success_count: 7, plan_failed_count: 0, failure_count: 3, failure_details_available: true,
      failure_category_counts: { at_invalid: 0, other: 0 },
      retryable_counts: { total: 0, at_invalid: 0, at_refresh_failed: 0, at_continue: 3, live: 3, other: 0 },
    }],
  });
  const planCheckHtml = h.element('inspectionHistoryContent').innerHTML;
  assert.match(planCheckHtml, /以查询AT继续（3）/);
  assert.doesNotMatch(planCheckHtml, /重试查活失败项/);

  // 翻到第 2 页时活跃任务不在当前页，列表顶部应渲染活跃任务条并提供停止排队入口；同时验证换绑本轮 24h限制/其他失败实时展示
  h.run('inspectionPage = 2; refreshInspectionHistory()');
  await h.resolve(10, {
    active: { id: 141, mode: 'email_change', status: 'running', can_stop: true, running_count: 60 },
    total: 40,
    items: [{
      id: 140, mode: 'email_change', archived: '0', status: 'completed', workers: 10, total_count: 100, processed_count: 100,
      email_change_success_count: 90, email_change_failed_count: 10,
      current_round: { action: 'retry_failed', label: '重试24h限制', total: 30, processed: 30, succeeded: 20, failed: 10, failure_categories: { cooldown_24h: 3, other: 7 }, status: 'completed' },
    }],
  });
  const page2Html = h.element('inspectionHistoryContent').innerHTML;
  assert.match(page2Html, /inspection-active-banner/);
  assert.match(page2Html, /进行中任务 #141 · 换绑邮箱 · 正在换绑邮箱 60 个/);
  assert.match(page2Html, /id="inspectionStopQueue"/);
  assert.match(page2Html, /本轮成功 <strong class="inspection-number">20<\/strong>/);
  assert.match(page2Html, /本轮失败 <strong class="inspection-number">10<\/strong>/);
  assert.match(page2Html, /24小时限制 <strong class="inspection-number">3<\/strong>/);
  assert.match(page2Html, /其他失败 <strong class="inspection-number">7<\/strong>/);

  // 6. 任务分类 Tab：展示各类型计数、进行中指示点、切 Tab 带 mode 参数与重置页码、空态提示与切回活跃任务
  h.run("selectInspectionModeTab('plan')");
  assert.equal(h.requests[11].url, '/api/accounts/inspections?page=1&mode=plan');
  await h.resolve(11, {
    active: { id: 141, mode: 'email_change', status: 'running', can_stop: true, running_count: 12 },
    total: 0,
    unfiltered_total: 15,
    mode: 'plan',
    mode_counts: { all: 15, plan: 0, quota: 2, live: 5, email_change: 8, registration_resume: 0, password_setup: 0, totp_setup: 0, inspection: 0 },
    items: [],
  });
  const tabsHtml = h.element('inspectionModeTabs').innerHTML;
  assert.match(tabsHtml, /data-mode-tab="plan"[^>]*aria-selected="true"|aria-selected="true"[^>]*data-mode-tab="plan"/);
  assert.match(tabsHtml, /换绑邮箱<span class="inspection-mode-tab-count">8<\/span>/);
  assert.match(tabsHtml, /inspection-mode-tab-dot/);
  const planEmptyHtml = h.element('inspectionHistoryContent').innerHTML;
  assert.match(planEmptyHtml, /暂无「查套餐」任务记录/);
  assert.match(planEmptyHtml, /进行中任务 #141 · 换绑邮箱/);
  assert.match(h.element('inspectionPageLabel').textContent, /查套餐 · 共 0 条记录/);

  // 点击「查看进行中任务」自动切到活跃任务所在分类第 1 页
  h.run('jumpToActiveInspection()');
  assert.equal(h.requests[12].url, '/api/accounts/inspections?page=1&mode=email_change');
  await h.resolve(12, { active: null, total: 0, items: [] });

  // 切回「全部」时不带 mode 参数
  h.run("selectInspectionModeTab('all')");
  assert.equal(h.requests[13].url, '/api/accounts/inspections?page=1');
  await h.resolve(13, {
    active: null,
    total: 1,
    items: [{
      id: 141, mode: 'email_change', archived: '0', status: 'stopped', workers: 60,
      total_count: 5530, processed_count: 5530, skipped_count: 83,
      email_change_success_count: 3250, email_change_failed_count: 2197, failure_count: 2197,
      failure_details_available: true,
      pending_count: 0, can_resume_pending: false,
      round_pending_count: 2181, can_resume_round: true,
      failure_category_counts: { cooldown_24h: 2181, other: 16 },
      current_round: {
        round: 2, action: 'retry_failed', label: '重试24h限制', failure_category: 'cooldown_24h',
        workers: 60, total: 3756, processed: 1575, succeeded: 1559, failed: 16, status: 'stopped',
      },
      selection: { scope: 'filtered', email_source: 'cloudmail', skip_same_domain: true, email_domains: ['zhiaojiyun.com'] },
    }],
  });
  // 停止重试轮次后，卡片必须展示「继续执行（剩余 2181）」并走 action='resume_round'
  const stoppedRoundHtml = h.element('inspectionHistoryContent').innerHTML;
  assert.match(stoppedRoundHtml, /继续执行（剩余 2181）/);
  assert.match(stoppedRoundHtml, /openInspectionContinueDialog\(141, 'resume_round'\)/);
  assert.match(stoppedRoundHtml, /3349 \/ 5530 · 60%/);
  h.run("openInspectionContinueDialog(141, 'resume_round')");
  assert.equal(h.element('inspectionContinueTitle').textContent, '原任务 #141 · 继续「重试24h限制」');
  assert.equal(h.element('inspectionContinueWorkers').value, '60');
  assert.match(h.element('inspectionContinueHint').textContent, /1575 \/ 3756/);

  // 7. 首次任务停排继续（resume_pending）运行中不误显「退出排队」，且双继续共存（can_resume_round + can_resume_pending）时文案清晰、仅一个主按钮
  h.run('refreshInspectionHistory()');
  await h.resolve(15, {
    active: { id: 201, mode: 'plan', status: 'running', can_stop: true, running_count: 3, current_round: { action: 'resume_pending', label: '继续剩余项', total: 60, processed: 20, status: 'running' } },
    total: 2,
    items: [
      {
        id: 201, mode: 'plan', archived: '0', status: 'running', workers: 10,
        total_count: 100, processed_count: 60, cancelled_count: 40, pending_count: 40,
        plan_success_count: 55, plan_failed_count: 5,
        current_round: { action: 'resume_pending', label: '继续剩余项', total: 60, processed: 20, succeeded: 18, failed: 2, status: 'running' },
      },
      {
        id: 202, mode: 'plan', archived: '0', status: 'stopped', workers: 10,
        total_count: 100, processed_count: 40, cancelled_count: 60,
        pending_count: 60, can_resume_pending: true,
        round_pending_count: 4, can_resume_round: true,
        plan_success_count: 30, plan_failed_count: 10, failure_count: 10, failure_details_available: true,
        failure_category_counts: { at_invalid: 4, other: 6 },
        retryable_counts: { total: 10, at_invalid: 4, at_refresh_failed: 0, at_continue: 4, other: 6 },
        current_round: { action: 'retry_failed', label: '重试其他失败', total: 6, processed: 2, succeeded: 2, failed: 0, status: 'stopped' },
      },
    ],
  });
  const compatHtml = h.element('inspectionHistoryContent').innerHTML;
  const card201 = compatHtml.split('data-inspection-id="202"')[0];
  const card202 = compatHtml.split('data-inspection-id="202"')[1];
  assert.doesNotMatch(card201, /退出排队 40 个/);
  assert.match(card201, /60 \/ 100 · 60%/);
  assert.match(card202, /继续本轮（剩余 4）/);
  assert.match(card202, /继续原任务剩余（60）/);
  assert.match(card202, /36 \/ 100 · 36%/);
  assert.equal((card202.match(/inspection-btn--primary/g) || []).length, 1);

  console.log('test_account_inspection_ext_ui.cjs OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
