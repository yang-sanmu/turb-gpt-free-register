import sqlite3
import unittest
from concurrent.futures import Future
from unittest.mock import patch

import test_account_inspection as fixtures
from core import account_inspection_ext as ext, account_inspection_service as service, db
from webui.app import create_app


class AccountInspectionExtTests(unittest.TestCase):
    setUp = fixtures.AccountInspectionTests.setUp

    def update(self, account_id, **values):
        rows = db._load_accounts()
        next(row for row in rows if row["id"] == account_id).update(values)
        db._save_accounts(rows)

    def test_python_and_sql_classifiers_match_real_error_matrix(self):
        email_cases = [
            (
                "RuntimeError: /backend-api/accounts/change_email/begin 返回 403: "
                "{'detail': {'code': 'sensitive_action_cooldown', 'message': 'This email change is on hold for 24 hours to protect your account.', 'param': '1798077807787'}}",
                True,
            ),
            (
                "RuntimeError: /backend-api/accounts/change_email/verify 返回 403: "
                "{'detail': {'code': 'sensitive_action_cooldown', 'message': 'アカウントを保護するため、メールアドレスの変更は24時間保留されています。', 'param': '1798077905490'}}",
                True,
            ),
            (
                "RuntimeError: /backend-api/accounts/change_email/begin 返回 400: "
                "{'detail': {'code': 'email_change_account_too_new', 'message': 'Email changes are not allowed within 24 hours of account creation.'}}",
                True,
            ),
            (
                "ConnectionError: Failed to perform, curl: (7) Failed to connect to chatgpt.com:443 over proxy 127.0.0.1 after 2024 ms",
                False,
            ),
            (
                "QQMailClientError: 等待 ew24aj9h@zhiaojiyun.com 的 OTP 超时（>90s）",
                False,
            ),
            (
                "SSLError: Failed to perform, curl: (35) BoringSSL SSL_connect: Connection closed abruptly",
                False,
            ),
            ("HTTPError: HTTP Error 403: ", False),
            ("", False),
        ]
        plan_cases = [
            ("AT已过期/失效，请手动查活刷新", True),
            ("token 为空", True),
            ("账号缺少 access_token", True),
            ("missing token", True),
            ("invalid token", True),
            ("HTTP 401", True),
            ("RuntimeError: /backend-api/accounts/check 返回 401: Encountered invalidated oauth token", True),
            ("Timeout: Operation timed out after 15401 milliseconds with 0 bytes received", False),
            ("SSLError: Failed to perform, curl: (35) BoringSSL SSL_connect", False),
            ("HTTP 403", False),
            ("HTTP 503", False),
            ("", False),
        ]

        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        ec_sql = ext.email_change_cooldown_sql("err")
        at_sql = ext.plan_at_invalid_sql("err")
        for text, expected in email_cases:
            with self.subTest(kind="email_change", text=text[:80]):
                self.assertEqual(ext.is_email_change_cooldown_24h(text), expected)
                sql_res = bool(conn.execute(f"SELECT ({ec_sql}) FROM (SELECT ? AS err)", (text,)).fetchone()[0])
                self.assertEqual(sql_res, expected)
                cat_key, _ = ext.classify_failure("email_change_failed", text)
                self.assertEqual(cat_key, "cooldown_24h" if expected else "other")
        for text, expected in plan_cases:
            with self.subTest(kind="plan", text=text[:80]):
                self.assertEqual(ext.is_plan_at_invalid(text), expected)
                sql_res = bool(conn.execute(f"SELECT ({at_sql}) FROM (SELECT ? AS err)", (text,)).fetchone()[0])
                self.assertEqual(sql_res, expected)
                cat_key, _ = ext.classify_failure("plan_failed", text)
                self.assertEqual(cat_key, "at_invalid" if expected else "other")

    def test_email_change_category_counts_filter_and_selective_retry(self):
        sel = service._validate_selection(mode="email_change", email_source="cloudflare_domain")[3]
        run, _ = db.create_account_inspection(mode="email_change", selection=sel)
        failures = [
            (1, "RuntimeError: /backend-api/accounts/change_email/begin 返回 403: {'detail': {'code': 'sensitive_action_cooldown', 'message': '24h'}}"),
            (2, "RuntimeError: /backend-api/accounts/change_email/begin 返回 400: {'detail': {'code': 'email_change_account_too_new', 'message': '24h'}}"),
            (3, "SSLError: Failed to perform, curl: (35) Connection closed abruptly"),
            (4, "HTTPError: HTTP Error 403: "),
        ]
        for acc_id, err in failures:
            self.assertTrue(db.save_account_inspection(run, failure={
                "account_id": acc_id,
                "email": db.get_account(acc_id)["email"],
                "status": "email_change_failed",
                "error": err,
                "failed_at": "2026-12-20T10:00:00",
            }))
        run.update(status="completed", processed_count=4, email_change_failed_count=4, failure_count=4)
        db.save_account_inspection(run)

        # 列表接口自动补充 failure_category_counts（不改动原 status）
        listing = db.list_account_inspections()
        item = listing["items"][0]
        self.assertEqual(item["failure_category_counts"], {"cooldown_24h": 2, "other": 2})

        # 失败详情接口返回分类汇总，并支持按 category 过滤
        all_fail = db.list_account_inspection_failures(run["id"])
        self.assertEqual(all_fail["total"], 4)
        self.assertEqual(all_fail["unfiltered_total"], 4)
        self.assertEqual(
            all_fail["category_counts"],
            [
                {"key": "cooldown_24h", "label": "24小时限制", "count": 2},
                {"key": "other", "label": "其他失败", "count": 2},
            ],
        )
        cool_fail = db.list_account_inspection_failures(run["id"], category="cooldown_24h")
        self.assertEqual([r["account_id"] for r in cool_fail["items"]], [1, 2])
        self.assertEqual(cool_fail["total"], 2)
        self.assertEqual({r["failure_category"] for r in cool_fail["items"]}, {"cooldown_24h"})
        other_fail = db.list_account_inspection_failures(run["id"], category="other")
        self.assertEqual([r["account_id"] for r in other_fail["items"]], [3, 4])
        self.assertEqual(other_fail["total"], 2)
        self.assertEqual({r["failure_category"] for r in other_fail["items"]}, {"other"})

        # 历史失败按分类预览与启动：只重试其他失败，排除 24 小时限制
        self.assertEqual(
            service.preview_inspection(
                mode="email_change",
                email_source="cloudflare_domain",
                scope="history_failed",
                source_inspection_id=run["id"],
                failure_category="other",
            )["total_count"],
            2,
        )
        self.assertEqual(
            service.preview_inspection(
                mode="email_change",
                email_source="cloudflare_domain",
                scope="history_failed",
                source_inspection_id=run["id"],
                failure_category="cooldown_24h",
            )["total_count"],
            2,
        )

        # 账号 #3 后来已换绑成功，应自动跳过；启动「仅其他失败」只执行 #4
        self.update(3, email_change_status="success", email_change_completed_at="2026-12-20T12:00:00")
        retry_sel = service._validate_selection(
            mode="email_change",
            email_source="cloudflare_domain",
            scope="history_failed",
            source_inspection_id=run["id"],
            failure_category="other",
        )[3]
        retry_run, _ = db.create_account_inspection(mode="email_change", selection=retry_sel)
        self.assertEqual(retry_run["account_ids"], [4])
        with patch.object(service, "_change_email", return_value={"ok": True}) as change_mock:
            service._run(retry_run)
        self.assertEqual([c.args[0]["id"] for c in change_mock.call_args_list], [4])

        # scope='failed'（最近一次失败）同样支持按 24 小时限制 vs 其他失败筛选
        self.update(1, email_change_status="failed", email_change_error="{'detail': {'code': 'sensitive_action_cooldown'}}")
        self.update(2, email_change_status="failed", email_change_error="Timeout: curl (28)")
        self.update(4, email_change_status="success", email_change_error=None)
        self.assertEqual(
            service.preview_inspection(
                mode="email_change", email_source="cloudflare_domain", scope="failed", failure_category="cooldown_24h"
            )["total_count"],
            1,
        )
        self.assertEqual(
            service.preview_inspection(
                mode="email_change", email_source="cloudflare_domain", scope="failed", failure_category="other"
            )["total_count"],
            1,
        )

    def test_plan_category_counts_and_targeted_at_refresh_vs_other_retry(self):
        run, _ = db.create_account_inspection([1, 2, 3, 4], mode="plan")
        plan_failures = [
            (1, "AT已过期/失效，请手动查活刷新"),
            (2, "token 为空"),
            (3, "SSLError: Failed to perform, curl: (35) Connection closed abruptly"),
            (4, "Timeout: Operation timed out after 15401 milliseconds"),
        ]
        for acc_id, err in plan_failures:
            self.assertTrue(db.save_account_inspection(run, failure={
                "account_id": acc_id,
                "email": db.get_account(acc_id)["email"],
                "status": "plan_failed",
                "error": err,
                "failed_at": "2026-12-20T10:00:00",
            }))
        run.update(status="completed", processed_count=4, plan_failed_count=4, plan_failure_details_count=4, failure_count=4)
        db.save_account_inspection(run)

        # 任务列表自动汇总 AT 失效 vs 其他失败
        listed = db.list_account_inspections()["items"][0]
        self.assertEqual(listed["failure_category_counts"], {"at_invalid": 2, "other": 2})

        # 失败详情分类过滤
        at_details = db.list_account_inspection_failures(run["id"], category="at_invalid")
        self.assertEqual([r["account_id"] for r in at_details["items"]], [1, 2])
        self.assertEqual({r["failure_category"] for r in at_details["items"]}, {"at_invalid"})
        other_details = db.list_account_inspection_failures(run["id"], category="other")
        self.assertEqual([r["account_id"] for r in other_details["items"]], [3, 4])
        self.assertEqual({r["failure_category"] for r in other_details["items"]}, {"other"})

        # 1) 针对该查套餐任务的 AT 失效项单独发起 mode='live'（查活刷新 AT）
        self.assertEqual(
            service.preview_inspection(
                mode="live", scope="history_failed", source_inspection_id=run["id"], failure_category="at_invalid"
            )["total_count"],
            2,
        )
        # 账号 #1 若早于失败时间查过活，仍应纳入刷新；若晚于失败时间已刷新 AT，则跳过
        self.update(1, live_check_status="live", live_check_completed_at="2026-12-19T10:00:00")
        self.assertEqual(
            service.preview_inspection(
                mode="live", scope="history_failed", source_inspection_id=run["id"], failure_category="at_invalid"
            )["total_count"],
            2,
        )
        self.update(1, live_check_status="live", live_check_completed_at="2026-12-20T11:00:00")
        live_sel = service._validate_selection(
            mode="live", scope="history_failed", source_inspection_id=run["id"], failure_category="at_invalid"
        )[3]
        live_run, _ = db.create_account_inspection(mode="live", selection=live_sel)
        self.assertEqual(live_run["account_ids"], [2])
        with patch.object(service, "_check_live", return_value={"ok": True, "plan_result": {"ok": True}}) as live_mock:
            service._run(live_run)
        self.assertEqual([c.args[0]["id"] for c in live_mock.call_args_list], [2])
        self.assertEqual(live_run["live_success_count"], 1)
        self.assertEqual(live_run["plan_success_count"], 1)

        # 2) 仅重试其他失败项（mode='plan', failure_category='other'）不触发查活
        plan_sel = service._validate_selection(
            mode="plan", scope="history_failed", source_inspection_id=run["id"], failure_category="other"
        )[3]
        plan_retry, _ = db.create_account_inspection(mode="plan", selection=plan_sel)
        self.assertEqual(plan_retry["account_ids"], [4, 3])
        with patch.object(service, "_check_plan", return_value={"ok": True}) as plan_mock, \
             patch.object(service, "_check_live") as live_mock:
            service._run(plan_retry)
        live_mock.assert_not_called()
        self.assertEqual({c.args[0]["id"] for c in plan_mock.call_args_list}, {3, 4})

        # 3) mode='live' + scope='failed' + failure_category='plan_at_invalid'（最近一次查套餐 AT 失效）
        self.update(1, plan_check_status="failed", plan_check_error="AT已过期/失效，请手动查活刷新", plan_check_completed_at="2026-12-21T10:00:00")
        self.update(2, plan_check_status="failed", plan_check_error="HTTP 403", plan_check_completed_at="2026-12-21T10:00:00")
        # 账号 #3 缺少 plan 时间戳但曾有旧查活记录，不得被误排除
        self.update(
            3,
            live_check_status="live",
            live_check_completed_at="2026-12-19T10:00:00",
            plan_check_status="failed",
            plan_check_error="token 为空",
            plan_check_completed_at=None,
            plan_checked_at=None,
        )
        # 账号 #4 在套餐失败之后已刷新 AT 成功，应排除
        self.update(
            4,
            live_check_status="live",
            live_check_completed_at="2026-12-21T12:00:00",
            plan_check_status="failed",
            plan_check_error="AT已过期/失效，请手动查活刷新",
            plan_check_completed_at="2026-12-21T10:00:00",
        )
        self.assertEqual(
            service.preview_inspection(mode="live", scope="failed", failure_category="plan_at_invalid")["total_count"],
            2,
        )

    def test_api_category_validation_and_endpoints(self):
        client = create_app(auth_code="ext-test").test_client()
        headers = {"X-Auth-Code": "ext-test", "Accept-Encoding": "identity"}

        run, _ = db.create_account_inspection([1, 2], mode="plan")
        db.save_account_inspection(run, failure={
            "account_id": 1, "email": "valid@example.test", "status": "plan_failed",
            "error": "AT已过期/失效，请手动查活刷新", "failed_at": "2026-12-20T10:00:00",
        })
        db.save_account_inspection(run, failure={
            "account_id": 2, "email": "expired@example.test", "status": "plan_failed",
            "error": "HTTP 403", "failed_at": "2026-12-20T10:00:00",
        })
        run.update(status="completed", processed_count=2, plan_failed_count=2, plan_failure_details_count=2, failure_count=2)
        db.save_account_inspection(run)

        # GET /api/accounts/inspections 返回分类计数
        hist = client.get("/api/accounts/inspections", headers=headers).get_json()
        self.assertEqual(hist["items"][0]["failure_category_counts"], {"at_invalid": 1, "other": 1})

        # GET /api/accounts/inspections/<id>/failures?category=...
        res_at = client.get(f"/api/accounts/inspections/{run['id']}/failures?category=at_invalid", headers=headers)
        self.assertEqual(res_at.status_code, 200)
        body_at = res_at.get_json()
        self.assertEqual(body_at["total"], 1)
        self.assertEqual(body_at["unfiltered_total"], 2)
        self.assertEqual(body_at["items"][0]["account_id"], 1)
        self.assertEqual(body_at["items"][0]["failure_category"], "at_invalid")

        # 无效 category 返回 400（含不支持分类筛选的任务类型）
        self.assertEqual(
            client.get(f"/api/accounts/inspections/{run['id']}/failures?category=cooldown_24h", headers=headers).status_code,
            400,
        )
        self.assertEqual(
            client.get(f"/api/accounts/inspections/{run['id']}/failures?category=bad", headers=headers).status_code,
            400,
        )
        quota_run, _ = db.create_account_inspection([1], mode="quota")
        quota_run.update(status="completed")
        db.save_account_inspection(quota_run)
        self.assertEqual(
            client.get(f"/api/accounts/inspections/{quota_run['id']}/failures?category=other", headers=headers).status_code,
            200,
        )
        totp_run, _ = db.create_account_inspection([1], mode="totp_setup")
        totp_run.update(status="completed")
        db.save_account_inspection(totp_run)
        self.assertEqual(
            client.get(f"/api/accounts/inspections/{totp_run['id']}/failures?category=other", headers=headers).status_code,
            400,
        )

        # POST preview / start 校验 failure_category
        with patch.object(service._EXECUTOR, "submit") as submit:
            for bad_body in (
                {"mode": "plan", "scope": "all", "failure_category": "at_invalid"},
                {"mode": "plan", "scope": "failed", "failure_category": "cooldown_24h"},
                {"mode": "email_change", "email_source": "cloudflare_domain", "scope": "failed", "failure_category": "at_invalid"},
                {"mode": "live", "scope": "failed", "failure_category": "other"},
                {"mode": "live", "scope": "history_failed", "source_inspection_id": run["id"], "failure_category": 123},
            ):
                resp = client.post("/api/accounts/inspections/preview", headers=headers, json=bad_body)
                self.assertEqual(resp.status_code, 400, (bad_body, resp.get_json()))
            submit.assert_not_called()

            ok_prev = client.post("/api/accounts/inspections/preview", headers=headers, json={
                "mode": "live", "scope": "history_failed",
                "source_inspection_id": run["id"], "failure_category": "at_invalid",
            })
            self.assertEqual(ok_prev.status_code, 200)
            self.assertEqual(ok_prev.get_json()["total_count"], 1)

            ok_start = client.post("/api/accounts/inspections", headers=headers, json={
                "mode": "live", "workers": 100, "scope": "history_failed",
                "source_inspection_id": run["id"], "failure_category": "at_invalid",
            })
            self.assertEqual(ok_start.status_code, 202)
            task = ok_start.get_json()["task"]
            self.assertEqual(task["workers"], 100)
            self.assertEqual(task["selection"]["failure_category"], "at_invalid")
            self.assertEqual(submit.call_args.args[1]["account_ids"], [1])

            too_many = client.post("/api/accounts/inspections", headers=headers, json={
                "mode": "plan", "workers": 101,
            })
            self.assertEqual(too_many.status_code, 400)

    def test_stop_and_resume_pending_in_place_inherits_progress_for_plan(self):
        """需求 1：查套餐支持停止排队，取消后在原任务继续剩余项，进度继承、不重复执行已完成项。"""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        client = create_app(auth_code="ext-resume").test_client()
        headers = {"X-Auth-Code": "ext-resume", "Accept-Encoding": "identity"}

        started = threading.Barrier(2)
        release = threading.Event()
        seen_first_round = []

        def fake_plan(account, executor):
            seen_first_round.append(account["id"])
            if len(seen_first_round) <= 1:
                started.wait(timeout=5)
                release.wait(timeout=10)
            return {"ok": True, "eligible_promo_campaigns": {"plus": {"metadata": {"discount": {"percentage": 100}}}}}

        with patch.object(service, "_check_plan", side_effect=fake_plan), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post("/api/accounts/inspections", headers=headers, json={
                "mode": "plan", "workers": 1, "scope": "selected", "account_ids": [1, 2, 3, 4],
            })
            self.assertEqual(resp.status_code, 202)
            task_id = resp.get_json()["task"]["id"]
            try:
                started.wait(timeout=5)
                active = client.get("/api/accounts/inspections", headers=headers).get_json()["active"]
                self.assertEqual(active["id"], task_id)
                self.assertTrue(active["can_stop"])
                self.assertEqual(active["running_count"], 1)
                self.assertEqual(
                    client.post(f"/api/accounts/inspections/{task_id}/stop-queue", headers=headers).status_code,
                    202,
                )
            finally:
                release.set()

        hist = client.get("/api/accounts/inspections", headers=headers).get_json()
        self.assertIsNone(hist["active"])
        stopped = hist["items"][0]
        self.assertEqual(stopped["id"], task_id)
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["processed_count"], 1)
        self.assertEqual(stopped["plan_success_count"], 1)
        self.assertEqual(stopped["cancelled_count"], 3)
        self.assertEqual(stopped["pending_count"], 3)
        self.assertTrue(stopped["can_resume_pending"])

        # 预览继续剩余项
        prev = client.post(
            f"/api/accounts/inspections/{task_id}/continue/preview",
            headers=headers,
            json={"action": "resume_pending"},
        )
        self.assertEqual(prev.status_code, 200)
        prev_body = prev.get_json()
        self.assertEqual(prev_body["total_count"], 3)
        self.assertEqual(prev_body["executable_count"], 3)
        self.assertEqual(prev_body["default_workers"], 1)

        # 在原任务上以 2 线程继续剩余项，仅执行未跑的 3 个
        seen_second_round = []

        def fake_plan_round2(account, executor):
            seen_second_round.append(account["id"])
            return {"ok": True, "eligible_promo_campaigns": {}}

        with patch.object(service, "_check_plan", side_effect=fake_plan_round2), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            cont = client.post(
                f"/api/accounts/inspections/{task_id}/continue",
                headers=headers,
                json={"action": "resume_pending", "workers": 2},
            )
            self.assertEqual(cont.status_code, 202)
            self.assertEqual(cont.get_json()["task"]["id"], task_id)

        self.assertEqual(len(seen_first_round), 1)
        self.assertEqual(len(seen_second_round), 3)
        self.assertEqual(set(seen_first_round) | set(seen_second_round), {1, 2, 3, 4})
        self.assertEqual(set(seen_first_round) & set(seen_second_round), set())

        after = client.get("/api/accounts/inspections", headers=headers).get_json()
        self.assertEqual(after["total"], 1)  # 仍然是同一个任务，未新开任务
        done = after["items"][0]
        self.assertEqual(done["id"], task_id)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["workers"], 2)
        self.assertEqual(done["total_count"], 4)
        self.assertEqual(done["processed_count"], 4)
        self.assertEqual(done["plan_success_count"], 4)
        self.assertEqual(done["cancelled_count"], 0)
        self.assertEqual(done["pending_count"], 0)
        self.assertFalse(done["can_resume_pending"])
        self.assertEqual(done["no_promo_count"], 3)
        self.assertEqual(done["promo_type_counts"], {"plus · 100%优惠": 1})
        self.assertEqual(done["current_round"]["status"], "completed")
        self.assertEqual(done["current_round"]["processed"], 3)

    def test_in_place_retry_updates_counts_reconciles_external_and_keeps_pending(self):
        """需求 2 + 确认 4A/5A：原任务重试实时更新成功/失败计数、同步外部状态、保留未跑项、任务浮至列表最前。"""
        from concurrent.futures import ThreadPoolExecutor

        client = create_app(auth_code="ext-retry").test_client()
        headers = {"X-Auth-Code": "ext-retry", "Accept-Encoding": "identity"}

        # 任务 #1：含 4 个账号，先跑出 1 成功 / 3 失败（模拟外部解决 1 个、重查成功 1 个、重查仍失败 1 个）
        run1, _ = db.create_account_inspection([1, 2, 3, 4], mode="plan", workers=4)
        with patch.object(
            service,
            "_check_plan",
            side_effect=lambda acc, ex: (
                {"ok": True, "eligible_promo_campaigns": {}}
                if acc["id"] == 1
                else {"ok": False, "error": "HTTP 503"}
            ),
        ):
            service._run(run1)

        # 创建一个更新的任务 #2，用于验证 #1 重试后按最近活动时间浮到最前（确认 5A）
        run2, _ = db.create_account_inspection([1], mode="quota", workers=2)
        with patch.object(service, "_check_quota", return_value={"ok": True}):
            service._run(run2)
        before_order = [t["id"] for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"]]
        self.assertEqual(before_order, [run2["id"], run1["id"]])

        # 账号 #2 在外部已手工查套餐成功（晚于 failed_at），应免请求直接转正
        self.update(
            2,
            plan_check_status="success",
            plan_check_completed_at="2099-01-01T00:00:00",
            eligible_promo_campaigns={"go": {"metadata": {"discount": {"percentage": 50}}}},
        )

        prev = client.post(
            f"/api/accounts/inspections/{run1['id']}/continue/preview",
            headers=headers,
            json={"action": "retry_failed", "failure_category": "other"},
        ).get_json()
        self.assertEqual(prev["total_count"], 3)
        self.assertEqual(prev["external_resolved_count"], 1)
        self.assertEqual(prev["executable_count"], 2)

        called_ids = []

        def retry_plan(acc, ex):
            called_ids.append(acc["id"])
            if acc["id"] == 3:
                return {"ok": True, "eligible_promo_campaigns": {}}
            return {"ok": False, "error": "Timeout: still failing"}

        with patch.object(service, "_check_plan", side_effect=retry_plan), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{run1['id']}/continue",
                headers=headers,
                json={"action": "retry_failed", "failure_category": "other", "workers": 2},
            )
            self.assertEqual(resp.status_code, 202)

        # 账号 #2 外部已成功，不发网络请求；仅重查 #3、#4
        self.assertEqual(set(called_ids), {3, 4})

        hist = client.get("/api/accounts/inspections", headers=headers).get_json()
        # 任务总数仍是 2，且 #1 按最近活动时间排在 #2 之前
        self.assertEqual(hist["total"], 2)
        self.assertEqual([t["id"] for t in hist["items"]], [run1["id"], run2["id"]])
        updated = hist["items"][0]
        self.assertEqual(updated["status"], "completed")
        self.assertEqual(updated["processed_count"], 4)
        self.assertEqual(updated["plan_success_count"], 3)  # 1 原成功 + 1 外部转正 + 1 重试成功
        self.assertEqual(updated["plan_failed_count"], 1)   # 3 -> 1
        self.assertEqual(updated["failure_count"], 1)
        self.assertEqual(updated["no_promo_count"], 2)      # #1 + #3
        self.assertEqual(updated["promo_type_counts"], {"go · 50%优惠": 1})
        self.assertEqual(updated["current_round"]["succeeded"], 2)
        self.assertEqual(updated["current_round"]["failed"], 1)

        # 失败详情仅剩 #4，且已覆写为最新报错
        details = client.get(f"/api/accounts/inspections/{run1['id']}/failures", headers=headers).get_json()
        self.assertEqual(details["total"], 1)
        self.assertEqual(details["items"][0]["account_id"], 4)
        self.assertEqual(details["items"][0]["error"], "Timeout: still failing")

    def test_plan_at_refresh_continue_handles_all_four_outcomes(self):
        """需求 3（查套餐）：AT 失效原任务以查询 AT 继续，覆盖 4 种结果并验证已废标废与重归类。"""
        from concurrent.futures import ThreadPoolExecutor

        client = create_app(auth_code="ext-plan-at").test_client()
        headers = {"X-Auth-Code": "ext-plan-at", "Accept-Encoding": "identity"}

        run, _ = db.create_account_inspection([1, 2, 3, 4], mode="plan", workers=30)
        with patch.object(
            service,
            "_check_plan",
            return_value={"ok": False, "error": "AT已过期/失效，请手动查活刷新"},
        ):
            service._run(run)

        # 预览以查询 AT 继续：默认线程建议 min(30, 10) = 10
        prev = client.post(
            f"/api/accounts/inspections/{run['id']}/continue/preview",
            headers=headers,
            json={"action": "at_refresh"},
        ).get_json()
        self.assertEqual(prev["total_count"], 4)
        self.assertEqual(prev["default_workers"], 10)

        # 4 种结果：
        # #1 查 AT 成功 + 查套餐成功
        # #2 查 AT 成功 + 查套餐失败（重归类到其他失败）
        # #3 查 AT 发现已废（账号库标废 + 移出套餐失败单列已废）
        # #4 查 AT 本身失败（归类到查AT失败，不误归为套餐其他失败）
        def fake_live(acc, ex, trigger="one_click_live", force_quota_check=False):
            aid = acc["id"]
            self.assertFalse(force_quota_check)
            if aid == 1:
                return {
                    "ok": True,
                    "status": "live",
                    "access_token": "new-at-1",
                    "plan_result": {"ok": True, "eligible_promo_campaigns": {"plus": {"metadata": {"discount": {"percentage": 100}}}}},
                }
            if aid == 2:
                return {
                    "ok": True,
                    "status": "live",
                    "access_token": "new-at-2",
                    "plan_result": {"ok": False, "error": "HTTP 502 Bad Gateway"},
                }
            if aid == 3:
                return {"ok": False, "status": "deactivated", "error": "account_deactivated"}
            return {"ok": False, "status": "failed", "error": "OTP 收码超时"}

        with patch.object(service, "_check_live", side_effect=fake_live), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{run['id']}/continue",
                headers=headers,
                json={"action": "at_refresh", "workers": 4},
            )
            self.assertEqual(resp.status_code, 202)

        # 账号 #3 已在账号库标记为已废
        self.assertEqual(db.get_account(3)["live_check_status"], "deactivated")

        task = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(task["id"], run["id"])
        self.assertEqual(task["plan_success_count"], 1)         # #1 转正
        self.assertEqual(task["plan_failed_count"], 2)          # 仅剩 #2(其他失败) + #4(查AT失败)，#3 已移出
        self.assertEqual(task["deactivated_found_count"], 1)    # #3 单列已废
        self.assertEqual(task["promo_type_counts"], {"plus · 100%优惠": 1})
        self.assertEqual(
            task["failure_category_counts"],
            {"at_invalid": 0, "at_refresh_failed": 1, "other": 1},
        )
        self.assertEqual(task["retryable_counts"]["at_continue"], 1)
        self.assertEqual(task["retryable_counts"]["other"], 1)
        self.assertEqual(task["current_round"]["succeeded"], 1)
        self.assertEqual(task["current_round"]["deactivated"], 1)
        self.assertEqual(task["current_round"]["reclassified_other"], 1)
        self.assertEqual(
            task["current_round"]["failure_categories"],
            {"other": 1, "at_refresh_failed": 1},
        )

        # 分类查询：#2 在 other，#4 在 at_refresh_failed，#3 在 deactivated
        other_list = client.get(f"/api/accounts/inspections/{run['id']}/failures?category=other", headers=headers).get_json()
        self.assertEqual([r["account_id"] for r in other_list["items"]], [2])
        self.assertEqual(other_list["items"][0]["error"], "HTTP 502 Bad Gateway")

        at_ref_list = client.get(f"/api/accounts/inspections/{run['id']}/failures?category=at_refresh_failed", headers=headers).get_json()
        self.assertEqual([r["account_id"] for r in at_ref_list["items"]], [4])
        self.assertEqual(at_ref_list["items"][0]["status"], "at_refresh_failed")

        deact_list = client.get(f"/api/accounts/inspections/{run['id']}/failures?category=deactivated", headers=headers).get_json()
        self.assertEqual([r["account_id"] for r in deact_list["items"]], [3])

        # 再次点「以查询 AT 继续」只会选中 #4（不会再选中已废的 #3 或已转 other 的 #2）
        prev2 = client.post(
            f"/api/accounts/inspections/{run['id']}/continue/preview",
            headers=headers,
            json={"action": "at_refresh"},
        ).get_json()
        self.assertEqual(prev2["total_count"], 1)
        self.assertEqual(prev2["executable_count"], 1)

    def test_quota_at_refresh_continue_forces_quota_check_and_reclassifies(self):
        """需求 3（查限额）：支持 AT 失效分类、强制同会话查限额（含免费号）、重归类与标废。"""
        from concurrent.futures import ThreadPoolExecutor
        from core import live_check_service, plan_check_service, quota_check_service

        client = create_app(auth_code="ext-quota-at").test_client()
        headers = {"X-Auth-Code": "ext-quota-at", "Accept-Encoding": "identity"}

        # 1) 验证 complete_authenticated_live_check(force_quota_check=True) 对免费号和查套餐失败也必查限额
        acc1 = db.get_account(1)
        with patch.object(db, "update_account_liveness", return_value=True), \
             patch.object(plan_check_service, "check_account_plan_in_session", return_value={"ok": True, "current_plan_type": "free"}), \
             patch.object(quota_check_service, "check_account_quota_in_session", return_value={"ok": True, "quota_type": "5w", "quota_type_label": "5周限"}) as q_mock:
            res_default = live_check_service.complete_authenticated_live_check(
                account_id=1, expected_account={"email": acc1["email"]},
                result={"ok": True, "access_token": "tok"}, session=object(), force_quota_check=False,
            )
            self.assertNotIn("quota_result", res_default)
            q_mock.assert_not_called()

            res_forced = live_check_service.complete_authenticated_live_check(
                account_id=1, expected_account={"email": acc1["email"]},
                result={"ok": True, "access_token": "tok"}, session=object(), force_quota_check=True,
            )
            self.assertTrue(res_forced["quota_result"]["ok"])
            q_mock.assert_called_once()

        # 2) 端到端查限额任务 -> AT 失效分类 -> 原任务以查询 AT 继续
        run, _ = db.create_account_inspection([1, 2, 3, 4], mode="quota", workers=20)
        with patch.object(
            service,
            "_check_quota",
            side_effect=lambda acc, ex: (
                {"ok": False, "error": "AT已过期/失效，请先查活刷新 AT"}
                if acc["id"] in (1, 2, 3)
                else {"ok": False, "error": "HTTP 503"}
            ),
        ):
            service._run(run)

        initial = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(initial["failure_category_counts"], {"at_invalid": 3, "other": 1})

        seen_force_flags = []

        def fake_live(acc, ex, trigger="one_click_live", force_quota_check=False):
            seen_force_flags.append((acc["id"], force_quota_check))
            if acc["id"] == 1:
                return {"ok": True, "status": "live", "quota_result": {"ok": True, "quota_type": "5w"}}
            if acc["id"] == 2:
                return {"ok": True, "status": "live", "quota_result": {"ok": False, "error": "HTTP 504 Timeout"}}
            return {"ok": False, "status": "deactivated", "error": "account_deactivated"}

        with patch.object(service, "_check_live", side_effect=fake_live), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{run['id']}/continue",
                headers=headers,
                json={"action": "at_refresh", "workers": 3},
            )
            self.assertEqual(resp.status_code, 202)

        self.assertEqual(dict(seen_force_flags), {1: True, 2: True, 3: True})
        self.assertEqual(db.get_account(3)["live_check_status"], "deactivated")

        done = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(done["quota_success_count"], 1)
        self.assertEqual(done["quota_failed_count"], 2)  # #2(转其他失败) + #4(原其他失败)
        self.assertEqual(done["deactivated_found_count"], 1)
        self.assertEqual(done["failure_category_counts"], {"at_invalid": 0, "other": 2})
        self.assertEqual(done["current_round"]["failure_categories"], {"other": 1})

    def test_legacy_task_without_items_tracking_rejects_resume_but_allows_retry(self):
        """确认 6：旧任务无逐账号进度记录，不允许 continue pending，但允许原任务重试失败项。"""
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing
        import json

        client = create_app(auth_code="ext-legacy").test_client()
        headers = {"X-Auth-Code": "ext-legacy", "Accept-Encoding": "identity"}

        run, _ = db.create_account_inspection([1], mode="plan", workers=2)
        db.save_account_inspection(run, failure={
            "account_id": 1, "email": "valid@example.test", "status": "plan_failed",
            "error": "HTTP 502", "failed_at": "2026-12-20T10:00:00",
        })
        run.update(status="stopped", processed_count=0, cancelled_count=1, plan_failed_count=1, failure_count=1)
        run.pop("items_tracked", None)
        db.save_account_inspection(run)
        with closing(db._inspection_conn()) as conn, conn:
            conn.execute("DELETE FROM account_inspection_items WHERE inspection_id=?", (run["id"],))
            row = json.loads(conn.execute("SELECT payload FROM account_inspections WHERE id=?", (run["id"],)).fetchone()[0])
            row.pop("items_tracked", None)
            conn.execute("UPDATE account_inspections SET payload=? WHERE id=?", (json.dumps(row, ensure_ascii=False), run["id"]))

        listed = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertFalse(listed["can_resume_pending"])
        self.assertEqual(
            client.post(f"/api/accounts/inspections/{run['id']}/continue/preview", headers=headers, json={"action": "resume_pending"}).status_code,
            400,
        )
        with patch.object(service, "_check_plan", return_value={"ok": True, "eligible_promo_campaigns": {}}), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{run['id']}/continue",
                headers=headers,
                json={"action": "retry_failed", "workers": 1},
            )
            self.assertEqual(resp.status_code, 202)
        after = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(after["plan_success_count"], 1)
        self.assertEqual(after["plan_failed_count"], 0)

    def test_retry_failed_on_stopped_task_preserves_remaining_pending_items(self):
        """任务停在 1 成功 / 1 失败 / 2 待处理：先重试失败项后仍保持 stopped 且剩余 2 待继续。"""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        client = create_app(auth_code="ext-mixed").test_client()
        headers = {"X-Auth-Code": "ext-mixed", "Accept-Encoding": "identity"}

        gate = threading.Event()
        barrier = threading.Barrier(2)
        calls = []

        def first_run_plan(acc, ex):
            calls.append(acc["id"])
            if len(calls) == 2:
                barrier.wait(timeout=5)
                gate.wait(timeout=10)
            return {"ok": len(calls) == 1, "error": "HTTP 502", "eligible_promo_campaigns": {}}

        with patch.object(service, "_check_plan", side_effect=first_run_plan), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post("/api/accounts/inspections", headers=headers, json={
                "mode": "plan", "workers": 1, "scope": "selected", "account_ids": [1, 2, 3, 4],
            })
            task_id = resp.get_json()["task"]["id"]
            try:
                barrier.wait(timeout=5)
                client.post(f"/api/accounts/inspections/{task_id}/stop-queue", headers=headers)
            finally:
                gate.set()

        mid = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(mid["status"], "stopped")
        self.assertEqual(mid["plan_success_count"], 1)
        self.assertEqual(mid["plan_failed_count"], 1)
        self.assertEqual(mid["pending_count"], 2)

        # 先重试失败的 1 个
        with patch.object(service, "_check_plan", return_value={"ok": True, "eligible_promo_campaigns": {}}), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{task_id}/continue",
                headers=headers,
                json={"action": "retry_failed", "workers": 1},
            )
            self.assertEqual(resp.status_code, 202)

        after_retry = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(after_retry["status"], "stopped")  # 还有 2 个 pending 未跑，不能误标 completed
        self.assertEqual(after_retry["plan_success_count"], 2)
        self.assertEqual(after_retry["plan_failed_count"], 0)
        self.assertEqual(after_retry["pending_count"], 2)
        self.assertTrue(after_retry["can_resume_pending"])

        # 再继续剩余 2 个
        with patch.object(service, "_check_plan", return_value={"ok": True, "eligible_promo_campaigns": {}}), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{task_id}/continue",
                headers=headers,
                json={"action": "resume_pending", "workers": 2},
            )
            self.assertEqual(resp.status_code, 202)

        final = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["processed_count"], 4)
        self.assertEqual(final["plan_success_count"], 4)
        self.assertEqual(final["pending_count"], 0)

    def test_email_change_external_success_reconciles_even_when_email_changed(self):
        """换绑邮箱在外部成功导致邮箱变更后，原任务重试仍能识别并转正而非误跳。"""
        from concurrent.futures import ThreadPoolExecutor

        client = create_app(auth_code="ext-ec").test_client()
        headers = {"X-Auth-Code": "ext-ec", "Accept-Encoding": "identity"}

        sel = service._validate_selection(
            mode="email_change", email_source="cloudflare_domain", scope="selected", account_ids=[1, 2]
        )[3]
        run, _ = db.create_account_inspection(mode="email_change", selection=sel)
        with patch.object(service, "_change_email", return_value={"ok": False, "error": "Timeout"}):
            service._run(run)

        # 账号 #1 在外部换绑成功（邮箱已改为 new1@example.test，original_email 保留旧邮箱）
        self.update(
            1,
            original_email="valid@example.test",
            email_history=["valid@example.test"],
            email="new1@example.test",
            email_change_status="success",
            email_change_completed_at="2099-01-01T00:00:00",
        )

        called = []
        with patch.object(service, "_change_email", side_effect=lambda acc, s, ex: (called.append((acc["id"], s["email_source"])), {"ok": True})[1]), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{run['id']}/continue",
                headers=headers,
                json={"action": "retry_failed", "workers": 2, "email_source": "cloudflare_domain"},
            )
            self.assertEqual(resp.status_code, 202)

        self.assertEqual(called, [(2, "cloudflare_domain")])
        done = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(done["email_change_success_count"], 2)
        self.assertEqual(done["email_change_failed_count"], 0)
        self.assertEqual(done["failure_count"], 0)

    def test_review_edge_cases_live_external_plan_fail_and_resume_domain_preview(self):
        """Review 回归：live 外部查活成功但套餐失败不得吞掉套餐失败；换绑 resume 预览准确统计跳过域名；401 不误计重归类。"""
        from concurrent.futures import ThreadPoolExecutor

        client = create_app(auth_code="ext-rev").test_client()
        headers = {"X-Auth-Code": "ext-rev", "Accept-Encoding": "identity"}

        # 1) live 失败项在外部查活成功但查套餐失败：重试时应转为 live_success + plan_failed，不丢失失败明细
        live_run, _ = db.create_account_inspection([1], mode="live", workers=1)
        with patch.object(service, "_check_live", return_value={"ok": False, "status": "failed", "error": "proxy error"}):
            service._run(live_run)
        self.update(
            1,
            live_check_status="live",
            live_check_completed_at="2099-01-01T00:00:00",
            plan_check_status="failed",
            plan_check_completed_at="2099-01-01T00:00:01",
            plan_check_error="HTTP 503 external",
        )
        with patch.object(service, "_check_live") as live_mock, \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{live_run['id']}/continue",
                headers=headers,
                json={"action": "retry_failed", "stage": "live", "workers": 1},
            )
            self.assertEqual(resp.status_code, 202)
        live_mock.assert_not_called()
        after_live = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(after_live["live_success_count"], 1)
        self.assertEqual(after_live["live_failed_count"], 0)
        self.assertEqual(after_live["plan_failed_count"], 1)
        fails = client.get(f"/api/accounts/inspections/{live_run['id']}/failures", headers=headers).get_json()
        self.assertEqual(fails["total"], 1)
        self.assertEqual(fails["items"][0]["status"], "plan_failed")
        self.assertEqual(fails["items"][0]["error"], "HTTP 503 external")

        # 2) plan at_refresh 后若套餐仍返回 HTTP 401，reclassified_other 应为 0（仍属 at_invalid）
        p_run, _ = db.create_account_inspection([2], mode="plan", workers=1)
        with patch.object(service, "_check_plan", return_value={"ok": False, "error": "AT已过期"}):
            service._run(p_run)
        with patch.object(service, "_check_live", return_value={"ok": True, "status": "live", "plan_result": {"ok": False, "error": "HTTP 401"}}), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{p_run['id']}/continue",
                headers=headers,
                json={"action": "at_refresh", "workers": 1},
            )
            self.assertEqual(resp.status_code, 202)
        after_p = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(after_p["current_round"]["reclassified_other"], 0)
        self.assertEqual(after_p["failure_category_counts"]["at_invalid"], 1)

        # 3) email_change resume_pending 预览应识别新勾选的 skip_same_domain
        sel = service._validate_selection(mode="email_change", email_source="cloudflare_domain", scope="selected", account_ids=[1, 2])[3]
        ec_run, _ = db.create_account_inspection(mode="email_change", selection=sel)
        ec_run.update(status="stopped", cancelled_count=2)
        db.save_account_inspection(ec_run)
        prev_ec = client.post(
            f"/api/accounts/inspections/{ec_run['id']}/continue/preview",
            headers=headers,
            json={"action": "resume_pending", "email_source": "cloudflare_domain", "skip_same_domain": True, "email_domains": ["example.test"]},
        ).get_json()
        self.assertEqual(prev_ec["total_count"], 2)
        self.assertEqual(prev_ec["executable_count"], 0)
        self.assertEqual(prev_ec["skipped_count"], 2)

        # 4) 换绑邮箱重试与续跑在 current_round.failure_categories 中实时区分 24小时限制 / 其他失败
        ec_run2, _ = db.create_account_inspection(mode="email_change", selection=sel)
        with patch.object(service, "_change_email", return_value={"ok": False, "error": "Timeout"}):
            service._run(ec_run2)
        with patch.object(
            service,
            "_change_email",
            side_effect=lambda acc, s, ex: (
                {"ok": False, "error": "{'detail': {'code': 'sensitive_action_cooldown'}}"}
                if acc["id"] == 1
                else {"ok": False, "error": "SSLError: connection closed"}
            ),
        ), ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{ec_run2['id']}/continue",
                headers=headers,
                json={"action": "retry_failed", "workers": 1},
            )
            self.assertEqual(resp.status_code, 202)
        after_ec2 = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(after_ec2["current_round"]["failed"], 2)
        self.assertEqual(after_ec2["current_round"]["failure_categories"], {"cooldown_24h": 1, "other": 1})

    def test_list_inspections_mode_tabs_filter_and_counts(self):
        """任务弹窗分类 Tab：按 mode 服务端筛选与分页计数（plan 合并 plan_check，空 mode 归 inspection，非法 mode 返回 400）。"""
        client = create_app(auth_code="ext-tabs").test_client()
        headers = {"X-Auth-Code": "ext-tabs", "Accept-Encoding": "identity"}

        r_plan, _ = db.create_account_inspection([1], mode="plan")
        r_plan.update(status="completed"); db.save_account_inspection(r_plan)
        r_plan_old, _ = db.create_account_inspection([1], mode="plan_check")
        r_plan_old.update(status="completed"); db.save_account_inspection(r_plan_old)
        r_quota, _ = db.create_account_inspection([1], mode="quota")
        r_quota.update(status="completed"); db.save_account_inspection(r_quota)
        r_insp, _ = db.create_account_inspection([1], mode="inspection")
        r_insp.update(status="completed"); db.save_account_inspection(r_insp)

        all_res = client.get("/api/accounts/inspections?page=1", headers=headers).get_json()
        self.assertEqual(all_res["total"], 4)
        self.assertEqual(all_res["mode"], "all")
        self.assertEqual(all_res["mode_counts"]["all"], 4)
        self.assertEqual(all_res["mode_counts"]["plan"], 2)
        self.assertEqual(all_res["mode_counts"]["quota"], 1)
        self.assertEqual(all_res["mode_counts"]["inspection"], 1)
        self.assertEqual(all_res["mode_counts"].get("email_change", 0), 0)

        plan_res = client.get("/api/accounts/inspections?page=1&mode=plan", headers=headers).get_json()
        self.assertEqual(plan_res["total"], 2)
        self.assertEqual(plan_res["mode"], "plan")
        self.assertEqual({t["id"] for t in plan_res["items"]}, {r_plan["id"], r_plan_old["id"]})
        self.assertEqual(plan_res["mode_counts"]["all"], 4)

        ec_res = client.get("/api/accounts/inspections?page=1&mode=email_change", headers=headers).get_json()
        self.assertEqual(ec_res["total"], 0)
        self.assertEqual(ec_res["items"], [])
        self.assertEqual(ec_res["mode_counts"]["plan"], 2)

        bad_res = client.get("/api/accounts/inspections?page=1&mode=invalid_xyz", headers=headers)
        self.assertEqual(bad_res.status_code, 400)

    def test_stop_and_resume_retry_round_inherits_round_progress_and_supports_pre_upgrade_stopped_round(self):
        """停止重试轮次后（含重启 WebUI 或升级前已停的旧轮次如 #141），提供继续按钮并继承本轮进度不重跑已处理项。"""
        import json
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing

        client = create_app(auth_code="ext-resume-round").test_client()
        headers = {"X-Auth-Code": "ext-resume-round", "Accept-Encoding": "identity"}

        # 1) 发起一轮重试，在第 2 个账号处停止排队（共 4 个失败项：跑完 2 个，剩 2 个未跑）
        run, _ = db.create_account_inspection([1, 2, 3, 4], mode="plan", workers=1)
        with patch.object(service, "_check_plan", return_value={"ok": False, "error": "HTTP 503"}):
            service._run(run)

        barrier = threading.Barrier(2)
        gate = threading.Event()
        first_part_ids = []

        def retry_part1(acc, ex):
            first_part_ids.append(acc["id"])
            if len(first_part_ids) == 2:
                barrier.wait(timeout=5)
                gate.wait(timeout=10)
                return {"ok": False, "error": "HTTP 502"}
            return {"ok": True, "eligible_promo_campaigns": {}}

        with patch.object(service, "_check_plan", side_effect=retry_part1), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{run['id']}/continue",
                headers=headers,
                json={"action": "retry_failed", "failure_category": "other", "workers": 1},
            )
            self.assertEqual(resp.status_code, 202)
            try:
                barrier.wait(timeout=5)
                self.assertEqual(
                    client.post(f"/api/accounts/inspections/{run['id']}/stop-queue", headers=headers).status_code,
                    202,
                )
            finally:
                gate.set()

        stopped = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["current_round"]["status"], "stopped")
        self.assertEqual(stopped["current_round"]["processed"], 2)
        self.assertEqual(stopped["current_round"]["total"], 4)
        self.assertEqual(stopped["current_round"]["succeeded"], 1)
        self.assertEqual(stopped["current_round"]["failed"], 1)
        self.assertTrue(stopped["can_resume_round"])
        self.assertEqual(stopped["round_pending_count"], 2)

        # 预览并点击「继续本轮」：应仅执行剩余 2 个，不重跑本轮已失败的那个，且继承原 round=1 与 2/4 进度
        prev = client.post(
            f"/api/accounts/inspections/{run['id']}/continue/preview",
            headers=headers,
            json={"action": "resume_round"},
        ).get_json()
        self.assertEqual(prev["total_count"], 2)
        self.assertEqual(prev["default_workers"], 1)

        second_part_ids = []
        with patch.object(service, "_check_plan", side_effect=lambda acc, ex: (second_part_ids.append(acc["id"]), {"ok": True, "eligible_promo_campaigns": {}})[1]), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp2 = client.post(
                f"/api/accounts/inspections/{run['id']}/continue",
                headers=headers,
                json={"action": "resume_round", "workers": 2},
            )
            self.assertEqual(resp2.status_code, 202)

        self.assertEqual(len(first_part_ids), 2)
        self.assertEqual(len(second_part_ids), 2)
        self.assertEqual(set(first_part_ids) & set(second_part_ids), set())
        self.assertEqual(set(first_part_ids) | set(second_part_ids), {1, 2, 3, 4})

        done = client.get("/api/accounts/inspections", headers=headers).get_json()["items"][0]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["continue_rounds_count"], 1)  # 继承同一轮，未新开轮次
        self.assertEqual(done["current_round"]["round"], 1)
        self.assertEqual(done["current_round"]["total"], 4)
        self.assertEqual(done["current_round"]["processed"], 4)
        self.assertEqual(done["current_round"]["succeeded"], 3)
        self.assertEqual(done["current_round"]["failed"], 1)
        self.assertFalse(done.get("can_resume_round"))
        self.assertEqual(done.get("round_pending_count", 0), 0)
        self.assertEqual(done["plan_success_count"], 3)
        self.assertEqual(done["plan_failed_count"], 1)

        # 2) 模拟升级前已停止的重试轮次（类似真实 #141：无 items_tracked / 无 round_items_tracked，1 条失败在本轮内、2 条失败在本轮开始前）
        legacy_run, _ = db.create_account_inspection([1, 2, 3], mode="plan", workers=5)
        for aid, failed_at, err in (
            (1, "2026-12-24T15:30:00", "HTTP 502 in round"),
            (2, "2026-12-23T08:30:00", "HTTP 503 old"),
            (3, "2026-12-23T08:30:00", "HTTP 503 old"),
        ):
            db.save_account_inspection(legacy_run, failure={
                "account_id": aid, "email": db.get_account(aid)["email"],
                "status": "plan_failed", "error": err, "failed_at": failed_at,
            })
        legacy_run.pop("items_tracked", None)
        legacy_run.pop("pending_count", None)
        legacy_run.update(
            status="stopped", processed_count=3, plan_failed_count=3, failure_count=3,
            continue_rounds_count=2,
            current_round={
                "round": 2, "action": "retry_failed", "label": "重试其他失败",
                "stage": None, "failure_category": "other", "workers": 5,
                "total": 3, "processed": 1, "succeeded": 0, "failed": 1,
                "started_at": "2026-12-24T15:27:56", "finished_at": "2026-12-24T16:15:44", "status": "stopped",
            },
        )
        with closing(db._inspection_conn()) as conn, conn:
            conn.execute("DELETE FROM account_inspection_items WHERE inspection_id=?", (legacy_run["id"],))
            conn.execute("UPDATE account_inspections SET status='stopped', payload=? WHERE id=?",
                         (json.dumps({k: v for k, v in legacy_run.items() if k != "account_ids"}, ensure_ascii=False), legacy_run["id"]))

        listed_legacy = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == legacy_run["id"])
        self.assertTrue(listed_legacy["can_resume_round"])
        self.assertEqual(listed_legacy["round_pending_count"], 2)

        resumed_legacy_ids = []
        with patch.object(service, "_check_plan", side_effect=lambda acc, ex: (resumed_legacy_ids.append(acc["id"]), {"ok": True, "eligible_promo_campaigns": {}})[1]), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp_l = client.post(
                f"/api/accounts/inspections/{legacy_run['id']}/continue",
                headers=headers,
                json={"action": "resume_round", "workers": 5},
            )
            self.assertEqual(resp_l.status_code, 202)
        self.assertEqual(set(resumed_legacy_ids), {2, 3})  # 精确跳过本轮已失败的 #1
        after_legacy = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == legacy_run["id"])
        self.assertEqual(after_legacy["status"], "completed")
        self.assertEqual(after_legacy["current_round"]["processed"], 3)
        self.assertEqual(after_legacy["current_round"]["succeeded"], 2)
        self.assertEqual(after_legacy["current_round"]["failure_categories"], {"other": 1})
        self.assertEqual(after_legacy["plan_success_count"], 2)
        self.assertEqual(after_legacy["plan_failed_count"], 1)

        # 3) 模拟重试轮次运行中被 WebUI 重启中断（recover_interrupted_account_inspections），恢复后同样支持继续执行
        from core import account_inspection_continue_ext as cont_ext

        intr_run, _ = db.create_account_inspection([1, 2], mode="plan", workers=1)
        with patch.object(service, "_check_plan", return_value={"ok": False, "error": "HTTP 503"}):
            service._run(intr_run)
        cont_ext._reopen_inspection_for_continue(intr_run["id"], action="retry_failed", failure_category="other", workers=1)
        recovered = db.recover_interrupted_account_inspections()
        self.assertEqual(recovered, 1)
        listed_intr = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == intr_run["id"])
        self.assertEqual(listed_intr["status"], "interrupted")
        self.assertEqual(listed_intr["current_round"]["status"], "interrupted")
        self.assertTrue(listed_intr["can_resume_round"])
        self.assertEqual(listed_intr["round_pending_count"], 2)

    def test_first_run_and_retry_round_stop_resume_compatibility(self):
        """首次任务停排继续、多次停排继续、首轮停排后先重试再停排（双继续共存）、以及查AT轮次停排继续的完整兼容性。"""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        client = create_app(auth_code="ext-compat").test_client()
        headers = {"X-Auth-Code": "ext-compat", "Accept-Encoding": "identity"}

        # 场景 1：首次任务停排 -> resume_pending 途中再次停排 -> 再次 resume_pending 跑完（4 个账号分 1 + 1 + 2）
        seen_s1 = []

        def run_s1_stop_after_one(barrier, gate):
            count = 0

            def _fn(acc, ex):
                nonlocal count
                seen_s1.append(acc["id"])
                count += 1
                if count == 1:
                    barrier.wait(timeout=5)
                    gate.wait(timeout=10)
                return {"ok": True, "eligible_promo_campaigns": {}}

            return _fn

        b1, g1 = threading.Barrier(2), threading.Event()
        with patch.object(service, "_check_plan", side_effect=run_s1_stop_after_one(b1, g1)), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post("/api/accounts/inspections", headers=headers, json={"mode": "plan", "workers": 1})
            self.assertEqual(resp.status_code, 202)
            tid1 = resp.get_json()["task"]["id"]
            try:
                b1.wait(timeout=5)
                self.assertEqual(client.post(f"/api/accounts/inspections/{tid1}/stop-queue", headers=headers).status_code, 202)
            finally:
                g1.set()

        t1_after_first_stop = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == tid1)
        self.assertEqual(t1_after_first_stop["status"], "stopped")
        self.assertTrue(t1_after_first_stop["can_resume_pending"])
        self.assertFalse(t1_after_first_stop.get("can_resume_round"))
        self.assertEqual(t1_after_first_stop["pending_count"], 3)

        # 第 1 次 resume_pending 跑 1 个后再次停排
        b2, g2 = threading.Barrier(2), threading.Event()
        with patch.object(service, "_check_plan", side_effect=run_s1_stop_after_one(b2, g2)), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(f"/api/accounts/inspections/{tid1}/continue", headers=headers, json={"action": "resume_pending", "workers": 1})
            self.assertEqual(resp.status_code, 202)
            try:
                b2.wait(timeout=5)
                self.assertEqual(client.post(f"/api/accounts/inspections/{tid1}/stop-queue", headers=headers).status_code, 202)
            finally:
                g2.set()

        t1_after_second_stop = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == tid1)
        self.assertEqual(t1_after_second_stop["status"], "stopped")
        self.assertTrue(t1_after_second_stop["can_resume_pending"])
        self.assertFalse(t1_after_second_stop.get("can_resume_round"))
        self.assertEqual(t1_after_second_stop["pending_count"], 2)
        self.assertEqual(t1_after_second_stop["cancelled_count"], 2)

        # 第 2 次 resume_pending 跑完最后 2 个
        with patch.object(service, "_check_plan", side_effect=lambda acc, ex: (seen_s1.append(acc["id"]), {"ok": True, "eligible_promo_campaigns": {}})[1]), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(f"/api/accounts/inspections/{tid1}/continue", headers=headers, json={"action": "resume_pending", "workers": 2})
            self.assertEqual(resp.status_code, 202)

        t1_done = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == tid1)
        self.assertEqual(t1_done["status"], "completed")
        self.assertEqual(t1_done["processed_count"], 4)
        self.assertEqual(t1_done["plan_success_count"], 4)
        self.assertEqual(t1_done["cancelled_count"], 0)
        self.assertFalse(t1_done["can_resume_pending"])
        self.assertEqual(len(seen_s1), 4)
        self.assertEqual(set(seen_s1), {1, 2, 3, 4})

        # 场景 2：首次任务停排（2 失败 + 2 未跑）-> 先点重试失败项并中途停排（双继续共存）-> 先 resume_round 再 resume_pending
        b3, g3 = threading.Barrier(2), threading.Event()
        s2_initial_ids = []

        def s2_first_run(acc, ex):
            s2_initial_ids.append(acc["id"])
            if len(s2_initial_ids) == 2:
                b3.wait(timeout=5)
                g3.wait(timeout=10)
            return {"ok": False, "error": "HTTP 503"}

        with patch.object(service, "_check_plan", side_effect=s2_first_run), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post("/api/accounts/inspections", headers=headers, json={"mode": "plan", "workers": 1})
            self.assertEqual(resp.status_code, 202)
            tid2 = resp.get_json()["task"]["id"]
            try:
                b3.wait(timeout=5)
                self.assertEqual(client.post(f"/api/accounts/inspections/{tid2}/stop-queue", headers=headers).status_code, 202)
            finally:
                g3.set()

        # 先重试 2 个失败项，跑完第 1 个就停排 -> 同时出现 can_resume_round(1) 和 can_resume_pending(2)
        b4, g4 = threading.Barrier(2), threading.Event()
        s2_retry_part1 = []

        def s2_retry_stop(acc, ex):
            s2_retry_part1.append(acc["id"])
            if len(s2_retry_part1) == 1:
                b4.wait(timeout=5)
                g4.wait(timeout=10)
            return {"ok": True, "eligible_promo_campaigns": {}}

        with patch.object(service, "_check_plan", side_effect=s2_retry_stop), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{tid2}/continue",
                headers=headers,
                json={"action": "retry_failed", "failure_category": "other", "workers": 1},
            )
            self.assertEqual(resp.status_code, 202)
            try:
                b4.wait(timeout=5)
                self.assertEqual(client.post(f"/api/accounts/inspections/{tid2}/stop-queue", headers=headers).status_code, 202)
            finally:
                g4.set()

        t2_both = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == tid2)
        self.assertEqual(t2_both["status"], "stopped")
        self.assertTrue(t2_both["can_resume_round"])
        self.assertEqual(t2_both["round_pending_count"], 1)
        self.assertTrue(t2_both["can_resume_pending"])
        self.assertEqual(t2_both["pending_count"], 2)

        # 先继续本轮重试（仅跑剩余 1 个失败项），结束后任务仍保持 stopped 且保留首轮剩余 2 个未跑项
        s2_retry_part2 = []
        with patch.object(service, "_check_plan", side_effect=lambda acc, ex: (s2_retry_part2.append(acc["id"]), {"ok": True, "eligible_promo_campaigns": {}})[1]), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(f"/api/accounts/inspections/{tid2}/continue", headers=headers, json={"action": "resume_round", "workers": 1})
            self.assertEqual(resp.status_code, 202)

        self.assertEqual(len(s2_retry_part2), 1)
        self.assertEqual(set(s2_retry_part1) | set(s2_retry_part2), set(s2_initial_ids))
        t2_after_round = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == tid2)
        self.assertEqual(t2_after_round["status"], "stopped")
        self.assertFalse(t2_after_round.get("can_resume_round"))
        self.assertTrue(t2_after_round["can_resume_pending"])
        self.assertEqual(t2_after_round["pending_count"], 2)
        self.assertEqual(t2_after_round["plan_success_count"], 2)
        self.assertEqual(t2_after_round["plan_failed_count"], 0)

        # 再继续原任务首轮剩余 2 个
        s2_pending_ids = []
        with patch.object(service, "_check_plan", side_effect=lambda acc, ex: (s2_pending_ids.append(acc["id"]), {"ok": True, "eligible_promo_campaigns": {}})[1]), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(f"/api/accounts/inspections/{tid2}/continue", headers=headers, json={"action": "resume_pending", "workers": 2})
            self.assertEqual(resp.status_code, 202)

        self.assertEqual(set(s2_pending_ids), {1, 2, 3, 4} - set(s2_initial_ids))
        t2_done = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == tid2)
        self.assertEqual(t2_done["status"], "completed")
        self.assertEqual(t2_done["processed_count"], 4)
        self.assertEqual(t2_done["plan_success_count"], 4)
        self.assertFalse(t2_done["can_resume_pending"])
        self.assertFalse(t2_done.get("can_resume_round"))

        # 场景 3：以查询 AT 继续（at_refresh，多线程=2）中途停排 -> resume_round 继承本轮线程数继续走 at_refresh 完成剩余项
        at_run, _ = db.create_account_inspection([1, 2, 3, 4], mode="plan", workers=20)
        with patch.object(service, "_check_plan", return_value={"ok": False, "error": "HTTP 401 unauthorized"}):
            service._run(at_run)

        b5, g5 = threading.Barrier(3), threading.Event()
        at_part1 = []
        at_lock = threading.Lock()

        def at_live_part1(acc, ex, **kw):
            with at_lock:
                at_part1.append(acc["id"])
            b5.wait(timeout=5)
            g5.wait(timeout=10)
            return {"ok": True, "status": "live", "plan_result": {"ok": True, "eligible_promo_campaigns": {}}}

        with patch.object(service, "_check_live", side_effect=at_live_part1), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{at_run['id']}/continue",
                headers=headers,
                json={"action": "at_refresh", "failure_category": "at_continue", "workers": 2},
            )
            self.assertEqual(resp.status_code, 202)
            try:
                b5.wait(timeout=5)
                self.assertEqual(client.post(f"/api/accounts/inspections/{at_run['id']}/stop-queue", headers=headers).status_code, 202)
            finally:
                g5.set()

        prev_resp = client.post(
            f"/api/accounts/inspections/{at_run['id']}/continue/preview",
            headers=headers,
            json={"action": "resume_round"},
        )
        self.assertEqual(prev_resp.status_code, 200)
        prev_at = prev_resp.get_json()
        self.assertEqual(prev_at["total_count"], 2)
        self.assertEqual(prev_at["default_workers"], 2)

        at_part2 = []
        with patch.object(service, "_check_live", side_effect=lambda acc, ex, **kw: (at_part2.append(acc["id"]), {"ok": True, "status": "live", "plan_result": {"ok": True, "eligible_promo_campaigns": {}}})[1]), \
             ThreadPoolExecutor(1) as executor, patch.object(service, "_EXECUTOR", executor):
            resp = client.post(
                f"/api/accounts/inspections/{at_run['id']}/continue",
                headers=headers,
                json={"action": "resume_round", "workers": 2},
            )
            self.assertEqual(resp.status_code, 202)

        self.assertEqual(len(at_part1), 2)
        self.assertEqual(len(at_part2), 2)
        self.assertEqual(set(at_part1) & set(at_part2), set())
        self.assertEqual(set(at_part1) | set(at_part2), {1, 2, 3, 4})
        at_done = next(t for t in client.get("/api/accounts/inspections", headers=headers).get_json()["items"] if t["id"] == at_run["id"])
        self.assertEqual(at_done["status"], "completed")
        self.assertEqual(at_done["current_round"]["action"], "at_refresh")
        self.assertEqual(at_done["current_round"]["processed"], 4)
        self.assertEqual(at_done["current_round"]["succeeded"], 4)
        self.assertEqual(at_done["plan_success_count"], 4)
        self.assertEqual(at_done["plan_failed_count"], 0)


if __name__ == "__main__":
    unittest.main()
