import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from config import env_loader


class LongEnvValueTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.path = Path(stack.enter_context(TemporaryDirectory())) / ".env"
        stack.enter_context(patch.dict(os.environ, clear=True))
        stack.enter_context(patch.multiple(
            env_loader, _ENV_PATH=self.path, _LOADED=False, _FILE_ONLY={}, _WINDOWS_ENV_LIMIT=32767,
        ))

    def test_long_list_survives_save_and_reload(self):
        items = ["a" * 20000, "b" * 20000]
        raw = "\n".join(items)
        env_loader.write_env_values({"ITEMS": raw, "AFTER": "ok"})
        env_loader.load_env(override=True)
        self.assertNotIn("ITEMS", os.environ)
        self.assertEqual(os.environ["AFTER"], "ok")
        self.assertEqual(env_loader.read_env_file()["ITEMS"], raw)
        self.assertEqual(env_loader.env_str("ITEMS"), raw)
        self.assertEqual(env_loader.env_list("ITEMS"), items)
        namespace = {"ITEMS": []}
        env_loader.apply_env_overrides(namespace)
        self.assertEqual(namespace["ITEMS"], items)

    def test_override_and_reload_do_not_keep_stale_values(self):
        raw = "x" * 33000
        self.path.write_text(f"ITEMS={raw}\n", encoding="utf-8")
        os.environ["ITEMS"] = "external"
        env_loader.load_env(override=False)
        self.assertEqual(env_loader.env_str("ITEMS"), "external")
        env_loader.load_env(override=True)
        self.assertNotIn("ITEMS", os.environ)
        self.assertEqual(env_loader.env_str("ITEMS"), raw)
        env_loader.write_env_values({"ITEMS": "short"})
        self.assertEqual(os.environ["ITEMS"], "short")
        self.assertEqual(env_loader.env_str("ITEMS"), "short")
        env_loader.write_env_values({"ITEMS": raw})
        self.path.write_text("", encoding="utf-8")
        env_loader.load_env(override=True)
        self.assertEqual(env_loader.env_str("ITEMS", "default"), "default")

    def test_limit_counts_key_separator_and_utf16_units(self):
        exact = "a" * (32767 - len("ITEMS=") - 2) + "\U0001f332"
        env_loader.write_env_values({"ITEMS": exact})
        self.assertEqual(os.environ["ITEMS"], exact)
        env_loader.write_env_values({"ITEMS": exact + "b"})
        self.assertNotIn("ITEMS", os.environ)
        self.assertEqual(env_loader.env_str("ITEMS"), exact + "b")

    def test_builtin_parser_also_skips_long_values(self):
        with patch.dict(sys.modules, {"dotenv": None}):
            env_loader.write_env_values({"ITEMS": "x" * 33000, "AFTER": "ok"})
        self.assertNotIn("ITEMS", os.environ)
        self.assertEqual(env_loader.env_str("ITEMS"), "x" * 33000)
        self.assertEqual(os.environ["AFTER"], "ok")

    def test_mixed_case_duplicate_keys_do_not_leave_stale_values(self):
        raw = "x" * 33000
        self.path.write_text(f"items={raw}\nITEMS=short\n", encoding="utf-8")
        env_loader.load_env(override=True)
        self.assertEqual(os.environ["ITEMS"], "short")
        self.assertNotIn("ITEMS", env_loader._FILE_ONLY)
        self.assertEqual(env_loader.env_str("ITEMS"), "short")

        self.path.write_text(f"items=short\nITEMS={raw}\n", encoding="utf-8")
        env_loader.load_env(override=True)
        self.assertNotIn("ITEMS", os.environ)
        self.assertEqual(env_loader.env_str("ITEMS"), raw)

    def test_python_dotenv_disabled_preserves_existing_file_only_snapshot(self):
        raw = "x" * 33000
        env_loader.write_env_values({"ITEMS": raw})
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        self.path.write_text("", encoding="utf-8")
        env_loader.load_env(override=True)
        self.assertEqual(env_loader.env_str("ITEMS"), raw)

    def test_override_false_does_not_overwrite_existing_file_only_value(self):
        first = "a" * 33000
        second = "b" * 33000
        self.path.write_text(f"ITEMS={first}\n", encoding="utf-8")
        env_loader.load_env(override=False)
        self.assertEqual(env_loader.env_str("ITEMS"), first)

        self.path.write_text(f"ITEMS={second}\n", encoding="utf-8")
        env_loader.load_env(override=False)
        self.assertEqual(env_loader.env_str("ITEMS"), first)

        self.path.write_text("ITEMS=short\n", encoding="utf-8")
        env_loader.load_env(override=False)
        self.assertNotIn("ITEMS", os.environ)
        self.assertEqual(env_loader.env_str("ITEMS"), first)

    def test_missing_env_path_fallback_find_dotenv_respects_windows_limit(self):
        raw = "x" * 33000
        fallback = self.path.with_name("fallback.env")
        fallback.write_text(f"ITEMS={raw}\nAFTER=ok\n", encoding="utf-8")
        self.assertFalse(self.path.exists())
        with patch("dotenv.find_dotenv", return_value=str(fallback)):
            env_loader.load_env(override=True)
        self.assertNotIn("ITEMS", os.environ)
        self.assertEqual(env_loader.env_str("ITEMS"), raw)
        self.assertEqual(os.environ["AFTER"], "ok")

    def test_short_to_long_transition_updates_snapshot_before_popping_environ(self):
        raw = "x" * 33000
        env_loader.write_env_values({"ITEMS": "short"})
        self.path.write_text(f"ITEMS={raw}\n", encoding="utf-8")
        seen_during_pop = []
        orig_pop = os.environ.pop

        def spy_pop(key, *args):
            if key.upper() == "ITEMS":
                seen_during_pop.append(env_loader._FILE_ONLY.get("ITEMS"))
            return orig_pop(key, *args)

        with patch.object(os.environ, "pop", side_effect=spy_pop):
            env_loader.load_env(override=True)
        self.assertEqual(seen_during_pop, [raw])
        self.assertNotIn("ITEMS", os.environ)
        self.assertEqual(env_loader.env_str("ITEMS"), raw)

    def test_config_editor_loads_and_saves_long_icloud_emails(self):
        from webui import config_editor

        emails = [f"user{i:04d}_long_alias@icloud.com" for i in range(1300)]
        self.assertGreater(len("\n".join(emails)), 32767)
        result = config_editor.update_config({"ICLOUD_EMAILS": emails})
        self.assertEqual(result["updated"], ["ICLOUD_EMAILS"])
        self.assertNotIn("ICLOUD_EMAILS", os.environ)

        loaded = {item["key"]: item["value"] for item in config_editor.get_config()}
        self.assertEqual(loaded["ICLOUD_EMAILS"], emails)
        self.assertEqual(env_loader.env_list("ICLOUD_EMAILS"), emails)


class WebStartupTests(unittest.TestCase):
    def test_flask_run_does_not_load_env_again(self):
        import web
        from flask import Flask

        # 走真实的 Flask.run，直到监听端口之前。test_client 不会触发 Flask 的 dotenv 读取。
        with (
            patch.object(sys, "argv", ["web.py"]),
            patch.dict(os.environ, {"FLASK_SKIP_DOTENV": "", "FLASK_RUN_FROM_CLI": ""}),
            patch.object(web, "_setup_logging"),
            patch.object(web, "_acquire_single_instance", return_value=None),
            patch.object(web, "is_generated_code", return_value=False),
            patch.object(web, "create_app", return_value=Flask(__name__)),
            patch("flask.cli.show_server_banner"),
            patch("flask.cli.load_dotenv") as load_dotenv,
            patch("werkzeug.serving.run_simple") as serve,
        ):
            web.main()
        serve.assert_called_once()
        load_dotenv.assert_not_called()
