const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const listDialogHtml = fs.readFileSync('webui/templates/wzyp_list_dialog.html', 'utf8');
const shopTabHtml = fs.readFileSync('webui/templates/wzyp_shop_tab.html', 'utf8');

// 1) index.html hooks for wzyp primary tab, auto-list, quick sync & sidebar badge
assert.match(indexHtml, /data-tab="wzyp"/);
assert.match(indexHtml, /id="wzypSidebarDiscBadge"/);
assert.match(indexHtml, /id="btnWzypAutoListV2"[^>]*disabled/);
assert.match(indexHtml, /id="btnWzypQuickSyncV2"/);
assert.match(indexHtml, /id="btnWzypOpenTabV2"/);
assert.match(indexHtml, /\{% include 'wzyp_shop_tab\.html' %\}/);
assert.match(indexHtml, /\{% include 'wzyp_list_dialog\.html' %\}/);
assert.match(indexHtml, /if \(tab === 'wzyp' && typeof loadWzypShopTab === 'function'\) loadWzypShopTab\(\);/);

// 2) Auto-list dialog markup checks
assert.match(listDialogHtml, /<dialog id="wzypAutoListDialog"/);
assert.match(listDialogHtml, /id="wzListGoodsSelect"/);
assert.match(listDialogHtml, /id="wzListUnitCost"/);
assert.match(listDialogHtml, /id="wzListAutoGenOtp"[^>]*checked/);
assert.match(listDialogHtml, /id="wzListGoConfigBtn"/);
assert.match(listDialogHtml, /id="wzListOpenShopTabBtn"/);
assert.match(listDialogHtml, /邮箱---密码---2FA---取码链接/);
assert.match(listDialogHtml, /强制跳过/);

// 3) Embedded main-page tab markup & scoping checks
assert.match(shopTabHtml, /<div id="tab-wzyp" class="hidden">/);
assert.match(shopTabHtml, /id="wzypPanelStats"/);
assert.match(shopTabHtml, /id="wzypPanelBans"/);
assert.match(shopTabHtml, /id="wzypPanelSync"/);
assert.match(shopTabHtml, /id="wzypPanelGoods"/);
assert.match(shopTabHtml, /id="wzypPanelConfig"/);
assert.match(shopTabHtml, /id="wzypKpiBanCard"/);
assert.match(shopTabHtml, /id="wzypKpiReissueCard"/);
assert.match(shopTabHtml, /<dialog id="wzypReissueDialog"/);
assert.match(shopTabHtml, /id="wzypBanRateDailyBody"/);
assert.match(shopTabHtml, /id="wzypStripRate1d"/);
assert.match(shopTabHtml, /id="wzypStripRate2d"/);
assert.match(shopTabHtml, /id="wzypStripRate3d"/);
assert.match(shopTabHtml, /id="wzypStripRate4d"/);
assert.match(shopTabHtml, /id="wzypStripRate4dPlus"/);
assert.match(shopTabHtml, /id="wzypRate1dVal"/);
assert.match(shopTabHtml, /id="wzypRate2dVal"/);
assert.match(shopTabHtml, /id="wzypRate3dVal"/);
assert.match(shopTabHtml, /id="wzypRate4dVal"/);
assert.match(shopTabHtml, /id="wzypRate4dPlusVal"/);
assert.match(shopTabHtml, /id="wzypBtnTopBanSync"/);
assert.match(shopTabHtml, /id="wzypDailyChartBars"/);
assert.match(shopTabHtml, /id="wzypDiscBody"/);
assert.match(shopTabHtml, /id="wzypBtnTopBackfill10d"/);
assert.match(shopTabHtml, /data-wzyp-days="10"/);
assert.match(shopTabHtml, /data-wzyp-preset="10d"/);
assert.match(shopTabHtml, /id="wzypBackfillSyncStock"[^>]*checked/);
assert.match(shopTabHtml, /id="wzypCfgToken"[^>]*type="password"|type="password"[^>]*id="wzypCfgToken"/);

// Verify wzyp_shop_tab.html JS parses & exposes loadWzypShopTab / openWzypShopTab cleanly
const tabScriptMatch = shopTabHtml.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(tabScriptMatch, 'wzyp_shop_tab.html should contain script block');
const tabActivated = [];
const tabCtx = {
  window: {},
  document: {
    getElementById: () => null,
    querySelectorAll: () => [],
  },
  activateTab: t => tabActivated.push(t),
  showToast: () => {},
  api: async url => {
    if (url === '/api/wzyp/status') return { ok: true, configured: true, pending_discrepancies: 0 };
    if (url.startsWith('/api/wzyp/goods')) return { ok: true, goods: [] };
    if (url.startsWith('/api/wzyp/stats')) return { ok: true, kpi: {}, inventory: {}, daily: [], by_goods: [], orders: [] };
    return { ok: true };
  },
};
tabCtx.window = tabCtx;
vm.runInNewContext(tabScriptMatch[1], tabCtx);
assert.equal(typeof tabCtx.loadWzypShopTab, 'function');
assert.equal(typeof tabCtx.openWzypShopTab, 'function');
assert.equal(typeof tabCtx.openWzypReissueDialog, 'function');
tabCtx.openWzypShopTab('config');
assert.deepEqual(tabActivated, ['wzyp']);

// 4) Evaluate wzyp_list_dialog.html script inside VM sandbox
const scriptMatch = listDialogHtml.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(scriptMatch, 'wzyp_list_dialog.html should contain script block');

const elements = new Map();
const apiCalls = [];
const toasts = [];
let reloadCount = 0;

