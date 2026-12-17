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
            self.assertEqual(client.get(f"/api/accounts/{self.acc_direct}/otp-link").status_code, 401)
            self.assertEqual(client.delete(f"/api/accounts/{self.acc_direct}/otp-link").status_code, 401)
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
            plain_headers = {**auth_headers, "Accept-Encoding": "identity"}
            one_resp = client.post(
                f"/api/accounts/{self.acc_icloud}/otp-link",
                json={"ttl_seconds": 7 * 86400, "endpoint": "both"},
                headers=plain_headers,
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

    def test_otp_link_persistence_filter_copy_and_email_change(self):
        client = create_app(auth_code="test-auth").test_client()
        client.environ_base["HTTP_X_AUTH_CODE"] = "test-auth"
        client.environ_base["HTTP_ACCEPT_ENCODING"] = "identity"
        gw.install_db(db)

        with self._patched_cfg(), patch.object(email_cfg, "CLOUDMAIL_ADMIN_EMAIL", "admin@example.com"):
            # 1) 初始均未设：列表仅返回 otp_link_set=False，不暴露任何带 sig 的链接；复制保留第 4 段空位
            resp_all = client.get("/api/accounts?paged=1&page=1&page_size=50&archived=0")
            self.assertEqual(resp_all.status_code, 200)
            items = resp_all.get_json()["items"]
            self.assertTrue(items)
            for it in items:
                self.assertIs(it.get("otp_link_set"), False)
                self.assertNotIn("otp_link", it)

            resp_set0 = client.get("/api/accounts?paged=1&archived=0&otp_link_status=set")
            self.assertEqual(resp_set0.get_json()["total"], 0)
            resp_unset0 = client.get("/api/accounts?paged=1&archived=0&otp_link_status=unset")
            self.assertEqual(resp_unset0.get_json()["total"], len(items))

            sec_empty = client.get(f"/api/accounts/{self.acc_direct}/secret?field=login_credentials_with_otp")
            self.assertEqual(sec_empty.status_code, 200)
            self.assertIn("no-store", sec_empty.headers.get("Cache-Control", ""))
            self.assertEqual(sec_empty.get_json()["value"], "user1@example.com---Pwd!123456---JBSWY3DPEHPK3PXP---")

            # GET /otp-link 初始返回 is_set=False
            get_empty = client.get(f"/api/accounts/{self.acc_direct}/otp-link")
            self.assertEqual(get_empty.status_code, 200)
            self.assertFalse(get_empty.get_json()["is_set"])

            snap_before = db.list_account_plan_check_statuses(archived="0")

            # 2) 单账号生成并持久化（persist="false" 不落库）
            post_nopersist = client.post(
                f"/api/accounts/{self.acc_direct}/otp-link",
                json={"ttl_seconds": 3600, "endpoint": "both", "persist": "false"},
            )
            self.assertEqual(post_nopersist.status_code, 200)
            self.assertFalse(post_nopersist.get_json()["saved"])
            self.assertFalse(client.get(f"/api/accounts/{self.acc_direct}/otp-link").get_json()["is_set"])

            post_ok = client.post(
                f"/api/accounts/{self.acc_direct}/otp-link",
                json={"ttl_seconds": 86400, "endpoint": "both"},
            )
            self.assertEqual(post_ok.status_code, 200)
            gen_data = post_ok.get_json()
            self.assertTrue(gen_data["saved"])
            self.assertTrue(gen_data["view_url"])
            self.assertTrue(gen_data["code_url"])
            self.assertEqual(
                gen_data["login_credentials_with_otp"],
                f"user1@example.com---Pwd!123456---JBSWY3DPEHPK3PXP---{gen_data['view_url']}",
            )

            # GET /otp-link 返回已保存链接，不覆盖原 URL
            get_saved = client.get(f"/api/accounts/{self.acc_direct}/otp-link")
            self.assertEqual(get_saved.status_code, 200)
            self.assertIn("no-store", get_saved.headers.get("Cache-Control", ""))
            saved_json = get_saved.get_json()
            self.assertTrue(saved_json["is_set"])
            self.assertEqual(saved_json["view_url"], gen_data["view_url"])

            # 列表返回 otp_link_set=True 与过期元数据，仍绝不泄漏带 sig 的原始 URL
            resp_set1 = client.get("/api/accounts?paged=1&archived=0&otp_link_status=set")
            set_items = resp_set1.get_json()["items"]
            self.assertEqual([x["id"] for x in set_items], [self.acc_direct])
            self.assertIs(set_items[0]["otp_link_set"], True)
            self.assertIs(set_items[0]["otp_link_expired"], False)
            self.assertEqual(set_items[0]["otp_link_endpoint"], "both")
            self.assertNotIn("sig=", json.dumps(set_items[0]))

            # plan-check-status 携带 otp_link_set 且 revision 发生变化
            snap_after = db.list_account_plan_check_statuses(archived="0")
            self.assertNotEqual(snap_before["revision"], snap_after["revision"])
            snap_by_id = {it["id"]: it for it in snap_after["items"]}
            self.assertIs(snap_by_id[self.acc_direct]["otp_link_set"], True)
            self.assertIs(snap_by_id[self.acc_icloud]["otp_link_set"], False)
            self.assertNotIn("sig=", json.dumps(snap_by_id[self.acc_direct]))

            # 3) 单条与批量复制 login_credentials_with_otp（含已设与未设）
            sec_one = client.get(f"/api/accounts/{self.acc_direct}/secret?field=login_credentials_with_otp")
            self.assertEqual(
                sec_one.get_json()["value"],
                f"user1@example.com---Pwd!123456---JBSWY3DPEHPK3PXP---{gen_data['view_url']}",
            )
            bulk = client.post(
                "/api/accounts/secret-bulk",
                json={"account_ids": [self.acc_direct, self.acc_icloud], "field": "login_credentials_with_otp"},
            )
            self.assertEqual(bulk.status_code, 200)
            self.assertIn("no-store", bulk.headers.get("Cache-Control", ""))
            vals = {v["id"]: v["value"] for v in bulk.get_json()["values"]}
            self.assertEqual(vals[self.acc_direct], f"user1@example.com---Pwd!123456---JBSWY3DPEHPK3PXP---{gen_data['view_url']}")
            self.assertTrue(vals[self.acc_icloud].startswith("alice_demo+sub123@icloud.com---"))
            self.assertTrue(vals[self.acc_icloud].endswith("---"))

            # 4) 批量按 otp_link_status=unset 签发（endpoint=code 仅落库 code_url）
            batch_res = gw.generate_account_links(
                scope="filtered",
                archived="0",
                filters={"otp_link_status": "unset"},
                skip_deactivated=True,
                ttl_seconds=3600,
                endpoint="code",
            )
            self.assertEqual(batch_res["saved_count"], batch_res["generated_count"])
            gen_ids = {it["account_id"] for it in batch_res["items"]}
            self.assertNotIn(self.acc_direct, gen_ids)
            self.assertIn(self.acc_icloud, gen_ids)
            ic_saved = gw.get_account_saved_otp_link(self.acc_icloud)
            self.assertTrue(ic_saved["is_set"])
            self.assertEqual(ic_saved["endpoint"], "code")
            self.assertEqual(ic_saved["view_url"], "")
            self.assertIn("/code?", ic_saved["code_url"])
            self.assertTrue(gw.format_login_credentials_with_otp(db.get_account(self.acc_icloud)).endswith(ic_saved["code_url"]))

            # 5) 过滤参数兼容巡检 / 提链预览 API，以及提链导出 login_credentials_with_otp 与表达式索引
            from core import batch_extract_link_service

            insp_prev = client.post(
                "/api/accounts/inspections/preview",
                json={"mode": "plan", "scope": "filtered", "filters": {"otp_link_status": "set"}},
            )
            self.assertEqual(insp_prev.status_code, 200)
            self.assertEqual(insp_prev.get_json()["total_count"], 2)

            insp_prev_unset = client.post(
                "/api/accounts/inspections/preview",
                json={"mode": "plan", "scope": "filtered", "filters": {"otp_link_status": "unset"}},
            )
            self.assertEqual(insp_prev_unset.status_code, 200)
            self.assertEqual(insp_prev_unset.get_json()["total_count"], 3)

            ext_prev = client.post(
                "/api/accounts/extract-link-batch/preview",
                json={"archived": "0", "scope": "filtered", "eligibility": "all", "filters": {"otp_link_status": "set"}},
            )
            self.assertEqual(ext_prev.status_code, 200)
            # acc_direct (free) 与 acc_icloud (plus) 均已设；一键提链会自动跳过已开通 plus 的 acc_icloud
            ext_body = ext_prev.get_json()
            self.assertEqual(ext_body["total_count"], 1)

            with patch.object(
                batch_extract_link_service,
                "export_succeeded_items",
                return_value=[{"account_id": self.acc_direct}, {"account_id": self.acc_icloud}],
            ):
                exp_resp = client.get("/api/accounts/extract-link-batch/999/export?format=login_credentials_with_otp&raw=1")
                self.assertEqual(exp_resp.status_code, 200)
                exp_lines = exp_resp.get_json()["text"].strip().splitlines()
                self.assertEqual(len(exp_lines), 2)
                self.assertTrue(exp_lines[0].endswith(gen_data["view_url"]))
                self.assertTrue(exp_lines[1].endswith(ic_saved["code_url"]))

            conn = db._sqlite_conn()
            try:
                idx_row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_accounts_otp_link_set_expr'"
                ).fetchone()
                self.assertIsNotNone(idx_row)
            finally:
                conn.close()

            # 6) 过期链接仍属于已设，但标记 otp_link_expired=True
            with db._LOCK, db._account_for_update(self.acc_icloud) as row:
                row["otp_link_exp"] = 1000
                row["otp_link_expires_at"] = "1970-01-01 08:16:40"
            ic_info = gw.get_account_saved_otp_link(self.acc_icloud)
            self.assertTrue(ic_info["is_set"])
            self.assertTrue(ic_info["expired"])
            set_after_exp = {
                x["id"]: x for x in client.get("/api/accounts?paged=1&archived=0&otp_link_status=set").get_json()["items"]
            }
            self.assertIn(self.acc_icloud, set_after_exp)
            self.assertIs(set_after_exp[self.acc_icloud]["otp_link_expired"], True)

            # 7) 换绑邮箱成功后自动清理旧邮箱取码链接，防止串码
            self.assertTrue(db.claim_account_email_change(self.acc_icloud, source="cloudmail"))
            self.assertTrue(db.mark_account_email_change_running(self.acc_icloud, "new_user@example.com"))
            self.assertTrue(
                db.finish_account_email_change(self.acc_icloud, ok=True, new_email="new_user@example.com", source="cloudmail")
            )
            self.assertFalse(gw.get_account_saved_otp_link(self.acc_icloud)["is_set"])
            self.assertTrue(
                gw.format_login_credentials_with_otp(db.get_account(self.acc_icloud)).endswith("---")
            )

            # 8) DELETE /otp-link 清除后恢复为未设
            del_resp = client.delete(f"/api/accounts/{self.acc_direct}/otp-link")
            self.assertEqual(del_resp.status_code, 200)
            self.assertFalse(del_resp.get_json()["is_set"])
            self.assertEqual(
                client.get("/api/accounts?paged=1&archived=0&otp_link_status=set").get_json()["total"],
                0,
            )

            # 9) Review 回归：未知过滤值 fail-closed、仅主字段回填、persist=False 保留 is_set、并发写失败报错、endpoint 变更更新 revision
            self.assertEqual(
                client.get("/api/accounts?paged=1&archived=0&otp_link_status=typo_val").get_json()["total"],
                0,
            )
            self.assertEqual(
                gw.preview_account_links(scope="filtered", archived="0", filters={"otp_link_status": "typo_val"})["total_count"],
                0,
            )
            self.assertEqual(
                client.post(
                    "/api/accounts/inspections/preview",
                    json={"mode": "plan", "scope": "filtered", "filters": {"otp_link_status": "typo_val"}},
                ).get_json()["total_count"],
                0,
            )
            self.assertFalse(gw.account_matches_otp_link_filter({"email": "a@example.com"}, "typo_val"))
            self.assertTrue(gw.account_matches_otp_link_filter({"email": "a@example.com"}, "all"))

            legacy_info = gw.get_saved_otp_link_info({
                "email": "user1@example.com",
                "otp_link": "https://otp.example.test/code?email=user1%40example.com&sig=abc",
                "otp_link_endpoint": "code",
            })
            self.assertTrue(legacy_info["is_set"])
            self.assertEqual(legacy_info["code_url"], legacy_info["url"])
            self.assertEqual(legacy_info["view_url"], "")

            saved_once = gw.generate_single_account_link(self.acc_direct, ttl_seconds=3600, endpoint="view")
            self.assertTrue(saved_once["saved"])
            # 同一秒/同 exp 切换 endpoint，revision 必须变化
            snap_v = db.list_account_plan_check_statuses(archived="0")
            with db._LOCK, db._account_for_update(self.acc_direct) as row:
                row["otp_link_endpoint"] = "code"
            snap_c = db.list_account_plan_check_statuses(archived="0")
            self.assertNotEqual(snap_v["revision"], snap_c["revision"])

            # 已设账号传 persist=False 时 is_set 仍为 True 且不覆盖已保存链接
            nopersist = gw.generate_single_account_link(
                self.acc_direct, ttl_seconds=7200, endpoint="code", persist=False
            )
            self.assertFalse(nopersist["saved"])
            self.assertTrue(nopersist["is_set"])
            self.assertEqual(gw.get_account_saved_otp_link(self.acc_direct)["url"], saved_once["url"])

            # persist=True 但落库失败（并发换绑/删除）必须抛错而非返回 200
            with patch("core.otp_gateway_ext.save_account_otp_link", return_value=False):
                with self.assertRaisesRegex(gw.OtpGatewayError, "不存在|变更"):
                    gw.generate_single_account_link(self.acc_direct, ttl_seconds=3600, endpoint="view", persist=True)

            # 换绑邮箱时连空值/None 的残留 otp_link_* 键也一并清理
            with db._LOCK, db._account_for_update(self.acc_direct) as row:
                row["otp_link"] = ""
                row["otp_link_view_url"] = ""
                row["otp_link_exp"] = None
                row["otp_link_email"] = "user1@example.com"
            self.assertTrue(db.claim_account_email_change(self.acc_direct, source="cloudmail"))
            self.assertTrue(db.mark_account_email_change_running(self.acc_direct, "user1_new@example.com"))
            self.assertTrue(
                db.finish_account_email_change(self.acc_direct, ok=True, new_email="user1_new@example.com", source="cloudmail")
            )
            acc_after = db.get_account(self.acc_direct)
            for key in gw.OTP_LINK_FIELDS:
                self.assertNotIn(key, acc_after)


if __name__ == "__main__":
    unittest.main()
