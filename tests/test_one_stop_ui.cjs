const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const indexHtml = fs.readFileSync('webui/templates/index.html', 'utf8');
const legacyHtml = fs.readFileSync('webui/templates/index_legacy.html', 'utf8');
const tabsJs = fs.readFileSync('webui/templates/one_stop_provider_tabs.js', 'utf8');
const dialogHtml = fs.readFileSync('webui/templates/one_stop_dialog.html', 'utf8');

// 1) Template hooks exist in both modern & legacy UI
assert.match(indexHtml, /id="btnOneStop"/);
assert.match(indexHtml, /\{% include "one_stop_provider_tabs\.js" %\}/);
assert.match(indexHtml, /\{% include 'one_stop_dialog\.html' %\}/);
assert.match(indexHtml, /name === '一条龙' \? renderOneStopConfigFields/);

assert.match(legacyHtml, /id="btnOneStop"/);
assert.match(legacyHtml, /\{% include "one_stop_provider_tabs\.js" %\}/);
assert.match(legacyHtml, /\{% include 'one_stop_dialog\.html' %\}/);
assert.match(legacyHtml, /CONFIG_ACTIVE_GROUP === '一条龙'.*renderOneStopConfigFields/);

// 2) Verify dialog script compiles cleanly (no syntax errors) and includes review hardening hooks
const dialogScript = dialogHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(dialogScript, { filename: 'one_stop_dialog.html' });
assert.match(dialogHtml, /execCommand\('copy'\)/);
assert.match(dialogHtml, /addEventListener\('close'/);
assert.match(dialogHtml, /id="osPagerSucceeded"/);
assert.match(dialogHtml, /id="osPagerFailed"/);
assert.match(dialogHtml, /id="osPagerOther"/);
assert.match(dialogHtml, /id="osPagerHistory"/);
assert.match(dialogHtml, /changeOneStopDetailPage/);
assert.match(dialogHtml, /重试跳过 \/ 取消项/);
assert.match(dialogHtml, /Number\(run\.skipped_count \|\| 0\) \+ Number\(run\.canceled_count \|\| 0\)/);
assert.match(dialogHtml, /'Content-Type': 'application\/json'/);
// Ensure no POST with body bypasses _postJson / Content-Type header
assert.doesNotMatch(dialogScript, /api\([^)]*method:\s*'POST'[^}]*body:/);
assert.match(dialogScript, /_postJson\('\/api\/one-stop\/preview'/);
assert.match(dialogScript, /_postJson\('\/api\/one-stop\/runs'/);
assert.match(dialogScript, /_postJson\('\/api\/accounts\/check-plan'/);
assert.match(dialogScript, /_postJson\('\/api\/accounts\/check-quota'/);
assert.match(dialogScript, /_postJson\('\/api\/accounts\/check-live-bulk'/);
assert.match(dialogHtml, /id="osBtnInspectLive"/);
assert.match(dialogHtml, /id="osBtnPlanCheck"/);
assert.match(dialogHtml, /id="osBtnQuotaCheck"/);
assert.match(dialogHtml, /startOneStopInspection\('live'\)/);
assert.match(dialogHtml, /startOneStopInspection\('plan'\)/);
assert.match(dialogHtml, /startOneStopInspection\('quota'\)/);
assert.doesNotMatch(dialogHtml, /id="oneStopPlanCheckDialog"/);
assert.match(dialogHtml, /oneStopCheckSingleQuota/);
assert.match(dialogHtml, /oneStopCheckSingleLive/);
assert.match(dialogHtml, /<th>限额<\/th>/);
assert.match(dialogScript, /_hasActiveSucceededChecks/);
assert.match(dialogHtml, /id="osRemoteProgressWrap"/);
assert.match(dialogHtml, /id="osRemoteProgressFill"/);
assert.match(dialogHtml, /id="osBtnResumeRun"/);
assert.match(dialogHtml, /id="osBtnUnlockUnknown"/);
assert.match(dialogScript, /resumeCurrentOneStopRun/);
assert.match(dialogScript, /unlockCurrentOneStopUnknown/);
assert.match(dialogScript, /run\.baseline_counts/);
assert.match(dialogScript, /已放弃解锁/);
assert.match(dialogScript, /resume_count/);
// Seashore provider switch, submit modes, chain rates & remote actions
assert.match(dialogHtml, /id="osProviderSelect"/);
assert.match(dialogHtml, /id="osSeashoreOptionsBox"/);
assert.match(dialogHtml, /name="osSeashoreMode"/);
assert.match(dialogHtml, /id="osSeashoreClearPool"/);
assert.match(dialogHtml, /id="osRemoteChainRates"/);
assert.match(dialogHtml, /id="osBtnRemotePause"/);
assert.match(dialogHtml, /id="osBtnRemoteEnd"/);
assert.match(dialogHtml, /id="osBtnRemoteCancelWaiting"/);
assert.match(dialogScript, /triggerOneStopRemoteAction/);
assert.match(dialogScript, /runOneStopProviderAction/);
assert.match(dialogScript, /_postJson\('\/api\/one-stop\/provider-action'/);
assert.match(dialogScript, /\/remote-action/);
assert.match(tabsJs, /stage_items/);
assert.match(tabsJs, /chain_rates/);

// Verify account_inspections.html script compiles cleanly and includes quota mode + preset scope
const inspHtml = fs.readFileSync('webui/templates/account_inspections.html', 'utf8');
const inspScript = inspHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(inspScript, { filename: 'account_inspections.html' });
assert.match(inspScript, /quota:\s*\{name:'查限额'/);
assert.match(inspScript, /inspectionPresetLabel/);

// 3) Verify _planCell displays one_stop actual arrival time on plus, free, and plan_check_status=failed accounts
const planHelpersSource = indexHtml.match(/function _fmtPlanTime\([\s\S]*?\nfunction _planAction\(/)[0]
  .replace(/\nfunction _planAction\($/, '');
const planCtx = vm.createContext({
  esc: v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
});
vm.runInContext(planHelpersSource, planCtx);

const oneStopPlusHtml = planCtx._planCell({
  current_plan_type: 'plus',
  billing_period: 'monthly',
  plan_renews_at: '2027-01-19T14:00:00+00:00',
  plan_paid_at: '2026-12-18T14:30:00',
  plan_paid_at_source: 'one_stop',
});
assert.match(oneStopPlusHtml, /到账 2026-12-18 14:30/);
assert.match(oneStopPlusHtml, /实际到账: 2026-12-18 14:30（一条龙到账）/);

const oneStopFreeHtml = planCtx._planCell({
  current_plan_type: 'free',
  plan_check_status: 'success',
  plan_check_ok: true,
  plan_paid_at: '2026-12-18T14:35:00',
  plan_paid_at_source: 'one_stop',
});
assert.match(oneStopFreeHtml, />free</);
assert.match(oneStopFreeHtml, /到账 2026-12-18 14:35/);
assert.match(oneStopFreeHtml, /一条龙到账，请手动查套餐核验/);

const oneStopPlanCheckFailedHtml = planCtx._planCell({
  current_plan_type: 'free',
  plan_check_status: 'failed',
  plan_check_error: 'network timeout',
  plan_paid_at: '2026-12-18T14:40:00',
  plan_paid_at_source: 'one_stop',
});
assert.match(oneStopPlanCheckFailedHtml, /查询失败/);
assert.match(oneStopPlanCheckFailedHtml, /到账 2026-12-18 14:40/);

// 4) Verify renderOneStopConfigFields groups fields by provider prefix cleanly
const tabCtx = vm.createContext({
  window: {},
  document: { getElementById: () => null },
  CONFIG_PENDING_UPDATES: {},
  esc: v => String(v ?? ''),
  attrEsc: v => String(v ?? ''),
});
vm.runInContext(tabsJs + '\nthis.__render = renderOneStopConfigFields;', tabCtx);
const htmlOut = tabCtx.__render(
  [
    {
      key: 'ONE_STOP_PROVIDER',
      value: 'sboai_upi',
      choices: [
        { value: 'sboai_upi', label: 'Rolls-bao UPI' },
        { value: 'future_pix', label: 'Future PIX' },
      ],
    },
    { key: 'ONE_STOP_SBOAI_UPI_CDK', value: '' },
    { key: 'ONE_STOP_FUTURE_PIX_CDK', value: '' },
  ],
  f => `<field key="${f.key}"/>`,
  true,
);
assert.match(htmlOut, /data-onestop-tab="sboai_upi"/);
assert.match(htmlOut, /data-onestop-tab="future_pix"/);
assert.match(htmlOut, /<field key="ONE_STOP_SBOAI_UPI_CDK"\/>/);
assert.doesNotMatch(htmlOut, /<field key="ONE_STOP_FUTURE_PIX_CDK"\/>/);

console.log('一条龙 UI 测试全部通过：模板接入、语法校验、到账时间展示及可扩展子标签分组。');
