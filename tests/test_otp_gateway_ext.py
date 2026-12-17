# -*- coding: utf-8 -*-
import gzip
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from config import email as email_cfg
from config import env_loader
from config import icloud as icloud_cfg
from config import otp_gateway as gw_cfg
from core import db, email_suffix_archive_ext, otp_gateway_ext as gw
from webui.app import create_app


class OtpGatewayExtTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self._db_path = root / "test_otp_gw.sqlite3"
        missing = root / "missing.json"
        self._db_patch = patch.multiple(
            db,
            _SQLITE_PATH=self._db_path,
            _LEGACY_SQLITE=root / "missing.db",
            _ACCOUNTS_JSON=missing,
            _ACCOUNTS_TXT=missing,
            _TOKENS_TXT=missing,
            _LEGACY_ACCOUNTS_JSON=missing,
            _OUTLOOK_JSON=missing,
            _OUTLOOK_TXT=missing,
            _LEGACY_OUTLOOK_JSON=missing,
            _GENERIC_API_EMAIL_JSON=missing,
            _GENERIC_API_EMAIL_TXT=missing,
            _JOBS_JSON=missing,
            _LEGACY_JOBS_JSON=missing,
            _CODEX_DIR=root / "codex_empty",
            _CODEX_AGENT_DIR=root / "codex_agent_empty",
            _SQLITE_READY=False,
            _SQLITE_READY_PATH=None,
        )
        self._db_patch.start()
        db._ensure_sqlite()
        email_suffix_archive_ext.install_db(db)

        # 准备多类型测试账号（涵盖直收、iCloud +后缀、已归档、已废、外购 Outlook、管理员、转发母箱）
        self.acc_direct = self._insert_account(
            "user1@example.com",
            archived=False,
            plan="free",
            totp_secret="JBSWY3DPEHPK3PXP",
            password="Pwd!123456",
        )
        self.acc_icloud = self._insert_account(
            "alice_demo+sub123@icloud.com",
            archived=False,
            plan="plus",
            totp_secret="KRSXG5CTMVRXEZLU",
            password="Pwd!654321",
        )
        self.acc_archived = self._insert_account(
            "archived1@example.com",
            archived=True,
            plan="free",
        )
        self.acc_deactivated = self._insert_account(
            "dead1@example.com",
            archived=False,
            plan="free",
            live_check_status="deactivated",
        )
        self.acc_outlook = self._insert_account(
            "buyer@outlook.com",
            archived=False,
            plan="free",
        )
        self.acc_admin = self._insert_account(
            "admin@example.com",
            archived=False,
            plan="free",
        )
        self.acc_collector = self._insert_account(
            "icloud-10001@example.com",
            archived=False,
            plan="free",
        )

    def tearDown(self):
        self._db_patch.stop()
        db._SQLITE_READY = False
        db._SQLITE_READY_PATH = None
        self._tmpdir.cleanup()

    def _insert_account(
        self,
        email: str,
        *,
        archived: bool = False,
        plan: str = "free",
        totp_secret: str = "",
        password: str = "",
        live_check_status: str = "live",
    ) -> int:
        acc_id = db.insert_account(
            email=email,
            access_token="tok-" + email,
            totp_secret=totp_secret or None,
            plan_type=plan,
            extra={"registration_password": password} if password else None,
        )
        with db._LOCK, db._account_for_update(acc_id) as row:
            row["archived"] = archived
            row["plan_type"] = plan
            row["live_check_status"] = live_check_status
        return acc_id

    def _patched_cfg(self, **overrides):
        gw_defaults = {
            "OTP_GATEWAY_BASE_URL": "https://otp.example.test",
            "OTP_GATEWAY_SIGNING_SECRET": "super-secret-signing-key-32-chars-min",
            "OTP_GATEWAY_DEFAULT_TTL_SECONDS": 604800,
            "OTP_GATEWAY_MAX_TTL_SECONDS": 7776000,
            "OTP_GATEWAY_REQUIRE_EXP": True,
            "OTP_GATEWAY_DEFAULT_ENDPOINT": "view",
            "OTP_GATEWAY_ALLOW_ICLOUD": True,
            "OTP_GATEWAY_ALLOWED_DOMAINS": ["example.com"],
            "OTP_GATEWAY_BLOCKED_EMAILS": [],
            "OTP_GATEWAY_PROXY": "",
        }
        gw_defaults.update(overrides)
        return patch.multiple(gw_cfg, **gw_defaults)

    def test_hmac_matches_gateway_worker_js_byte_for_byte(self):
        gateway_root = Path(r"e:\cloudmail-otp-gateway")
        if not (gateway_root / "src" / "auth.js").exists():
            self.skipTest("sibling cloudmail-otp-gateway repo not found")

        secret = "cross-repo-parity-secret-9876543210"
        cases = [
            ("user1@example.com", 1799999999),
            ("alice_demo+sub123@icloud.com", 1799999999),
            ("USER1@EXAMPLE.COM", None),
        ]
        js_script = (
            "import { signEmail } from './src/auth.js';"
            "const cases = JSON.parse(process.argv[1]);"
            "const secret = process.argv[2];"
            "const out = [];"
            "for (const [email, exp] of cases) out.push(await signEmail(secret, email, exp ?? ''));"
            "console.log(JSON.stringify(out));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", js_script, json.dumps(cases), secret],
            cwd=str(gateway_root),
            check=True,
            capture_output=True,
            text=True,
        )
        js_sigs = json.loads(proc.stdout)
        for (email, exp), expected_sig in zip(cases, js_sigs):
            self.assertEqual(gw.sign_email(secret, email, exp), expected_sig)

    def test_security_boundaries_and_ttl_guardrails(self):
        with self._patched_cfg(), patch.object(email_cfg, "CLOUDMAIL_ADMIN_EMAIL", "admin@example.com"):
            # 1. 状态摘要绝不暴露 SIGNING_SECRET 明文
            status = gw.get_gateway_status()
            self.assertTrue(status["configured"])
            self.assertTrue(status["has_secret"])
            self.assertNotIn("super-secret-signing-key", json.dumps(status))

            # 2. 管理员邮箱、iCloud 转发母箱与外购邮箱必须被拦截
            self.assertFalse(gw.validate_email_for_gateway("admin@example.com")[0])
            self.assertFalse(gw.validate_email_for_gateway("icloud-10001@example.com")[0])
            self.assertFalse(gw.validate_email_for_gateway("buyer@outlook.com")[0])
            self.assertEqual(gw.validate_email_for_gateway("user1@example.com")[:2], (True, "direct"))
            self.assertEqual(gw.validate_email_for_gateway("alice_demo+sub123@icloud.com")[:2], (True, "icloud"))

            # 3. 强制有效期与最大上限校验（允许 7 天 / 30 天 / 90 天，拒绝永久或 91 天）
            with self.assertRaisesRegex(gw.OtpGatewayError, "永久"):
                gw.resolve_ttl_and_exp(0, now_sec=1765864800)
            with self.assertRaisesRegex(gw.OtpGatewayError, "上限"):
                gw.resolve_ttl_and_exp(91 * 86400, now_sec=1765864800)
            exp7, _ = gw.resolve_ttl_and_exp(7 * 86400, now_sec=1765864800)
            exp90, _ = gw.resolve_ttl_and_exp(90 * 86400, now_sec=1765864800)
            self.assertEqual(exp7, 1765864800 + 7 * 86400)
            self.assertEqual(exp90, 1765864800 + 90 * 86400)

    def test_preview_and_generate_respect_scope_archive_filters_and_formats(self):
        with self._patched_cfg(), patch.object(email_cfg, "CLOUDMAIL_ADMIN_EMAIL", "admin@example.com"):
            # 未归档 + 跳过已废：应仅签发 user1@example.com 和 alice_demo+sub123@icloud.com
            prev = gw.preview_account_links(scope="all", archived="0", skip_deactivated=True)
            self.assertEqual(prev["total_count"], 5)
            self.assertEqual(prev["eligible_count"], 2)
            self.assertEqual(prev["direct_count"], 1)
            self.assertEqual(prev["icloud_count"], 1)
            self.assertEqual(prev["skipped_count"], 3)

            # 仅已归档范围：应仅签发 archived1@example.com
            arch_res = gw.generate_account_links(
                scope="all",
                archived="only",
                ttl_seconds=30 * 86400,
                endpoint="view",
                export_format="email_url",
                now_sec=1765864800,
            )
            self.assertEqual(arch_res["generated_count"], 1)
            self.assertEqual(arch_res["items"][0]["email"], "archived1@example.com")
            self.assertEqual(arch_res["exp"], 1765864800 + 30 * 86400)

            # 按当前筛选范围（email_suffix=icloud.com）签发，确认 '+' 被编码为 '%2B'
            flt_res = gw.generate_account_links(
                scope="filtered",
                archived="0",
                filters={"email_suffix": "icloud.com"},
                ttl_seconds=7 * 86400,
                endpoint="code",
                export_format="delivery",
                now_sec=1765864800,
            )
            self.assertEqual(flt_res["generated_count"], 1)
            code_url = flt_res["items"][0]["code_url"]
            self.assertIn("%2B", code_url)
            parsed = urlparse(code_url)
            qs = parse_qs(parsed.query)
            self.assertEqual(qs["email"], ["alice_demo+sub123@icloud.com"])
            self.assertEqual(len(qs["sig"][0]), 22)
            self.assertIn("Pwd!654321", flt_res["text"])
            self.assertIn("2FA:KRSXG5CTMVRXEZLU", flt_res["text"])

            # 单账号签发拒绝外购邮箱，正常签发托管邮箱
            with self.assertRaisesRegex(gw.OtpGatewayError, "不支持"):
                gw.generate_single_account_link(self.acc_outlook)
            single = gw.generate_single_account_link(self.acc_direct, ttl_seconds=14 * 86400, now_sec=1765864800)
            self.assertIn("/view?", single["view_url"])
            self.assertIn("/code?", single["code_url"])
            self.assertIn("Pwd!123456", single["delivery_line"])

    def test_webui_routes_require_auth_and_never_leak_secret(self):
        app = create_app(auth_code="test-webui-code-123")
        client = app.test_client()
        auth_headers = {"X-Auth-Code": "test-webui-code-123"}

        with self._patched_cfg(), patch.object(email_cfg, "CLOUDMAIL_ADMIN_EMAIL", "admin@example.com"):
            # 未授权访问必须被拦
            self.assertEqual(client.get("/api/otp-gateway/status").status_code, 401)
            self.assertEqual(client.post("/api/otp-gateway/generate", json={}).status_code, 401)
            self.assertEqual(client.get("/otp-gateway").status_code, 302)

            # 授权访问独立页面与状态接口，绝不泄密
            page_resp = client.get("/otp-gateway", headers=auth_headers)
            self.assertEqual(page_resp.status_code, 200)
            self.assertNotIn("super-secret-signing-key", page_resp.get_data(as_text=True))

            status_resp = client.get("/api/otp-gateway/status", headers=auth_headers)
            self.assertEqual(status_resp.status_code, 200)
            self.assertIn("no-store", status_resp.headers.get("Cache-Control", ""))
            self.assertNotIn("super-secret-signing-key", status_resp.get_data(as_text=True))

            # /api/config 也绝不回显 OTP_GATEWAY_SIGNING_SECRET
            cfg_resp = client.get("/api/config", headers=auth_headers)
            self.assertEqual(cfg_resp.status_code, 200)
            raw_cfg = cfg_resp.get_data()
            if cfg_resp.headers.get("Content-Encoding") == "gzip":
                raw_cfg = gzip.decompress(raw_cfg)
            cfg_text = raw_cfg.decode("utf-8")
            self.assertNotIn("OTP_GATEWAY_SIGNING_SECRET", cfg_text)
            self.assertNotIn("super-secret-signing-key", cfg_text)

            # 单账号与批量生成接口正常工作
            one_resp = client.post(
                f"/api/accounts/{self.acc_icloud}/otp-link",
                json={"ttl_seconds": 7 * 86400, "endpoint": "both"},
                headers=auth_headers,
            )
            self.assertEqual(one_resp.status_code, 200)
            one_data = one_resp.get_json()
            self.assertTrue(one_data["ok"])
            self.assertEqual(one_data["mode"], "icloud")
            self.assertIn("%2B", one_data["view_url"])

            # 连通性测试接口
            mock_resp = Mock(status_code=200)
            mock_resp.json.return_value = {"ok": True, "service": "cloudmail-otp-gateway"}
            with patch("core.otp_gateway_ext.requests.Session.get", return_value=mock_resp):
                health_resp = client.post(
                    "/api/otp-gateway/health",
                    json={"base_url": "https://otp.example.test"},
                    headers=auth_headers,
                )
            self.assertEqual(health_resp.status_code, 200)
            self.assertTrue(health_resp.get_json()["ok"])
            self.assertIn("no-store", one_resp.headers.get("Cache-Control", ""))

            # 批量接口也必须带 Cache-Control: no-store
            gen_resp = client.post(
                "/api/otp-gateway/generate",
                json={"scope": "selected", "account_ids": [self.acc_direct], "ttl_seconds": 3600},
                headers=auth_headers,
            )
            self.assertEqual(gen_resp.status_code, 200)
            self.assertIn("no-store", gen_resp.headers.get("Cache-Control", ""))

            # 配置接口校验：default_ttl > max_ttl、非法 URL、过短密钥均应返回 400
            bad_ttl = client.post(
                "/api/otp-gateway/config",
                json={"default_ttl_seconds": 100 * 86400, "max_ttl_seconds": 90 * 86400},
                headers=auth_headers,
            )
            self.assertEqual(bad_ttl.status_code, 400)

            bad_url = client.post(
                "/api/otp-gateway/config",
                json={"base_url": "https://user:pass@evil.example"},
                headers=auth_headers,
            )
            self.assertEqual(bad_url.status_code, 400)

            short_secret = client.post(
                "/api/otp-gateway/config",
                json={"signing_secret": "too-short"},
                headers=auth_headers,
            )
            self.assertEqual(short_secret.status_code, 400)

            ws_secret = client.post(
                "/api/otp-gateway/config",
                json={"signing_secret": "has space inside secret 12345"},
                headers=auth_headers,
            )
            self.assertEqual(ws_secret.status_code, 400)

            bool_ttl = client.post(
                "/api/otp-gateway/config",
                json={"default_ttl_seconds": True},
                headers=auth_headers,
            )
            self.assertEqual(bool_ttl.status_code, 400)

    def test_review_regressions_proxy_fallback_custom_icloud_pattern_and_validation(self):
        self.assertIn("OTP_GATEWAY_SIGNING_SECRET", env_loader.SECRET_ENV_KEYS)
        self.assertFalse(gw.is_valid_email_format("+lead@icloud.com"))
        self.assertFalse(gw.is_valid_email_format("trail+@icloud.com"))

        with self._patched_cfg(OTP_GATEWAY_PROXY=""), patch.object(
            email_cfg, "GENERIC_API_PROXY", "http://127.0.0.1:7897"
        ), patch.object(
            icloud_cfg, "ICLOUD_CLOUDMAIL_TO_PATTERN", "apple-fwd-%@example.com"
        ):
            # 传入空字符串 override 时必须回退到 GENERIC_API_PROXY
            self.assertEqual(gw.effective_proxy_url(""), "http://127.0.0.1:7897")
            self.assertEqual(gw.effective_proxy_url("http://127.0.0.1:8888"), "http://127.0.0.1:8888")

            # 自定义 ICLOUD_CLOUDMAIL_TO_PATTERN 自动进入黑名单
            self.assertFalse(gw.validate_email_for_gateway("apple-fwd-99@example.com")[0])

            # /health 必须禁用重定向且校验 URL
            mock_resp = Mock(status_code=200)
            mock_resp.json.return_value = {"ok": True}
            with patch("core.otp_gateway_ext.requests.Session.get", return_value=mock_resp) as mock_get:
                gw.check_gateway_health(base_url="https://otp.example.test", proxy_url="")
                self.assertIs(mock_get.call_args.kwargs.get("allow_redirects"), False)

            with self.assertRaises(gw.OtpGatewayError):
                gw.validate_base_url("https://otp.example.test?foo=bar")
            with self.assertRaises(gw.OtpGatewayError):
                gw.validate_base_url("https://otp.example.test/health")

            with self.assertRaises(gw.OtpGatewayError):
                gw.generate_account_links(scope="all", archived="0", export_format="invalid_fmt")
            with self.assertRaises(gw.OtpGatewayError):
                gw.generate_single_account_link(self.acc_direct, ttl_seconds=False)
            with self.assertRaises(gw.OtpGatewayError):
                gw.generate_single_account_link(self.acc_direct, max_age="abc")
            with self.assertRaises(gw.OtpGatewayError):
                gw.generate_single_account_link(self.acc_direct, endpoint="xml")

            # 302 重定向给出明确 HTTPS 根地址提示
            redir_resp = Mock(status_code=302)
            with patch("core.otp_gateway_ext.requests.Session.get", return_value=redir_resp):
                with self.assertRaisesRegex(gw.OtpGatewayError, "重定向"):
                    gw.check_gateway_health(base_url="http://otp.example.test")

            # 纯通配前缀 %@example.com 不得误把整域名直收邮箱全部拉黑
            with patch.object(icloud_cfg, "ICLOUD_CLOUDMAIL_TO_PATTERN", "%@example.com"):
                self.assertTrue(gw.validate_email_for_gateway("user1@example.com")[0])

            # 超过单次批量上限时标记 truncated=True
            with patch.object(gw, "_MAX_BATCH_ACCOUNTS", 2):
                trunc = gw.preview_account_links(scope="all", archived="0")
                self.assertTrue(trunc["truncated"])
                self.assertEqual(trunc["total_count"], 2)


if __name__ == "__main__":
    unittest.main()
