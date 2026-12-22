# -*- coding: utf-8 -*-
"""继续注册（registration_resume）防无密码 / 防假密码源头保护回归测试。"""
from __future__ import annotations

import base64
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from requests.cookies import RequestsCookieJar

import main
from core import (
    account_inspection_service as inspection_svc,
    db,
    password_setup as pw_proto,
    registration_resume_password_ext as resume_pw_ext,
)
from core.openai_auth import AccountUnusableError
from core.registration_service import StopRequested


def _encode_auth_session_cookie(payload: dict, *, jwt_style: bool = False) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    if not jwt_style:
        return body + ".sig"
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{header}.{body}.sig"


class ResumePasswordChainTests(unittest.TestCase):
    def setUp(self):
        from tests.test_protocol_registration_alignment import RegistrationChainTests
        RegistrationChainTests.setUp(self)

    def _attach_auth_cookie(self, payload: dict, *, jwt_style: bool = False, path: str = "/") -> None:
        jar = RequestsCookieJar()
        jar.set(
            "oai-client-auth-session",
            _encode_auth_session_cookie(payload, jwt_style=jwt_style),
            domain="auth.openai.com",
            path=path,
        )
        self.patches["BrowserSession"].return_value.session.cookies = jar

    def test_layer_a_passwordless_signup_cookie_keeps_password_registration_branch(self):
        p = self.patches
        p["follow_authorize"].return_value = "https://auth.openai.com/email-verification?auth_page=p1"
        self._attach_auth_cookie({"email_verification_mode": "passwordless_signup", "signup_mode": "email_signup"})
        account = {"extra_json": json.dumps({"registration_password": "SavedStrong!1234"})}

        with patch.object(db, "get_account_by_email", return_value=account), \
             patch.object(resume_pw_ext, "ensure_resumed_account_password") as guard:
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)

        self.assertTrue(res["success"])
        p["navigate_create_account_password"].assert_called_once()
        p["register_user"].assert_called_once()
        self.assertEqual(p["register_user"].call_args.args[2], "SavedStrong!1234")
        p["generate_registration_password"].assert_not_called()
        p["continue_existing_login"].assert_not_called()
        guard.assert_not_called()
        self.assertEqual(p["save_account_data"].call_args.kwargs["extra"]["registration_password"], "SavedStrong!1234")

    def test_layer_a_jwt_style_and_scoped_path_passwordless_signup_cookie_keeps_password_branch(self):
        p = self.patches
        p["follow_authorize"].return_value = "https://auth.openai.com/email-verification?auth_page=p1"
        self._attach_auth_cookie(
            {"email_verification_mode": "passwordless_signup"},
            jwt_style=True,
            path="/email-verification",
        )
        account = {"extra_json": json.dumps({"registration_password": "SavedStrong!1234"})}

        with patch.object(db, "get_account_by_email", return_value=account), \
             patch.object(resume_pw_ext, "ensure_resumed_account_password") as guard:
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)

        self.assertTrue(res["success"])
        p["register_user"].assert_called_once()
        self.assertEqual(p["register_user"].call_args.args[2], "SavedStrong!1234")
        p["continue_existing_login"].assert_not_called()
        guard.assert_not_called()

    def test_layer_a_passwordless_login_cookie_keeps_existing_otp_branch(self):
        p = self.patches
        p["follow_authorize"].return_value = "https://auth.openai.com/email-verification?auth_page=p1"
        self._attach_auth_cookie({"email_verification_mode": "passwordless_login"}, jwt_style=True)
        p["continue_existing_login"].return_value = (
            "SavedStrong!1234",
            {"page": {"type": "email_otp_verification"}, "continue_url": "/email-verification", "_otp_already_sent": True},
        )

        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": True, "add_eligible": False, "change_status": 200, "add_status": 200},
        ) as elig, patch.object(resume_pw_ext, "setup_account_password") as repair:
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)

        self.assertTrue(res["success"])
        p["register_user"].assert_not_called()
        p["continue_existing_login"].assert_called_once()
        elig.assert_called_once()
        repair.assert_not_called()
        self.assertEqual(p["save_account_data"].call_args.kwargs["extra"]["registration_password"], "SavedStrong!1234")

    def test_layer_b_repairs_passwordless_resumed_account_and_refreshes_session(self):
        p = self.patches
        p["follow_authorize"].return_value = "https://auth.openai.com/email-verification?auth_page=p1"
        self._attach_auth_cookie({"email_verification_mode": "passwordless_login"})
        p["continue_existing_login"].return_value = (
            "SavedStrong!1234",
            {"page": {"type": "email_otp_verification"}, "continue_url": "/email-verification", "_otp_already_sent": True},
        )

        repaired_session = {"user": {"email": "a@example.com", "id": "u-1"}, "account": {"planType": "free"}, "accessToken": "fresh-at-after-add"}
        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": False, "add_eligible": True, "change_status": 200, "add_status": 200},
        ), patch.object(
            resume_pw_ext,
            "setup_account_password",
            return_value={
                "ok": True,
                "password": "SavedStrong!1234",
                "access_token": "fresh-at-after-add",
                "session": repaired_session,
                "session_refreshed": True,
            },
        ) as repair:
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)

        self.assertTrue(res["success"])
        repair.assert_called_once()
        self.assertEqual(repair.call_args.kwargs["pending_password"], "SavedStrong!1234")
        self.assertIs(repair.call_args.kwargs["reset_if_exists"], False)
        self.assertEqual(p["save_account_data"].call_args.kwargs["access_token"], "fresh-at-after-add")
        self.assertEqual(p["save_account_data"].call_args.kwargs["extra"]["registration_password"], "SavedStrong!1234")
        self.assertIsNone(p["save_account_data"].call_args.kwargs["extra"].get("pending_set_password"))

    def test_layer_b_partial_eligibility_add_true_change_none_triggers_repair(self):
        p = self.patches
        p["continue_existing_login"].return_value = (
            "SavedStrong!1234",
            {"page": {"type": "email_otp_verification"}, "continue_url": "/email-verification", "_otp_already_sent": True},
        )
        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": None, "add_eligible": True, "change_status": 500, "add_status": 200},
        ), patch.object(
            resume_pw_ext,
            "setup_account_password",
            return_value={"ok": True, "password": "SavedStrong!1234", "access_token": None, "session": None, "session_refreshed": False},
        ) as repair:
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)
        self.assertTrue(res["success"])
        repair.assert_called_once()
        self.assertEqual(p["save_account_data"].call_args.kwargs["extra"]["registration_password"], "SavedStrong!1234")

    def test_layer_b_passwordless_signup_validate_result_triggers_repair_even_if_eligibility_unchecked(self):
        p = self.patches
        p["follow_authorize"].return_value = "https://auth.openai.com/email-verification?auth_page=p1"
        p["continue_existing_login"].return_value = (
            "SavedStrong!1234",
            {"page": {"type": "email_otp_verification"}, "continue_url": "/email-verification", "_otp_already_sent": True},
        )
        p["validate_email_otp"].return_value = {
            "page": {"type": "about_you"},
            "continue_url": "/about-you",
            "oai-client-auth-session": {"email_verification_mode": "passwordless_signup"},
        }

        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": False, "change_eligible": None, "add_eligible": None, "change_status": 401, "add_status": None},
        ), patch.object(
            resume_pw_ext,
            "setup_account_password",
            side_effect=TimeoutError("otp timeout"),
        ) as repair, patch.object(resume_pw_ext, "clear_unconfirmed_checkpoint_password") as clear_cp:
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)

        self.assertTrue(res["success"])
        repair.assert_called_once()
        clear_cp.assert_called_once()
        saved_extra = p["save_account_data"].call_args.kwargs["extra"]
        self.assertEqual(saved_extra["registration_password"], "")
        self.assertEqual(saved_extra["pending_set_password"], "SavedStrong!1234")

    def test_layer_b_stop_requested_propagates_without_clearing_checkpoint(self):
        p = self.patches
        p["continue_existing_login"].return_value = (
            "SavedStrong!1234",
            {"page": {"type": "email_otp_verification"}, "continue_url": "/email-verification", "_otp_already_sent": True},
        )
        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": False, "add_eligible": True, "change_status": 200, "add_status": 200},
        ), patch.object(
            resume_pw_ext,
            "setup_account_password",
            side_effect=StopRequested("user stopped"),
        ), patch.object(resume_pw_ext, "clear_unconfirmed_checkpoint_password") as clear_cp:
            with self.assertRaises(StopRequested):
                main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)
        clear_cp.assert_not_called()

    def test_layer_b_already_has_password_preserves_saved_password(self):
        p = self.patches
        p["continue_existing_login"].return_value = (
            "SavedStrong!1234",
            {"page": {"type": "email_otp_verification"}, "continue_url": "/email-verification", "_otp_already_sent": True},
        )
        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": False, "add_eligible": True, "change_status": 200, "add_status": 200},
        ), patch.object(
            resume_pw_ext,
            "setup_account_password",
            side_effect=pw_proto.AlreadyHasPasswordError("already has password"),
        ), patch.object(resume_pw_ext, "clear_unconfirmed_checkpoint_password") as clear_cp:
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)
        self.assertTrue(res["success"])
        clear_cp.assert_not_called()
        self.assertEqual(p["save_account_data"].call_args.kwargs["extra"]["registration_password"], "SavedStrong!1234")

    def test_layer_b_account_unusable_propagates_without_saving_dead_account(self):
        p = self.patches
        p["continue_existing_login"].return_value = (
            "SavedStrong!1234",
            {"page": {"type": "email_otp_verification"}, "continue_url": "/email-verification", "_otp_already_sent": True},
        )
        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": False, "add_eligible": True, "change_status": 200, "add_status": 200},
        ), patch.object(
            resume_pw_ext,
            "setup_account_password",
            side_effect=AccountUnusableError("账号已废弃", error_code="account_deactivated"),
        ):
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)
        self.assertFalse(res["success"])
        p["save_account_data"].assert_not_called()
        self.assertEqual(self.release.call_args.kwargs["status"], "failed")

    def test_layer_b_without_email_service_clears_ghost_password_without_repair(self):
        p = self.patches
        p["continue_existing_login"].return_value = (
            "SavedStrong!1234",
            {"page": {"type": "email_otp_verification"}, "continue_url": "/email-verification", "_otp_already_sent": True},
        )
        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": False, "add_eligible": True, "change_status": 200, "add_status": 200},
        ), patch.object(resume_pw_ext._email_cfg, "USE_EMAIL_SERVICE", False), \
             patch.object(resume_pw_ext, "setup_account_password") as repair, \
             patch.object(resume_pw_ext, "clear_unconfirmed_checkpoint_password") as clear_cp:
            res = main.run_registration("a@example.com", "Test User", "1990-01-01", otp_code="123456", resume_registration=True)
        self.assertTrue(res["success"])
        repair.assert_not_called()
        clear_cp.assert_called_once()
        saved_extra = p["save_account_data"].call_args.kwargs["extra"]
        self.assertEqual(saved_extra["registration_password"], "")
        self.assertEqual(saved_extra["pending_set_password"], "SavedStrong!1234")


