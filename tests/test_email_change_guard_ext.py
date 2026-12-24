# -*- coding: utf-8 -*-
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import (
    account_liveness,
    db,
    email_change_guard_ext,
    email_change_service,
    openai_auth,
)


def _temp_storage(root: Path) -> dict:
    return {
        "_ACCOUNTS_JSON": root / "accounts.json",
        "_OUTLOOK_JSON": root / "outlook.json",
        "_GENERIC_API_EMAIL_JSON": root / "generic.json",
        "_DOMAIN_EMAIL_JSON": root / "domain.json",
        "_JOBS_JSON": root / "jobs.json",
        "_LEGACY_ACCOUNTS_JSON": root / "legacy-accounts.json",
        "_LEGACY_OUTLOOK_JSON": root / "legacy-outlook.json",
        "_LEGACY_JOBS_JSON": root / "legacy-jobs.json",
        "_LEGACY_SQLITE": root / "legacy.db",
        "_CODEX_DIR": root / "codex",
        "_CODEX_AGENT_DIR": root / "agent",
        "_LEGACY_CODEX_EXPORT_STATE": root / "state.json",
        "_SQLITE_READY": False,
        "_SQLITE_READY_PATH": None,
    }


def _mock_response(status_code: int, payload: dict | None = None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text or ("" if payload is None else str(payload))
    if payload is not None:
        resp.json.return_value = payload
    else:
        resp.json.side_effect = ValueError("not json")
    if status_code >= 400:
        err = RuntimeError(f"HTTP Error {status_code}")
        err.response = resp
        resp.raise_for_status.side_effect = err
    return resp


class EmailChangeGuardExtTests(unittest.TestCase):
    def test_verify_500_confirmed_changed_via_me_skips_retry_and_succeeds(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old@icloud.com",
                access_token="valid-token",
                email_source="icloud",
                user_id="user-11962",
            )
            session = MagicMock()
            session.proxy = "http://127.0.0.1:18096"
            session.device_id = "dev-11962"
            session.navigator_language.return_value = "en-US"
            session.get_chatgpt_headers.return_value = {}
            session.get.return_value = _mock_response(
                200, {"id": "user-11962", "email": "opvcs9t6cmoa@zhiaojiyun.com"},
            )

            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_service, "_new_session", return_value=session) as new_sess, \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="opvcs9t6cmoa@zhiaojiyun.com"), \
                 patch.object(email_change_service, "_begin_change_with_optional_reauth", return_value=(session, "valid-token", 0.0, False)), \
                 patch.object(email_change_service, "wait_for_otp", return_value="123456"), \
                 patch.object(email_change_service, "_post", side_effect=RuntimeError("/backend-api/accounts/change_email/verify 返回 500: {'detail': 'Unknown error'}")) as post, \
                 patch.object(email_change_service, "email_material_line", return_value="opvcs9t6cmoa@zhiaojiyun.com"), \
                 patch.object(email_change_service, "_check_live_in_current_session", return_value={"ok": True}), \
                 patch.object(email_change_service, "release_email_if_unconsumed") as release:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertTrue(result["ok"])
            self.assertEqual(result["email"], "opvcs9t6cmoa@zhiaojiyun.com")
            self.assertEqual(post.call_count, 1)  # 确认已变更，绝不重试第 2 次 verify
            self.assertEqual(new_sess.call_count, 1)  # 只有初始建会话
            release.assert_not_called()
            row = db.get_account(acc_id)
            self.assertEqual(row["email"], "opvcs9t6cmoa@zhiaojiyun.com")
            self.assertEqual(row["original_email"], "old@icloud.com")
            self.assertEqual(row["email_change_status"], "success")
            self.assertEqual(row["email_change_last_verify_email"], "opvcs9t6cmoa@zhiaojiyun.com")

    def test_verify_502_confirmed_unchanged_retries_on_same_session_without_ip_switch(self):
        session = MagicMock()
        session.proxy = "http://127.0.0.1:18028"
        session.device_id = "dev-12752"
        session.navigator_language.return_value = "en-US"
        session.get_chatgpt_headers.return_value = {}
        session.get.return_value = _mock_response(
            200, {"id": "user-12752", "email": "old@icloud.com"},
        )

        with patch.object(email_change_service, "_append_log"), \
             patch.object(email_change_service.time, "sleep"), \
             patch.object(email_change_service, "_new_session") as new_sess, \
             patch.object(
                 email_change_service,
                 "_post",
                 side_effect=[
                     RuntimeError("/backend-api/accounts/change_email/verify 返回 502: <html>Bad Gateway</html>"),
                     {"success": True},
                 ],
             ) as post:
            resp, used_session = email_change_service._post_with_network_retry(
                session,
                account_id=12752,
                path="/backend-api/accounts/change_email/verify",
                token="valid-token",
                payload={"email": "new@zhiaojiyun.com", "code": "654321"},
                fingerprint_email="old@icloud.com",
                expected_user_id="user-12752",
            )

        self.assertTrue(resp["success"])
        self.assertIs(used_session, session)
        self.assertEqual(post.call_count, 2)
        new_sess.assert_not_called()

    def test_verify_400_or_403_reconciles_via_me_changed_vs_unchanged(self):
        for label, remote_email, expect_ok in (
            ("server_changed_despite_400", "realnew@522eeff.tech", True),
            ("server_unchanged_on_403", "old@icloud.com", False),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
                acc_id = db.insert_account(
                    email="old@icloud.com",
                    access_token="valid-token",
                    email_source="icloud",
                    user_id="user-6971",
                )
                session = MagicMock()
                session.proxy = ""
                session.device_id = "dev-6971"
                session.navigator_language.return_value = "en-US"
                session.get_chatgpt_headers.return_value = {}
                session.get.return_value = _mock_response(200, {"id": "user-6971", "email": remote_email})

                err_msg = (
                    "/backend-api/accounts/change_email/verify 返回 400: {'detail': 'Unknown error'}"
                    if expect_ok
                    else "/backend-api/accounts/change_email/verify 返回 403: {'detail': {'code': 'sensitive_action_cooldown'}}"
                )
                with patch.object(email_change_service, "_append_log"), \
                     patch.object(email_change_service, "_new_session", return_value=session), \
                     patch.object(email_change_service, "acquire_email_from_source", return_value="realnew@522eeff.tech"), \
                     patch.object(email_change_service, "_begin_change_with_optional_reauth", return_value=(session, "valid-token", 0.0, False)), \
                     patch.object(email_change_service, "wait_for_otp", return_value="123456"), \
                     patch.object(email_change_service, "_post", side_effect=RuntimeError(err_msg)), \
                     patch.object(email_change_service, "email_material_line", return_value=remote_email), \
                     patch.object(email_change_service, "_check_live_in_current_session", return_value={"ok": True}), \
                     patch.object(email_change_service, "release_email_if_unconsumed") as release:
                    queued = email_change_service.enqueue(acc_id, "cloudmail")
                    result = queued["future"].result(timeout=5)

                row = db.get_account(acc_id)
                if expect_ok:
                    self.assertTrue(result["ok"])
                    self.assertEqual(row["email"], "realnew@522eeff.tech")
                    self.assertEqual(row["email_change_status"], "success")
                    release.assert_not_called()
                else:
                    self.assertFalse(result["ok"])
                    self.assertEqual(row["email"], "old@icloud.com")
                    self.assertEqual(row["email_change_status"], "failed")
                    release.assert_called_once()

    def test_verify_revoked_401_confirmed_via_new_email_login_saves_email_and_token(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old@icloud.com",
                access_token="old-token",
                email_source="icloud",
                user_id="user-6910",
                extra={"registration_password": "StrongPassword!1"},
            )
            session = MagicMock()
            session.proxy = ""
            session.device_id = "dev-6910"
            session.navigator_language.return_value = "en-US"
            session.get_chatgpt_headers.return_value = {}
            session.get.return_value = _mock_response(401, {"error": {"code": "token_revoked"}})

            new_session_info = {
                "accessToken": "brand-new-at",
                "user": {"id": "user-6910", "email": "new6910@zhiaojiyun.com"},
            }
            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_service, "_new_session", return_value=session), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="new6910@zhiaojiyun.com"), \
                 patch.object(email_change_service, "_begin_change_with_optional_reauth", return_value=(session, "old-token", 0.0, False)), \
                 patch.object(email_change_service, "wait_for_otp", return_value="123456"), \
                 patch.object(email_change_service, "_post", side_effect=RuntimeError("/backend-api/accounts/change_email/verify 返回 401: Encountered invalidated oauth token")), \
                 patch.object(email_change_service, "email_material_line", return_value="new6910@zhiaojiyun.com"), \
                 patch.object(email_change_guard_ext, "_confirm_changed_via_new_email_login", return_value={
                     "outcome": "changed",
                     "confirmed_email": "new6910@zhiaojiyun.com",
                     "confirmed_source": "cloudmail",
                     "live_session_info": new_session_info,
                     "session": session,
                 }), \
                 patch("core.account_liveness._safe_fingerprint_for_account", return_value={}), \
                 patch("core.account_liveness._safe_fingerprint_text_for_account", return_value=""), \
                 patch("core.live_check_service.complete_authenticated_live_check", return_value={"ok": True}) as complete_live, \
                 patch.object(email_change_service, "_check_live_in_current_session") as second_login, \
                 patch.object(email_change_service, "release_email_if_unconsumed") as release:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertTrue(result["ok"])
            self.assertEqual(result["email"], "new6910@zhiaojiyun.com")
            complete_live.assert_called_once()
            self.assertEqual(complete_live.call_args.kwargs["result"]["access_token"], "brand-new-at")
            second_login.assert_not_called()
            release.assert_not_called()
            self.assertEqual(db.get_account(acc_id)["email"], "new6910@zhiaojiyun.com")

    def test_verify_uncertain_outcome_does_not_release_new_email_and_records_history(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old@icloud.com",
                access_token="old-token",
                email_source="icloud",
                user_id="user-uncertain",
            )
            session = MagicMock()
            session.proxy = ""
            session.device_id = "dev-u"
            session.navigator_language.return_value = "en-US"
            session.get_chatgpt_headers.return_value = {}
            session.get.side_effect = OSError("network unreachable")

            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_service, "_new_session", return_value=session), \
                 patch.object(email_change_guard_ext, "BrowserSession", return_value=session), \
                 patch.object(email_change_guard_ext, "close_browser_session"), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="cand@zhiaojiyun.com"), \
                 patch.object(email_change_service, "_begin_change_with_optional_reauth", return_value=(session, "old-token", 0.0, False)), \
                 patch.object(email_change_service, "wait_for_otp", return_value="123456"), \
                 patch.object(email_change_service, "_post", side_effect=OSError("connection reset after verify")), \
                 patch.object(email_change_service, "release_email_if_unconsumed") as release:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertFalse(result["ok"])
            release.assert_not_called()  # 不确定时严禁回收新邮箱
            row = db.get_account(acc_id)
            self.assertEqual(row["email"], "old@icloud.com")
            self.assertIn("cand@zhiaojiyun.com", row["email_change_error"])
            self.assertEqual(row["email_change_last_verify_email"], "cand@zhiaojiyun.com")
            self.assertEqual(row["email_change_attempted_emails"][0]["email"], "cand@zhiaojiyun.com")

    def test_reauth_email_address_changed_self_heals_from_valid_old_token(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old@icloud.com",
                access_token="still-valid-token",
                email_source="icloud",
                user_id="user-6935",
            )
            session = MagicMock()
            session.proxy = ""
            session.device_id = "dev-6935"
            session.navigator_language.return_value = "en-US"
            session.get_chatgpt_headers.return_value = {}
            session.get.return_value = _mock_response(200, {"id": "user-6935", "email": "uq34jixfillt@522eeff.tech"})

            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_service, "_new_session", return_value=session), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="unused_new@zhiaojiyun.com"), \
                 patch.object(
                     email_change_service,
                     "_begin_change_with_optional_reauth",
                     side_effect=openai_auth.EmailAddressChangedError("email_address_changed"),
                 ), \
                 patch.object(email_change_service, "email_material_line", return_value="uq34jixfillt@522eeff.tech"), \
                 patch.object(email_change_service, "_check_live_in_current_session", return_value={"ok": True}), \
                 patch.object(email_change_service, "release_email_if_unconsumed") as release:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertTrue(result["ok"])
            self.assertEqual(result["email"], "uq34jixfillt@522eeff.tech")
            release.assert_called_once()
            self.assertEqual(release.call_args.args[0], "unused_new@zhiaojiyun.com")
            row = db.get_account(acc_id)
            self.assertEqual(row["email"], "uq34jixfillt@522eeff.tech")
            self.assertEqual(row["original_email"], "old@icloud.com")
            self.assertEqual(row["email_change_status"], "success")

    def test_append_log_preserving_history_keeps_previous_run_and_caps_size(self):
        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "email-change-99.log"
            email_change_guard_ext.append_log_preserving_history(log_file, "run1 start", clear=True)
            email_change_guard_ext.append_log_preserving_history(log_file, "run1 verify new=first@zhiaojiyun.com")
            email_change_guard_ext.append_log_preserving_history(log_file, "run2 start", clear=True)
            text = log_file.read_text(encoding="utf-8")
            self.assertIn("run1 verify new=first@zhiaojiyun.com", text)
            self.assertIn("新一轮换绑任务", text)
            self.assertIn("run2 start", text)

            # 超出上限时裁剪最早部分但保留最新内容
            email_change_guard_ext.append_log_preserving_history(log_file, "x" * 20000)
            email_change_guard_ext.append_log_preserving_history(log_file, "run3 start", clear=True, max_bytes=8192)
            trimmed = log_file.read_text(encoding="utf-8")
            self.assertIn("run3 start", trimmed)
            self.assertLessEqual(len(trimmed.encode("utf-8")), 8192)

    def test_email_address_changed_raises_dedicated_error_and_stops_reauth_retries(self):
        body = {
            "error": {
                "message": "This email can no longer be used to sign in because the account previously associated with it now uses a different email address.",
                "type": "invalid_request_error",
                "code": "email_address_changed",
            }
        }
        resp = _mock_response(400, body, text='{"error":{"code":"email_address_changed"}}')
        session = MagicMock()
        session.get_auth_headers.return_value = {}
        session.post.return_value = resp

        with self.assertRaises(openai_auth.EmailAddressChangedError) as ctx:
            openai_auth.validate_email_otp(session, "123456")
        self.assertIn("email_address_changed", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, openai_auth.AccountUnusableError)

        # reauth 路径遇到 email_address_changed 也应立即失败，不重复重发 3 次验证码
        reauth_err = RuntimeError("HTTP 400")
        reauth_err.response = resp
        with patch.object(account_liveness, "wait_for_otp", return_value="123456") as wait_otp, \
             patch.object(account_liveness, "human_delay"), \
             patch.object(account_liveness, "_validate_reauth_otp", side_effect=reauth_err), \
             patch.object(account_liveness, "send_email_otp") as resend:
            with self.assertRaises(openai_auth.EmailAddressChangedError):
                account_liveness._validate_reauth_with_retry(session, "old@icloud.com", 0.0, max_otp_attempts=3)
        self.assertEqual(wait_otp.call_count, 1)
        resend.assert_not_called()

    def test_probe_remote_email_retries_clean_direct_even_when_current_session_is_direct_and_broken(self):
        broken_direct = MagicMock()
        broken_direct.proxy = ""
        broken_direct.device_id = "dev-broken"
        broken_direct.navigator_language.return_value = "en-US"
        broken_direct.get_chatgpt_headers.return_value = {}
        broken_direct.get.side_effect = RuntimeError("当前 BrowserSession 已熔断冷却：HTTP 403")

        fresh_direct = MagicMock()
        fresh_direct.proxy = ""
        fresh_direct.device_id = "dev-fresh"
        fresh_direct.navigator_language.return_value = "en-US"
        fresh_direct.get_chatgpt_headers.return_value = {}
        fresh_direct.get.return_value = _mock_response(200, {"id": "user-1", "email": "real@zhiaojiyun.com"})

        with patch.object(email_change_guard_ext, "BrowserSession", return_value=fresh_direct) as ctor, \
             patch.object(email_change_guard_ext, "close_browser_session") as close_sess:
            res = email_change_guard_ext.probe_remote_email(
                broken_direct, account_id=1, token="tok", fingerprint_email="old@icloud.com",
            )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["email"], "real@zhiaojiyun.com")
        ctor.assert_called_once()
        close_sess.assert_called_once_with(fresh_direct)

    def test_verify_business_false_200_stops_without_blind_retry(self):
        session = MagicMock()
        session.proxy = "http://127.0.0.1:18001"
        session.device_id = "dev-biz"
        session.navigator_language.return_value = "en-US"
        session.get_chatgpt_headers.return_value = {}
        session.get.return_value = _mock_response(200, {"id": "user-biz", "email": "old@icloud.com"})

        with patch.object(email_change_service, "_append_log"), \
             patch.object(email_change_service, "_new_session") as new_sess, \
             patch.object(
                 email_change_service,
                 "_post",
                 side_effect=RuntimeError("/backend-api/accounts/change_email/verify 返回失败: {'success': False}"),
             ) as post:
            with self.assertRaises(email_change_guard_ext.VerifyReconciliationError) as ctx:
                email_change_service._post_with_network_retry(
                    session,
                    account_id=42,
                    path="/backend-api/accounts/change_email/verify",
                    token="tok",
                    payload={"email": "new@zhiaojiyun.com", "code": "123456"},
                    fingerprint_email="old@icloud.com",
                    expected_user_id="user-biz",
                )
        self.assertEqual(post.call_count, 1)
        new_sess.assert_not_called()
        self.assertEqual(ctx.exception.probe["status"], "ok")

    def test_confirmed_email_not_released_and_unused_not_double_released_if_db_write_fails(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old@icloud.com",
                access_token="valid-token",
                email_source="icloud",
                user_id="user-db-err",
            )
            session = MagicMock()
            session.proxy = ""
            session.device_id = "dev-db"
            session.navigator_language.return_value = "en-US"
            session.get_chatgpt_headers.return_value = {}
            session.get.return_value = _mock_response(200, {"id": "user-db-err", "email": "already@zhiaojiyun.com"})

            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_service, "_new_session", return_value=session), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="unused@zhiaojiyun.com"), \
                 patch.object(
                     email_change_service,
                     "_begin_change_with_optional_reauth",
                     side_effect=openai_auth.EmailAddressChangedError("email_address_changed"),
                 ), \
                 patch.object(email_change_service, "email_material_line", return_value="already@zhiaojiyun.com"), \
                 patch.object(db, "finish_account_email_change", side_effect=[OSError("disk busy"), True]), \
                 patch.object(email_change_service, "release_email_if_unconsumed") as release:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertFalse(result["ok"])
            # unused@zhiaojiyun.com 只回收一次，不会在 except 中重复回收
            self.assertEqual(release.call_count, 1)
            self.assertEqual(release.call_args.args[0], "unused@zhiaojiyun.com")

    def test_owned_reconcile_direct_session_is_closed_in_finally(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old@icloud.com",
                access_token="old-token",
                email_source="icloud",
                user_id="user-own",
            )
            orig_session = MagicMock()
            orig_session.proxy = "http://127.0.0.1:18099"
            orig_session.device_id = "dev-orig"
            orig_session.navigator_language.return_value = "en-US"
            orig_session.get_chatgpt_headers.return_value = {}
            orig_session.get.return_value = _mock_response(401, {"error": {"code": "token_revoked"}})

            direct_session = MagicMock()
            direct_session.proxy = ""
            direct_session.device_id = "dev-direct"

            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_service, "_new_session", return_value=orig_session), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="newown@zhiaojiyun.com"), \
                 patch.object(email_change_service, "_begin_change_with_optional_reauth", return_value=(orig_session, "old-token", 0.0, False)), \
                 patch.object(email_change_service, "wait_for_otp", return_value="123456"), \
                 patch.object(email_change_service, "_post", side_effect=RuntimeError("/backend-api/accounts/change_email/verify 返回 401: revoked")), \
                 patch.object(email_change_service, "email_material_line", return_value="newown@zhiaojiyun.com"), \
                 patch.object(email_change_guard_ext, "_confirm_changed_via_new_email_login", return_value={
                     "outcome": "changed",
                     "confirmed_email": "newown@zhiaojiyun.com",
                     "confirmed_source": "cloudmail",
                     "live_session_info": {"accessToken": "at-own", "user": {"id": "user-own", "email": "newown@zhiaojiyun.com"}},
                     "session": direct_session,
                     "owns_session": True,
                 }), \
                 patch.object(email_change_guard_ext, "complete_preconfirmed_live_check", return_value={"ok": True}), \
                 patch.object(email_change_service, "close_browser_session") as close_sess:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertTrue(result["ok"])
            close_sess.assert_called_once_with(direct_session)

    def test_append_log_small_max_bytes_stays_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "small.log"
            email_change_guard_ext.append_log_preserving_history(log_file, "a" * 4000, clear=True, max_bytes=512)
            email_change_guard_ext.append_log_preserving_history(log_file, "latest", clear=True, max_bytes=512)
            text = log_file.read_text(encoding="utf-8")
            self.assertIn("latest", text)
            self.assertLessEqual(len(text.encode("utf-8")), 512)

    def test_verify_409_with_stale_me_settles_and_confirms_via_new_email_auth_login(self):
        """复现 #11139/#11175：verify 返回 409 后 /me 短期缓存仍返回旧邮箱，延迟核验+Auth 登录可当场确认。"""
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old11139@icloud.com",
                access_token="valid-token",
                email_source="icloud",
                user_id="user-11139",
            )
            session = MagicMock()
            session.proxy = "http://127.0.0.1:18089"
            session.device_id = "dev-11139"
            session.navigator_language.return_value = "en-US"
            session.get_chatgpt_headers.return_value = {}
            session.get.return_value = _mock_response(200, {"id": "user-11139", "email": "old11139@icloud.com"})

            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_guard_ext, "_VERIFY_SETTLE_DELAY_SECONDS", 0.0), \
                 patch.object(email_change_service, "_new_session", return_value=session), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="h27hxyt2iyk8@zhiaojiyun.com"), \
                 patch.object(email_change_service, "_begin_change_with_optional_reauth", return_value=(session, "valid-token", 0.0, False)), \
                 patch.object(email_change_service, "wait_for_otp", return_value="123456"), \
                 patch.object(email_change_service, "_post", side_effect=RuntimeError("/backend-api/accounts/change_email/verify 返回 409: {'detail': 'Unknown error'}")), \
                 patch.object(email_change_service, "email_material_line", return_value="h27hxyt2iyk8@zhiaojiyun.com"), \
                 patch.object(email_change_guard_ext, "_confirm_changed_via_new_email_login", return_value={
                     "outcome": "changed",
                     "confirmed_email": "h27hxyt2iyk8@zhiaojiyun.com",
                     "confirmed_source": "cloudmail",
                     "live_session_info": {"accessToken": "fresh-11139", "user": {"id": "user-11139", "email": "h27hxyt2iyk8@zhiaojiyun.com"}},
                     "session": session,
                     "owns_session": False,
                 }) as login_check, \
                 patch.object(email_change_guard_ext, "complete_preconfirmed_live_check", return_value={"ok": True}) as complete_live, \
                 patch.object(email_change_service, "release_email_if_unconsumed") as release:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertTrue(result["ok"])
            self.assertEqual(result["email"], "h27hxyt2iyk8@zhiaojiyun.com")
            # /me 仍返回旧邮箱时必须传 session=None 避免复用旧邮箱 Cookie
            self.assertIsNone(login_check.call_args.args[0])
            complete_live.assert_called_once()
            release.assert_not_called()
            self.assertEqual(db.get_account(acc_id)["email"], "h27hxyt2iyk8@zhiaojiyun.com")

    def test_verify_500_unknown_error_stops_retry_and_preserves_candidate_if_still_propagating(self):
        """复现 #11131：verify 返回 500 Unknown error 且 /me 暂未刷新时，不再盲目重发第 2 次 verify，且不回收候选邮箱。"""
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old11131@icloud.com",
                access_token="valid-token",
                email_source="icloud",
                user_id="user-11131",
            )
            session = MagicMock()
            session.proxy = ""
            session.device_id = "dev-11131"
            session.navigator_language.return_value = "en-US"
            session.get_chatgpt_headers.return_value = {}
            session.get.return_value = _mock_response(200, {"id": "user-11131", "email": "old11131@icloud.com"})

            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_guard_ext, "_VERIFY_SETTLE_DELAY_SECONDS", 0.0), \
                 patch.object(email_change_service, "_new_session", return_value=session), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="x7aszunozxkd@522eeff.tech"), \
                 patch.object(email_change_service, "_begin_change_with_optional_reauth", return_value=(session, "valid-token", 0.0, False)), \
                 patch.object(email_change_service, "wait_for_otp", return_value="123456"), \
                 patch.object(email_change_service, "_post", side_effect=RuntimeError("/backend-api/accounts/change_email/verify 返回 500: {'detail': 'Unknown error'}")) as post, \
                 patch.object(email_change_guard_ext, "_confirm_changed_via_new_email_login", return_value={"outcome": "unchanged"}), \
                 patch.object(email_change_service, "release_email_if_unconsumed") as release:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertFalse(result["ok"])
            self.assertEqual(post.call_count, 1)  # 不重复打第 2 次 verify
            release.assert_not_called()  # 保留候选邮箱不回收
            row = db.get_account(acc_id)
            self.assertEqual(row["email_change_last_verify_email"], "x7aszunozxkd@522eeff.tech")
            self.assertIn("x7aszunozxkd@522eeff.tech", row["email_change_error"])

    def test_reauth_email_address_changed_recovers_from_historical_last_verify_email_when_old_token_revoked(self):
        """复现 #11139/#11175 Round 3：旧 AT 已 401 失效时，利用 email_change_last_verify_email 登录核验自动找回。"""
        with tempfile.TemporaryDirectory() as td, patch.multiple(db, **_temp_storage(Path(td))):
            acc_id = db.insert_account(
                email="old11175@icloud.com",
                access_token="revoked-token",
                email_source="icloud",
                user_id="user-11175",
            )
            email_change_guard_ext.record_attempted_email(acc_id, "zcamxp120qtb@522eeff.tech", "cloudmail", stage="verify")

            orig_session = MagicMock()
            orig_session.proxy = ""
            orig_session.device_id = "dev-orig"
            orig_session.navigator_language.return_value = "en-US"
            orig_session.get_chatgpt_headers.return_value = {}
            orig_session.get.return_value = _mock_response(401, {"error": {"code": "token_revoked"}})

            recovered_session = MagicMock()
            recovered_session.proxy = ""
            recovered_session.device_id = "dev-rec"

            with patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_service, "_new_session", return_value=orig_session), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="unused_round3@522eeff.tech"), \
                 patch.object(
                     email_change_service,
                     "_begin_change_with_optional_reauth",
                     side_effect=openai_auth.EmailAddressChangedError("email_address_changed"),
                 ), \
                 patch.object(email_change_guard_ext, "_confirm_changed_via_new_email_login", return_value={
                     "outcome": "changed",
                     "confirmed_email": "zcamxp120qtb@522eeff.tech",
                     "confirmed_source": "cloudmail",
                     "live_session_info": {"accessToken": "at-11175", "user": {"id": "user-11175", "email": "zcamxp120qtb@522eeff.tech"}},
                     "session": recovered_session,
                     "owns_session": True,
                 }) as login_check, \
                 patch.object(email_change_service, "email_material_line", return_value="zcamxp120qtb@522eeff.tech"), \
                 patch.object(email_change_guard_ext, "complete_preconfirmed_live_check", return_value={"ok": True}) as complete_live, \
                 patch.object(email_change_service, "close_browser_session") as close_sess, \
                 patch.object(email_change_service, "release_email_if_unconsumed") as release:
                queued = email_change_service.enqueue(acc_id, "cloudmail")
                result = queued["future"].result(timeout=5)

            self.assertTrue(result["ok"])
            self.assertEqual(result["email"], "zcamxp120qtb@522eeff.tech")
            self.assertEqual(login_check.call_args.kwargs["new_email"], "zcamxp120qtb@522eeff.tech")
            complete_live.assert_called_once()
            close_sess.assert_called_once_with(recovered_session)
            release.assert_called_once()
            self.assertEqual(release.call_args.args[0], "unused_round3@522eeff.tech")
            row = db.get_account(acc_id)
            self.assertEqual(row["email"], "zcamxp120qtb@522eeff.tech")
            self.assertEqual(row["original_email"], "old11175@icloud.com")

    def test_totp_factor_matches_list_shaped_mfa_info_response(self):
        """复现 #7164/#9052/#9495：OpenAI /mfa_info 返回 factors.totp 为数组时正确匹配 factor_id。"""
        from core import account_export

        info = {
            "mfa_enabled": True,
            "native_default_factor_id": "6b21203f52fc81918b35dd72a61ec3f6",
            "factors": {
                "totp": [
                    {"id": "other-id", "type": "totp"},
                    {"id": "6b21203f52fc81918b35dd72a61ec3f6", "type": "totp"},
                ],
            },
        }
        self.assertEqual(
            account_export._totp_factor(info, "6b21203f52fc81918b35dd72a61ec3f6").get("id"),
            "6b21203f52fc81918b35dd72a61ec3f6",
        )
        self.assertEqual(account_export._totp_factor(info).get("id"), "other-id")
        # 兼容旧版 dict 结构
        legacy = {"factors": {"totp": {"id": "legacy-id"}}}
        self.assertEqual(account_export._totp_factor(legacy, "legacy-id").get("id"), "legacy-id")


if __name__ == "__main__":
    unittest.main()
