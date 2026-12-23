# -*- coding: utf-8 -*-
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from config import link_providers as cfg
from core import batch_extract_link_service as svc, db, lumen_flow_client as lf
from webui.app import create_app


class BatchExtractLinkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        accounts = [
            {"id": 1, "email": "plus1@example.test", "access_token": "tok-1", "registration_password": "pwd-1", "totp_secret": "TOTP1", "current_plan_type": "free", "plus_trial_eligible": True},
            {"id": 2, "email": "plus2@example.test", "access_token": "tok-2", "current_plan_type": "free", "plus_trial_eligible": True, "extract_link_status": "success", "extract_link_long_url": "https://old/link"},
            {"id": 3, "email": "regular@example.test", "access_token": "tok-3", "current_plan_type": "free", "plus_trial_eligible": False},
            {"id": 4, "email": "notoken@example.test", "access_token": ""},
            {"id": 5, "email": "dead@example.test", "access_token": "tok-5", "live_check_status": "deactivated"},
            {"id": 6, "email": "archived@example.test", "access_token": "tok-6", "archived": True, "current_plan_type": "free", "plus_trial_eligible": True},
        ]
        (root / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
        paths = {
            name: root / (name + ".missing")
            for name in (
                "_OUTLOOK_JSON", "_GENERIC_API_EMAIL_JSON", "_DOMAIN_EMAIL_JSON", "_JOBS_JSON",
                "_LEGACY_ACCOUNTS_JSON", "_LEGACY_OUTLOOK_JSON", "_LEGACY_JOBS_JSON",
                "_LEGACY_SQLITE", "_LEGACY_CODEX_EXPORT_STATE", "_CODEX_DIR", "_CODEX_AGENT_DIR",
                "_TOKENS_TXT", "_ACCOUNTS_TXT",
            )
        }
        paths.update(_ACCOUNTS_JSON=root / "accounts.json", _SQLITE_READY=False, _SQLITE_READY_PATH=None)
        self.db_patch = patch.multiple(db, **paths)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        svc._reset_schema_cache()
        self.addCleanup(svc._reset_schema_cache)

        self.cfg_patch = patch.multiple(
            cfg,
            LINK_PROVIDER="lumen_flow",
            LUMEN_FLOW_API_BASE="https://api.int31.space",
            LUMEN_FLOW_CDK="CDK-BATCH-OK",
            LUMEN_FLOW_PAYMENT_METHOD="IDEAL",
            LUMEN_FLOW_PLAN_NAME="chatgptplusplan",
            LUMEN_FLOW_PROCESSING_MODE="auto",
            LUMEN_FLOW_CHECKOUT_COUNTRY="",
            LUMEN_FLOW_APPLY_PROMOTION="auto",
            LUMEN_FLOW_PROMOTION_CAMPAIGN_ID="",
            LUMEN_FLOW_PROMO_CODE="",
            LUMEN_FLOW_MAX_AMOUNT_CENTS=0,
            LUMEN_FLOW_PROXY_POOL=[],
            LUMEN_FLOW_MAX_CONCURRENT=0,
            LUMEN_FLOW_POLL_INTERVAL=2,
            LUMEN_FLOW_TIMEOUT=60,
        )
        self.cfg_patch.start()
        self.addCleanup(self.cfg_patch.stop)

    def _wait_finished(self, run_id: int, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            detail = svc.get_run_detail(run_id)
            if detail and detail["run"]["status"] not in ("queued", "running"):
                return detail
            time.sleep(0.05)
        raise AssertionError(f"run #{run_id} did not finish within {timeout}s")

    def test_preview_all_vs_plus_trial_and_skip_succeeded(self):
        # all + skip_succeeded=True -> accounts 1, 3 (skips 2 already succeeded, 4 no token, 5 deactivated, 6 archived)
        p_all = svc.preview_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True)
        self.assertEqual(p_all["total_count"], 2)
        self.assertEqual(p_all["skipped_succeeded_count"], 1)

        # all + skip_succeeded=False -> accounts 1, 2, 3
        p_all_no_skip = svc.preview_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=False)
        self.assertEqual(p_all_no_skip["total_count"], 3)
        self.assertEqual(p_all_no_skip["skipped_succeeded_count"], 0)

        # plus_trial + skip_succeeded=True -> account 1 only
        p_trial = svc.preview_batch_extract(archived="0", eligibility="plus_trial", scope="all", skip_succeeded=True)
        self.assertEqual(p_trial["total_count"], 1)
        self.assertEqual(p_trial["skipped_succeeded_count"], 1)

        # archived=only -> account 6
        p_arch = svc.preview_batch_extract(archived="only", eligibility="plus_trial", scope="all", skip_succeeded=True)
        self.assertEqual(p_arch["total_count"], 1)

    def test_skips_subscribed_accounts_in_preview_start_and_runtime_claim(self):
        # 往测试库补充多种“已开通套餐”与“未开通/已过期恢复为 free”的账号
        extra_accounts = [
            # 101: 真实场景 — 已开通 Plus 且之前提链成功（不得混入 skipped_succeeded，也不得在 skip_succeeded=False 时被选中）
            {
                "id": 101, "email": "paid-plus@example.test", "access_token": "tok-101",
                "current_plan_type": "plus", "plan_type": "plus",
                "subscription_plan": "chatgptplusplan", "has_active_subscription": True,
                "extract_link_status": "success", "extract_link_long_url": "https://old/plus",
            },
            # 102: 已开通 Go（未提过链）
            {"id": 102, "email": "paid-go@example.test", "access_token": "tok-102", "current_plan_type": "go"},
            # 103: 仅 plan_type=pro（未做过 plan_check）
            {"id": 103, "email": "paid-pro@example.test", "access_token": "tok-103", "plan_type": "pro"},
            # 104: has_active_subscription=True 兜底
            {"id": 104, "email": "paid-flag@example.test", "access_token": "tok-104", "current_plan_type": "free", "has_active_subscription": True},
            # 105: subscription_plan 为付费套餐兜底
            {"id": 105, "email": "paid-sub@example.test", "access_token": "tok-105", "current_plan_type": "free", "subscription_plan": "chatgptprolite"},
            # 106: 之前查套餐为 free(可试用)，付款后仅做了查限额得到 quota_plan_type=plus
            {
                "id": 106, "email": "paid-quota@example.test", "access_token": "tok-106",
                "current_plan_type": "free", "plan_type": "free", "plus_trial_eligible": True,
                "plan_last_success_at": "2026-12-10T10:00:00",
                "quota_plan_type": "plus", "quota_last_success_at": "2026-12-10T10:30:00",
            },
            # 107: 旧查限额记录为 plus，但之后套餐过期并重新查套餐确认为 free -> 应允许提链
            {
                "id": 107, "email": "expired-back-free@example.test", "access_token": "tok-107",
                "current_plan_type": "free", "plan_type": "free",
                "subscription_plan": "chatgptfreeplan", "has_active_subscription": False,
                "plan_last_success_at": "2027-01-15T10:00:00",
                "quota_plan_type": "plus", "quota_last_success_at": "2026-12-10T10:30:00",
            },
            # 108: 未查套餐（空套餐字段）-> 应允许提链
            {"id": 108, "email": "unchecked@example.test", "access_token": "tok-108"},
            # 109: 含换行/制表符与非标准 free 变体/布尔 false -> 不得被误判为已开通套餐
            {"id": 109, "email": "ws-free@example.test", "access_token": "tok-109", "current_plan_type": "\tfree\n", "plan_type": "chatgpt_free_plan", "subscription_plan": False},
            # 110: 旧行无 plan_last_success_at，但 plan_check_status=success 且时间更新于旧查限额 plus -> 应允许提链
            {
                "id": 110, "email": "legacy-plan-ok@example.test", "access_token": "tok-110",
                "current_plan_type": "free", "plan_check_status": "success", "plan_checked_at": "2027-01-15T10:00:00",
                "quota_plan_type": "plus", "quota_last_success_at": "2026-12-10T10:30:00",
            },
            # 111: plan_check 失败时的 plan_checked_at 不得覆盖之前成功的查限额 plus -> 必须跳过
            {
                "id": 111, "email": "failed-plan-after-quota@example.test", "access_token": "tok-111",
                "current_plan_type": "free", "plan_check_status": "failed", "plan_check_ok": False, "plan_checked_at": "2027-01-15T10:00:00",
                "quota_plan_type": "plus", "quota_last_success_at": "2026-12-10T10:30:00",
            },
        ]
        with svc.closing(svc._conn()) as conn, conn:
            for acc in extra_accounts:
                conn.execute(
                    """INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                       VALUES (?, ?, 'ok', 0, '2026-12-10T10:00:00', '2026-12-10T10:00:00', ?)""",
                    (acc["id"], acc["email"], json.dumps(acc, ensure_ascii=False)),
                )

        # 1) eligibility=all, skip_succeeded=True:
        #    选中 1, 3, 107, 108, 109, 110（6个）；跳过已开通套餐 101..106, 111（7个）；跳过已成功仅 2（1个，不重复计 101）
        p_all = svc.preview_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True)
        self.assertEqual(p_all["total_count"], 6)
        self.assertEqual(p_all["skipped_subscribed_count"], 7)
        self.assertEqual(p_all["skipped_succeeded_count"], 1)

        # 2) eligibility=all, skip_succeeded=False:
        #    即便取消“跳过已提链成功”，仍必须跳过全部 7 个已开通套餐账号（仅多选出未开通套餐的账号 2）
        p_no_skip = svc.preview_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=False)
        self.assertEqual(p_no_skip["total_count"], 7)
        self.assertEqual(p_no_skip["skipped_subscribed_count"], 7)
        self.assertEqual(p_no_skip["skipped_succeeded_count"], 0)

        # 3) eligibility=plus_trial: 106 虽有旧 plus_trial_eligible=True，但较新查限额已为 plus -> 应被跳过
        p_trial = svc.preview_batch_extract(archived="0", eligibility="plus_trial", scope="all", skip_succeeded=True)
        self.assertEqual(p_trial["total_count"], 1)  # 仅账号 1
        self.assertEqual(p_trial["skipped_subscribed_count"], 1)  # 账号 106
        self.assertEqual(p_trial["skipped_succeeded_count"], 1)  # 账号 2

        # 4) 仅勾选已开通套餐账号启动时应直接拒绝并提示原因
        with self.assertRaisesRegex(ValueError, "已开通套餐"):
            svc.start_batch_extract(archived="0", eligibility="all", scope="selected", account_ids=[101, 102], skip_succeeded=False)

        # 5) 严格校验 SQL _subscribed_sql() 与 Python _subscribed_plan_label() 在库内每一行上完全一致
        expected_subscribed = {101, 102, 103, 104, 105, 106, 111}
        with svc.closing(svc._conn()) as conn:
            sql_rows = conn.execute(f"SELECT id, ({svc._subscribed_sql()}) AS is_sub FROM accounts").fetchall()
        for r in sql_rows:
            acc_id = int(r["id"])
            py_label = svc._subscribed_plan_label(db.get_account(acc_id))
            self.assertEqual(bool(r["is_sub"]), py_label is not None, f"SQL/Python mismatch for account {acc_id}")
            self.assertEqual(bool(r["is_sub"]), acc_id in expected_subscribed, f"Unexpected subscribed state for {acc_id}")

        # 5b) has_active_subscription=True 且无具体付费套餐名 -> 跳过文案不含占位符
        st_104, _, reason_104 = svc._claim_account_for_batch(104, link_type="ideal", skip_succeeded=True)
        self.assertEqual(st_104, "skipped")
        self.assertEqual(reason_104, "账号已开通套餐，自动跳过")

        # 6) 排队等待期间某账号被查出已开通套餐 -> 轮到领取时原子跳过，不提交到远端
        submitted_tokens = []
        def fake_submit_mid_upgrade(items, max_concurrent=None, base_url=None):
            submitted_tokens.append(items[0]["accessToken"])
            # ORDER BY id DESC 先提交账号 3；提交期间模拟账号 1 开通了 Plus 并完成查套餐
            db.update_account_plan_check(
                1,
                result={
                    "ok": True,
                    "current_plan_type": "plus",
                    "subscription_plan": "chatgptplusplan",
                    "has_active_subscription": True,
                },
            )
            return {
                "results": [{
                    "index": 0, "outcome": "ACCEPTED", "status": 202,
                    "task": {
                        "taskId": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                        "status": "SUCCEEDED", "paymentMethodType": "IDEAL",
                        "result": {"paymentArtifact": {"url": "https://pay.test/only-3"}},
                    },
                }],
            }

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 1, "maxActiveTasks": 1}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_submit_mid_upgrade), \
                patch.object(svc, "_wait_interruptible", return_value=False):
            run, created = svc.start_batch_extract(
                archived="0", eligibility="all", scope="selected", account_ids=[1, 3, 101], skip_succeeded=True
            )
            self.assertTrue(created)
            self.assertEqual(run["total_count"], 2)  # 启动前已排除 101
            self.assertEqual(run["skipped_subscribed_excluded_count"], 1)
            final = self._wait_finished(run["id"])
        self.assertEqual(submitted_tokens, ["tok-3"])
        self.assertEqual(final["run"]["succeeded_count"], 1)
        self.assertEqual(final["run"]["skipped_count"], 1)
        self.assertEqual(final["failed"], [])
        self.assertEqual(final["failed_total"], 0)
        self.assertEqual(final["skipped_canceled_total"], 1)
        self.assertEqual(final["skipped_canceled"][0]["status"], "skipped")
        self.assertIn("已开通套餐", final["skipped_canceled"][0]["message"])

        # 7) 通用服务商（非 Lumen Flow）在排队期间账号升级为已开通套餐时同样跳过，不调用远端
        called_generic = []
        def fake_generic_run(account_id, access_token):
            called_generic.append(account_id)
            if account_id == 108:
                db.update_account_plan_check(107, result={"ok": True, "current_plan_type": "go", "has_active_subscription": True})
            return {"ok": True, "status": "success", "link_type": "upi", "job_id": f"g_{account_id}", "result": {"long_url": f"https://upi.test/{account_id}"}}

        with patch.object(cfg, "LINK_PROVIDER", "nerver_upi"), \
                patch.object(
                    svc.link_providers,
                    "active",
                    return_value=svc.link_providers.LinkProvider("nerver_upi", "upi", fake_generic_run),
                ):
            run_g, created_g = svc.start_batch_extract(
                archived="0", eligibility="all", scope="selected", account_ids=[107, 108, 102], skip_succeeded=True, workers=1
            )
            self.assertTrue(created_g)
            self.assertEqual(run_g["skipped_subscribed_excluded_count"], 1)
            final_g = self._wait_finished(run_g["id"])
        self.assertEqual(called_generic, [108])
        self.assertEqual(final_g["run"]["succeeded_count"], 1)
        self.assertEqual(final_g["run"]["skipped_count"], 1)
        self.assertEqual(final_g["failed"], [])
        self.assertIn("已开通套餐（go）", final_g["skipped_canceled"][0]["message"])

    def test_subscribed_sql_and_python_parity_across_all_json_types(self):
        cases = [
            # 非字符串 JSON 类型（true/false/int/float/dict/list/null）出现在套餐或时间戳字段时，SQL 与 Python 必须完全一致且不误判为付费
            ({"current_plan_type": True}, False),
            ({"current_plan_type": False}, False),
            ({"plan_type": 1}, False),
            ({"plan_type": 0}, False),
            ({"plan_type": 1.5}, False),
            ({"subscription_plan": {}}, False),
            ({"subscription_plan": []}, False),
            ({"quota_plan_type": True}, False),
            ({"quota_plan_type": {}}, False),
            # 各类 free / 空 / 空白变体
            ({"current_plan_type": ""}, False),
            ({"current_plan_type": "   \t\r\n  "}, False),
            ({"current_plan_type": "\tFree\r\n"}, False),
            ({"current_plan_type": "chatgpt-free-plan"}, False),
            ({"plan_type": "free_tier"}, False),
            ({"plan_type": "free(可Plus试用)"}, False),
            ({"plan_type": "free（待查资格）"}, False),
            # 各类付费套餐字符串
            ({"current_plan_type": "plus"}, True),
            ({"current_plan_type": "  ChatGPT Plus \n"}, True),
            ({"plan_type": "go"}, True),
            ({"plan_type": "pro_lite"}, True),
            ({"subscription_plan": "chatgptteamplan"}, True),
            # has_active_subscription 跨 JSON 类型矩阵
            ({"has_active_subscription": True}, True),
            ({"has_active_subscription": False}, False),
            ({"has_active_subscription": 1}, True),
            ({"has_active_subscription": 0}, False),
            ({"has_active_subscription": 2}, False),
            ({"has_active_subscription": "true"}, True),
            ({"has_active_subscription": " ON\n"}, True),
            ({"has_active_subscription": "false"}, False),
            ({"has_active_subscription": {}}, False),
            # 非字符串时间戳不会破坏 quota_ts vs plan_ts 比较
            ({"current_plan_type": "free", "plan_last_success_at": False, "quota_plan_type": "plus", "quota_last_success_at": "2026-12-10T10:00:00"}, True),
            ({"current_plan_type": "free", "plan_last_success_at": "2027-01-01T00:00:00", "quota_plan_type": "plus", "quota_last_success_at": 12345}, True),
            ({"current_plan_type": "free", "plan_check_ok": True, "plan_checked_at": "2027-01-02T00:00:00", "quota_plan_type": "plus", "quota_check_ok": True, "quota_checked_at": "2026-12-10T10:00:00"}, False),
            ({"current_plan_type": "free", "plan_check_ok": True, "plan_checked_at": "2026-12-01T00:00:00", "quota_plan_type": "plus", "quota_check_ok": True, "quota_checked_at": "2026-12-10T10:00:00"}, True),
        ]
        with svc.closing(svc._conn()) as conn, conn:
            for idx, (payload, _) in enumerate(cases, start=500):
                acc = {"id": idx, "email": f"m{idx}@example.test", "access_token": f"tok-{idx}", **payload}
                conn.execute(
                    """INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                       VALUES (?, ?, 'ok', 0, '2026-12-10T10:00:00', '2026-12-10T10:00:00', ?)""",
                    (idx, acc["email"], json.dumps(acc, ensure_ascii=False)),
                )
            sql_map = {
                int(r["id"]): bool(r["is_sub"])
                for r in conn.execute(
                    f"SELECT id, ({svc._subscribed_sql()}) AS is_sub FROM accounts WHERE id >= 500"
                ).fetchall()
            }
        for idx, (payload, expected) in enumerate(cases, start=500):
            py_val = svc._subscribed_plan_label(payload) is not None
            sql_val = sql_map[idx]
            self.assertEqual(py_val, expected, f"Python mismatch for case #{idx} payload={payload}")
            self.assertEqual(sql_val, expected, f"SQL mismatch for case #{idx} payload={payload}")
            self.assertEqual(sql_val, py_val, f"SQL/Python mismatch for case #{idx} payload={payload}")

    def test_lumen_flow_batch_surfaces_succeeded_items_in_realtime_before_completion(self):
        first_poll_done = threading.Event()
        allow_second_poll = threading.Event()
        poll_count = {"n": 0}
        tid_by_token = {}

        def fake_submit(items, max_concurrent=None, base_url=None):
            results = []
            for idx, req in enumerate(items):
                tid = f"00000000-0000-0000-0000-{idx+1:012d}"
                tid_by_token[req["accessToken"]] = tid
                results.append({
                    "index": idx,
                    "outcome": "ACCEPTED",
                    "status": 202,
                    "task": {"taskId": tid, "status": "QUEUED"},
                })
            return {"total": len(items), "accepted": len(items), "reused": 0, "rejected": 0, "unknown": 0, "results": results}

        def fake_poll(task_ids, base_url=None):
            poll_count["n"] += 1
            t1 = tid_by_token["tok-1"]
            t3 = tid_by_token["tok-3"]
            if poll_count["n"] == 1:
                # tok-1 立刻成功，tok-3 仍在运行
                return {
                    "tasks": [
                        {
                            "taskId": t1, "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "pollingRequired": False,
                            "result": {"hostedUrl": "https://pay.test/hosted-1", "paymentArtifact": {"url": "https://pay.test/live-1", "expiresAt": "2026-12-06T00:00:00Z"}},
                        },
                        {
                            "taskId": t3, "status": "RUNNING", "currentStep": "CREATE_PAYMENT_METHOD", "progressPercent": 60, "pollingRequired": True,
                        },
                    ],
                    "missingTaskIds": [],
                }
            first_poll_done.set()
            allow_second_poll.wait(timeout=5)
            return {
                "tasks": [
                    {
                        "taskId": t3, "status": "FAILED", "failureCode": "PROMOTION_NOT_ELIGIBLE", "failureType": "PROMO_FAIL",
                        "currentStep": "CREATE_CHECKOUT", "pollingRequired": False,
                    }
                ],
                "missingTaskIds": [],
            }

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 5, "maxActiveTasks": 50}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_submit), \
                patch.object(lf, "poll_batch", side_effect=fake_poll), \
                patch.object(svc, "_wait_interruptible", return_value=False):
            run, created = svc.start_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True)
            self.assertTrue(created)
            run_id = run["id"]

            # 等待第一轮轮询完成（此时 tok-3 仍在跑，但 tok-1 必须已经实时可见！）
            self.assertTrue(first_poll_done.wait(timeout=5))
            mid = svc.get_run_detail(run_id)
            self.assertEqual(mid["run"]["status"], "running")
            self.assertEqual(mid["succeeded_total"], 1)
            self.assertEqual(mid["succeeded"][0]["email"], "plus1@example.test")
            self.assertEqual(mid["succeeded"][0]["long_url"], "https://pay.test/live-1")
            # 同时账号主表也必须已即时写入
            acc1 = db.get_account(1)
            self.assertEqual(acc1["extract_link_status"], "success")
            self.assertEqual(acc1["extract_link_long_url"], "https://pay.test/live-1")

            # 放行第二轮轮询，任务结束
            allow_second_poll.set()
            final = self._wait_finished(run_id)
            self.assertEqual(final["run"]["status"], "completed")
            self.assertEqual(final["run"]["succeeded_count"], 1)
            self.assertEqual(final["run"]["failed_count"], 1)
            self.assertEqual(final["failed"][0]["failure_code"], "PROMOTION_NOT_ELIGIBLE")

        # 历史失败重试：只选中失败的账号 3（已成功的 1 不会重提）
        retry_preview = svc.preview_batch_extract(archived="0", eligibility="all", scope="history_failed", source_run_id=run_id)
        self.assertEqual(retry_preview["total_count"], 1)

    def test_stop_cancels_queued_remote_and_pending_items(self):
        submitted = threading.Event()
        cancel_called = []

        def fake_submit(items, max_concurrent=None, base_url=None):
            submitted.set()
            return {
                "total": len(items), "accepted": len(items), "reused": 0, "rejected": 0, "unknown": 0,
                "results": [
                    {"index": i, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": f"11111111-1111-1111-1111-{i+1:012d}", "status": "QUEUED"}}
                    for i in range(len(items))
                ],
            }

        def fake_cancel_queued(tids, base_url=None):
            cancel_called.extend(tids)
            return {"tasks": [{"taskId": t, "status": "CANCELED"} for t in tids], "missingTaskIds": []}

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 2, "maxActiveTasks": 1}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_submit), \
                patch.object(lf, "poll_batch", return_value={"tasks": [], "missingTaskIds": []}), \
                patch.object(lf, "cancel_queued_tasks", side_effect=fake_cancel_queued):
            run, created = svc.start_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True)
            self.assertTrue(created)
            self.assertTrue(submitted.wait(timeout=5))
            self.assertTrue(svc.stop_batch_extract(run["id"], force=False))
            final = self._wait_finished(run["id"])
            self.assertEqual(final["run"]["status"], "stopped")
            self.assertEqual(len(cancel_called), 1)
            self.assertEqual(final["run"]["canceled_count"], 2)

    def test_stop_queue_does_not_busy_loop_while_running_and_reused_tid_updates_all_accounts(self):
        # 1) 两个账号复用同一 REUSED taskId，终态时两个账号都应落库成功
        shared_tid = "33333333-3333-3333-3333-333333333333"
        poll_calls = {"n": 0}

        def fake_submit_reused(items, max_concurrent=None, base_url=None):
            return {
                "total": len(items), "accepted": 1, "reused": len(items) - 1, "rejected": 0, "unknown": 0,
                "results": [
                    {"index": i, "outcome": "ACCEPTED" if i == 0 else "REUSED", "status": 202, "task": {"taskId": shared_tid, "status": "RUNNING"}}
                    for i in range(len(items))
                ],
            }

        def fake_poll_reused(tids, base_url=None):
            poll_calls["n"] += 1
            return {
                "tasks": [{
                    "taskId": shared_tid, "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "pollingRequired": False,
                    "result": {"paymentArtifact": {"url": "https://pay.test/shared"}},
                }],
                "missingTaskIds": [],
            }

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 3, "maxActiveTasks": 10}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_submit_reused), \
                patch.object(lf, "poll_batch", side_effect=fake_poll_reused), \
                patch.object(svc, "_wait_interruptible", return_value=False):
            run, created = svc.start_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True)
            self.assertTrue(created)
            final = self._wait_finished(run["id"])
            self.assertEqual(final["run"]["succeeded_count"], 2)
            self.assertEqual(db.get_account(1)["extract_link_long_url"], "https://pay.test/shared")
            self.assertEqual(db.get_account(3)["extract_link_long_url"], "https://pay.test/shared")

        # 2) stop_queue (force=False) 后收尾轮询 RUNNING 任务时，stop_event 已清零不会空转
        submitted = threading.Event()
        waited_events = []

        def fake_submit_running(items, max_concurrent=None, base_url=None):
            submitted.set()
            return {
                "total": len(items), "accepted": len(items), "reused": 0, "rejected": 0, "unknown": 0,
                "results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": "44444444-4444-4444-4444-444444444444", "status": "RUNNING"}}],
            }

        def spy_wait(control, seconds):
            waited_events.append(control.stop_event.is_set())
            if len(waited_events) == 1:
                # 首次等待直到 stop_batch_extract 触发
                control.stop_event.wait(timeout=5)
                return True
            return False

        poll_seq = {"n": 0}
        def fake_poll_running(tids, base_url=None):
            poll_seq["n"] += 1
            if poll_seq["n"] == 1:
                return {"tasks": [{"taskId": tids[0], "status": "RUNNING", "pollingRequired": True}], "missingTaskIds": []}
            return {"tasks": [{"taskId": tids[0], "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "pollingRequired": False, "result": {"paymentArtifact": {"url": "https://pay.test/after-stop"}}}], "missingTaskIds": []}

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 2, "maxActiveTasks": 1}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_submit_running), \
                patch.object(lf, "poll_batch", side_effect=fake_poll_running), \
                patch.object(svc, "_wait_interruptible", side_effect=spy_wait):
            run2, created2 = svc.start_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=False)
            self.assertTrue(created2)
            self.assertTrue(submitted.wait(timeout=5))
            self.assertTrue(svc.stop_batch_extract(run2["id"], force=False))
            final2 = self._wait_finished(run2["id"])
            self.assertEqual(final2["run"]["status"], "stopped")
            self.assertEqual(final2["run"]["succeeded_count"], 1)
            # 第二次进入 _wait_interruptible 时 stop_event 必须为 False（不会空转）
            self.assertGreaterEqual(len(waited_events), 2)
            self.assertFalse(waited_events[1])

    def test_generic_provider_batch_and_recovery(self):
        with patch.object(cfg, "LINK_PROVIDER", "nerver_upi"), \
                patch.object(
                    svc.link_providers,
                    "active",
                    return_value=svc.link_providers.LinkProvider(
                        "nerver_upi",
                        "upi",
                        lambda account_id, access_token: {
                            "ok": True, "status": "success", "link_type": "upi", "job_id": f"req_{account_id}",
                            "result": {"long_url": f"https://upi.test/{account_id}", "image_url_png": f"https://upi.test/{account_id}.png"},
                        },
                    ),
                ):
            run, created = svc.start_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True, workers=2)
            self.assertTrue(created)
            final = self._wait_finished(run["id"])
            self.assertEqual(final["run"]["status"], "completed")
            self.assertEqual(final["run"]["succeeded_count"], 2)
            urls = {it["long_url"] for it in final["succeeded"]}
            self.assertEqual(urls, {"https://upi.test/1", "https://upi.test/3"})

    def test_recover_interrupted_runs_preserves_succeeded_items(self):
        # 构造一条包含 1 条已成功、1 条运行中的中断任务，验证重启恢复保留成功项
        with patch.object(cfg, "LINK_PROVIDER", "nerver_upi"), \
                patch.object(
                    svc.link_providers,
                    "active",
                    return_value=svc.link_providers.LinkProvider(
                        "nerver_upi",
                        "upi",
                        lambda account_id, access_token: {
                            "ok": True, "status": "success", "link_type": "upi", "job_id": f"req_{account_id}",
                            "result": {"long_url": f"https://upi.test/{account_id}"},
                        },
                    ),
                ):
            run, created = svc.start_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True, workers=1)
            self.assertTrue(created)
            self._wait_finished(run["id"])

        # 人为把 run 和其中 1 条 item 改回 running，且加上 remote_task_id + 活跃 result_unknown 场景
        tid_unk = "55555555-5555-5555-5555-555555555555"
        with svc.closing(svc._conn()) as conn, conn:
            conn.execute("UPDATE batch_extract_link_runs SET status='running', provider='lumen_flow', finished_at=NULL WHERE id=?", (run["id"],))
            conn.execute(
                "UPDATE batch_extract_link_items SET status='result_unknown', remote_task_id=?, completed_at='' WHERE run_id=? AND account_id=3",
                (tid_unk, run["id"]),
            )

        recovered = svc.recover_interrupted_runs()
        self.assertEqual(recovered, 1)
        detail = svc.get_run_detail(run["id"])
        self.assertEqual(detail["run"]["status"], "interrupted")
        self.assertEqual(detail["run"]["active_count"], 0)
        self.assertEqual(detail["run"]["processed_count"], 2)
        self.assertEqual(detail["succeeded_total"], 1)
        self.assertEqual(detail["succeeded"][0]["account_id"], 1)
        self.assertEqual(detail["run"]["unknown_count"], 1)
        self.assertEqual(db.get_account(3)["extract_link_status"], "result_unknown")

        # 通过 refresh_unknown_items 核对后找回已完成的链接
        with patch.object(
            lf,
            "poll_batch",
            return_value={
                "tasks": [{
                    "taskId": tid_unk, "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "pollingRequired": False,
                    "result": {"paymentArtifact": {"url": "https://pay.test/recovered-3"}},
                }],
                "missingTaskIds": [],
            },
        ):
            stats = svc.refresh_unknown_items(run["id"])
        self.assertEqual(stats["succeeded"], 1)
        detail2 = svc.get_run_detail(run["id"])
        self.assertEqual(detail2["succeeded_total"], 2)
        self.assertEqual(detail2["run"]["unknown_count"], 0)
        self.assertEqual(db.get_account(3)["extract_link_long_url"], "https://pay.test/recovered-3")

    def test_f1_f2_f4_f5_regressions(self):
        # F2: submit_batch 读取响应超时 -> 记为 result_unknown（账号表一致）且不进入 history_failed 重试
        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 3, "maxActiveTasks": 10}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=TimeoutError("read timed out")):
            run_f2, created = svc.start_batch_extract(archived="0", eligibility="plus_trial", scope="all", skip_succeeded=True)
            self.assertTrue(created)
            final_f2 = self._wait_finished(run_f2["id"])
        self.assertEqual(final_f2["run"]["unknown_count"], 1)
        self.assertEqual(final_f2["run"]["failed_count"], 0)
        self.assertEqual(db.get_account(1)["extract_link_status"], "result_unknown")
        # history_failed 不应包含 result_unknown
        retry_p = svc.preview_batch_extract(archived="0", eligibility="all", scope="history_failed", source_run_id=run_f2["id"])
        self.assertEqual(retry_p["total_count"], 0)

        # 复位账号 1 状态继续测 F4 和 F5
        db.update_account_extract(1, {"ok": False, "status": "failed", "error": "reset"})

        # F4: maxActiveTasks=1 时，第 1 个账号收到单账号 503，但 /status 仍 acceptingTasks=True -> 第 2 个账号正常提交成功
        submit_calls = {"n": 0}
        def fake_submit_503(items, max_concurrent=None, base_url=None):
            submit_calls["n"] += 1
            if submit_calls["n"] == 1:
                return {"results": [{"index": 0, "outcome": "REJECTED", "status": 503, "error": "old payment check unavailable"}]}
            return {"results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": "66666666-6666-6666-6666-666666666666", "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "result": {"paymentArtifact": {"url": "https://pay.test/second-ok"}}}}]}

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 1, "maxActiveTasks": 1}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_submit_503), \
                patch.object(svc, "_wait_interruptible", return_value=False):
            run_f4, created = svc.start_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True)
            self.assertTrue(created)
            final_f4 = self._wait_finished(run_f4["id"])
        self.assertEqual(submit_calls["n"], 2)
        self.assertEqual(final_f4["run"]["failed_count"], 1)
        self.assertEqual(final_f4["run"]["succeeded_count"], 1)

        # F5: 排队等待期间某账号已被行内提链成功 -> 轮到它时原子跳过，不覆盖原链接也不再提交
        # 当前账号 1 或 3 刚成功，先都设回 failed，再在第一个提交时把第二个在 DB 中标记为 success
        db.update_account_extract(1, {"ok": False, "status": "failed", "error": "reset"})
        db.update_account_extract(3, {"ok": False, "status": "failed", "error": "reset"})
        submitted_tokens = []
        def fake_submit_f5(items, max_concurrent=None, base_url=None):
            submitted_tokens.append(items[0]["accessToken"])
            # 模拟等待期间账号 1 从行内入口先提链成功
            db.update_account_extract(1, {"ok": True, "status": "success", "link_type": "ideal", "result": {"long_url": "https://pay.test/inline-win"}})
            return {"results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": "77777777-7777-7777-7777-777777777777", "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "result": {"paymentArtifact": {"url": "https://pay.test/batch-3"}}}}]}

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 1, "maxActiveTasks": 1}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_submit_f5), \
                patch.object(svc, "_wait_interruptible", return_value=False):
            run_f5, created = svc.start_batch_extract(archived="0", eligibility="all", scope="all", skip_succeeded=True)
            self.assertTrue(created)
            final_f5 = self._wait_finished(run_f5["id"])
        self.assertEqual(submitted_tokens, ["tok-3"])  # ORDER BY id DESC 先提交 3，再轮到 1 时自动跳过
        self.assertEqual(final_f5["run"]["skipped_count"], 1)
        self.assertEqual(db.get_account(1)["extract_link_long_url"], "https://pay.test/inline-win")

        # F1: 强制取消遇到 cancel_task 超时且 poll 仍非终态 -> 记为 result_unknown（绝不伪造 CANCELED）
        db.update_account_extract(3, {"ok": False, "status": "failed", "error": "reset"})
        sub_ev = threading.Event()
        def fake_submit_f1(items, max_concurrent=None, base_url=None):
            sub_ev.set()
            return {"results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": "88888888-8888-8888-8888-888888888888", "status": "RUNNING"}}]}

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 1, "maxActiveTasks": 1}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_submit_f1), \
                patch.object(lf, "cancel_task", side_effect=TimeoutError("cancel timeout")), \
                patch.object(lf, "poll_batch", return_value={"tasks": [{"taskId": "88888888-8888-8888-8888-888888888888", "status": "RUNNING", "pollingRequired": True}], "missingTaskIds": []}):
            run_f1, created = svc.start_batch_extract(archived="0", eligibility="all", scope="selected", account_ids=[3], skip_succeeded=False)
            self.assertTrue(created)
            self.assertTrue(sub_ev.wait(timeout=5))
            self.assertTrue(svc.stop_batch_extract(run_f1["id"], force=True))
            final_f1 = self._wait_finished(run_f1["id"])
        self.assertEqual(final_f1["run"]["canceled_count"], 0)
        self.assertEqual(final_f1["run"]["unknown_count"], 1)
        self.assertEqual(db.get_account(3)["extract_link_status"], "result_unknown")

    def test_f13_f14_f16_f17_f18_f19_regressions(self):
        # F14: submit_batch 超时产生无 taskId 的 result_unknown -> 普通预览排除该账号，核对报告 no_task_id=1
        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 2, "maxActiveTasks": 10}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=TimeoutError("timeout")):
            run_u, _ = svc.start_batch_extract(archived="0", eligibility="plus_trial", scope="all", skip_succeeded=True)
            self._wait_finished(run_u["id"])
        p_after_unk = svc.preview_batch_extract(archived="0", eligibility="plus_trial", scope="all", skip_succeeded=True)
        self.assertEqual(p_after_unk["total_count"], 0)
        self.assertEqual(p_after_unk["busy_excluded_count"], 1)
        ref_stats = svc.refresh_unknown_items(run_u["id"])
        self.assertEqual(ref_stats["checked"], 0)
        self.assertEqual(ref_stats["no_task_id"], 1)
        self.assertEqual(ref_stats["still_unknown"], 1)

        # F13: 核对旧批次时，若同账号已在更新的批次/任务成功，绝不覆盖账号表中的新成功链接
        tid_old = "99999999-9999-9999-9999-999999999991"
        with svc.closing(svc._conn()) as conn, conn:
            conn.execute("UPDATE batch_extract_link_items SET remote_task_id=? WHERE run_id=? AND account_id=1", (tid_old, run_u["id"]))
        db.update_account_extract(1, {"ok": True, "status": "success", "job_id": "new-job-id", "link_type": "ideal", "result": {"long_url": "https://pay.test/newer-win"}})
        with patch.object(lf, "poll_batch", return_value={"tasks": [{"taskId": tid_old, "status": "FAILED", "failureCode": "TIMEOUT"}], "missingTaskIds": []}):
            st_f13 = svc.refresh_unknown_items(run_u["id"])
        self.assertEqual(st_f13["failed"], 1)
        # 历史明细更新为 failed，但账号主表仍保持 newer-win
        self.assertEqual(db.get_account(1)["extract_link_status"], "success")
        self.assertEqual(db.get_account(1)["extract_link_long_url"], "https://pay.test/newer-win")

        # F16: 提交中（status='queued' 无 remote_task_id）遇到重启 -> 收口为 result_unknown 而非 canceled
        db.update_account_extract(3, {"ok": False, "status": "failed", "error": "reset"})
        with svc.closing(svc._conn()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO batch_extract_link_runs(status, provider, link_type, created_at, finished_at, payload) VALUES ('running','lumen_flow','ideal','2026-12-04T10:00:00',NULL,?)",
                (json.dumps({"id": 999, "status": "running", "provider": "lumen_flow", "total_count": 1}),),
            )
            sub_run_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO batch_extract_link_items(run_id, account_id, email, status, remote_task_id, updated_at) VALUES (?,?,?,?,?,?)",
                (sub_run_id, 3, "regular@example.test", "queued", "", "2026-12-04T10:00:01"),
            )
        svc.recover_interrupted_runs()
        det_f16 = svc.get_run_detail(sub_run_id)
        self.assertEqual(det_f16["run"]["unknown_count"], 1)
        self.assertEqual(det_f16["run"]["canceled_count"], 0)
        self.assertEqual(db.get_account(3)["extract_link_status"], "result_unknown")

        # F18: 行内提链运行超过 120s（即使超过 _PLAN_CHECK_STALE_SECONDS）仍不得被一键任务重复领取
        db.update_account_extract(3, {"ok": False, "status": "running", "message": "inline polling"})
        with db._LOCK:
            acc3 = db.get_account(3)
            self.assertEqual(acc3["extract_link_status"], "running")
        claim_state, _, _ = svc._claim_account_for_batch(3, link_type="ideal", skip_succeeded=True)
        self.assertEqual(claim_state, "skipped")

        # F17: stop_req 时 cancel_queued_tasks 返回 missingTaskIds -> 下轮观测到仍 QUEUED 会重试取消
        db.update_account_extract(3, {"ok": False, "status": "failed", "error": "reset"})
        tid_q = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        cancel_attempts = []
        sub_ev2 = threading.Event()
        def fake_sub_q(items, max_concurrent=None, base_url=None):
            sub_ev2.set()
            return {"results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": tid_q, "status": "QUEUED"}}]}
        def fake_cancel_q(tids, base_url=None):
            cancel_attempts.append(list(tids))
            if len(cancel_attempts) == 1:
                return {"tasks": [], "missingTaskIds": list(tids)}
            return {"tasks": [{"taskId": t, "status": "CANCELED"} for t in tids], "missingTaskIds": []}

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 1, "maxActiveTasks": 1}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", side_effect=fake_sub_q), \
                patch.object(lf, "poll_batch", return_value={"tasks": [{"taskId": tid_q, "status": "QUEUED", "pollingRequired": True}], "missingTaskIds": []}), \
                patch.object(lf, "cancel_queued_tasks", side_effect=fake_cancel_q), \
                patch.object(svc, "_wait_interruptible", return_value=False):
            run_f17, _ = svc.start_batch_extract(archived="0", eligibility="all", scope="selected", account_ids=[3], skip_succeeded=False)
            self.assertTrue(sub_ev2.wait(timeout=5))
            svc.stop_batch_extract(run_f17["id"], force=False)
            final_f17 = self._wait_finished(run_f17["id"])
        self.assertEqual(len(cancel_attempts), 2)
        self.assertEqual(final_f17["run"]["canceled_count"], 1)

        # F19: 批量轮询连续异常达到 5 次 -> 收口为 result_unknown 释放一键任务槽位
        db.update_account_extract(3, {"ok": False, "status": "failed", "error": "reset"})
        tid_err = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 10, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 1, "maxActiveTasks": 1}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", return_value={"results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": tid_err, "status": "QUEUED"}}]}), \
                patch.object(lf, "poll_batch", side_effect=TimeoutError("poll down")), \
                patch.object(svc, "_wait_interruptible", return_value=False):
            run_f19, _ = svc.start_batch_extract(archived="0", eligibility="all", scope="selected", account_ids=[3], skip_succeeded=False)
            final_f19 = self._wait_finished(run_f19["id"])
        self.assertEqual(final_f19["run"]["unknown_count"], 1)
        self.assertEqual(final_f19["run"]["active_count"], 0)
        self.assertEqual(db.get_account(3)["extract_link_status"], "result_unknown")

    def test_pix_records_links_and_excludes_unconfirmed_from_retry(self):
        with patch.multiple(cfg, LINK_PROVIDER="pix", PIX_CDK="EXT-TEST", PIX_API_BASE="https://pix.example"), \
                patch("core.pix_client.curl_requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.post.return_value.status_code = session.get.return_value.status_code = 200
            session.post.return_value.json.side_effect = [
                {"available_uses": 28, "max_concurrency": 20},
                {"batch_id": "a", "jobs": [{"index": 1, "job_id": "j1"}, {"index": 2, "job_id": "j2"}]},
            ]
            session.get.return_value.json.side_effect = [
                {"channels": [{"id": "pix", "max_concurrency": 500}]},
                {"running": False, "jobs": [{"id": "j2", "status": "done", "result": {"pix_link": "https://pay.test/pix"}}]},
            ]
            summary = svc.current_provider_summary()
            self.assertEqual(summary["provider_label"], "Colorarr PIX")
            self.assertEqual(summary["link_type"], "pix")
            run, _ = svc.start_batch_extract(workers=1)
            detail = self._wait_finished(run["id"])
            self.assertEqual(detail["run"]["workers"], 2)
            self.assertEqual(detail["run"]["succeeded_count"], 1)
            self.assertEqual(detail["run"]["unknown_count"], 1)
            self.assertEqual(svc.preview_batch_extract(scope="history_failed", source_run_id=run["id"])["total_count"], 0)
            self.assertNotIn("EXT-TEST", str((summary, detail)))
            self.assertEqual(session.post.call_count, 2)
            body = session.post.call_args.kwargs["json"]
            self.assertEqual(body["concurrency"], 2)
            self.assertCountEqual(body["tokens"], ["tok-1", "tok-3"])
            unknown, success = [int(t.split("-")[1]) for t in body["tokens"]]
            self.assertEqual(db.get_account(success)["extract_link_long_url"], "https://pay.test/pix")
            self.assertEqual(db.get_account(unknown)["extract_link_status"], "result_unknown")

    def test_pix_large_run_splits_at_500_and_respects_channel_limit(self):
        def claim(aid, **kwargs):
            return "claimed", {"access_token": f"tok-{aid}"}, ""

        with patch.multiple(cfg, LINK_PROVIDER="pix", PIX_CDK="EXT-TEST", PIX_API_BASE="https://pix.example"), \
                patch("core.pix_client.curl_requests.Session") as factory, \
                patch.object(svc, "_claim_account_for_batch", side_effect=claim), \
                patch.object(db, "mark_account_extract_running", return_value=True), \
                patch.object(svc, "_mark_items_submitting"), patch.object(svc, "_update_run_payload"), \
                patch.object(svc, "_record_item_success") as success:
            session = factory.return_value.__enter__.return_value
            session.post.return_value.status_code = session.get.return_value.status_code = 200
            session.post.return_value.json.side_effect = [
                {"available_uses": 700, "max_concurrency": 500}, {"batch_id": "a"}, {"batch_id": "b"},
            ]
            session.get.return_value.json.side_effect = [
                {"global_max_concurrency": 1000, "channels": [{"id": "pix", "max_concurrency": 350}]},
                {"running": False, "jobs": [
                    {"batch_index": i, "status": "done", "result": {"pix_link": f"https://pay.test/{i}"}}
                    for i in range(500, 0, -1)
                ]},
                {"running": False, "jobs": [{"status": "done", "result": {"pix_link": "https://pay.test/501"}}]},
            ]
            items = [(i, f"{i}@example.test") for i in range(1, 502)]
            svc._run_pix_batch(1, items, svc._validate_request(), svc._RunControl())
            batches = [c.kwargs["json"] for c in session.post.call_args_list if c.args[0].endswith("/api/pix/batch")]
            self.assertEqual([(len(b["tokens"]), b["concurrency"]) for b in batches], [(500, 350), (1, 1)])
            self.assertEqual(success.call_count, 501)
            for call in success.call_args_list:
                self.assertEqual(call.args[2]["result"]["long_url"], f"https://pay.test/{call.args[1]}")

    def test_pix_stop_finishes_current_batch_without_starting_next(self):
        def finish(accounts, opts, concurrency):
            self.assertTrue(svc.stop_batch_extract(next(iter(svc._ACTIVE_CONTROLS))))
            yield next(iter(accounts)), {"status": "success", "ok": True, "link_type": "pix",
                                         "result": {"long_url": "https://pay.test/current"}}

        with patch.multiple(cfg, LINK_PROVIDER="pix", PIX_CDK="EXT-TEST"), \
                patch.object(svc.pix_client, "BATCH_SIZE", 1), \
                patch.object(svc.pix_client, "batch_concurrency", return_value=1), \
                patch.object(svc.pix_client, "iter_batch", side_effect=finish) as submit:
            run, _ = svc.start_batch_extract()
            result = self._wait_finished(run["id"])["run"]
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["succeeded_count"], 1)
            self.assertEqual(result["canceled_count"], 1)
            submit.assert_called_once()

    def test_pix_no_overlapping_batch_when_poll_lost(self):
        with patch.multiple(cfg, LINK_PROVIDER="pix", PIX_CDK="EXT-TEST"), \
                patch.object(svc.pix_client, "BATCH_SIZE", 1), \
                patch.object(svc.pix_client, "batch_concurrency", return_value=1), \
                patch("core.pix_client.curl_requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.post.return_value.status_code = 200
            session.post.return_value.json.return_value = {"batch_id": "a"}
            session.get.return_value.status_code = 404
            with self.assertLogs(svc.logger, level="ERROR"):
                run, _ = svc.start_batch_extract()
                result = self._wait_finished(run["id"])["run"]
            self.assertEqual(result["unknown_count"], 1)
            self.assertEqual(result["canceled_count"], 1)
            session.post.assert_called_once()

    def test_pix_timeout_auto_cancels_and_continues_to_next_batch(self):
        # 第一批含 2 个账号，1 个成功、1 个超时卡死；客户端自动调用 /cancel 确认批次结束后，
        # 不得抛出“当前批次是否结束尚未确认”，应继续提交第二批并完成整轮任务。
        extra = {"id": 7, "email": "extra7@example.test", "access_token": "tok-7", "current_plan_type": "free"}
        with svc.closing(svc._conn()) as conn, conn:
            conn.execute(
                """INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                   VALUES (?, ?, 'ok', 0, '2026-12-10T10:00:00', '2026-12-10T10:00:00', ?)""",
                (extra["id"], extra["email"], json.dumps(extra, ensure_ascii=False)),
            )

        from types import SimpleNamespace
        # Batch 1: start=0, poll1=1(progress->idle=61), sleep=2, poll2=62(timeout->cancel)
        # Batch 2: start=100, poll1=101(done)
        clock = iter([0, 1, 1, 2, 62, 100, 101])
        fake_time = SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda *_: None)
        with patch.multiple(cfg, LINK_PROVIDER="pix", PIX_CDK="EXT-TEST", PIX_API_BASE="https://pix.example", PIX_TIMEOUT=60, PIX_POLL_INTERVAL=3), \
                patch.object(svc.pix_client, "BATCH_SIZE", 2), \
                patch.object(svc.pix_client, "batch_concurrency", return_value=2), \
                patch.object(svc.pix_client, "time", fake_time), \
                patch("core.pix_client.curl_requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.post.return_value.status_code = session.get.return_value.status_code = 200
            session.post.return_value.json.side_effect = [
                {"batch_id": "b1", "jobs": [{"index": 1, "job_id": "j1"}, {"index": 2, "job_id": "j2"}]},
                {"ok": True, "cancelled": 1},  # b1 超时自动 /cancel
                {"batch_id": "b2", "jobs": [{"index": 1, "job_id": "j3"}]},
            ]
            session.get.return_value.json.side_effect = [
                {"running": True, "jobs": [
                    {"id": "j1", "status": "done", "result": {"pix_link": "https://pay.test/b1-1"}},
                    {"id": "j2", "status": "running", "percent": 40},
                ]},
                {"running": False, "jobs": [
                    {"id": "j1", "status": "done", "result": {"pix_link": "https://pay.test/b1-1"}},
                    {"id": "j2", "status": "cancelled"},
                ]},
                {"running": False, "jobs": [
                    {"id": "j3", "status": "done", "result": {"pix_link": "https://pay.test/b2-1"}},
                ]},
            ]
            run, _ = svc.start_batch_extract(archived="0", eligibility="all", scope="selected", account_ids=[7, 3, 1], skip_succeeded=True)
            detail = self._wait_finished(run["id"])
        self.assertEqual(detail["run"]["status"], "completed")
        self.assertEqual(detail["run"]["error"], "")
        self.assertEqual(detail["run"]["succeeded_count"], 2)
        self.assertEqual(detail["run"]["failed_count"], 0)
        self.assertEqual(detail["run"]["canceled_count"], 1)
        self.assertEqual(detail["run"]["unknown_count"], 0)

    def test_pix_cdk_exhausted_cancelled_marks_canceled_and_stops_next_batch(self):
        extra = {"id": 8, "email": "extra8@example.test", "access_token": "tok-8", "current_plan_type": "free"}
        with svc.closing(svc._conn()) as conn, conn:
            conn.execute(
                """INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                   VALUES (?, ?, 'ok', 0, '2026-12-10T10:00:00', '2026-12-10T10:00:00', ?)""",
                (extra["id"], extra["email"], json.dumps(extra, ensure_ascii=False)),
            )

        with patch.multiple(cfg, LINK_PROVIDER="pix", PIX_CDK="EXT-TEST", PIX_API_BASE="https://pix.example", PIX_TIMEOUT=60, PIX_POLL_INTERVAL=1), \
                patch.object(svc.pix_client, "BATCH_SIZE", 2), \
                patch.object(svc.pix_client, "batch_concurrency", return_value=2), \
                patch("core.pix_client.curl_requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.post.return_value.status_code = session.get.return_value.status_code = 200
            session.post.return_value.json.return_value = {
                "batch_id": "b-cdk", "jobs": [{"index": 1, "job_id": "j1"}, {"index": 2, "job_id": "j2"}],
            }
            session.get.return_value.json.return_value = {
                "running": False,
                "jobs": [
                    {"id": "j1", "status": "done", "result": {"pix_link": "https://pay.test/ok1"}},
                    {"id": "j2", "status": "cancelled", "error": "CDK 次数已扣完，剩余任务已自动取消"},
                ],
            }
            run, _ = svc.start_batch_extract(archived="0", eligibility="all", scope="selected", account_ids=[8, 3, 1], skip_succeeded=True)
            detail = self._wait_finished(run["id"])

            self.assertEqual(session.post.call_count, 1)
            self.assertEqual(detail["run"]["status"], "stopped")
            self.assertIn("CDK 次数已扣完", detail["run"]["error"])
            self.assertEqual(detail["run"]["succeeded_count"], 1)
            self.assertEqual(detail["run"]["failed_count"], 0)
            self.assertEqual(detail["run"]["canceled_count"], 2)
            # 重试跳过/取消项应完整覆盖批内被取消项和后续排队项
            retry_preview = svc.preview_batch_extract(
                archived="0", eligibility="all", scope="history_skipped_canceled", source_run_id=run["id"],
            )
            self.assertEqual(retry_preview["total_count"], 2)

    def test_pix_submit_422_upgrade_marks_batch_and_remaining_canceled(self):
        extra = {"id": 9, "email": "extra9@example.test", "access_token": "tok-9", "current_plan_type": "free"}
        with svc.closing(svc._conn()) as conn, conn:
            conn.execute(
                """INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                   VALUES (?, ?, 'ok', 0, '2026-12-10T10:00:00', '2026-12-10T10:00:00', ?)""",
                (extra["id"], extra["email"], json.dumps(extra, ensure_ascii=False)),
            )

        with patch.multiple(cfg, LINK_PROVIDER="pix", PIX_CDK="EXT-TEST", PIX_API_BASE="https://pix.example", PIX_TIMEOUT=60, PIX_POLL_INTERVAL=1), \
                patch.object(svc.pix_client, "BATCH_SIZE", 2), \
                patch.object(svc.pix_client, "batch_concurrency", return_value=2), \
                patch("core.pix_client.curl_requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.post.return_value.status_code = 422
            session.post.return_value.json.return_value = {
                "error": "系统正在准备升级，暂时暂停接收新任务，已提交任务正常运行，预计 1 分钟内恢复",
            }
            with self.assertLogs(svc.logger, level="ERROR"):
                run, _ = svc.start_batch_extract(archived="0", eligibility="all", scope="selected", account_ids=[9, 3, 1], skip_succeeded=True)
                detail = self._wait_finished(run["id"])

            self.assertEqual(session.post.call_count, 1)
            self.assertEqual(detail["run"]["status"], "failed")
            self.assertIn("系统正在准备升级", detail["run"]["error"])
            self.assertEqual(detail["run"]["failed_count"], 0)
            self.assertEqual(detail["run"]["canceled_count"], 3)
            self.assertEqual(detail["skipped_canceled_total"], 3)
            # 整批被 422 拒收的 2 个 + 后续排队的 1 个全部可通过重试跳过/取消项续跑
            retry_preview = svc.preview_batch_extract(
                archived="0", eligibility="all", scope="history_skipped_canceled", source_run_id=run["id"],
            )
            self.assertEqual(retry_preview["total_count"], 3)

    def test_failure_categories_summary_filter_and_selective_retry(self):
        extra_accounts = [
            {"id": 301, "email": "inelig301@example.test", "access_token": "tok-301", "current_plan_type": "free"},
            {"id": 302, "email": "upgrade302@example.test", "access_token": "tok-302", "current_plan_type": "free"},
            {"id": 303, "email": "stripe303@example.test", "access_token": "tok-303", "current_plan_type": "free"},
            {"id": 304, "email": "dead304@example.test", "access_token": "tok-304", "current_plan_type": "free"},
            {"id": 305, "email": "block305@example.test", "access_token": "tok-305", "current_plan_type": "free"},
        ]
        with svc.closing(svc._conn()) as conn, conn:
            for acc in extra_accounts:
                conn.execute(
                    """INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                       VALUES (?, ?, 'ok', 0, '2026-12-10T10:00:00', '2026-12-10T10:00:00', ?)""",
                    (acc["id"], acc["email"], json.dumps(acc, ensure_ascii=False)),
                )
            run_payload = {
                "id": 99, "status": "completed", "provider": "pix", "provider_label": "Colorarr PIX",
                "link_type": "pix", "archived": "0", "eligibility": "all", "scope": "all",
                "skip_succeeded": True, "workers": 10, "source_run_id": None, "lumen_options": None,
                "created_at": "2026-12-15T23:32:42", "finished_at": "2026-12-15T23:46:30",
                "total_count": 5, "pending_count": 0, "queued_count": 0, "running_count": 0,
                "active_count": 0, "succeeded_count": 0, "failed_count": 5, "skipped_count": 0,
                "canceled_count": 0, "unknown_count": 0, "processed_count": 5, "error": "",
            }
            conn.execute(
                """INSERT INTO batch_extract_link_runs(id, status, provider, link_type, created_at, finished_at, payload)
                   VALUES (99, 'completed', 'pix', 'pix', '2026-12-15T23:32:42', '2026-12-15T23:46:30', ?)""",
                (json.dumps(run_payload, ensure_ascii=False),),
            )
            # 模拟历史任务：failure_code 和 failure_type 为空，仅依赖 error 文本归类
            legacy_items = [
                (99, 301, "inelig301@example.test", "PIX ineligible 今日应付非 0（amount=9990）"),
                (99, 302, "upgrade302@example.test", "PIX HTTP 422 系统正在准备升级，暂时暂停接收新任务"),
                (99, 303, "stripe303@example.test", 'PIX error payment_pages/init [400]: {"error": {"message": "Please specify the Stripe API version"}}'),
                (99, 304, "dead304@example.test", "PIX token_dead AT 已失效（check_coupon 401），请更换 Access Token"),
                (99, 305, "block305@example.test", "PIX error 账号风控受限（confirm: status=blocked）"),
            ]
            for rid, aid, email, err in legacy_items:
                conn.execute(
                    """INSERT INTO batch_extract_link_items
                       (run_id, account_id, email, status, link_type, message, error, failure_code, failure_type, updated_at, completed_at)
                       VALUES (?, ?, ?, 'failed', 'pix', ?, ?, '', '', '2026-12-15T23:46:00', '2026-12-15T23:46:00')""",
                    (rid, aid, email, err, err),
                )

        detail = svc.get_run_detail(99)
        cat_map = {c["key"]: c["count"] for c in detail["failed_categories"]}
        self.assertEqual(cat_map, {
            "unprocessed_canceled": 1,
            "ineligible": 1,
            "token_dead": 1,
            "risk_blocked": 1,
            "upstream_network": 1,
        })

        filtered = svc.get_run_detail(99, failed_categories=["unprocessed_canceled", "upstream_network"])
        self.assertEqual(filtered["failed_total"], 5)
        self.assertEqual(filtered["failed_filtered_total"], 2)
        self.assertEqual({it["account_id"] for it in filtered["failed"]}, {302, 303})

        preview = svc.preview_batch_extract(
            archived="0", eligibility="all", scope="history_failed", source_run_id=99,
            failure_categories=["unprocessed_canceled", "upstream_network"],
        )
        self.assertEqual(preview["total_count"], 2)

        app = create_app(auth_code="test-auth-code")
        client = app.test_client()
        client.post("/login", data={"auth_code": "test-auth-code", "next": "/"})
        dr = client.get(
            "/api/accounts/extract-link-batch/99?failed_categories=unprocessed_canceled,upstream_network",
            headers={"Accept-Encoding": "identity"},
        )
        self.assertEqual(dr.status_code, 200)
        dbody = dr.get_json()
        self.assertEqual(dbody["failed_filtered_total"], 2)
        self.assertEqual({it["account_id"] for it in dbody["failed"]}, {302, 303})
        pr = client.post(
            "/api/accounts/extract-link-batch/preview",
            json={
                "archived": "0", "eligibility": "all", "scope": "history_failed",
                "source_run_id": 99, "failure_categories": ["upstream_network"],
            },
            headers={"Accept-Encoding": "identity"},
        )
        self.assertEqual(pr.status_code, 200)
        self.assertEqual(pr.get_json()["total_count"], 1)

    def test_refresh_failed_at_preview_and_start_live_inspection(self):
        app = create_app(auth_code="test-auth-code")
        client = app.test_client()
        client.post("/login", data={"auth_code": "test-auth-code", "next": "/"})

        extra_accounts = [
            {"id": 401, "email": "dead401@example.test", "access_token": "tok-401", "current_plan_type": "free", "extract_link_status": "failed"},
            {"id": 402, "email": "deact402@example.test", "access_token": "tok-402", "current_plan_type": "free", "live_check_status": "deactivated", "extract_link_status": "failed"},
            {"id": 403, "email": "succ403@example.test", "access_token": "tok-403", "current_plan_type": "free", "extract_link_status": "success"},
            {"id": 404, "email": "inelig404@example.test", "access_token": "tok-404", "current_plan_type": "free", "extract_link_status": "failed"},
            {"id": 405, "email": "busy405@example.test", "access_token": "tok-405", "current_plan_type": "free", "extract_link_status": "running"},
        ]
        with svc.closing(svc._conn()) as conn, conn:
            for acc in extra_accounts:
                conn.execute(
                    """INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                       VALUES (?, ?, 'ok', 0, '2026-12-10T10:00:00', '2026-12-10T10:00:00', ?)""",
                    (acc["id"], acc["email"], json.dumps(acc, ensure_ascii=False)),
                )
            run_payload = {
                "id": 101, "status": "completed", "provider": "pix", "provider_label": "Colorarr PIX",
                "link_type": "pix", "archived": "0", "eligibility": "all", "scope": "all",
                "skip_succeeded": True, "workers": 10, "source_run_id": None, "lumen_options": None,
                "created_at": "2026-12-15T23:32:42", "finished_at": "2026-12-15T23:46:30",
                "total_count": 5, "pending_count": 0, "queued_count": 0, "running_count": 0,
                "active_count": 0, "succeeded_count": 0, "failed_count": 5, "skipped_count": 0,
                "canceled_count": 0, "unknown_count": 0, "processed_count": 5, "error": "",
            }
            conn.execute(
                """INSERT INTO batch_extract_link_runs(id, status, provider, link_type, created_at, finished_at, payload)
                   VALUES (101, 'completed', 'pix', 'pix', '2026-12-15T23:32:42', '2026-12-15T23:46:30', ?)""",
                (json.dumps(run_payload, ensure_ascii=False),),
            )
            items = [
                (101, 401, "dead401@example.test", "PIX token_dead AT 已失效（check_coupon 401）"),
                (101, 402, "deact402@example.test", "PIX token_dead AT 已失效（check_coupon 401）"),
                (101, 403, "succ403@example.test", "PIX token_dead AT 已失效（check_coupon 401）"),
                (101, 404, "inelig404@example.test", "PIX ineligible 今日应付非 0（amount=9990）"),
                (101, 405, "busy405@example.test", "PIX token_dead AT 已失效（check_coupon 401）"),
            ]
            for rid, aid, email, err in items:
                conn.execute(
                    """INSERT INTO batch_extract_link_items
                       (run_id, account_id, email, status, link_type, message, error, failure_code, failure_type, updated_at, completed_at)
                       VALUES (?, ?, ?, 'failed', 'pix', ?, ?, '', '', '2026-12-15T23:46:00', '2026-12-15T23:46:00')""",
                    (rid, aid, email, err, err),
                )

        # 默认仅针对 token_dead：共匹配 4 个（401 活、402 已废、403 已提链成功、405 提链中），仅 401 可立即查活刷新
        prev = svc.preview_live_refresh_for_failed(101)
        self.assertEqual(prev["failure_categories"], ["token_dead"])
        self.assertEqual(prev["matched_count"], 4)
        self.assertEqual(prev["eligible_count"], 1)
        self.assertEqual(prev["skipped_succeeded_count"], 1)
        self.assertEqual(prev["extract_busy_count"], 1)
        self.assertEqual(prev["excluded_deactivated_or_busy_count"], 1)

        # 关闭跳过已提链成功时，403 也纳入待刷新
        prev_all = svc.preview_live_refresh_for_failed(101, skip_succeeded=False)
        self.assertEqual(prev_all["eligible_count"], 2)
        self.assertEqual(prev_all["skipped_succeeded_count"], 0)

        pr = client.post(
            "/api/accounts/extract-link-batch/101/refresh-failed-at/preview",
            json={"failure_categories": ["token_dead"], "skip_succeeded": True},
            headers={"Accept-Encoding": "identity"},
        )
        self.assertEqual(pr.status_code, 200)
        self.assertEqual(pr.get_json()["eligible_count"], 1)

        with patch("core.account_inspection_service.start_inspection", return_value=({"id": 77, "status": "queued", "mode": "live", "total_count": 1}, True)) as mock_start:
            sr = client.post(
                "/api/accounts/extract-link-batch/101/refresh-failed-at",
                json={"failure_categories": ["token_dead"], "workers": 5, "skip_succeeded": True},
                headers={"Accept-Encoding": "identity"},
            )
            self.assertEqual(sr.status_code, 202)
            body = sr.get_json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["task"]["id"], 77)
            mock_start.assert_called_once()
            kwargs = mock_start.call_args.kwargs
            self.assertEqual(kwargs["workers"], 5)
            self.assertEqual(kwargs["archived"], "all")
            self.assertEqual(kwargs["mode"], "live")
            self.assertEqual(kwargs["scope"], "selected")
            self.assertEqual(set(kwargs["account_ids"]), {401, 402})

        # 若已有进行中的账号任务，返回 409
        with patch("core.account_inspection_service.start_inspection", return_value=({"id": 77, "status": "running"}, False)):
            conflict = client.post(
                "/api/accounts/extract-link-batch/101/refresh-failed-at",
                json={"failure_categories": ["token_dead"], "workers": 3},
                headers={"Accept-Encoding": "identity"},
            )
            self.assertEqual(conflict.status_code, 409)
            self.assertFalse(conflict.get_json()["ok"])

        # 非法参数与不存在任务
        bad_workers = client.post("/api/accounts/extract-link-batch/101/refresh-failed-at", json={"workers": 101})
        self.assertEqual(bad_workers.status_code, 400)
        not_found = client.post("/api/accounts/extract-link-batch/99999/refresh-failed-at", json={})
        self.assertEqual(not_found.status_code, 404)

    def test_split_failed_vs_skipped_canceled_detail_and_separate_retries(self):
        # 构造一个已结束任务：同时包含 succeeded(1)、failed(201)、skipped(202)、canceled(203)、result_unknown(204)
        extra_accounts = [
            {"id": 201, "email": "fail201@example.test", "access_token": "tok-201", "current_plan_type": "free"},
            {"id": 202, "email": "skip202@example.test", "access_token": "tok-202", "current_plan_type": "free"},
            {"id": 203, "email": "cancel203@example.test", "access_token": "tok-203", "current_plan_type": "free"},
            {"id": 204, "email": "unk204@example.test", "access_token": "tok-204", "current_plan_type": "free", "extract_link_status": "result_unknown"},
        ]
        with svc.closing(svc._conn()) as conn, conn:
            for acc in extra_accounts:
                conn.execute(
                    """INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                       VALUES (?, ?, 'ok', 0, '2026-12-10T10:00:00', '2026-12-10T10:00:00', ?)""",
                    (acc["id"], acc["email"], json.dumps(acc, ensure_ascii=False)),
                )
            run_payload = {
                "id": 0, "status": "stopped", "provider": "pix", "provider_label": "Colorarr PIX",
                "link_type": "pix", "archived": "0", "eligibility": "all", "scope": "all",
                "total_count": 5, "succeeded_count": 1, "failed_count": 1,
                "skipped_count": 1, "canceled_count": 1, "unknown_count": 1, "processed_count": 5,
            }
            cur = conn.execute(
                """INSERT INTO batch_extract_link_runs(status, provider, link_type, created_at, finished_at, payload)
                   VALUES ('stopped', 'pix', 'pix', '2026-12-15T20:00:00', '2026-12-15T20:05:00', ?)""",
                (json.dumps(run_payload, ensure_ascii=False),),
            )
            src_run_id = int(cur.lastrowid)
            run_payload["id"] = src_run_id
            conn.execute("UPDATE batch_extract_link_runs SET payload=? WHERE id=?", (json.dumps(run_payload, ensure_ascii=False), src_run_id))
            conn.executemany(
                """INSERT INTO batch_extract_link_items
                   (run_id, account_id, email, status, message, error, completed_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (src_run_id, 1, "plus1@example.test", "succeeded", "提链成功", "", "2026-12-15T20:01:00", "2026-12-15T20:01:00"),
                    (src_run_id, 201, "fail201@example.test", "failed", "PIX ineligible", "PIX ineligible", "2026-12-15T20:02:00", "2026-12-15T20:02:00"),
                    (src_run_id, 202, "skip202@example.test", "skipped", "其他任务占用", "", "2026-12-15T20:03:00", "2026-12-15T20:03:00"),
                    (src_run_id, 203, "cancel203@example.test", "canceled", "用户已停止排队", "", "2026-12-15T20:04:00", "2026-12-15T20:04:00"),
                    (src_run_id, 204, "unk204@example.test", "result_unknown", "等待超时待确认", "等待超时待确认", "2026-12-15T20:02:30", "2026-12-15T20:02:30"),
                ],
            )

        # 1) get_run_detail 拆分 failed 与 skipped_canceled（待确认置顶，失败不混入跳过/取消）
        detail = svc.get_run_detail(src_run_id)
        self.assertEqual(detail["failed_total"], 1)
        self.assertEqual([it["account_id"] for it in detail["failed"]], [201])
        self.assertEqual(detail["skipped_canceled_total"], 3)
        self.assertEqual([it["account_id"] for it in detail["skipped_canceled"]], [204, 203, 202])

        # 2) history_failed 只选 failed(201)，不再包含 skipped/canceled/result_unknown
        p_fail = svc.preview_batch_extract(archived="0", eligibility="all", scope="history_failed", source_run_id=src_run_id)
        self.assertEqual(p_fail["total_count"], 1)

        # 3) history_skipped_canceled 只选 skipped(202) 与 canceled(203)，排除 failed(201) 和 result_unknown(204)
        p_skip = svc.preview_batch_extract(archived="0", eligibility="all", scope="history_skipped_canceled", source_run_id=src_run_id)
        self.assertEqual(p_skip["total_count"], 2)

        # 4) 启动 history_skipped_canceled 实际只执行 202 和 203
        called_ids = []
        def fake_generic(account_id, access_token):
            called_ids.append(account_id)
            return {"ok": True, "status": "success", "link_type": "upi", "job_id": f"r_{account_id}", "result": {"long_url": f"https://upi.test/{account_id}"}}

        with patch.object(cfg, "LINK_PROVIDER", "nerver_upi"), \
                patch.object(svc.link_providers, "active", return_value=svc.link_providers.LinkProvider("nerver_upi", "upi", fake_generic)):
            retry_run, created = svc.start_batch_extract(
                archived="0", eligibility="all", scope="history_skipped_canceled", source_run_id=src_run_id, workers=1,
            )
            self.assertTrue(created)
            retry_final = self._wait_finished(retry_run["id"])
        self.assertCountEqual(called_ids, [202, 203])
        self.assertEqual(retry_final["run"]["succeeded_count"], 2)

        # 5) WebUI 路由支持 skipped_canceled 分页与 history_skipped_canceled 预览
        app = create_app(auth_code="test-auth-code")
        client = app.test_client()
        client.post("/login", data={"auth_code": "test-auth-code", "next": "/"})
        dr = client.get(
            f"/api/accounts/extract-link-batch/{src_run_id}?skipped_canceled_page=1&skipped_canceled_size=2",
            headers={"Accept-Encoding": "identity"},
        )
        self.assertEqual(dr.status_code, 200)
        body = dr.get_json()
        self.assertEqual(body["failed_total"], 1)
        self.assertEqual(body["skipped_canceled_total"], 3)
        self.assertEqual(len(body["skipped_canceled"]), 2)
        pr = client.post(
            "/api/accounts/extract-link-batch/preview",
            json={"archived": "0", "eligibility": "all", "scope": "history_skipped_canceled", "source_run_id": src_run_id},
            headers={"Accept-Encoding": "identity"},
        )
        self.assertEqual(pr.status_code, 200)
        # 202 和 203 刚刚已提链成功，强制 skip_succeeded=True 自动跳过
        self.assertEqual(pr.get_json()["total_count"], 0)
        self.assertEqual(pr.get_json()["skipped_succeeded_count"], 2)

    def test_pix_restart_keeps_running_items_out_of_next_batch(self):
        with patch.multiple(cfg, LINK_PROVIDER="pix", PIX_CDK="EXT-TEST"), patch.object(svc._EXECUTOR, "submit"):
            run, _ = svc.start_batch_extract(workers=1)
            self.addCleanup(svc._ACTIVE_CONTROLS.pop, run["id"], None)
            # PIX 轮询期间，任务明细尚未写入远端 ID。另一个账号仍未开始。
            svc._update_item(run["id"], 1, status="running")
            svc.recover_interrupted_runs()
            detail = svc.get_run_detail(run["id"])["run"]
            self.assertEqual(detail["unknown_count"], 1)
            self.assertEqual(detail["canceled_count"], 1)
            self.assertEqual(db.get_account(1)["extract_link_status"], "result_unknown")
            self.assertEqual(svc.preview_batch_extract()["total_count"], 1)

    def test_webui_routes_export_config_and_relaxed_single_extract(self):
        app = create_app(auth_code="test-auth-code")
        client = app.test_client()
        login = client.post("/login", data={"auth_code": "test-auth-code", "next": "/"})
        self.assertEqual(login.status_code, 302)

        # 主页与旧版页模板均可正常渲染，包含一键提链按钮与弹窗
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        page_html = page.get_data(as_text=True)
        self.assertIn("btnBatchExtractLinks", page_html)
        self.assertIn("extractBatchProgressDialog", page_html)

        with patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": ["UPI"], "blockedEmailDomains": {}}), \
                patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 9, "reservedUses": 1, "allowedPlans": ["chatgptplusplan"]}):
            r = client.get("/api/extract-link/lumen-flow/status")
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["provider"], "lumen_flow")
            self.assertEqual(body["cdk_info"]["remainingUses"], 9)

            vr = client.post("/api/extract-link/lumen-flow/validate-cdk", json={"cdk": "CDK-X"})
            self.assertEqual(vr.status_code, 200)
            self.assertEqual(vr.get_json()["cdk_info"]["remainingUses"], 9)

        # preview endpoint
        pr = client.post(
            "/api/accounts/extract-link-batch/preview",
            json={"archived": "0", "eligibility": "plus_trial", "scope": "all", "skip_succeeded": True},
            headers={"Accept-Encoding": "identity"},
        )
        self.assertEqual(pr.status_code, 200)
        self.assertEqual(pr.get_json()["total_count"], 1)
        self.assertEqual(pr.get_json()["skipped_subscribed_count"], 0)

        # 启动批量任务并导出成功链接
        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 9, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 3, "maxActiveTasks": 50}), \
                patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
                patch.object(lf, "submit_batch", return_value={
                    "total": 1, "accepted": 1, "reused": 0, "rejected": 0, "unknown": 0,
                    "results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": "22222222-2222-2222-2222-222222222222", "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "result": {"paymentArtifact": {"url": "https://pay.test/exported"}}}}],
                }):
            sr = client.post(
                "/api/accounts/extract-link-batch",
                json={"archived": "0", "eligibility": "plus_trial", "scope": "all", "skip_succeeded": True},
                headers={"Accept-Encoding": "identity"},
            )
            self.assertEqual(sr.status_code, 202)
            run_id = sr.get_json()["run"]["id"]
            self._wait_finished(run_id)

        dr = client.get(f"/api/accounts/extract-link-batch/{run_id}", headers={"Accept-Encoding": "identity"})
        self.assertEqual(dr.status_code, 200)
        self.assertEqual(dr.get_json()["succeeded_total"], 1)

        exp_raw = client.get(f"/api/accounts/extract-link-batch/{run_id}/export?format=email_link&raw=1", headers={"Accept-Encoding": "identity"})
        self.assertEqual(exp_raw.status_code, 200)
        self.assertEqual(exp_raw.get_json()["text"].strip(), "plus1@example.test----https://pay.test/exported")

        exp_txt = client.get(f"/api/accounts/extract-link-batch/{run_id}/export?format=links", headers={"Accept-Encoding": "identity"})
        self.assertEqual(exp_txt.status_code, 200)
        self.assertEqual(exp_txt.get_data(as_text=True).strip(), "https://pay.test/exported")

        exp_tok = client.get(f"/api/accounts/extract-link-batch/{run_id}/export?format=tokens&raw=1", headers={"Accept-Encoding": "identity"})
        self.assertEqual(exp_tok.status_code, 200)
        self.assertEqual(exp_tok.headers.get("Cache-Control"), "no-store")
        self.assertEqual(exp_tok.get_json()["text"].strip(), "tok-1")

        exp_cred = client.get(f"/api/accounts/extract-link-batch/{run_id}/export?format=login_credentials&raw=1", headers={"Accept-Encoding": "identity"})
        self.assertEqual(exp_cred.status_code, 200)
        self.assertEqual(exp_cred.headers.get("Cache-Control"), "no-store")
        self.assertEqual(exp_cred.get_json()["text"].strip(), "plus1@example.test---pwd-1---TOTP1")

        # 配置页字段包含 lumen_flow
        from webui import config_editor
        fields_by_key = {f["key"]: f for f in config_editor.get_config()}
        self.assertIn("LUMEN_FLOW_CDK", fields_by_key)
        self.assertIn("lumen_flow", {c["value"] for c in fields_by_key["LINK_PROVIDER"]["choices"]})

        # 单账号提链已放开：非可Plus试用的账号 3（有 AT 且未废）可正常入队；已废账号 5 返回 400
        with patch("core.extract_link_service.enqueue_account_extract", return_value={"accepted": True, "busy": False, "link_type": "ideal"}) as enq:
            ok_resp = client.post("/api/accounts/extract-link", json={"account_id": 3})
            self.assertEqual(ok_resp.status_code, 202)
            enq.assert_called_once()
        bad_dead = client.post("/api/accounts/extract-link", json={"account_id": 5})
        self.assertEqual(bad_dead.status_code, 400)
        bad_no_tok = client.post("/api/accounts/extract-link", json={"account_id": 4})
        self.assertEqual(bad_no_tok.status_code, 400)

    def test_resume_canceled_items_in_place_and_guards(self):
        from contextlib import closing

        payload = {
            "id": 10,
            "status": "stopped",
            "provider": "lumen_flow",
            "provider_label": "Lumen Flow",
            "link_type": "ideal",
            "archived": "0",
            "eligibility": "all",
            "scope": "all",
            "skip_succeeded": True,
            "workers": 3,
            "lumen_options": {
                "api_base": "https://api.int31.space",
                "payment_method": "IDEAL",
                "plan_name": "chatgptplusplan",
                "processing_mode": "auto",
                "checkout_country": "",
                "apply_promotion": "auto",
                "promotion_campaign_id": "",
                "promo_code": "",
                "max_amount_cents": 0,
                "max_concurrent": 0,
                "poll_interval": 2,
                "timeout": 60,
            },
            "created_at": "2026-12-18T10:00:00",
            "finished_at": "2026-12-18T10:05:00",
            "total_count": 5,
            "succeeded_count": 1,
            "failed_count": 1,
            "skipped_count": 1,
            "canceled_count": 1,
            "unknown_count": 1,
            "processed_count": 5,
            "error": "用户已停止",
        }
        with closing(svc._conn()) as conn, conn:
            conn.execute(
                """INSERT INTO batch_extract_link_runs(id, status, provider, link_type, created_at, finished_at, payload)
                   VALUES (10, 'stopped', 'lumen_flow', 'ideal', '2026-12-18T10:00:00', '2026-12-18T10:05:00', ?)""",
                (json.dumps(payload, ensure_ascii=False),),
            )
            conn.executemany(
                """INSERT INTO batch_extract_link_items
                   (run_id, account_id, email, status, remote_task_id, message, error, updated_at, completed_at)
                   VALUES (10, ?, ?, ?, ?, ?, ?, '2026-12-18T10:05:00', '2026-12-18T10:05:00')""",
                [
                    (1, "plus1@example.test", "canceled", "", "用户已停止排队", "用户已停止排队"),
                    (2, "plus2@example.test", "succeeded", "t-ok", "ok", ""),
                    (3, "regular@example.test", "failed", "t-fail", "bad", "bad"),
                    (4, "notoken@example.test", "skipped", "", "skip", ""),
                    (5, "dead@example.test", "result_unknown", "t-unk", "unk", "unk"),
                ],
            )

        app = create_app(auth_code="resume-auth")
        client = app.test_client()
        hdrs = {"X-Auth-Code": "resume-auth", "Accept-Encoding": "identity"}

        d0 = client.get("/api/accounts/extract-link-batch/10", headers=hdrs).get_json()
        self.assertTrue(d0["run"]["can_resume_canceled"])

        # 1) 提链服务不一致时直接返回 400 服务不一致（不先报 PIX CDK 错误）
        with patch.object(cfg, "LINK_PROVIDER", "pix"), patch.object(cfg, "PIX_CDK", ""):
            r_mismatch = client.post("/api/accounts/extract-link-batch/10/resume-canceled", headers=hdrs)
            self.assertEqual(r_mismatch.status_code, 400)
            self.assertIn("不一致", r_mismatch.get_json()["error"])

        # 2) 存在其他进行中任务时返回 409
        with closing(svc._conn()) as conn, conn:
            conn.execute(
                """INSERT INTO batch_extract_link_runs(id, status, provider, link_type, created_at, finished_at, payload)
                   VALUES (11, 'running', 'lumen_flow', 'ideal', '2026-12-18T10:06:00', NULL, ?)""",
                (json.dumps({"id": 11, "status": "running", "provider": "lumen_flow"}),),
            )
        r_conflict = client.post("/api/accounts/extract-link-batch/10/resume-canceled", headers=hdrs)
        self.assertEqual(r_conflict.status_code, 409)
        self.assertFalse(r_conflict.get_json()["ok"])
        with closing(svc._conn()) as conn, conn:
            conn.execute("DELETE FROM batch_extract_link_runs WHERE id=11")

        # 3) 正常原地继续：仅提交 acc1（canceled），其余 4 条状态丝毫不变
        submitted_tokens = []

        def fake_submit_batch(items_arg, **kw):
            submitted_tokens.extend(it["accessToken"] for it in items_arg)
            return {
                "total": len(items_arg), "accepted": len(items_arg), "reused": 0, "rejected": 0, "unknown": 0,
                "results": [{
                    "index": 0, "outcome": "ACCEPTED", "status": 202,
                    "task": {
                        "taskId": "33333333-3333-3333-3333-333333333333",
                        "status": "SUCCEEDED",
                        "paymentMethodType": "IDEAL",
                        "result": {"paymentArtifact": {"url": "https://pay.test/resumed-1"}},
                    },
                }],
            }

        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 5, "reservedUses": 0, "allowedPlans": ["chatgptplusplan"], "maxConcurrent": 3, "maxActiveTasks": 50}), \
             patch.object(lf, "get_service_status", return_value={"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}}), \
             patch.object(lf, "submit_batch", side_effect=fake_submit_batch):
            r_ok = client.post("/api/accounts/extract-link-batch/10/resume-canceled", headers=hdrs)
            self.assertEqual(r_ok.status_code, 202)
            body = r_ok.get_json()
            self.assertEqual(body["resumed_count"], 1)
            self.assertEqual(body["run"]["id"], 10)
            self.assertEqual(body["run"]["resume_count"], 1)
            self.assertEqual(body["run"]["error"], "")
            final = self._wait_finished(10)

        self.assertEqual(submitted_tokens, ["tok-1"])
        self.assertEqual(final["run"]["status"], "completed")
        self.assertEqual(final["run"]["succeeded_count"], 2)
        self.assertEqual(final["run"]["failed_count"], 1)
        self.assertEqual(final["run"]["skipped_count"], 1)
        self.assertEqual(final["run"]["canceled_count"], 0)
        self.assertEqual(final["run"]["unknown_count"], 1)
        self.assertFalse(final["run"]["can_resume_canceled"])
        with closing(svc._conn()) as conn:
            statuses = {int(r["account_id"]): r["status"] for r in conn.execute("SELECT account_id, status FROM batch_extract_link_items WHERE run_id=10").fetchall()}
        self.assertEqual(statuses, {1: "succeeded", 2: "succeeded", 3: "failed", 4: "skipped", 5: "result_unknown"})


if __name__ == "__main__":
    unittest.main()
