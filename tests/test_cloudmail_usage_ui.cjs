const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const widgetHtml = fs.readFileSync('webui/templates/cloudmail_usage_widget.html', 'utf8');

// 1) Markup & CSS checks
assert.match(indexHtml, /\{%\s*include\s+'cloudmail_usage_widget\.html'\s*%\}/);
assert.match(widgetHtml, /\.cmu-dialog \[hidden\]\s*\{\s*display:\s*none !important;\s*\}/);
assert.match(widgetHtml, /\.cmu-top-banner\[hidden\]\s*\{\s*display:\s*none !important;\s*\}/);
assert.match(widgetHtml, /id="cmUsageDialog"/);
assert.match(widgetHtml, /id="cmuBtnTestCloudmail"/);
assert.match(widgetHtml, /id="cmuBtnTestOtpGw"/);
assert.match(widgetHtml, /id="cmuBtnSaveConfig"/);

// 2) Sandbox DOM test for mounting, rendering, alerts, and XSS escaping
const scriptMatch = widgetHtml.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(scriptMatch, 'cloudmail_usage_widget.html should contain a script block');

const elements = new Map();
let sidebarInsertedBeforeFooter = false;
let bannerInsertedFirstInMain = false;

function makeClassList() {
  const set = new Set();
  return {
    add(c) { set.add(c); },
    remove(c) { set.delete(c); },
    toggle(c, flag) { if (flag) set.add(c); else set.delete(c); },
    contains(c) { return set.has(c); },
  };
}

function makeEl(id, tag = 'div') {
  const listeners = new Map();
  let _id = id || '';
  const el = {
    get id() { return _id; },
    set id(val) {
      _id = String(val || '');
      if (_id) elements.set(_id, el);
    },
    tagName: tag.toUpperCase(),
    value: '',
    placeholder: '',
    hidden: false,
    disabled: false,
    checked: false,
    open: false,
    textContent: '',
    _innerHTML: '',
    className: '',
    classList: makeClassList(),
    dataset: {},
    style: {},
    children: [],
    firstChild: null,
    get innerHTML() { return this._innerHTML; },
    set innerHTML(val) {
      this._innerHTML = String(val);
      // 自动登记内嵌的 id 节点供后续 getElementById 查询
      const idRe = /\bid="([^"]+)"/g;
      let m;
      while ((m = idRe.exec(this._innerHTML)) !== null) {
        if (!elements.has(m[1])) makeEl(m[1]);
      }
    },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    dispatch(ev, payload = {}) {
      for (const fn of listeners.get(ev) || []) fn(payload);
    },
    querySelector(sel) {
      if (sel === '.sidebar-footer') return footerEl;
      return null;
    },
    insertBefore(node, ref) {
      if (this === sidebarEl && ref === footerEl) sidebarInsertedBeforeFooter = true;
      if (this === mainEl && ref === mainEl.firstChild) bannerInsertedFirstInMain = true;
      this.children.unshift(node);
      this.firstChild = this.children[0];
    },
    appendChild(node) {
      this.children.push(node);
      if (!this.firstChild) this.firstChild = node;
    },
    showModal() { this.open = true; },
    close() { this.open = false; },
    closest() { return null; },
  };
  if (id) elements.set(id, el);
  return el;
}

const footerEl = makeEl('__footer__', 'div');
const sidebarEl = makeEl('__sidebar__', 'aside');
sidebarEl.appendChild(footerEl);
const mainEl = makeEl('__main__', 'main');
mainEl.appendChild(makeEl('__tab_register__', 'div'));

// 预注册静态 HTML 模板内的元素 ID（不含 <script> 内动态挂载的节点）
const staticMarkup = widgetHtml.split('<script>')[0];
for (const m of staticMarkup.matchAll(/\bid="([^"]+)"/g)) {
  if (!elements.has(m[1])) makeEl(m[1]);
}

