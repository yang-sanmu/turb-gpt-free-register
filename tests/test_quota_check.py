# -*- coding: utf-8 -*-
import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from config import proxy as proxy_cfg
from core import batch_extract_link_service as batch_svc
from core import chatgpt_quota, db, quota_check_service as quota_svc
from webui.app import _compact_account_for_list, create_app


def _make_jwt(plan_type: str = "free", account_id: str = "acc-123", exp: int = 4102444800) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {
                "exp": exp,
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": account_id,
                    "chatgpt_plan_type": plan_type,
                    "chatgpt_user_id": "user-123",
                },
                "https://api.openai.com/profile": {"email": "u@example.test"},
            }
        ).encode()
    ).decode().rstrip("=")
    return f"{header}.{payload}.sig"


class QuotaParsingAndRoutingTests(unittest.TestCase):
    def test_classify_three_quota_types(self):
        # 1. 5小时+周限
        self.assertEqual(chatgpt_quota.classify_quota_type(18000, 604800), ("5h_weekly", "5小时+周限"))
        self.assertEqual(chatgpt_quota.classify_quota_type(604800, 18000), ("5h_weekly", "5小时+周限"))
        # 2. 周限
        self.assertEqual(chatgpt_quota.classify_quota_type(604800, None), ("weekly", "周限"))
        # 3. 5周限（实测免费账号返回 2592000s=30天，以及 3024000s=35天）
        self.assertEqual(chatgpt_quota.classify_quota_type(2592000, None), ("5w", "5周限"))
        self.assertEqual(chatgpt_quota.classify_quota_type(3024000, None), ("5w", "5周限"))
        # 兜底
        self.assertEqual(chatgpt_quota.classify_quota_type(None, None), ("unknown", "未知限额"))

    def test_parse_wham_usage_free_and_plus_samples(self):
        free_payload = {
            "user_id": "user-1",
            "account_id": "acc-free",
            "email": "free@example.test",
            "plan_type": "free",
            "rate_limit": {
                "allowed": True,
                "limit_reached": False,
                "primary_window": {
                    "used_percent": 0,
                    "limit_window_seconds": 2592000,
                    "reset_after_seconds": 2592000,
                    "reset_at": 1799305105,
                },
                "secondary_window": None,
            },
        }
        parsed_free = chatgpt_quota.parse_wham_usage(free_payload, token=_make_jwt("free", "acc-free"))
        self.assertTrue(parsed_free["ok"])
        self.assertEqual(parsed_free["quota_plan_type"], "free")
        self.assertEqual(parsed_free["quota_type"], "5w")
        self.assertEqual(parsed_free["quota_type_label"], "5周限")
        self.assertEqual(parsed_free["quota_primary_window_seconds"], 2592000)
        self.assertIsNone(parsed_free["quota_secondary_window_seconds"])
        self.assertIn("30天/5周", parsed_free["quota_window_summary"])

        plus_5h_weekly = {
            "plan_type": "plus",
            "rate_limit": {
                "allowed": True,
                "limit_reached": False,
                "primary_window": {"used_percent": 15, "limit_window_seconds": 18000, "reset_at": 1799305105},
                "secondary_window": {"used_percent": 40, "limit_window_seconds": 604800, "reset_at": 1799905105},
            },
        }
        parsed_5h = chatgpt_quota.parse_wham_usage(plus_5h_weekly, token=_make_jwt("plus", "acc-plus"))
        self.assertEqual(parsed_5h["quota_plan_type"], "plus")
        self.assertEqual(parsed_5h["quota_type"], "5h_weekly")
        self.assertEqual(parsed_5h["quota_type_label"], "5小时+周限")
        self.assertEqual(parsed_5h["quota_primary_used_percent"], 15)
        self.assertEqual(parsed_5h["quota_secondary_used_percent"], 40)

        plus_weekly_only = {
            "plan_type": "plus",
            "rate_limit": {
                "allowed": True,
                "limit_reached": False,
                "primary_window": {"used_percent": 9, "limit_window_seconds": 604800, "reset_at": 1799905105},
                "secondary_window": None,
            },
        }
        parsed_w = chatgpt_quota.parse_wham_usage(plus_weekly_only)
        self.assertEqual(parsed_w["quota_plan_type"], "plus")
        self.assertEqual(parsed_w["quota_type"], "weekly")
        self.assertEqual(parsed_w["quota_type_label"], "周限")

    def test_route_uses_proxy_pool_and_ignores_plan_agent_proxy(self):
        with patch.multiple(
            proxy_cfg,
            PROXY_POOL=["socks5://127.0.0.1:7897"],
            PROXY_POOL_UPSTREAM_PROXY="",
            PLAN_CHECK_PROXY=["http://user:pass@agent-pool.example:9999"],
            PLAN_CHECK_PROXY_MODE="proxy",
            PLAN_CHECK_UPSTREAM_PROXY="http://127.0.0.1:8888",
        ):
            route = chatgpt_quota.resolve_quota_check_route()
            self.assertEqual(route["proxy"], "socks5://127.0.0.1:7897")
            self.assertEqual(route["upstream_proxy"], "")
            self.assertEqual(route["network_route"], "proxy")
            self.assertEqual(route["proxy_mode"], "proxy_pool")

        # PROXY_POOL 为空时即使配置了 PLAN_CHECK_PROXY 也绝不使用后者
        with patch.multiple(
            proxy_cfg,
            PROXY_POOL=[],
            PROXY_POOL_UPSTREAM_PROXY="",
            PLAN_CHECK_PROXY=["http://agent-pool.example:9999"],
            PLAN_CHECK_PROXY_MODE="proxy",
        ):
            route = chatgpt_quota.resolve_quota_check_route()
            self.assertEqual(route["proxy"], "")
            self.assertEqual(route["network_route"], "direct")

        # PROXY_POOL_UPSTREAM_PROXY 配置时走 proxy_chain
        with patch.multiple(
            proxy_cfg,
            PROXY_POOL=["http://exit.example:8080"],
            PROXY_POOL_UPSTREAM_PROXY="http://127.0.0.1:7897",
            PLAN_CHECK_PROXY=["http://agent-pool.example:9999"],
        ):
            route = chatgpt_quota.resolve_quota_check_route()
            self.assertEqual(route["proxy"], "http://exit.example:8080")
            self.assertEqual(route["upstream_proxy"], "http://127.0.0.1:7897")
            self.assertEqual(route["network_route"], "proxy_chain")


class QuotaCheckServiceAndRoutesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        tok1 = _make_jwt("plus", "acc-1")
        tok2 = _make_jwt("free", "acc-2")
        accounts = [
            {
                "id": 1,
                "email": "plus1@example.test",
                "access_token": tok1,
                "current_plan_type": "free",
                "plan_type": "free",
                "plan_check_status": "success",
                "plan_check_ok": True,
                "eligible_promo_campaigns": {"plus": {"id": "p1"}},
            },
            {
                "id": 2,
                "email": "free2@example.test",
                "access_token": tok2,
                "current_plan_type": "free",
                "plan_type": "free",
            },
            {
                "id": 3,
                "email": "notok3@example.test",
                "access_token": "",
                "current_plan_type": "free",
            },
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
        batch_svc._reset_schema_cache()
        self.addCleanup(batch_svc._reset_schema_cache)

    def _wait_quota_done(self, account_ids, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snaps = quota_svc.get_accounts_quota_snapshot(account_ids)
            if all(snaps.get(aid, {}).get("quota_check_status") in ("success", "failed") for aid in account_ids):
                return snaps
            time.sleep(0.03)
        raise AssertionError(f"quota checks did not finish within {timeout}s")

    def test_quota_update_isolated_from_plan_and_preserves_last_success(self):
        fake_ok = {
            "ok": True,
            "checked_at": "2026-12-08T15:00:00",
            "http_status": 200,
            "quota_plan_type": "plus",
            "quota_type": "weekly",
            "quota_type_label": "周限",
            "quota_allowed": True,
            "quota_limit_reached": False,
            "quota_primary_window_seconds": 604800,
            "quota_primary_used_percent": 12,
            "quota_window_summary": "主窗口: 7天(周) / 已用12%",
            "network_route": "proxy",
            "proxy_used": "socks5://127.0.0.1:7897",
        }
        with patch.object(quota_svc, "check_account_quota", return_value=fake_ok), \
             patch.object(quota_svc, "_wait_for_rate_slot", return_value=None):
            queued = quota_svc.enqueue_account_quota_check(
                account_id=1,
                email="plus1@example.test",
                access_token=db.get_account(1)["access_token"],
                trigger="manual",
                return_future=True,
            )
            self.assertTrue(queued["accepted"])
            queued["future"].result(timeout=5)

        acc = db.get_account(1)
        # 查限额字段正确写入
        self.assertEqual(acc["quota_check_status"], "success")
        self.assertEqual(acc["quota_type"], "weekly")
        self.assertEqual(acc["quota_type_label"], "周限")
        self.assertEqual(acc["quota_plan_type"], "plus")
        # 不干扰原有查套餐字段
        self.assertEqual(acc["current_plan_type"], "free")
        self.assertEqual(acc["plan_check_status"], "success")
        self.assertEqual(acc["eligible_promo_campaigns"], {"plus": {"id": "p1"}})

        # 列表精简字段和状态快照包含 quota_* 字段
        compact = _compact_account_for_list(acc)
        self.assertEqual(compact["quota_type_label"], "周限")
        self.assertEqual(compact["quota_plan_type"], "plus")

        snap_before = db.list_account_plan_check_statuses()
        acc1_snap = next(it for it in snap_before["items"] if it["id"] == 1)
        self.assertEqual(acc1_snap["quota_type_label"], "周限")

        # 再次查询失败时，保留上一次成功的限额类型
        fake_fail = {"ok": False, "checked_at": "2026-12-08T15:05:00", "http_status": 401, "error": "AT已过期/失效，请先查活刷新 AT"}
        with patch.object(quota_svc, "check_account_quota", return_value=fake_fail), \
             patch.object(quota_svc, "_wait_for_rate_slot", return_value=None):
            q2 = quota_svc.enqueue_account_quota_check(
                account_id=1,
                email="plus1@example.test",
                access_token=db.get_account(1)["access_token"],
                trigger="manual",
                return_future=True,
            )
            q2["future"].result(timeout=5)

        acc_after = db.get_account(1)
        self.assertEqual(acc_after["quota_check_status"], "failed")
        self.assertEqual(acc_after["quota_check_error"], "AT已过期/失效，请先查活刷新 AT")
        self.assertEqual(acc_after["quota_type_label"], "周限")
        self.assertEqual(acc_after["quota_plan_type"], "plus")
        snap_after = db.list_account_plan_check_statuses()
        self.assertNotEqual(snap_before["revision"], snap_after["revision"])

    def test_recover_interrupted_quota_checks(self):
        self.assertTrue(quota_svc.claim_account_quota_check(acc_id=1, trigger="manual", run_id="r1"))
        self.assertTrue(quota_svc.claim_account_quota_check(acc_id=2, trigger="manual", run_id="r2"))
        self.assertTrue(quota_svc.mark_account_quota_check_running(2, run_id="r2"))

        recovered = quota_svc.recover_interrupted_quota_checks()
        self.assertEqual(recovered, 2)
        self.assertEqual(db.get_account(1)["quota_check_status"], "failed")
        self.assertEqual(db.get_account(2)["quota_check_status"], "failed")
        self.assertEqual(quota_svc.recover_interrupted_quota_checks(), 0)

    def test_webui_routes_and_batch_extract_enrichment(self):
        # 构造一条包含账号 1 和 2 的已成功一键提链记录
        conn = batch_svc._conn()
        try:
            with conn:
                conn.execute(
                    """INSERT INTO batch_extract_link_runs (id, status, provider, link_type, created_at, payload)
                       VALUES (10, 'completed', 'lumen_flow', 'ideal', '2026-12-08T14:00:00', ?)""",
                    (json.dumps({"id": 10, "status": "completed", "provider": "lumen_flow", "link_type": "ideal", "succeeded_count": 2}),),
                )
                conn.execute(
                    """INSERT INTO batch_extract_link_items
                       (run_id, account_id, email, status, link_type, long_url, completed_at, updated_at)
                       VALUES
                       (10, 1, 'plus1@example.test', 'succeeded', 'ideal', 'https://pay.test/1', '2026-12-08T14:01:00', '2026-12-08T14:01:00'),
                       (10, 2, 'free2@example.test', 'succeeded', 'ideal', 'https://pay.test/2', '2026-12-08T14:02:00', '2026-12-08T14:02:00')"""
                )
        finally:
            conn.close()

        def fake_check(token, **kwargs):
            claims = chatgpt_quota.token_claims(token)
            if claims.get("account_id") == "acc-1":
                return {
                    "ok": True,
                    "checked_at": "2026-12-08T15:10:00",
                    "http_status": 200,
                    "quota_plan_type": "plus",
                    "quota_type": "5h_weekly",
                    "quota_type_label": "5小时+周限",
                    "quota_window_summary": "主窗口: 5小时 / 已用0%；次窗口: 7天(周) / 已用0%",
                    "network_route": "proxy",
                    "proxy_used": "socks5://127.0.0.1:7897",
                }
            return {
                "ok": True,
                "checked_at": "2026-12-08T15:10:01",
                "http_status": 200,
                "quota_plan_type": "free",
                "quota_type": "5w",
                "quota_type_label": "5周限",
                "quota_window_summary": "主窗口: 30天/5周 / 已用0%",
                "network_route": "proxy",
                "proxy_used": "socks5://127.0.0.1:7897",
            }

        app = create_app(auth_code="test-auth-code")
        client = app.test_client()
        login = client.post("/login", data={"auth_code": "test-auth-code", "next": "/"})
        self.assertEqual(login.status_code, 302)

        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        page_html = page.get_data(as_text=True)
        self.assertIn("btnCheckSelectedQuotasV2", page_html)
        self.assertIn("ebBtnCheckAllQuota", page_html)

        # 单账号缺 token 返回 400
        resp_no_tok = client.post("/api/accounts/check-quota", json={"account_id": 3})
        self.assertEqual(resp_no_tok.status_code, 400)

        # 账号页批量查限额（跳过 3 号无 token）
        with patch.object(quota_svc, "check_account_quota", side_effect=fake_check), \
             patch.object(quota_svc, "_wait_for_rate_slot", return_value=None):
            resp_bulk = client.post("/api/accounts/check-quota-bulk", json={"account_ids": [1, 3, 999]})
            self.assertEqual(resp_bulk.status_code, 202)
            body = resp_bulk.get_json()
            self.assertEqual(body["started_count"], 1)
            self.assertEqual(body["skipped_count"], 2)
            self._wait_quota_done([1])

            # 提链成功页批量查限额（查该任务全部成功项：1 和 2）
            resp_batch = client.post("/api/accounts/extract-link-batch/10/check-quota", json={})
            self.assertEqual(resp_batch.status_code, 202)
            self.assertEqual(resp_batch.get_json()["started_count"], 2)
            self._wait_quota_done([1, 2])

        # 查询提链详情：succeeded 自动附带 quota_plan_type 与 quota_type_label
        detail_resp = client.get("/api/accounts/extract-link-batch/10", headers={"Accept-Encoding": "identity"})
        self.assertEqual(detail_resp.status_code, 200)
        succ_by_id = {it["account_id"]: it for it in detail_resp.get_json()["succeeded"]}
        self.assertEqual(succ_by_id[1]["quota_plan_type"], "plus")
        self.assertEqual(succ_by_id[1]["quota_type_label"], "5小时+周限")
        self.assertEqual(succ_by_id[2]["quota_plan_type"], "free")
        self.assertEqual(succ_by_id[2]["quota_type_label"], "5周限")

        # 轻量轮询接口 /api/accounts/quota-status
        status_resp = client.get("/api/accounts/quota-status?run_id=10", headers={"Accept-Encoding": "identity"})
        self.assertEqual(status_resp.status_code, 200)
        status_body = status_resp.get_json()
        self.assertEqual(status_body["active_count"], 0)
        self.assertEqual(status_body["items"]["1"]["quota_type"], "5h_weekly")
        self.assertEqual(status_body["items"]["2"]["quota_type"], "5w")


if __name__ == "__main__":
    unittest.main()
