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


if __name__ == "__main__":
    unittest.main()