const toasts = [];
let mockFetchResponse = {
  ok: true,
  configured_any: false,
  overall_status: 'unconfigured',
  overall_status_label: '未配置',
  overall_peak_percent: 0,
  clock: { utc_date: '2026-12-22', reset_at_beijing: '2026-12-23 08:00', reset_in_seconds: 65000 },
  config: {
    cloudmail: { label: 'Cloud Mail', account_id: '', configured: false, has_token: false, token_length: 0 },
    otp_gateway: { label: 'OTP Gateway', account_id: '', configured: false, has_token: false, token_length: 0 },
    warn_percent: 80,
    critical_percent: 90,
    cache_seconds: 180,
    timeout: 15,
    proxy_url: '',
  },
  accounts: {
    cloudmail: { slot: 'cloudmail', configured: false, status: 'unconfigured', status_label: '未配置', highlights: [], metrics: {} },
    otp_gateway: { slot: 'otp_gateway', configured: false, status: 'unconfigured', status_label: '未配置', highlights: [], metrics: {} },
  },
};

const win = {
  showToast: msg => toasts.push(msg),
};

const ctx = vm.createContext({
  window: win,
  document: {
    visibilityState: 'visible',
    getElementById: id => elements.get(id) || null,
    querySelector: sel => {
      if (sel === 'aside.app-sidebar') return sidebarEl;
      if (sel === 'main') return mainEl;
      return null;
    },
    createElement: tag => makeEl('', tag),
    addEventListener: () => {},
  },
  fetch: async () => ({
    ok: true,
    status: 200,
    json: async () => mockFetchResponse,
  }),
  setInterval: () => 1,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Object,
  Array,
  Set,
  Error,
  JSON,
  Promise,
});

vm.runInContext(scriptMatch[1], ctx);

assert.equal(sidebarInsertedBeforeFooter, true, 'sidebar card should mount before .sidebar-footer');
assert.equal(bannerInsertedFirstInMain, true, 'top alert banner should mount at top of main');
assert.ok(win.__cloudmailUsageWidget, 'widget helper should be exposed');

const w = win.__cloudmailUsageWidget;
assert.equal(w.formatBytes(4_500_000_000), '4.50 GB');
assert.equal(w.formatCompactNumber(12500), '12.5k');
assert.equal(w.formatResetCountdown(3660), '1h 1m');
assert.equal(w.formatResetCountdown(30), '<1m');
assert.equal(w.formatResetCountdown(0), '即将重置');

