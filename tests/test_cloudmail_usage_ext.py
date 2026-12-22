# -*- coding: utf-8 -*-
"""Cloud Mail / OTP Gateway（Cloudflare 免费额度）用量监控后端与 WebUI 路由测试。"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from config import cloudmail_usage as usage_cfg
from config import env_loader
from core import cloudmail_usage_ext as usage_ext
from webui.app import create_app


_VALID_ACC_1 = "0123456789abcdef0123456789abcdef"
_VALID_ACC_2 = "fedcba9876543210fedcba9876543210"
_FAKE_TOKEN_1 = "cf_secret_token_alpha_1234567890"
_FAKE_TOKEN_2 = "cf_secret_token_beta_0987654321"


def _mock_response(status_code: int = 200, payload: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if payload is None:
        resp.json.side_effect = ValueError("not json")
    else:
        resp.json.return_value = payload
    return resp


def _sample_graphql_payload(
    *,
    rows_written: int = 12_500,
    rows_read: int = 250_000,
    db_bytes: int = 12_345_678,
    worker_reqs: int = 4_200,
    worker_subreqs: int = 800,
    worker_errors: int = 1,
    script_name: str = "cloud-mail",
    kv_read: int = 500,
    kv_write: int = 120,
    kv_delete: int = 10,
    kv_list: int = 25,
    do_reqs: int = 300,
    do_rows_written: int = 200,
    do_rows_read: int = 400,
    do_bytes: int = 1_048_576,
) -> dict:
    return {
        "data": {
            "viewer": {
                "accounts": [
                    {
                        "d1AnalyticsAdaptiveGroups": [
                            {
                                "sum": {
                                    "rowsRead": rows_read,
                                    "rowsWritten": rows_written,
                                    "readQueries": 1200,
                                    "writeQueries": 350,
                                },
                                "dimensions": {"databaseId": "db-1"},
                            }
                        ],
                        "d1StorageAdaptiveGroups": [
                            {"max": {"databaseSizeBytes": db_bytes}, "dimensions": {"databaseId": "db-1"}}
                        ],
                        "workersInvocationsAdaptive": [
                            {
                                "sum": {
                                    "requests": worker_reqs,
                                    "subrequests": worker_subreqs,
                                    "errors": worker_errors,
                                },
                                "dimensions": {"scriptName": script_name},
                            }
                        ],
                        "kvOperationsAdaptiveGroups": [
                            {"sum": {"requests": kv_read}, "dimensions": {"actionType": "read"}},
                            {"sum": {"requests": kv_write}, "dimensions": {"actionType": "write"}},
                            {"sum": {"requests": kv_delete}, "dimensions": {"actionType": "delete"}},
                            {"sum": {"requests": kv_list}, "dimensions": {"actionType": "list"}},
                        ],
                        "durableObjectsInvocationsAdaptiveGroups": [
                            {"sum": {"requests": do_reqs, "errors": 0}}
                        ],
                        "durableObjectsPeriodicGroups": [
                            {"sum": {"rowsRead": do_rows_read, "rowsWritten": do_rows_written}}
                        ],
                        "durableObjectsSqlStorageGroups": [
                            {"max": {"storedBytes": do_bytes}}
                        ],
                    }
                ]
            }
        },
        "errors": None,
    }


class CloudMailUsageExtTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._tmp_env = Path(self._tmpdir.name) / ".env"
        self._tmp_env.write_text("", encoding="utf-8")
        self._orig_env_path = env_loader._ENV_PATH
        self._orig_env_backup = {k: os.environ.get(k) for k in usage_cfg._ENV_SCHEMA}
        for k in usage_cfg._ENV_SCHEMA:
            os.environ.pop(k, None)
        env_loader._ENV_PATH = self._tmp_env
        usage_cfg.reload()
        usage_ext.clear_cache()

    def tearDown(self) -> None:
        usage_ext.clear_cache()
        env_loader._ENV_PATH = self._orig_env_path
        for k, v in self._orig_env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        usage_cfg.reload()
        self._tmpdir.cleanup()

    def test_validation_rules(self) -> None:
        self.assertEqual(usage_ext.validate_account_id(_VALID_ACC_1.upper()), _VALID_ACC_1)
        self.assertEqual(usage_ext.validate_account_id(""), "")
        with self.assertRaises(usage_ext.CloudMailUsageError):
            usage_ext.validate_account_id("not-a-hex-id")
        with self.assertRaises(usage_ext.CloudMailUsageError):
            usage_ext.validate_api_token("short")
        with self.assertRaises(usage_ext.CloudMailUsageError):
            usage_ext.validate_api_token("has space inside token 12345")
        self.assertEqual(usage_ext.validate_proxy_url("http://127.0.0.1:7897"), "http://127.0.0.1:7897")
        with self.assertRaises(usage_ext.CloudMailUsageError):
            usage_ext.validate_proxy_url("ftp://127.0.0.1:21")

    def test_parse_multi_db_and_thresholds(self) -> None:
        raw_node = _sample_graphql_payload(rows_written=85_000, rows_read=4_500_000, kv_write=1_050)["data"]["viewer"]["accounts"][0]
        # 追加第二个 D1 库，验证跨库求和（analytics 累加、storage 按 databaseId 取 max 后再累加）
        raw_node["d1AnalyticsAdaptiveGroups"].append({
            "sum": {"rowsRead": 500_000, "rowsWritten": 5_000, "readQueries": 50, "writeQueries": 10},
            "dimensions": {"databaseId": "db-2"},
        })
        raw_node["d1StorageAdaptiveGroups"].extend([
            {"max": {"databaseSizeBytes": 20_000_000}, "dimensions": {"databaseId": "db-1"}},
            {"max": {"databaseSizeBytes": 5_000_000}, "dimensions": {"databaseId": "db-2"}},
        ])
        parsed = usage_ext._parse_account_graphql_node(
            raw_node, slot="cloudmail", warn_percent=80, critical_percent=90
        )
        m = parsed["metrics"]
        self.assertEqual(m["d1_rows_written"]["used"], 90_000)
        self.assertEqual(m["d1_rows_written"]["percent"], 90.0)
        self.assertEqual(m["d1_rows_written"]["status"], "critical")
        self.assertEqual(m["d1_rows_read"]["used"], 5_000_000)
        self.assertEqual(m["d1_rows_read"]["status"], "exhausted")
        self.assertEqual(m["d1_storage_bytes"]["used"], 25_000_000)
        self.assertEqual(m["kv_writes"]["used"], 1_050)
        self.assertEqual(m["kv_writes"]["percent"], 105.0)
        self.assertEqual(m["kv_writes"]["status"], "exhausted")
        self.assertEqual(parsed["status"], "exhausted")
        self.assertEqual(parsed["peak_metric_key"], "kv_writes")

    def test_near_limit_rounding_does_not_false_exhaust(self) -> None:
        # 99,960 / 100,000 = 99.96%，四舍五入不应误报为 100.0% 已打穿，应显示 99.9% + critical
        raw_node = _sample_graphql_payload(rows_written=99_960, rows_read=0, kv_write=0)["data"]["viewer"]["accounts"][0]
        parsed = usage_ext._parse_account_graphql_node(
            raw_node, slot="cloudmail", warn_percent=80, critical_percent=90
        )
        d1w = parsed["metrics"]["d1_rows_written"]
        self.assertEqual(d1w["remaining"], 40)
        self.assertEqual(d1w["percent"], 99.9)
        self.assertEqual(d1w["status"], "critical")
        self.assertEqual(parsed["status"], "critical")

        # 真正达到 100,000 才判为 exhausted
        raw_full = _sample_graphql_payload(rows_written=100_000, rows_read=0, kv_write=0)["data"]["viewer"]["accounts"][0]
        parsed_full = usage_ext._parse_account_graphql_node(
            raw_full, slot="cloudmail", warn_percent=80, critical_percent=90
        )
        self.assertEqual(parsed_full["metrics"]["d1_rows_written"]["percent"], 100.0)
        self.assertEqual(parsed_full["metrics"]["d1_rows_written"]["status"], "exhausted")

    def test_strict_config_validation_and_null_test_payload(self) -> None:
        with self.assertRaises(usage_ext.CloudMailUsageError):
            usage_ext.save_usage_config({"warn_percent": 80.5})
        with self.assertRaises(usage_ext.CloudMailUsageError):
            usage_ext.save_usage_config({"warn_percent": True})
        with self.assertRaises(usage_ext.CloudMailUsageError):
            usage_ext.save_usage_config({"warn_percent": 95, "critical_percent": 85})

        res = usage_ext.save_usage_config({
            "cloudmail_account_id": _VALID_ACC_1,
            "cloudmail_api_token": _FAKE_TOKEN_1,
            "cloudmail_label": "  My\nCloud\tMail  ",
        })
        self.assertEqual(res["config"]["cloudmail"]["label"], "My Cloud Mail")

        # test_slot_connection 传入 null proxy_url 与自定义 timeout 必须安全处理，不出现 "None"
        with patch.object(usage_ext.requests, "post", return_value=_mock_response(200, _sample_graphql_payload())) as mock_post:
            r = usage_ext.test_slot_connection({
                "slot": "cloudmail",
                "proxy_url": None,
                "timeout": 25,
            })
            self.assertTrue(r["ok"])
            self.assertEqual(mock_post.call_args[1]["timeout"], 25)
            self.assertIsNone(mock_post.call_args[1]["proxies"])

        # account_id 为 null 时明确提示请先填写 Account ID，而非把 "None" 当成非法 ID
        with self.assertRaises(usage_ext.CloudMailUsageError) as ctx:
            usage_ext.test_slot_connection({"slot": "cloudmail", "account_id": None})
        self.assertIn("Account ID", str(ctx.exception))
        self.assertNotIn("None", str(ctx.exception))

    def test_error_backoff_prevents_hammering_until_force(self) -> None:
        usage_ext.save_usage_config({
            "cloudmail_account_id": _VALID_ACC_1,
            "cloudmail_api_token": _FAKE_TOKEN_1,
        })
        with patch.object(usage_ext.requests, "post", return_value=_mock_response(429, {})) as mock_post:
            s1 = usage_ext.get_usage_status(force=False)
            self.assertEqual(s1["overall_status"], "error")
            self.assertEqual(mock_post.call_count, 1)

            # 退避窗口内再次非强制查询不应重复打 Cloudflare
            s2 = usage_ext.get_usage_status(force=False)
            self.assertEqual(s2["overall_status"], "error")
            self.assertEqual(mock_post.call_count, 1)

            # force=True 立即绕过退避重试
            s3 = usage_ext.get_usage_status(force=True)
            self.assertEqual(s3["overall_status"], "error")
            self.assertEqual(mock_post.call_count, 2)

    def test_query_security_and_fallback(self) -> None:
        # 1) 重定向中止
        with patch.object(usage_ext.requests, "post", return_value=_mock_response(302, {})) as mock_post:
            with self.assertRaises(usage_ext.CloudMailUsageError) as ctx:
                usage_ext.query_cloudflare_account_usage(
                    slot="cloudmail",
                    account_id=_VALID_ACC_1,
                    api_token=_FAKE_TOKEN_1,
                    proxy_url="http://127.0.0.1:7897",
                )
            self.assertIn("重定向", str(ctx.exception))
            self.assertNotIn(_FAKE_TOKEN_1, str(ctx.exception))
            _, kwargs = mock_post.call_args
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["proxies"], {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"})

        # 2) 次要数据集报错时自动降级为核心数据集
        err_resp = _mock_response(200, {"data": None, "errors": [{"message": "unknown field durableObjectsSqlStorageGroups"}]})
        core_resp = _mock_response(200, _sample_graphql_payload(rows_written=1234))
        with patch.object(usage_ext.requests, "post", side_effect=[err_resp, core_resp]) as mock_post:
            res = usage_ext.query_cloudflare_account_usage(
                slot="cloudmail",
                account_id=_VALID_ACC_1,
                api_token=_FAKE_TOKEN_1,
                now_utc=datetime(2026, 12, 22, 6, 0, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(mock_post.call_count, 2)
            self.assertTrue(res["ok"])
            self.assertIn("降级", res["warning"])
            self.assertEqual(res["metrics"]["d1_rows_written"]["used"], 1234)

        # 3) 鉴权失败直接报错且不泄露 Token
        auth_err = _mock_response(403, {})
        with patch.object(usage_ext.requests, "post", return_value=auth_err):
            with self.assertRaises(usage_ext.CloudMailUsageError) as ctx:
                usage_ext.query_cloudflare_account_usage(
                    slot="cloudmail", account_id=_VALID_ACC_1, api_token=_FAKE_TOKEN_1
                )
            self.assertIn("403", str(ctx.exception))
            self.assertNotIn(_FAKE_TOKEN_1, str(ctx.exception))

    def test_dual_account_cache_stale_and_error_visibility(self) -> None:
        usage_ext.save_usage_config({
            "cloudmail_account_id": _VALID_ACC_1,
            "cloudmail_api_token": _FAKE_TOKEN_1,
            "otp_gateway_account_id": _VALID_ACC_2,
            "otp_gateway_api_token": _FAKE_TOKEN_2,
            "cache_seconds": 180,
        })

        def _fake_post(url, *, json, headers, **kwargs):
            acc = json["variables"]["account"]
            if acc == _VALID_ACC_1:
                return _mock_response(200, _sample_graphql_payload(rows_written=20_000, worker_reqs=3_000, script_name="cloud-mail"))
            return _mock_response(200, _sample_graphql_payload(rows_written=0, rows_read=0, db_bytes=0, worker_reqs=610, kv_read=0, kv_write=0, kv_delete=0, kv_list=0, do_reqs=0, do_rows_read=0, do_rows_written=0, do_bytes=0, script_name="cloudmail-otp-gateway"))

        with patch.object(usage_ext.requests, "post", side_effect=_fake_post) as mock_post:
            s1 = usage_ext.get_usage_status(force=False)
            self.assertEqual(mock_post.call_count, 2)
            self.assertEqual(s1["overall_status"], "ok")
            self.assertFalse(s1["accounts"]["cloudmail"]["cached"])
            self.assertEqual(s1["accounts"]["otp_gateway"]["metrics"]["workers_requests"]["used"], 610)

            # 第二次走缓存，不重复请求
            s2 = usage_ext.get_usage_status(force=False)
            self.assertEqual(mock_post.call_count, 2)
            self.assertTrue(s2["accounts"]["cloudmail"]["cached"])
            self.assertTrue(s2["accounts"]["otp_gateway"]["cached"])

        # 强制刷新时：若 CF #1 报错而 CF #2 正常，overall_status 必须为 error（不能被绿色 ok 掩盖），且保留 stale 快照
        def _fake_post_partial_fail(url, *, json, headers, **kwargs):
            acc = json["variables"]["account"]
            if acc == _VALID_ACC_1:
                return _mock_response(429, {})
            return _mock_response(200, _sample_graphql_payload(rows_written=0, rows_read=0, db_bytes=0, worker_reqs=700, kv_read=0, kv_write=0, kv_delete=0, kv_list=0, do_reqs=0, do_rows_read=0, do_rows_written=0, do_bytes=0, script_name="cloudmail-otp-gateway"))

        with patch.object(usage_ext.requests, "post", side_effect=_fake_post_partial_fail):
            s3 = usage_ext.get_usage_status(force=True)
            self.assertTrue(s3["has_any_error"])
            self.assertEqual(s3["overall_status"], "error")
            self.assertTrue(s3["accounts"]["cloudmail"]["stale"])
            self.assertFalse(s3["accounts"]["cloudmail"]["ok"])
            self.assertIn("429", s3["accounts"]["cloudmail"]["error"])
            self.assertEqual(s3["accounts"]["cloudmail"]["metrics"]["d1_rows_written"]["used"], 20_000)

    def test_webui_routes_auth_config_and_no_secret_echo(self) -> None:
        app = create_app(auth_code="test-secret-code")
        client = app.test_client()

        # 1) 未登录必须 401
        r_unauth = client.get("/api/cloudmail-usage/status")
        self.assertEqual(r_unauth.status_code, 401)

        headers = {"X-Auth-Code": "test-secret-code", "Accept-Encoding": "identity"}

        # 2) 未配置初始状态
        r0 = client.get("/api/cloudmail-usage/status", headers=headers)
        self.assertEqual(r0.status_code, 200)
        self.assertIn("no-store", r0.headers.get("Cache-Control", ""))
        d0 = r0.get_json()
        self.assertTrue(d0["ok"])
        self.assertFalse(d0["configured_any"])
        self.assertEqual(d0["overall_status"], "unconfigured")

        # 3) 保存配置，验证绝不回显 Token 且支持留空保留 / 显式清空
        r_save = client.post(
            "/api/cloudmail-usage/config",
            headers=headers,
            json={
                "cloudmail_account_id": _VALID_ACC_1,
                "cloudmail_api_token": _FAKE_TOKEN_1,
                "otp_gateway_account_id": _VALID_ACC_2,
                "otp_gateway_api_token": _FAKE_TOKEN_2,
                "warn_percent": 75,
                "critical_percent": 90,
            },
        )
        self.assertEqual(r_save.status_code, 200)
        self.assertNotIn(_FAKE_TOKEN_1, r_save.get_data(as_text=True))
        self.assertNotIn(_FAKE_TOKEN_2, r_save.get_data(as_text=True))
        saved_cfg = r_save.get_json()["config"]
        self.assertTrue(saved_cfg["cloudmail"]["has_token"])
        self.assertEqual(saved_cfg["cloudmail"]["token_length"], len(_FAKE_TOKEN_1))
        self.assertTrue(saved_cfg["otp_gateway"]["has_token"])
        self.assertEqual(saved_cfg["warn_percent"], 75)

        # 4) 留空 token 仅改阈值，原 token 应保留
        r_keep = client.post(
            "/api/cloudmail-usage/config",
            headers=headers,
            json={"cloudmail_api_token": "", "warn_percent": 80, "critical_percent": 90},
        )
        self.assertEqual(r_keep.status_code, 200)
        self.assertTrue(r_keep.get_json()["config"]["cloudmail"]["has_token"])

        # 5) 测试连接路由（不传 api_token 时自动使用已保存 Token）
        with patch.object(usage_ext.requests, "post", return_value=_mock_response(200, _sample_graphql_payload(rows_written=82_000))) as mock_post:
            r_test = client.post(
                "/api/cloudmail-usage/test",
                headers=headers,
                json={"slot": "cloudmail"},
            )
            self.assertEqual(r_test.status_code, 200)
            self.assertNotIn(_FAKE_TOKEN_1, r_test.get_data(as_text=True))
            acc = r_test.get_json()["account"]
            self.assertEqual(acc["status"], "warn")
            self.assertEqual(acc["metrics"]["d1_rows_written"]["used"], 82_000)
            self.assertEqual(mock_post.call_args[1]["headers"]["Authorization"], f"Bearer {_FAKE_TOKEN_1}")

        # 6) 显式清空账号 #2 Token
        r_clear = client.post(
            "/api/cloudmail-usage/config",
            headers=headers,
            json={"clear_otp_gateway_token": True},
        )
        self.assertEqual(r_clear.status_code, 200)
        self.assertFalse(r_clear.get_json()["config"]["otp_gateway"]["has_token"])

        # 7) 首页模板正常渲染并包含侧边栏监控弹窗与脚本
        r_page = client.get("/", headers=headers)
        self.assertEqual(r_page.status_code, 200)
        html = r_page.get_data(as_text=True)
        self.assertIn('id="cmUsageDialog"', html)
        self.assertIn("__cloudmailUsageWidget", html)


if __name__ == "__main__":
    unittest.main()
