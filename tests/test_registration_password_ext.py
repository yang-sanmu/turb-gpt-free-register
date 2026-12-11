# -*- coding: utf-8 -*-
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import patch

from config import register as register_cfg
from core import browser_use_registration as browser_use
from core import db
from core import openai_auth
from core import registration_password_ext as pwd_ext
from core import roxy_registration as roxy


class RegistrationPasswordExtTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db_path = Path(temp.name) / "fixed_pwd.sqlite3"
        for target, value in (
            ("core.db._active_sqlite_path", self.db_path),
            ("core.db._SQLITE_READY", False),
            ("core.db._SQLITE_READY_PATH", None),
        ):
            p = patch(target, return_value=value) if target.endswith("_path") else patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        db._ensure_sqlite()

    def test_same_email_password_is_permanently_fixed_across_all_drivers(self):
        with patch.object(register_cfg, "REGISTER_PASSWORD", ""):
            p_proto = openai_auth.generate_registration_password(email="User.One@iCloud.com")
            p_proto_retry = openai_auth.generate_registration_password(email="user.one@icloud.com")
            p_roxy = roxy._registration_password("USER.ONE@ICLOUD.COM")
            p_browser_use = browser_use._registration_password("user.one@icloud.com")

        self.assertTrue(len(p_proto) >= 14)
        self.assertEqual(p_proto, p_proto_retry)
        self.assertEqual(p_proto, p_roxy)
        self.assertEqual(p_proto, p_browser_use)
        self.assertEqual(pwd_ext.get_saved_password("user.one@icloud.com"), p_proto)

    def test_bare_and_split_alias_have_independent_fixed_passwords(self):
        with patch.object(register_cfg, "REGISTER_PASSWORD", ""):
            p_bare = openai_auth.generate_registration_password(email="mother@icloud.com")
            p_split = openai_auth.generate_registration_password(email="mother+abc1234@icloud.com")
            self.assertNotEqual(p_bare, p_split)
            self.assertEqual(roxy._registration_password("mother@icloud.com"), p_bare)
            self.assertEqual(browser_use._registration_password("mother+abc1234@icloud.com"), p_split)

            # 适用于所有邮箱来源（不仅限于 iCloud）
            p_remail = openai_auth.generate_registration_password(email="buyer@outlook.com")
            self.assertEqual(roxy._registration_password("BUYER@OUTLOOK.COM"), p_remail)

    def test_inherits_existing_table_rows_and_backfills_from_accounts(self):
        with closing(db._sqlite_conn()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS gptaccount_registration_passwords "
                "(email TEXT PRIMARY KEY COLLATE NOCASE, password TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO gptaccount_registration_passwords(email, password) VALUES(?, ?)",
                ("legacy@icloud.com", "LegacyFixed#2026"),
            )
            conn.execute(
                "INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload) "
                "VALUES(1, ?, 'active', 0, '', '', ?)",
                (
                    "saved@example.com",
                    json.dumps({
                        "email": "saved@example.com",
                        "password": "mailbox-imap-password",
                        "extra_json": json.dumps({"registration_password": "SavedAccount#99"}),
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload) "
                "VALUES(2, ?, 'active', 0, '', '', ?)",
                (
                    "mailbox-only@example.com",
                    json.dumps({"email": "mailbox-only@example.com", "password": "mailbox-only-secret"}),
                ),
            )

        with patch.object(register_cfg, "REGISTER_PASSWORD", ""):
            self.assertEqual(
                openai_auth.generate_registration_password(email="LEGACY@ICLOUD.COM"),
                "LegacyFixed#2026",
            )
            self.assertEqual(
                roxy._registration_password("saved@example.com"),
                "SavedAccount#99",
            )
            self.assertEqual(pwd_ext.get_saved_password("saved@example.com"), "SavedAccount#99")

            # 不能误把邮箱取件密码当成 ChatGPT 注册密码回填
            generated = openai_auth.generate_registration_password(email="mailbox-only@example.com")
            self.assertNotEqual(generated, "mailbox-only-secret")
            self.assertEqual(
                openai_auth.generate_registration_password(email="mailbox-only@example.com"),
                generated,
            )

    def test_configured_register_password_still_takes_precedence(self):
        with patch.object(register_cfg, "REGISTER_PASSWORD", "Configured#Pwd1"):
            self.assertEqual(openai_auth.generate_registration_password(email="a@icloud.com"), "Configured#Pwd1")
            self.assertEqual(roxy._registration_password("a@icloud.com"), "Configured#Pwd1")
            self.assertEqual(browser_use._registration_password("a@icloud.com"), "Configured#Pwd1")

    def test_concurrent_cross_process_calls_converge_to_single_password(self):
        seq = {"n": 0}

        def next_pwd() -> str:
            seq["n"] += 1
            return f"FixedPwd#{seq['n']}Ab!"

        with patch.object(db, "_LOCK", nullcontext()), ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: pwd_ext.get_or_create_password("race@icloud.com", next_pwd), range(6)))

        self.assertEqual(len(set(results)), 1)
        self.assertEqual(pwd_ext.get_saved_password("race@icloud.com"), results[0])

    def test_schema_matches_legacy_gptaccount_table(self):
        pwd_ext.get_or_create_password("schema@icloud.com", lambda: "SchemaPwd#1234")
        with closing(sqlite3.connect(self.db_path)) as conn:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(gptaccount_registration_passwords)").fetchall()]
        self.assertEqual(cols, ["email", "password"])

    def test_protocol_saved_registration_password_falls_back_to_fixed_password_table(self):
        from core import protocol_registration

        with patch.object(register_cfg, "REGISTER_PASSWORD", ""):
            fixed = openai_auth.generate_registration_password(email="crash-before-save@icloud.com")
        # accounts 尚未落库时，协议重试登录仍能从固定密码表取回原密码。
        self.assertEqual(protocol_registration.saved_registration_password("CRASH-BEFORE-SAVE@ICLOUD.COM"), fixed)
        # 未落库且未生成过固定密码的邮箱仍返回 None。
        self.assertIsNone(protocol_registration.saved_registration_password("never-seen@icloud.com"))

    def test_corrupted_empty_password_row_is_healed_without_overwriting_valid_rows(self):
        with closing(db._sqlite_conn()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS gptaccount_registration_passwords "
                "(email TEXT PRIMARY KEY COLLATE NOCASE, password TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO gptaccount_registration_passwords(email, password) VALUES(?, ?), (?, ?)",
                ("blank@icloud.com", "   ", "valid@icloud.com", "KeepMe#2026"),
            )

        healed = pwd_ext.get_or_create_password("blank@icloud.com", lambda: "HealedPwd#2026")
        self.assertEqual(healed, "HealedPwd#2026")
        self.assertEqual(pwd_ext.get_saved_password("blank@icloud.com"), "HealedPwd#2026")
        self.assertEqual(
            pwd_ext.get_or_create_password("valid@icloud.com", lambda: "ShouldNotOverwrite#1"),
            "KeepMe#2026",
        )


if __name__ == "__main__":
    unittest.main()