// 测试未配置时打开弹窗自动切到 config 页签
(async () => {
  await w.refresh(false);
  w.open();
  assert.equal(elements.get('cmuPanelConfig').hidden, false);
  assert.equal(elements.get('cmuPanelOverview').hidden, true);
  assert.equal(elements.get('cmuBtnSaveConfig').hidden, false);

  // 模拟未保存配置输入时，后台静默刷新绝不能覆盖表单中的 Account ID / Token
  elements.get('cmuInCmAccountId').value = '0123456789abcdef0123456789abcdef';
  elements.get('cmuInCmToken').value = 'unsaved_user_token_value';
  elements.get('cmuPanelConfig').dispatch('input');
  await w.refresh(false);
  assert.equal(elements.get('cmuInCmAccountId').value, '0123456789abcdef0123456789abcdef');
  assert.equal(elements.get('cmuInCmToken').value, 'unsaved_user_token_value');

  // 键盘在刷新按钮上按 Enter 时不误触发打开弹窗
  elements.get('cmUsageDialog').close();
  elements.get('cmUsageSidebarCard').dispatch('keydown', {
    key: 'Enter',
    preventDefault() {},
    target: { closest: sel => (sel === '#cmuSbRefreshBtn' ? {} : null) },
  });
  assert.equal(elements.get('cmUsageDialog').open, false);

  // 模拟双账号高危 + 非默认指标（D1 存储 85%）+ 脚本名 XSS 测试
  const highUsageData = {
    ok: true,
    configured_any: true,
    overall_status: 'critical',
    overall_status_label: '紧急',
    overall_peak_percent: 92.5,
    alert_slot: 'Cloud Mail',
    alert_metric: 'D1 写入行数',
    clock: { utc_date: '2026-12-22', reset_at_beijing: '2026-12-23 08:00', reset_in_seconds: 18000 },
    config: {
      cloudmail: { label: 'Cloud Mail', account_id: '0123456789abcdef0123456789abcdef', configured: true, has_token: true, token_length: 40 },
      otp_gateway: { label: 'OTP Gateway', account_id: 'fedcba9876543210fedcba9876543210', configured: true, has_token: true, token_length: 40 },
      warn_percent: 80,
      critical_percent: 90,
      cache_seconds: 120,
      timeout: 15,
      proxy_url: '',
    },
    accounts: {
      cloudmail: {
        slot: 'cloudmail',
        label: 'Cloud Mail',
        configured: true,
        ok: true,
        account_id: '0123456789abcdef0123456789abcdef',
        status: 'critical',
        status_label: '紧急',
        peak_percent: 92.5,
        peak_metric_label: 'D1 写入行数',
        fetched_at: '2026-12-22 13:45:00',
        latency_ms: 320,
        cached: false,
        stale: false,
        error: '',
        warning: '',
        has_d1_activity: true,
        has_kv_activity: true,
        has_do_activity: false,
        scripts: [{ script_name: '<img src=x onerror=alert(1)>', requests: 2000, subrequests: 100, errors: 0 }],
        highlights: [
          { key: 'd1_rows_written', label: 'D1 写入行数', short_label: 'D1写', used: 92500, limit: 100000, remaining: 7500, unit: '行', percent: 92.5, status: 'critical' },
          { key: 'd1_rows_read', label: 'D1 读取行数', short_label: 'D1读', used: 100000, limit: 5000000, remaining: 4900000, unit: '行', percent: 2.0, status: 'ok' },
          { key: 'workers_requests', label: 'Workers 请求数', short_label: 'Worker', used: 2000, limit: 100000, remaining: 98000, unit: '次', percent: 2.0, status: 'ok' },
          { key: 'kv_writes', label: 'KV 写入次数', short_label: 'KV写', used: 50, limit: 1000, remaining: 950, unit: '次', percent: 5.0, status: 'ok' },
        ],
        metrics: {
          d1_rows_written: { key: 'd1_rows_written', label: 'D1 写入行数', short_label: 'D1写', used: 92500, limit: 100000, remaining: 7500, unit: '行', percent: 92.5, status: 'critical' },
          d1_rows_read: { key: 'd1_rows_read', label: 'D1 读取行数', short_label: 'D1读', used: 100000, limit: 5000000, remaining: 4900000, unit: '行', percent: 2.0, status: 'ok' },
          d1_storage_bytes: { key: 'd1_storage_bytes', label: 'D1 存储空间', short_label: 'D1存储', used: 4250000000, limit: 5000000000, remaining: 750000000, unit: 'bytes', percent: 85.0, status: 'warn' },
          workers_requests: { key: 'workers_requests', label: 'Workers 请求数', short_label: 'Worker', used: 2000, limit: 100000, remaining: 98000, unit: '次', percent: 2.0, status: 'ok' },
          kv_reads: { key: 'kv_reads', label: 'KV 读取次数', short_label: 'KV读', used: 10, limit: 100000, remaining: 99990, unit: '次', percent: 0.0, status: 'ok' },
          kv_writes: { key: 'kv_writes', label: 'KV 写入次数', short_label: 'KV写', used: 50, limit: 1000, remaining: 950, unit: '次', percent: 5.0, status: 'ok' },
          kv_deletes: { key: 'kv_deletes', label: 'KV 删除次数', short_label: 'KV删', used: 0, limit: 1000, remaining: 1000, unit: '次', percent: 0.0, status: 'ok' },
          kv_lists: { key: 'kv_lists', label: 'KV 列表次数', short_label: 'KV列', used: 0, limit: 1000, remaining: 1000, unit: '次', percent: 0.0, status: 'ok' },
          do_requests: { key: 'do_requests', label: 'DO 请求数', short_label: 'DO请求', used: 0, limit: 100000, remaining: 100000, unit: '次', percent: 0.0, status: 'ok' },
          do_rows_read: { key: 'do_rows_read', label: 'DO 读取', short_label: 'DO读', used: 0, limit: 5000000, remaining: 5000000, unit: '行', percent: 0.0, status: 'ok' },
          do_rows_written: { key: 'do_rows_written', label: 'DO 写入', short_label: 'DO写', used: 0, limit: 100000, remaining: 100000, unit: '行', percent: 0.0, status: 'ok' },
          do_storage_bytes: { key: 'do_storage_bytes', label: 'DO 存储', short_label: 'DO存储', used: 0, limit: 5000000000, remaining: 5000000000, unit: 'bytes', percent: 0.0, status: 'ok' },
        },
      },
      otp_gateway: {
        slot: 'otp_gateway',
        label: 'OTP Gateway',
        configured: true,
        ok: false,
        account_id: 'fedcba9876543210fedcba9876543210',
        status: 'ok',
        status_label: '正常',
        peak_percent: 0.6,
        peak_metric_label: 'Workers 请求数',
        fetched_at: '2026-12-22 13:45:00',
        latency_ms: 280,
        cached: true,
        stale: true,
        error: 'Cloudflare Analytics 接口限流（HTTP 429）',
        warning: '',
        has_d1_activity: false,
        has_kv_activity: false,
        has_do_activity: false,
        scripts: [{ script_name: 'cloudmail-otp-gateway', requests: 610, subrequests: 145, errors: 0 }],
        highlights: [
          { key: 'workers_requests', label: 'Workers 请求数', short_label: 'Worker', used: 610, limit: 100000, remaining: 99390, unit: '次', percent: 0.6, status: 'ok' },
        ],
        metrics: {
          workers_requests: { key: 'workers_requests', label: 'Workers 请求数', short_label: 'Worker', used: 610, limit: 100000, remaining: 99390, unit: '次', percent: 0.6, status: 'ok' },
        },
      },
    },
  };

  w.renderSidebar(highUsageData);
  w.renderDialog(highUsageData);

  // 1) 侧边栏状态变为 critical，并动态追加了 >=80% 的 D1存储（以 GB 展示）以及 OTP Gateway 区块
  assert.equal(elements.get('cmUsageSidebarCard').dataset.status, 'critical');
  const sbHtml = elements.get('cmuSbBody').innerHTML;
  assert.match(sbHtml, /92\.5%/);
  assert.match(sbHtml, /D1存储/);
  assert.match(sbHtml, /4\.25 GB/);
  assert.match(sbHtml, /OTP Gateway/);

  // 2) 主区高危横幅应展示
  const banner = elements.get('cmUsageAlertBanner');
  assert.equal(banner.hidden, false);
  assert.match(elements.get('cmuTopBannerText').textContent, /92\.5%/);

  // 3) XSS 脚本名必须被转义
  const ovHtml = elements.get('cmuOverviewAccounts').innerHTML;
  assert.doesNotMatch(ovHtml, /<img src=x/);
  assert.match(ovHtml, /&lt;img src=x onerror=alert\(1\)&gt;/);

  // 4) 动态刷新周期提示同步为 2 分钟
  assert.match(elements.get('cmuDlgFootHint').textContent, /每 2 分钟/);

  // 5) stale 状态在侧边栏和弹窗标题均应展示异常缓存提示
  assert.match(sbHtml, /缓存\/异常/);
  assert.match(ovHtml, /缓存 · 刷新异常/);

  console.log('test_cloudmail_usage_ui.cjs passed');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
