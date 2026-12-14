const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('webui/templates/index.html', 'utf8');

// 1. 验证模板中包含顶部批量按钮、单行菜单操作及限额展示函数
assert.match(html, /id="btnCheckSelectedQuotasV2"[^>]*>查限额</);
assert.match(html, /_quotaAction\(r\)/);
assert.match(html, /_quotaCell\(r\)/);
assert.match(html, /bind\('btnCheckSelectedQuotasV2',\s*checkSelectedQuotas\)/);

// 2. 提取主脚本校验 JS 语法无误（避免模板编辑引入语法错误）
const smsCatalogJs = fs.readFileSync('webui/templates/sms_tiger_catalog.js', 'utf8');
const scriptMatches = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
assert.ok(scriptMatches.length >= 1, 'index.html should have inline script');
for (const m of scriptMatches) {
  const expanded = m[1].replace(/\{%\s*include\s*"sms_tiger_catalog\.js"\s*%\}/g, smsCatalogJs);
  new vm.Script(expanded, { filename: 'index.html' });
}

// 3. 单独提取 _quotaCell 与 _quotaAction 校验渲染逻辑（不重复展示 plan_type）
const mainScript = scriptMatches[0][1];
const quotaCellMatch = mainScript.match(/function _quotaCell\(r\)[\s\S]*?\n\}\nfunction _quotaAction\(r\)[\s\S]*?\n\}/);
assert.ok(quotaCellMatch, 'should find _quotaCell and _quotaAction');

const ctx = vm.createContext({
  esc(v) {
    return String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  },
});
vm.runInContext(quotaCellMatch[0], ctx);

// 未查询时不输出多余内容
assert.equal(ctx._quotaCell({ id: 1, current_plan_type: 'free' }), '');

// 三种限额类型展示，且不重复输出套餐名
const c5h = ctx._quotaCell({ id: 1, quota_check_status: 'success', quota_type: '5h_weekly', quota_type_label: '5小时+周限', quota_plan_type: 'plus' });
assert.match(c5h, /status-success/);
assert.match(c5h, /限额: 5小时\+周限/);

const cw = ctx._quotaCell({ id: 2, quota_check_status: 'success', quota_type: 'weekly', quota_type_label: '周限', quota_plan_type: 'plus' });
assert.match(cw, /status-running/);
assert.match(cw, /限额: 周限/);

const c5w = ctx._quotaCell({ id: 3, quota_check_status: 'success', quota_type: '5w', quota_type_label: '5周限', quota_plan_type: 'free' });
assert.match(c5w, /status-used/);
assert.match(c5w, /限额: 5周限/);

// 查询中/失败状态与单行按钮
const qRun = ctx._quotaAction({ id: 4, quota_check_status: 'running' });
assert.match(qRun, /disabled/);
assert.match(qRun, /查限额中…/);
assert.match(ctx._quotaCell({ quota_check_status: 'running', live_check_status: 'queued' }), /查活中…/);
assert.match(ctx._quotaCell({ quota_check_status: 'running', live_check_status: 'live' }), /查询中…/);

const qIdle = ctx._quotaAction({ id: 4, quota_check_status: 'success' });
assert.match(qIdle, /data-quota-check="4"/);
assert.doesNotMatch(qIdle, /disabled/);

console.log('test_quota_check_ui.cjs OK');