function makeClassList(initial = '') {
  const set = new Set(initial.split(/\s+/).filter(Boolean));
  return {
    add: (...cs) => cs.forEach(c => set.add(c)),
    remove: (...cs) => cs.forEach(c => set.delete(c)),
    toggle: (c, force) => {
      if (force === undefined) { if (set.has(c)) set.delete(c); else set.add(c); }
      else if (force) set.add(c); else set.delete(c);
    },
    contains: c => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  const listeners = {};
  const el = {
    id,
    value: '',
    checked: false,
    disabled: false,
    hidden: false,
    open: false,
    textContent: '',
    innerHTML: '',
    dataset: {},
    classList: makeClassList(),
    addEventListener: (ev, fn) => { (listeners[ev] ||= []).push(fn); },
    dispatch: (ev, evt = {}) => { (listeners[ev] || []).forEach(fn => fn({ target: el, ...evt })); },
    showModal: () => { el.open = true; },
    close: () => { el.open = false; },
    ...extra,
  };
  elements.set(id, el);
  return el;
}

makeEl('wzypAutoListDialog');
makeEl('wzListConfigNotice', { hidden: true });
makeEl('wzListGoodsSelect');
makeEl('wzListRefreshGoodsBtn');
makeEl('wzListUnitCost');
makeEl('wzListAutoGenOtp', { checked: true });
makeEl('wzListSaveDefaultCost', { checked: false });
makeEl('wzListRemoveRepeat', { checked: true });
makeEl('wzListPriorityFirst', { checked: false });
makeEl('wzListBanner', { hidden: true });
makeEl('wzKpiTotal');
makeEl('wzKpiReady');
makeEl('wzKpiNeedOtp');
makeEl('wzKpiSkipped');
makeEl('wzTabReady', { dataset: { wzTab: 'ready' } });
makeEl('wzTabNeedOtp', { dataset: { wzTab: 'need_otp' } });
makeEl('wzTabSkipped', { dataset: { wzTab: 'skipped' } });
makeEl('wzListDetail');
makeEl('wzListFooterHint');
makeEl('wzListCloseBtn');
makeEl('wzListCancelBtn');
makeEl('wzListSubmitBtn', { disabled: true });

const tabButtons = [elements.get('wzTabReady'), elements.get('wzTabNeedOtp'), elements.get('wzTabSkipped')];
const selected = new Set([10, 11]);

const ctx = {
  window: {},
  document: {
    getElementById: id => elements.get(id) || null,
    querySelectorAll: sel => (sel === '#wzListTabs .ss-tab' ? tabButtons : []),
  },
  ACCOUNT_SELECTED: selected,
  showToast: m => toasts.push(m),
  loadAccounts: async () => { reloadCount += 1; },
  api: async (url, opts) => {
    apiCalls.push({ url, body: opts?.body ? JSON.parse(opts.body) : null });
    if (url === '/api/wzyp/status') return { ok: true, configured: true };
    if (url.startsWith('/api/wzyp/goods')) {
      return {
        ok: true,
        goods: [{ goods_id: 1054497, name: 'TEST', price: 10, stock_count: 6, remote_status: 1, default_cost: 2.5 }],
      };
    }
    if (url === '/api/wzyp/auto-list/preview') {
      return {
        ok: true,
        otp_gateway_ready: true,
        ready_count: 1,
        need_otp_count: 1,
        need_otp_generatable_count: 1,
        need_otp_blocked_count: 0,
        skipped_count: 0,
        will_list_count: 2,
        ready_sample: [{ id: 10, email: 'a@example.com' }],
        need_otp_sample: [{ id: 11, email: 'b@example.com', can_auto_generate_otp: true, reason: '未生成取码链接' }],
        skipped_sample: [],
      };
    }
    if (url === '/api/wzyp/auto-list/execute') {
      return {
        ok: true,
        goods_id: 1054497,
        goods_name: 'TEST',
        listed_count: 2,
        listed_ids: [10, 11],
        otp_generated_count: 1,
        skipped_count: 0,
        remote_msg: '共 2 张卡密，去除重复 0 张，成功添加 2 张卡密！',
      };
    }
    return { ok: true };
  },
};
ctx.window = ctx;

vm.runInNewContext(scriptMatch[1], ctx);

(async () => {
  await ctx.openWzypAutoListDialog();
  assert.equal(elements.get('wzypAutoListDialog').open, true);
  // Single product auto-selected & default cost auto-filled
  elements.get('wzListGoodsSelect').value = '1054497';
  elements.get('wzListGoodsSelect').dispatch('change');
  assert.equal(elements.get('wzListUnitCost').value, '2.5');
  assert.equal(elements.get('wzKpiTotal').textContent, '2');
  assert.equal(elements.get('wzListSubmitBtn').disabled, false);

  // Unchecking auto-gen OTP drops count from 2 -> 1
  elements.get('wzListAutoGenOtp').checked = false;
  elements.get('wzListAutoGenOtp').dispatch('change');
  assert.equal(elements.get('wzKpiTotal').textContent, '1');

  // Re-check and submit
  elements.get('wzListAutoGenOtp').checked = true;
  elements.get('wzListAutoGenOtp').dispatch('change');
  elements.get('wzListSubmitBtn').dispatch('click');
  await new Promise(r => setTimeout(r, 20));

  const execCall = apiCalls.find(c => c.url === '/api/wzyp/auto-list/execute');
  assert.ok(execCall, 'should invoke /api/wzyp/auto-list/execute');
  assert.equal(execCall.body.goods_id, 1054497);
  assert.equal(execCall.body.unit_cost, 2.5);
  assert.equal(execCall.body.auto_generate_otp, true);
  assert.equal(selected.size, 0, 'listed accounts removed from selection');
  assert.equal(reloadCount, 1);
  assert.match(elements.get('wzListBanner').textContent, /上架完成/);
  console.log('test_wzyp_shop_ui.cjs: ALL PASSED');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