class ResumePasswordSqlitePersistenceTests(unittest.TestCase):
    """使用真实临时 SQLite 验证：补设失败时彻底清空假密码且可被「一键设密码」接管。"""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        missing = root / "missing.json"
        stack.enter_context(
            patch.multiple(
                db,
                _ACCOUNTS_JSON=root / "accounts.json",
                _JOBS_JSON=root / "jobs.json",
                _OUTLOOK_JSON=missing,
                _GENERIC_API_EMAIL_JSON=missing,
                _DOMAIN_EMAIL_JSON=missing,
                _LEGACY_ACCOUNTS_JSON=missing,
                _LEGACY_JOBS_JSON=missing,
                _LEGACY_OUTLOOK_JSON=missing,
                _LEGACY_SQLITE=root / "missing.db",
                _CODEX_DIR=root / "codex",
                _CODEX_AGENT_DIR=root / "agent",
                _LEGACY_CODEX_EXPORT_STATE=missing,
                _LOG_DIR=root / "logs",
                _SQLITE_READY=False,
                _SQLITE_READY_PATH=None,
            )
        )
        self.account = {
            "id": 9001,
            "email": "ghost@example.test",
            "email_source": "cloudmail",
            "access_token": "",
            "created_at": "2026-12-22T08:00:00",
            "updated_at": "2026-12-22T08:00:00",
            "extra_json": json.dumps(
                {
                    "registration_stage": "password_registered",
                    "registration_password": "GhostPass!1234",
                }
            ),
        }
        db._save_accounts([self.account])

    def test_failed_auto_repair_clears_ghost_password_and_exposes_to_one_click_password_setup(self):
        from core.account_export import save_account_data
        from core.protocol_registration import install_registration_checkpoint

        sess = MagicMock()
        sess.proxy = ""
        sess.device_id = "dev-9001"
        sess.sentinel_sid = "sid-9001"
        sess.browser_profile = None
        sess._registration_password = "GhostPass!1234"
        sess.blocked_until = 9999999999.0
        sess.blocked_reason = "403"

        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": False, "add_eligible": True, "change_status": 200, "add_status": 200},
        ), patch.object(
            resume_pw_ext,
            "setup_account_password",
            side_effect=RuntimeError("mock add failed"),
        ), patch.object(resume_pw_ext._email_cfg, "USE_EMAIL_SERVICE", True):
            guard = resume_pw_ext.ensure_resumed_account_password(
                sess,
                email="ghost@example.test",
                access_token="valid-at-9001",
                session_info={"user": {"email": "ghost@example.test", "id": "u-9001"}, "account": {"planType": "free"}},
                registration_password="GhostPass!1234",
                validate_result={"page": {"type": "about_you"}},
                did_create_account=True,
            )

        self.assertTrue(guard["password_confirmed_absent"])
        self.assertEqual(guard["password"], "")
        self.assertEqual(guard["extra_patch"], {"pending_set_password": "GhostPass!1234"})
        sess.reset_circuit_breaker.assert_called_once()
        self.assertIsNone(sess._registration_password)

        # 模拟 main.py 阶段 7 + 阶段 8 真实落库，验证假密码绝不会复活
        checkpoint = install_registration_checkpoint(
            sess,
            "ghost@example.test",
            guard["session_info"],
            guard["access_token"],
            guard["password"],
        )
        checkpoint(totp_secret="JBSWY3DPEHPK3PXP")
        save_account_data(
            email="ghost@example.test",
            access_token=guard["access_token"],
            totp_secret="JBSWY3DPEHPK3PXP",
            email_source="cloudmail",
            auto_plan_check=False,
            auto_twofa=False,
            extra={
                "registration_stage": "complete",
                "user": guard["session_info"]["user"],
                "account": guard["session_info"]["account"],
                "registration_password": guard["password"],
                **guard["extra_patch"],
            },
        )

        stored = db.get_account(9001)
        self.assertEqual(pw_proto.extract_account_password(stored), "")
        self.assertEqual(pw_proto.extract_pending_password(stored), "GhostPass!1234")
        self.assertNotIn("GhostPass!1234", stored.get("copy_line") or "")
        self.assertEqual(stored.get("password_setup_status"), "failed")
        self.assertIn("远端无密码", stored.get("password_setup_error") or "")

        # 必须能被「一键设密码」立即筛选出来（all 与 failed 均包含）
        self.assertEqual(
            inspection_svc.preview_inspection(mode="password_setup", archived="0", scope="all")["total_count"],
            1,
        )
        self.assertEqual(
            inspection_svc.preview_inspection(mode="password_setup", archived="0", scope="failed")["total_count"],
            1,
        )

    def test_successful_auto_repair_persists_password_immediately_and_clears_stale_pending(self):
        from core.account_export import save_account_data

        # 预先模拟上次失败后留下的 stale pending_set_password 与 failed 状态
        db._save_accounts([
            {
                **self.account,
                "password_setup_status": "failed",
                "password_setup_ok": False,
                "password_setup_error": "old error",
                "extra_json": json.dumps(
                    {
                        "registration_stage": "password_registered",
                        "registration_password": "",
                        "pending_set_password": "StalePending!12",
                    }
                ),
            }
        ])

        sess = MagicMock()
        sess.proxy = ""
        sess.device_id = "dev-9001"
        sess.sentinel_sid = "sid-9001"
        sess.browser_profile = None

        def fake_setup(*_args, **kwargs):
            # 模拟 /password/add 已成功但紧接着 Stage 6 收到 StopRequested
            kwargs["on_password_set"]("RepairedReal!1234")
            raise StopRequested("stop during stage 6 callback")

        with patch.object(
            resume_pw_ext,
            "check_password_eligibility",
            return_value={"checked": True, "change_eligible": False, "add_eligible": True, "change_status": 200, "add_status": 200},
        ), patch.object(
            resume_pw_ext,
            "setup_account_password",
            side_effect=fake_setup,
        ), patch.object(resume_pw_ext._email_cfg, "USE_EMAIL_SERVICE", True):
            with self.assertRaises(StopRequested):
                resume_pw_ext.ensure_resumed_account_password(
                    sess,
                    email="ghost@example.test",
                    access_token="valid-at-9001",
                    session_info={"user": {"email": "ghost@example.test", "id": "u-9001"}, "account": {"planType": "free"}},
                    registration_password="",
                    validate_result={"page": {"type": "about_you"}},
                    did_create_account=True,
                )

        stored_mid = db.get_account(9001)
        self.assertEqual(pw_proto.extract_account_password(stored_mid), "RepairedReal!1234")
        self.assertEqual(pw_proto.extract_pending_password(stored_mid), "")
        self.assertEqual(stored_mid.get("password_setup_status"), "success")

        # 正常落库后同样不会残留 stale pending，也不会再被一键设密码筛选为无密码账号
        save_account_data(
            email="ghost@example.test",
            access_token="valid-at-9001",
            totp_secret=None,
            email_source="cloudmail",
            auto_plan_check=False,
            auto_twofa=False,
            extra={
                "registration_stage": "complete",
                "registration_password": "RepairedReal!1234",
                "pending_set_password": None,
            },
        )
        stored_final = db.get_account(9001)
        self.assertEqual(pw_proto.extract_account_password(stored_final), "RepairedReal!1234")
        self.assertEqual(pw_proto.extract_pending_password(stored_final), "")
        self.assertEqual(
            inspection_svc.preview_inspection(mode="password_setup", archived="0", scope="all")["total_count"],
            0,
        )


if __name__ == "__main__":
    unittest.main()
