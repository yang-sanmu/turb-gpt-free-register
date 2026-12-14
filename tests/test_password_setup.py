# -*- coding: utf-8 -*-
"""纯协议无密码账户设置密码：协议状态机、队列服务、WebUI 路由与一键任务离线回归测试。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from config import email as email_cfg
from core import (
    account_inspection_service as inspection_svc,
    db,
    password_setup as proto,
    password_setup_service as svc,
    registration_password_ext as reg_pw_ext,
)
from core.openai_auth import AccountUnusableError
from webui.app import _compact_account_for_list, create_app


class _FakeResp:
    def __init__(self, status_code: int = 200, data=None, url: str = "", text: str = ""):
        self.status_code = status_code
        self._data = data
        self.url = url
        self.text = text if text else (json.dumps(data, ensure_ascii=False) if data is not None else "")
        self.headers: dict[str, str] = {}

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        if self._data is not None:
            return self._data
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            err = RuntimeError(f"HTTP {self.status_code}")
            err.response = self  # type: ignore[attr-defined]
            raise err


class _FakeSession:
    def __init__(self, *, proxy: str | None = None):
        self.proxy = proxy
        self.device_id = "dev-test-1234567890"
        self.auth_session_logging_id = "asl-test"
        self.oai_session_id = "oai-sess-test"
        self.sentinel_sid = "sentinel-sid-test"
        self.blocked_until = 0.0
        self.blocked_reason = ""
        self.get = MagicMock()
        self.post = MagicMock()

    def navigator_language(self) -> str:
        return "en-US"

    def fingerprint_summary_text(self) -> str:
        return "proxy=direct ua=Chrome/150"

    def reset_circuit_breaker(self) -> None:
        self.blocked_until = 0.0
        self.blocked_reason = ""

    def get_chatgpt_headers(self, referer: str = "https://chatgpt.com/") -> dict:
        return {"referer": referer, "accept": "*/*"}

    def get_nextauth_headers(self, referer: str = "https://chatgpt.com/") -> dict:
        return {"referer": referer, "accept": "application/json"}

    def get_auth_headers(self, referer: str = "https://auth.openai.com/") -> dict:
        return {"referer": referer, "accept": "application/json", "origin": "https://auth.openai.com"}

    def get_auth_navigate_headers(self, referer: str = "https://chatgpt.com/", **_kwargs) -> dict:
        return {"referer": referer, "accept": "text/html"}


class ProtocolPasswordSetupTests(unittest.TestCase):
    def test_happy_path_add_password_and_refresh_at(self):
        session = _FakeSession()
        seen_pending: list[str] = []
        seen_committed: list[str] = []

        def fake_get(url, **_kwargs):
            if "change_password/eligibility" in url:
                return _FakeResp(200, {"eligible": False}, url=url)
            if "add_password/eligibility" in url:
                return _FakeResp(200, {"eligible": True}, url=url)
            if url.endswith("/api/auth/csrf"):
                return _FakeResp(200, {"csrfToken": "csrf-xyz"}, url=url)
            if "/reset-password/new-password" in url:
                return _FakeResp(200, text="<html>ok</html>", url="https://auth.openai.com/reset-password/new-password")
            raise AssertionError(f"unexpected GET {url}")

        def fake_post(url, **kwargs):
            if "/api/auth/signin/openai" in url:
                self.assertIn("post_login_add_password=true", url)
                self.assertIn("reauth=password", url)
                self.assertIn("max_age=0", url)
                return _FakeResp(200, {"url": "https://auth.openai.com/oauth/authorize?state=abc"}, url=url)
            if url == "https://auth.openai.com/api/accounts/password/add":
                # 必须在提交前已写入候选密码检查点
                self.assertEqual(len(seen_pending), 1)
                self.assertEqual(len(seen_committed), 0)
                body = json.loads(kwargs["data"])
                self.assertEqual(body["password"], seen_pending[0])
                self.assertEqual(kwargs["headers"]["openai-sentinel-token"], "sent-tok")
                self.assertEqual(kwargs["headers"]["openai-sentinel-so-token"], "so-tok")
                return _FakeResp(
                    200,
                    {
                        "continue_url": "https://chatgpt.com/api/auth/callback/openai?code=abc",
                        "page": {"type": "external_url"},
                    },
                    url=url,
                )
            raise AssertionError(f"unexpected POST {url}")

        session.get.side_effect = fake_get
        session.post.side_effect = fake_post

        with patch.object(proto, "authenticated_bootstrap"), \
             patch.object(proto, "human_delay"), \
             patch.object(proto, "_follow_reauth_with_retry", return_value="https://auth.openai.com/email-verification?auth_page=p1"), \
             patch.object(proto, "send_email_otp") as send_otp, \
             patch.object(proto, "wait_for_otp", return_value="123456"), \
             patch.object(
                 proto,
                 "validate_email_otp",
                 return_value={
                     "continue_url": "https://auth.openai.com/reset-password/new-password?auth_page=p2",
                     "page": {"type": "reset_password_new_password"},
                     "oai-client-auth-session": {"post_login_add_password": True, "reauth": True},
                 },
             ), \
             patch.object(proto, "resolve_candidate_password", return_value="StrongPass!9876"), \
             patch.object(proto, "request_sentinel_token", return_value={"token": "c1"}) as req_sent, \
             patch.object(proto, "build_sentinel_header", return_value=("sent-tok", "so-tok")) as build_sent, \
             patch.object(proto, "follow_oauth_callback", return_value="https://chatgpt.com/"), \
             patch.object(proto, "fetch_session", return_value={"accessToken": "fresh-at-999", "user": {"id": "u1"}}):
            res = proto.setup_account_password(
                session,
                "nopw@example.test",
                access_token="old-at",
                email_source="cloudmail",
                on_pending_password=seen_pending.append,
                on_password_set=seen_committed.append,
            )

        send_otp.assert_called_once_with(session)
        req_sent.assert_called_once_with(session, "password_reset")
        build_sent.assert_called_once_with(session, {"token": "c1"}, "password_reset")
        self.assertTrue(res["ok"])
        self.assertEqual(res["password"], "StrongPass!9876")
        self.assertEqual(seen_committed, ["StrongPass!9876"])
        self.assertTrue(res["session_refreshed"])
        self.assertEqual(res["access_token"], "fresh-at-999")

    def test_mfa_challenge_branch_completes_before_password_add(self):
        session = _FakeSession()

        def fake_get(url, **_kwargs):
            if "change_password/eligibility" in url:
                return _FakeResp(200, {"eligible": False}, url=url)
            if "add_password/eligibility" in url:
                return _FakeResp(200, {"eligible": True}, url=url)
            if url.endswith("/api/auth/csrf"):
                return _FakeResp(200, {"csrfToken": "csrf-1"}, url=url)
            if "/reset-password/new-password" in url:
                return _FakeResp(200, text="ok", url="https://auth.openai.com/reset-password/new-password")
            raise AssertionError(f"unexpected GET {url}")

        def fake_post(url, **_kwargs):
            if "/api/auth/signin/openai" in url:
                return _FakeResp(200, {"url": "https://auth.openai.com/oauth/authorize?s=1"}, url=url)
            if url == "https://auth.openai.com/api/accounts/password/add":
                return _FakeResp(200, {"continue_url": "https://auth.openai.com/reset-password/success"}, url=url)
            raise AssertionError(f"unexpected POST {url}")

        session.get.side_effect = fake_get
        session.post.side_effect = fake_post

        with patch.object(proto, "authenticated_bootstrap"), \
             patch.object(proto, "human_delay"), \
             patch.object(proto, "_follow_reauth_with_retry", return_value="https://auth.openai.com/email-verification"), \
             patch.object(proto, "send_email_otp"), \
             patch.object(proto, "wait_for_otp", return_value="654321"), \
             patch.object(
                 proto,
                 "validate_email_otp",
                 return_value={
                     "continue_url": "https://auth.openai.com/mfa-challenge/fac_123",
                     "page": {"type": "mfa_challenge", "payload": {"factor_id": "fac_123"}},
                 },
             ), \
             patch.object(proto, "_mfa_issue_challenge", return_value={}) as mfa_issue, \
             patch.object(proto, "_resolve_totp_code", return_value="888999"), \
             patch.object(
                 proto,
                 "_mfa_verify",
                 return_value={
                     "continue_url": "https://auth.openai.com/reset-password/new-password",
                     "page": {"type": "reset_password_new_password"},
                     "oai-client-auth-session": {"post_login_add_password": True},
                 },
             ) as mfa_verify, \
             patch.object(proto, "resolve_candidate_password", return_value="StrongMfaPass!42"), \
             patch.object(proto, "request_sentinel_token", return_value={"token": "c2"}), \
             patch.object(proto, "build_sentinel_header", return_value=("tok2", None)), \
             patch.object(proto, "follow_oauth_callback", return_value="https://auth.openai.com/reset-password/success"):
            res = proto.setup_account_password(
                session,
                "mfa@example.test",
                access_token="at",
                totp_secret="JBSWY3DPEHPK3PXP",
            )

        mfa_issue.assert_called_once_with(session, "fac_123")
        mfa_verify.assert_called_once_with(session, "fac_123", "888999")
        self.assertTrue(res["ok"])
        self.assertEqual(res["password"], "StrongMfaPass!42")
        self.assertFalse(res["session_refreshed"])

    def test_remote_already_has_password_aborts_immediately(self):
        session = _FakeSession()
        session.get.side_effect = lambda url, **_k: _FakeResp(
            200,
            {"eligible": True if "change_password" in url else False},
            url=url,
        )
        with self.assertRaises(proto.AlreadyHasPasswordError):
            proto.setup_account_password(session, "haspw@example.test", access_token="at")
        session.post.assert_not_called()

    def test_authorize_landing_on_login_password_aborts_without_reset(self):
        session = _FakeSession()
        session.get.side_effect = lambda url, **_k: (
            _FakeResp(401, {}, url=url) if "eligibility" in url else _FakeResp(200, {"csrfToken": "c"}, url=url)
        )
        session.post.return_value = _FakeResp(200, {"url": "https://auth.openai.com/oauth/authorize?x=1"})

        with patch.object(proto, "authenticated_bootstrap"), \
             patch.object(proto, "human_delay"), \
             patch.object(proto, "_follow_reauth_with_retry", return_value="https://auth.openai.com/log-in/password"), \
             patch.object(proto, "send_email_otp") as send_otp:
            with self.assertRaises(proto.AlreadyHasPasswordError):
                proto.setup_account_password(session, "haspw@example.test", access_token="expired-at")
        send_otp.assert_not_called()

    def test_post_network_drop_raises_ambiguous_error(self):
        session = _FakeSession()

        def fake_get(url, **_kwargs):
            if "change_password/eligibility" in url:
                return _FakeResp(200, {"eligible": False}, url=url)
            if "add_password/eligibility" in url:
                return _FakeResp(200, {"eligible": True}, url=url)
            if url.endswith("/api/auth/csrf"):
                return _FakeResp(200, {"csrfToken": "c"}, url=url)
            return _FakeResp(200, text="ok", url="https://auth.openai.com/reset-password/new-password")

        def fake_post(url, **_kwargs):
            if "/api/auth/signin/openai" in url:
                return _FakeResp(200, {"url": "https://auth.openai.com/oauth/authorize?x=1"})
            if url == "https://auth.openai.com/api/accounts/password/add":
                raise ConnectionResetError("connection dropped mid-post")
            raise AssertionError(url)

        session.get.side_effect = fake_get
        session.post.side_effect = fake_post

        with patch.object(proto, "authenticated_bootstrap"), \
             patch.object(proto, "human_delay"), \
             patch.object(proto, "_follow_reauth_with_retry", return_value="https://auth.openai.com/reset-password/new-password"), \
             patch.object(proto, "resolve_candidate_password", return_value="StrongPass!9876"), \
             patch.object(proto, "request_sentinel_token", return_value={"token": "c"}), \
             patch.object(proto, "build_sentinel_header", return_value=("tok", None)):
            with self.assertRaises(proto.PasswordPostAmbiguousError):
                proto.setup_account_password(session, "drop@example.test", access_token="at")

    def test_sensitive_action_cooldown_is_not_retried_and_formats_unlock_time(self):
        resp = _FakeResp(
            403,
            {
                "error": {
                    "code": "sensitive_action_cooldown",
                    "cooldownAction": "password_change",
                    "param": "1797323133891",
                }
            },
        )
        err = RuntimeError("HTTP 403")
        err.response = resp  # type: ignore[attr-defined]
        self.assertFalse(proto.is_retryable_network_error(err))
        msg = proto.format_sensitive_cooldown_error(resp)
        self.assertIsNotNone(msg)
        self.assertIn("sensitive_action_cooldown", msg)
        self.assertIn("24 小时", msg)
        self.assertIn("预计解冻时间", msg)

    def test_reset_if_exists_switches_to_password_reset_on_eligibility(self):
        session = _FakeSession()
        seen_pending: list[str] = []
        seen_committed: list[str] = []

        def fake_get(url, **_kwargs):
            if "change_password/eligibility" in url:
                return _FakeResp(200, {"eligible": True}, url=url)
            if "add_password/eligibility" in url:
                return _FakeResp(200, {"eligible": False}, url=url)
            if url.endswith("/api/auth/csrf"):
                return _FakeResp(200, {"csrfToken": "csrf-reset"}, url=url)
            if "/reset-password/new-password" in url:
                return _FakeResp(200, text="ok", url="https://auth.openai.com/reset-password/new-password")
            raise AssertionError(f"unexpected GET {url}")

        def fake_post(url, **kwargs):
            if "/api/auth/signin/openai" in url:
                self.assertIn("post_login_password_reset=true", url)
                self.assertNotIn("post_login_add_password=true", url)
                return _FakeResp(200, {"url": "https://auth.openai.com/oauth/authorize?s=reset"}, url=url)
            if url == "https://auth.openai.com/api/accounts/password/reset":
                self.assertEqual(len(seen_pending), 1)
                self.assertEqual(json.loads(kwargs["data"])["password"], seen_pending[0])
                return _FakeResp(
                    200,
                    {"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=r1", "page": {"type": "external_url"}},
                    url=url,
                )
            raise AssertionError(f"unexpected POST {url}")

        session.get.side_effect = fake_get
        session.post.side_effect = fake_post

        with patch.object(proto, "authenticated_bootstrap"), \
             patch.object(proto, "human_delay"), \
             patch.object(proto, "_follow_reauth_with_retry", return_value="https://auth.openai.com/email-verification?auth_page=p1"), \
             patch.object(proto, "send_email_otp") as send_otp, \
             patch.object(proto, "wait_for_otp", return_value="654321"), \
             patch.object(
                 proto,
                 "validate_email_otp",
                 return_value={
                     "continue_url": "https://auth.openai.com/reset-password/new-password?auth_page=p2",
                     "page": {"type": "reset_password_new_password"},
                     "oai-client-auth-session": {"post_login_add_password": False, "reauth": True},
                 },
             ), \
             patch.object(proto, "resolve_candidate_password", return_value="ResetStrong!9876"), \
             patch.object(proto, "request_sentinel_token", return_value={"token": "c1"}), \
             patch.object(proto, "build_sentinel_header", return_value=("sent-tok", None)), \
             patch.object(proto, "follow_oauth_callback", return_value="https://chatgpt.com/"), \
             patch.object(proto, "fetch_session", return_value={"accessToken": "fresh-at-reset"}):
            res = proto.setup_account_password(
                session,
                "remote-haspw@example.test",
                access_token="old-at",
                reset_if_exists=True,
                on_pending_password=seen_pending.append,
                on_password_set=seen_committed.append,
            )

        send_otp.assert_called_once_with(session)
        self.assertTrue(res["ok"])
        self.assertTrue(res["password_reset"])
        self.assertEqual(res["mode"], "reset")
        self.assertEqual(res["password"], "ResetStrong!9876")
        self.assertEqual(seen_committed, ["ResetStrong!9876"])
        self.assertTrue(res["session_refreshed"])
        self.assertEqual(res["access_token"], "fresh-at-reset")

    def test_reset_if_exists_falls_back_from_login_password_and_retries_already_used(self):
        session = _FakeSession()
        signin_urls: list[str] = []
        reset_passwords: list[str] = []

        def fake_get(url, **_kwargs):
            if url.endswith("/api/auth/csrf"):
                return _FakeResp(200, {"csrfToken": "csrf-fb"}, url=url)
            if "/reset-password/new-password" in url:
                return _FakeResp(200, text="ok", url="https://auth.openai.com/reset-password/new-password")
            raise AssertionError(f"unexpected GET {url}")

        def fake_post(url, **kwargs):
            if "/api/auth/signin/openai" in url:
                signin_urls.append(url)
                return _FakeResp(200, {"url": f"https://auth.openai.com/oauth/authorize?n={len(signin_urls)}"}, url=url)
            if url == "https://auth.openai.com/api/accounts/password/reset":
                pw = json.loads(kwargs["data"])["password"]
                reset_passwords.append(pw)
                if len(reset_passwords) == 1:
                    return _FakeResp(400, {"error": {"code": "password_already_used"}}, url=url)
                return _FakeResp(200, {"continue_url": "https://auth.openai.com/reset-password/success"}, url=url)
            raise AssertionError(f"unexpected POST {url}")

        session.get.side_effect = fake_get
        session.post.side_effect = fake_post

        with patch.object(proto, "_warm_login_fingerprint_context"), \
             patch.object(proto, "human_delay"), \
             patch.object(
                 proto,
                 "_follow_reauth_with_retry",
                 side_effect=[
                     "https://auth.openai.com/log-in/password",
                     "https://auth.openai.com/email-verification?auth_page=p2",
                 ],
             ), \
             patch.object(proto, "send_email_otp") as send_otp, \
             patch.object(proto, "wait_for_otp", return_value="112233"), \
             patch.object(
                 proto,
                 "validate_email_otp",
                 return_value={
                     "continue_url": "https://auth.openai.com/reset-password/new-password",
                     "page": {"type": "reset_password_new_password"},
                 },
             ), \
             patch.object(proto, "resolve_candidate_password", return_value="OldColliding!123"), \
             patch.object(proto, "_configured_fixed_password", return_value=""), \
             patch.object(proto, "_regenerate_non_colliding_password", return_value="BrandNewPwd!456"), \
             patch.object(proto, "request_sentinel_token", return_value={"token": "c2"}), \
             patch.object(proto, "build_sentinel_header", return_value=("tok", None)), \
             patch.object(proto, "follow_oauth_callback", return_value="https://auth.openai.com/reset-password/success"):
            res = proto.setup_account_password(
                session,
                "noat-haspw@example.test",
                access_token="",
                reset_if_exists=True,
            )

        self.assertEqual(len(signin_urls), 2)
        self.assertIn("post_login_add_password=true", signin_urls[0])
        self.assertIn("post_login_password_reset=true", signin_urls[1])
        send_otp.assert_called_once_with(session)
        self.assertEqual(reset_passwords, ["OldColliding!123", "BrandNewPwd!456"])
        self.assertTrue(res["ok"])
        self.assertTrue(res["password_reset"])
        self.assertEqual(res["password"], "BrandNewPwd!456")

    def test_reset_if_exists_keeps_add_flow_for_passwordless_account(self):
        session = _FakeSession()

        def fake_get(url, **_kwargs):
            if "change_password/eligibility" in url:
                return _FakeResp(200, {"eligible": False}, url=url)
            if "add_password/eligibility" in url:
                return _FakeResp(200, {"eligible": True}, url=url)
            if url.endswith("/api/auth/csrf"):
                return _FakeResp(200, {"csrfToken": "csrf-add"}, url=url)
            raise AssertionError(f"unexpected GET {url}")

        def fake_post(url, **_kwargs):
            if "/api/auth/signin/openai" in url:
                self.assertIn("post_login_add_password=true", url)
                return _FakeResp(200, {"url": "https://auth.openai.com/oauth/authorize?s=add"}, url=url)
            if url == "https://auth.openai.com/api/accounts/password/add":
                return _FakeResp(200, {"continue_url": "https://auth.openai.com/reset-password/success"}, url=url)
            raise AssertionError(f"unexpected POST {url}")

        session.get.side_effect = fake_get
        session.post.side_effect = fake_post

        with patch.object(proto, "authenticated_bootstrap"), \
             patch.object(proto, "human_delay"), \
             patch.object(proto, "_follow_reauth_with_retry", return_value="https://auth.openai.com/reset-password/new-password"), \
             patch.object(proto, "resolve_candidate_password", return_value="PureAddPass!789"), \
             patch.object(proto, "request_sentinel_token", return_value={"token": "c3"}), \
             patch.object(proto, "build_sentinel_header", return_value=("tok", None)), \
             patch.object(proto, "follow_oauth_callback", return_value="https://auth.openai.com/reset-password/success"):
            res = proto.setup_account_password(
                session,
                "still-nopw@example.test",
                access_token="at",
                reset_if_exists=True,
            )

        self.assertTrue(res["ok"])
        self.assertFalse(res["password_reset"])
        self.assertEqual(res["mode"], "add")


class PasswordSetupServiceRoutesAndInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        accounts = [
            {
                "id": 1,
                "email": "nopw1@example.test",
                "access_token": "at-1",
                "email_source": "cloudmail",
                "live_check_status": "live",
                "extra_json": json.dumps({}),
            },
            {
                "id": 2,
                "email": "haspw2@example.test",
                "access_token": "at-2",
                "email_source": "cloudmail",
                "live_check_status": "live",
                "extra_json": json.dumps({"registration_password": "ExistingPassword!1"}),
            },
            {
                "id": 3,
                "email": "dead3@example.test",
                "access_token": "at-3",
                "email_source": "cloudmail",
                "live_check_status": "deactivated",
                "extra_json": json.dumps({}),
            },
            {
                "id": 4,
                "email": "nopw4@example.test",
                "access_token": "at-4",
                "email_source": "icloud",
                "live_check_status": "live",
                "extra_json": json.dumps({}),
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
        self.log_patch = patch.object(svc, "_LOG_DIR", root / "logs")
        self.log_patch.start()
        self.addCleanup(self.log_patch.stop)
        reg_pw_ext._SCHEMA_READY_PATH = None
        self.addCleanup(lambda: setattr(reg_pw_ext, "_SCHEMA_READY_PATH", None))
        self.email_patch = patch.object(email_cfg, "USE_EMAIL_SERVICE", True)
        self.email_patch.start()
        self.addCleanup(self.email_patch.stop)
        self.rate_patch = patch.object(svc, "_wait_for_rate_slot")
        self.rate_patch.start()
        self.addCleanup(self.rate_patch.stop)

    def _wait_account_done(self, acc_id: int, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            acc = db.get_account(acc_id) or {}
            if acc.get("password_setup_status") in ("success", "failed", "skipped") and not svc.is_running(acc_id):
                return acc
            time.sleep(0.03)
        raise AssertionError(f"account {acc_id} did not settle within {timeout}s")

    def _wait_inspection_done(self, run_id: int, timeout: float = 8.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            listing = inspection_svc.list_inspections()
            for item in listing["items"]:
                if item["id"] == run_id and item["status"] in ("completed", "failed", "stopped", "interrupted"):
                    return item
            time.sleep(0.04)
        raise AssertionError(f"inspection {run_id} did not finish within {timeout}s")

    def test_single_and_bulk_routes_strictly_target_passwordless_accounts(self):
        app = create_app(auth_code="secret")
        client = app.test_client()
        login = client.post("/login", data={"auth_code": "secret", "next": "/"})
        self.assertEqual(login.status_code, 302)

        # 已有密码账号单个请求必须被拒绝（400）
        r_haspw = client.post("/api/accounts/2/password-setup", json={})
        self.assertEqual(r_haspw.status_code, 400)
        self.assertIn("已有密码", r_haspw.get_json()["error"])

        # 已废账号单个请求必须被拒绝（400）
        r_dead = client.post("/api/accounts/3/password-setup", json={})
        self.assertEqual(r_dead.status_code, 400)

        # 单个无密码账号成功设置并落库 + 刷新 AT + 日志可读
        def fake_setup(session, email, **kwargs):
            kwargs["on_pending_password"]("NewStrongPwd!123")
            kwargs["on_password_set"]("NewStrongPwd!123")
            return {
                "ok": True,
                "password": "NewStrongPwd!123",
                "access_token": "refreshed-at-1",
                "session": {"user": {"id": "u-1", "name": "User One"}, "expires": "2027-01-01T00:00:00Z"},
                "session_refreshed": True,
            }

        with patch.object(svc, "BrowserSession", side_effect=lambda **_k: _FakeSession()), \
             patch.object(svc, "close_browser_session"), \
             patch.object(svc, "setup_account_password", side_effect=fake_setup):
            r_ok = client.post("/api/accounts/1/password-setup", json={})
            self.assertEqual(r_ok.status_code, 202)
            acc1 = self._wait_account_done(1)

        self.assertEqual(acc1["password_setup_status"], "success")
        self.assertEqual(proto.extract_account_password(acc1), "NewStrongPwd!123")
        self.assertEqual(proto.extract_pending_password(acc1), "")
        self.assertEqual(acc1["access_token"], "refreshed-at-1")
        self.assertIn("NewStrongPwd!123", acc1["copy_line"])
        self.assertEqual(reg_pw_ext.get_saved_password("nopw1@example.test"), "NewStrongPwd!123")

        # 紧凑列表字段可见 password_setup_status
        compact = _compact_account_for_list(acc1)
        self.assertEqual(compact["password"], "NewStrongPwd!123")
        self.assertEqual(compact["password_setup_status"], "success")

        # 日志端点返回内容且不泄露密码原文
        r_log = client.get("/api/accounts/1/password-setup-log")
        self.assertEqual(r_log.status_code, 200)
        log_data = r_log.get_json()
        self.assertTrue(log_data["ok"])
        self.assertIn("设置密码完成", log_data["log"])
        self.assertNotIn("NewStrongPwd!123", log_data["log"])

        # 批量接口：传 [1(现已有密码), 2(原有密码), 3(已废), 4(无密码)] -> 仅 4 入队，其余自动跳过
        with patch.object(svc, "BrowserSession", side_effect=lambda **_k: _FakeSession()), \
             patch.object(svc, "close_browser_session"), \
             patch.object(svc, "setup_account_password", side_effect=fake_setup):
            r_bulk = client.post("/api/accounts/password-setup-bulk", json={"account_ids": [1, 2, 3, 4]})
            self.assertEqual(r_bulk.status_code, 202)
            bulk_data = r_bulk.get_json()
            self.assertEqual(bulk_data["started_count"], 1)
            self.assertEqual(bulk_data["started"][0]["id"], 4)
            self.assertEqual(bulk_data["skipped_count"], 3)
            acc4 = self._wait_account_done(4)
        self.assertEqual(acc4["password_setup_status"], "success")
        self.assertEqual(proto.extract_account_password(acc4), "NewStrongPwd!123")

    def test_one_click_inspection_password_setup_preview_run_and_retry(self):
        # 预览仅统计无密码且未废账号（id=1 和 id=4，共 2 个）
        preview = inspection_svc.preview_inspection(mode="password_setup", archived="0", scope="all")
        self.assertEqual(preview["total_count"], 2)

        # 模拟：账号 1 失败，账号 4 服务端返回已有密码（安全跳过）
        def fake_setup(session, email, **kwargs):
            if email == "nopw1@example.test":
                raise RuntimeError("mock otp timeout")
            raise proto.AlreadyHasPasswordError("OpenAI 服务端显示该账号已设置密码，已安全跳过")

        with patch.object(svc, "BrowserSession", side_effect=lambda **_k: _FakeSession()), \
             patch.object(svc, "close_browser_session"), \
             patch.object(svc, "setup_account_password", side_effect=fake_setup):
            run, created = inspection_svc.start_inspection(
                workers=2, archived="0", mode="password_setup", scope="all",
            )
            self.assertTrue(created)
            done = self._wait_inspection_done(run["id"])

        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["total_count"], 2)
        self.assertEqual(done["password_setup_success_count"], 0)
        self.assertEqual(done["password_setup_failed_count"], 1)
        self.assertEqual(done["skipped_count"], 1)

        failures = db.list_account_inspection_failures(done["id"])
        by_id = {f["account_id"]: f for f in failures["items"]}
        self.assertEqual(by_id[1]["status"], "password_setup_failed")
        self.assertEqual(by_id[4]["status"], "password_already_set")

        # 历史失败重试：仅重试 status='password_setup_failed' 的账号 1（不会重试已跳过的账号 4）
        retry_preview = inspection_svc.preview_inspection(
            mode="password_setup", archived="0", scope="history_failed", source_inspection_id=done["id"],
        )
        self.assertEqual(retry_preview["total_count"], 1)

        def fake_setup_ok(session, email, **kwargs):
            kwargs["on_password_set"]("RetriedPass!2026")
            return {"ok": True, "password": "RetriedPass!2026", "session_refreshed": False}

        with patch.object(svc, "BrowserSession", side_effect=lambda **_k: _FakeSession()), \
             patch.object(svc, "close_browser_session"), \
             patch.object(svc, "setup_account_password", side_effect=fake_setup_ok):
            run2, created2 = inspection_svc.start_inspection(
                workers=1, archived="0", mode="password_setup", scope="history_failed", source_inspection_id=done["id"],
            )
            self.assertTrue(created2)
            done2 = self._wait_inspection_done(run2["id"])

        self.assertEqual(done2["status"], "completed")
        self.assertEqual(done2["password_setup_success_count"], 1)
        self.assertEqual(done2["password_setup_failed_count"], 0)
        self.assertEqual(proto.extract_account_password(db.get_account(1)), "RetriedPass!2026")

        # 再次重试同一历史任务：因为账号 1 已有密码，预览应为 0
        retry_preview_after = inspection_svc.preview_inspection(
            mode="password_setup", archived="0", scope="history_failed", source_inspection_id=done["id"],
        )
        self.assertEqual(retry_preview_after["total_count"], 0)

    def test_recover_interrupted_password_setups(self):
        claimed, reason = svc.claim_account_password_setup(1, trigger="manual")
        self.assertTrue(claimed)
        self.assertEqual(reason, "ok")
        recovered = svc.recover_interrupted_password_setups()
        self.assertEqual(recovered, 1)
        acc1 = db.get_account(1)
        self.assertEqual(acc1["password_setup_status"], "failed")
        self.assertIn("中断", acc1["password_setup_error"])

    def test_dead_account_error_marks_account_deactivated(self):
        with patch.object(svc, "BrowserSession", side_effect=lambda **_k: _FakeSession()), \
             patch.object(svc, "close_browser_session"), \
             patch.object(svc, "setup_account_password", side_effect=AccountUnusableError("账号已废弃（account_deactivated）", error_code="account_deactivated")):
            queued = svc.enqueue_account_password_setup(account_id=1, trigger="manual")
            self.assertTrue(queued["accepted"])
            res = queued["future"].result(timeout=5)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("deactivated"))
        acc1 = db.get_account(1)
        self.assertEqual(acc1["live_check_status"], "deactivated")

    def test_cooldown_error_is_recorded_cleanly_without_class_prefix(self):
        cooldown_msg = "OpenAI 安全冷却（sensitive_action_cooldown/password_change）：需等待 24 小时后重新操作，预计解冻时间：2026-12-15 16:25:33"
        with patch.object(svc, "BrowserSession", side_effect=lambda **_k: _FakeSession()), \
             patch.object(svc, "close_browser_session"), \
             patch.object(svc, "setup_account_password", side_effect=proto.SensitiveActionCooldownError(cooldown_msg)):
            queued = svc.enqueue_account_password_setup(account_id=1, trigger="manual", reset_if_exists=True)
            self.assertTrue(queued["accepted"])
            res = queued["future"].result(timeout=5)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("cooldown"))
        self.assertEqual(res["error"], cooldown_msg)
        acc1 = db.get_account(1)
        self.assertEqual(acc1["password_setup_status"], "failed")
        self.assertEqual(acc1["password_setup_error"], cooldown_msg)

    def test_reset_if_exists_routes_and_inspection_still_exclude_local_password_accounts(self):
        app = create_app(auth_code="secret")
        client = app.test_client()
        self.assertEqual(client.post("/login", data={"auth_code": "secret", "next": "/"}).status_code, 302)

        # 1. 本地已有密码的账号（id=2）即使开启 reset_if_exists=True 也必须被单个/批量/一键预览拒绝或跳过
        r_haspw = client.post("/api/accounts/2/password-setup", json={"reset_if_exists": True})
        self.assertEqual(r_haspw.status_code, 400)
        self.assertIn("已有密码", r_haspw.get_json()["error"])

        # 非布尔参数校验
        r_bad_single = client.post("/api/accounts/1/password-setup", json={"reset_if_exists": "yes"})
        self.assertEqual(r_bad_single.status_code, 400)
        r_bad_bulk = client.post("/api/accounts/password-setup-bulk", json={"account_ids": [1], "reset_if_exists": 1})
        self.assertEqual(r_bad_bulk.status_code, 400)
        r_bad_insp = client.post("/api/accounts/inspections/preview", json={"mode": "live", "reset_if_exists": True})
        self.assertEqual(r_bad_insp.status_code, 400)

        # 2. 单个账号传 reset_if_exists=True 正确透传到 setup_account_password
        seen_calls: list[tuple[str, bool]] = []

        def fake_setup(session, email, **kwargs):
            seen_calls.append((email, bool(kwargs.get("reset_if_exists"))))
            kwargs["on_password_set"]("ResetViaOption!1")
            return {
                "ok": True,
                "password": "ResetViaOption!1",
                "password_reset": bool(kwargs.get("reset_if_exists")),
                "mode": "reset" if kwargs.get("reset_if_exists") else "add",
                "session_refreshed": False,
            }

        with patch.object(svc, "BrowserSession", side_effect=lambda **_k: _FakeSession()), \
             patch.object(svc, "close_browser_session"), \
             patch.object(svc, "setup_account_password", side_effect=fake_setup):
            r_single = client.post("/api/accounts/1/password-setup", json={"reset_if_exists": True})
            self.assertEqual(r_single.status_code, 202)
            acc1 = self._wait_account_done(1)

        self.assertEqual(seen_calls, [("nopw1@example.test", True)])
        self.assertEqual(acc1["password_setup_status"], "success")
        self.assertIn("重设", acc1["password_setup_message"])
        self.assertEqual(proto.extract_account_password(acc1), "ResetViaOption!1")

        # 3. 一键设密码预览与执行：仍严格仅选本地无密码账号（此时仅剩 id=4），并持久化 selection.reset_if_exists=True
        r_prev = client.post(
            "/api/accounts/inspections/preview",
            json={"mode": "password_setup", "archived": "0", "scope": "all", "reset_if_exists": True},
        )
        self.assertEqual(r_prev.status_code, 200)
        self.assertEqual(r_prev.get_json()["total_count"], 1)

        seen_calls.clear()
        with patch.object(svc, "BrowserSession", side_effect=lambda **_k: _FakeSession()), \
             patch.object(svc, "close_browser_session"), \
             patch.object(svc, "setup_account_password", side_effect=fake_setup):
            r_start = client.post(
                "/api/accounts/inspections",
                json={"workers": 1, "mode": "password_setup", "archived": "0", "scope": "all", "reset_if_exists": True},
            )
            self.assertEqual(r_start.status_code, 202)
            task_id = r_start.get_json()["task"]["id"]
            done = self._wait_inspection_done(task_id)

        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["password_setup_success_count"], 1)
        self.assertEqual(done["selection"].get("reset_if_exists"), True)
        self.assertEqual(seen_calls, [("nopw4@example.test", True)])
        self.assertEqual(proto.extract_account_password(db.get_account(4)), "ResetViaOption!1")

        # 4. 批量接口传 [1, 2, 3, 4] 且 reset_if_exists=True：全部已有本地密码或已废，仍全部跳过（0 入队）
        r_bulk = client.post(
            "/api/accounts/password-setup-bulk",
            json={"account_ids": [1, 2, 3, 4], "reset_if_exists": True},
        )
        self.assertEqual(r_bulk.status_code, 202)
        self.assertEqual(r_bulk.get_json()["started_count"], 0)
        self.assertEqual(r_bulk.get_json()["skipped_count"], 4)


if __name__ == "__main__":
    unittest.main()
