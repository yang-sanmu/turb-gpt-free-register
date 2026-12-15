# -*- coding: utf-8 -*-
"""回归测试：换绑邮箱后的 pending TOTP 恢复与无效 enrollment 清理。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import account_export as export, db, protocol_registration as flow, twofa_service
from tests.test_protocol_registration_alignment import Response, session


SECRET = "JBSWY3DPEHPK3PXP"


class TwofaPendingEmailChangeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        names = (
            "_ACCOUNTS_JSON", "_OUTLOOK_JSON", "_GENERIC_API_EMAIL_JSON", "_DOMAIN_EMAIL_JSON",
            "_JOBS_JSON", "_LEGACY_ACCOUNTS_JSON", "_LEGACY_OUTLOOK_JSON", "_LEGACY_JOBS_JSON",
            "_LEGACY_SQLITE", "_LEGACY_CODEX_EXPORT_STATE", "_CODEX_DIR", "_CODEX_AGENT_DIR",
            "_TOKENS_TXT", "_ACCOUNTS_TXT",
        )
        paths = {name: root / name for name in names}
        paths.update(_SQLITE_PATH=root / "twofa_pending.sqlite3", _SQLITE_READY=False, _SQLITE_READY_PATH=None)
        p = patch.multiple(db, **paths)
        p.start()
        self.addCleanup(p.stop)
        db._ensure_sqlite()

    def test_finish_email_change_syncs_extra_user_email(self):
        acc_id = db.insert_account(
            email="old@icloud.com",
            access_token="old-token",
            email_source="icloud",
            extra={"user": {"id": "user-1", "email": "old@icloud.com", "mfa": False}},
        )
        with patch.object(db, "_load_accounts", side_effect=AssertionError("不应全量读取")), \
             patch.object(db, "_save_accounts", side_effect=AssertionError("不应全量写回")):
            self.assertTrue(db.finish_account_email_change(
                acc_id, ok=True, new_email="new@522eeff.tech", source="cloudmail",
            ))
        row = db.get_account(acc_id)
        extra = json.loads(row["extra_json"])
        self.assertEqual(row["email"], "new@522eeff.tech")
        self.assertEqual(extra["user"]["email"], "new@522eeff.tech")

    def test_restore_enrollment_allows_historical_email_changed_user_snapshot(self):
        pending = {"secret": SECRET, "session_id": "sess-1", "factor_id": "factor-1"}
        acc_id = db.insert_account(
            email="old@icloud.com",
            access_token="token-1",
            email_source="icloud",
            extra={
                "user": {"id": "user-1", "email": "old@icloud.com", "mfa": False},
                "pending_totp_enrollment": pending,
            },
        )
        # 模拟历史已换绑但 extra_json.user.email 仍是旧邮箱的库记录
        with db._LOCK, db._account_for_update(acc_id) as row:
            row["original_email"] = "old@icloud.com"
            row["email_history"] = ["old@icloud.com"]
            row["email"] = "new@522eeff.tech"
            row["email_source"] = "cloudmail"

        s = session()
        s.device_id, s.browser_profile, s.sentinel_sid, s.proxy = "dev-1", {}, "sid-1", ""
        with patch("core.email_provider.resolve_email_source", return_value="cloudmail"):
            restored = twofa_service._restore_registration_enrollment(s, acc_id, "new@522eeff.tech", "token-2")
        self.assertTrue(restored)
        self.assertEqual(s._pending_totp_enrollment, pending)
        extra = json.loads(db.get_account(acc_id)["extra_json"])
        self.assertEqual(extra["user"]["email"], "new@522eeff.tech")

    def test_restore_enrollment_still_rejects_unrelated_user_email(self):
        pending = {"secret": SECRET, "session_id": "sess-1", "factor_id": "factor-1"}
        acc_id = db.insert_account(
            email="target@522eeff.tech",
            access_token="token-1",
            email_source="cloudmail",
            extra={
                "user": {"id": "user-other", "email": "stranger@example.com", "mfa": False},
                "pending_totp_enrollment": pending,
            },
        )
        s = session()
        s.device_id, s.browser_profile, s.sentinel_sid, s.proxy = "dev-1", {}, "sid-1", ""
        with patch("core.email_provider.resolve_email_source", return_value="cloudmail"):
            with self.assertRaisesRegex(RuntimeError, "邮箱与注册目标不匹配"):
                twofa_service._restore_registration_enrollment(s, acc_id, "target@522eeff.tech", "token-1")

    def test_activate_400_with_confirmed_mfa_disabled_clears_pending_enrollment(self):
        pending = {"secret": SECRET, "session_id": "enroll-1", "factor_id": "factor-1"}
        acc_id = db.checkpoint_registration_account(
            email="a@example.test",
            access_token="token",
            extra={"user": {"email": "a@example.test"}, "pending_totp_enrollment": pending},
        )
        s = session()
        s.device_id, s.browser_profile, s.sentinel_sid, s.proxy = "dev-1", {}, "sid-1", ""
        s.navigator_language.return_value = "en-US"
        s.get_chatgpt_headers.side_effect = lambda **kw: {}
        s.get.side_effect = [
            Response(data={"mfa_enabled": False, "factors": {}}),
            Response(data={"mfa_enabled": False, "factors": {}}),
        ]
        s.post.return_value = Response(400, data={"detail": "Invalid request"})

        with patch("core.email_provider.resolve_email_source", return_value="cloudmail"):
            flow.install_registration_checkpoint(
                s, "a@example.test", {"accessToken": "token", "user": {"email": "a@example.test"}}, "token", None,
            )
            with self.assertRaisesRegex(RuntimeError, "HTTP 400.*已清理无效 enrollment"):
                export._try_inline_totp(s, "token")

        self.assertIsNone(s._pending_totp_enrollment)
        extra = json.loads(db.get_account(acc_id)["extra_json"])
        self.assertIsNone(extra["pending_totp_enrollment"])

    def test_activate_non_400_or_ambiguous_mfa_info_retains_pending_enrollment(self):
        cases = [
            ("http_500_mfa_false", Response(500), Response(data={"mfa_enabled": False, "factors": {}})),
            ("http_400_mfa_missing", Response(400), Response(data={"factors": {}})),
            ("http_400_totp_present", Response(400), Response(data={"mfa_enabled": False, "factors": {"totp": True}})),
        ]
        for label, post_resp, mfa_resp in cases:
            with self.subTest(label=label):
                pending = {"secret": SECRET, "session_id": "enroll-1", "factor_id": "factor-1"}
                s = session()
                s.device_id = "dev-1"
                s.navigator_language.return_value = "en-US"
                s.get_chatgpt_headers.side_effect = lambda **kw: {}
                s._pending_totp_enrollment = dict(pending)
                s.get.side_effect = [Response(data={"mfa_enabled": False, "factors": {}}), mfa_resp]
                s.post.return_value = post_resp
                with self.assertRaisesRegex(RuntimeError, "factor_id 不匹配"):
                    export._try_inline_totp(s, "token")
                self.assertEqual(s._pending_totp_enrollment, pending)


if __name__ == "__main__":
    unittest.main()
