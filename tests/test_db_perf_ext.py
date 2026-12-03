# -*- coding: utf-8 -*-
"""回归与并发测试：db_perf_ext 读写分离、单行更新、批量复制去 N+1 与 GptAccount 分库压缩。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from core import db
from core.gptaccount_session_store import (
    SESSION_DB_FILENAME,
    get_browser_session,
    prune_browser_session,
    save_browser_session,
)
from tools.compact_accounts_db import compact_accounts_db


@contextmanager
def isolated_db():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        paths = {
            key: root / key
            for key, value in vars(db).items()
            if isinstance(value, Path) and not key.startswith("_DEFAULT_")
        }
        paths.update(_SQLITE_READY=False, _SQLITE_READY_PATH=None)
        with patch.multiple(db, **paths):
            db._ensure_sqlite()
            yield root


class DbPerfExtTests(unittest.TestCase):
    def test_reads_do_not_block_on_global_write_lock(self):
        with isolated_db():
            acc1 = db.insert_account(email="alice@example.test", access_token="tok-1", totp_secret="JBSWY3DPEHPK3PXP")
            db.import_outlook_accounts([
                {"email": "o1@outlook.test", "password": "pw", "client_id": "cid", "refresh_token": "rt"},
            ])
            db.import_generic_api_emails([
                {"email": "g1@gen.test", "code_url": "http://127.0.0.1:5055/code?email=g1@gen.test"},
            ])
            db.import_imap_emails([
                {"email": "i1@imap.test", "imap_password": "pw", "imap_server": "imap.example.test", "imap_port": 993},
            ])

            lock_acquired = threading.Event()
            release_lock = threading.Event()
            errors: list[BaseException] = []

            def holder():
                with db._LOCK:
                    lock_acquired.set()
                    release_lock.wait(timeout=5.0)

            t = threading.Thread(target=holder, daemon=True)
            t.start()
            self.assertTrue(lock_acquired.wait(timeout=2.0))
            try:
                results = {}

                def reader():
                    try:
                        results["get"] = db.get_account(acc1)
                        results["by_email"] = db.get_account_by_email("ALICE@EXAMPLE.TEST")
                        results["page"] = db.list_accounts_page(limit=10, offset=0)
                        results["status"] = db.list_account_plan_check_statuses(limit=10, offset=0)
                        results["count"] = db.count_accounts()
                        results["pool_page"] = db.list_email_pool_page(source="all", limit=10, offset=0)
                        results["outlook_sum"] = db.outlook_pool_summary()
                        results["generic_sum"] = db.generic_api_email_pool_summary()
                        results["imap_sum"] = db.imap_email_pool_summary()
                        results["domain_sum"] = db.domain_email_pool_summary()
                        results["codex_sum"] = db.codex_accounts_summary()
                        results["outlook_one"] = db.get_outlook_by_email("o1@outlook.test")
                        results["generic_one"] = db.get_generic_api_email_by_email("g1@gen.test")
                        results["imap_one"] = db.get_imap_email_by_email("i1@imap.test")
                    except BaseException as exc:
                        errors.append(exc)

                rt = threading.Thread(target=reader, daemon=True)
                rt.start()
                rt.join(timeout=2.0)
                self.assertFalse(rt.is_alive(), "纯读操作在 db._LOCK 被持有时发生阻塞")
                self.assertEqual(errors, [])
                self.assertEqual(results["get"]["id"], acc1)
                self.assertEqual(results["by_email"]["id"], acc1)
                self.assertEqual(results["page"]["total"], 1)
                self.assertEqual(results["status"]["total"], 1)
                self.assertEqual(results["count"], 1)
                self.assertEqual(results["pool_page"]["total"], 3)
                self.assertEqual(results["outlook_one"]["email"], "o1@outlook.test")
                self.assertEqual(results["generic_one"]["email"], "g1@gen.test")
                self.assertEqual(results["imap_one"]["email"], "i1@imap.test")
            finally:
                release_lock.set()
                t.join(timeout=2.0)

            # 嵌套场景：持有写锁的线程内部调用纯读函数，外层写锁仍保持配对释放
            with db._LOCK:
                self.assertEqual(db.get_account(acc1)["id"], acc1)
            # 外层已正常释放，其他线程可立即获取写锁
            other_acquired = threading.Event()

            def try_lock():
                with db._LOCK:
                    other_acquired.set()

            t2 = threading.Thread(target=try_lock, daemon=True)
            t2.start()
            self.assertTrue(other_acquired.wait(timeout=1.0))
            t2.join(timeout=1.0)

    def test_concurrent_cold_ensure_sqlite_initializes_indexes_once(self):
        from core import db_perf_ext

        with isolated_db():
            db._SQLITE_READY = False
            db._SQLITE_READY_PATH = None
            db_perf_ext._INDEXED_PATH = None
            barrier = threading.Barrier(8)
            errors: list[BaseException] = []

            def worker():
                try:
                    barrier.wait(timeout=3.0)
                    db._ensure_sqlite()
                except BaseException as exc:
                    errors.append(exc)

            with patch.object(db_perf_ext, "_ensure_perf_indexes", wraps=db_perf_ext._ensure_perf_indexes) as spy:
                threads = [threading.Thread(target=worker, daemon=True) for _ in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)
            self.assertEqual(errors, [])
            self.assertEqual(spy.call_count, 1)

    def test_single_row_account_updates_and_pool_ops_never_full_scan_or_rewrite(self):
        with isolated_db():
            acc1 = db.insert_account(email="keep@example.test", access_token="tok-keep")
            acc2 = db.insert_account(email="target@example.test", access_token="tok-target")
            db.import_outlook_accounts([
                {"email": "o1@outlook.test", "password": "pw", "client_id": "cid", "refresh_token": "rt"},
                {"email": "o2@outlook.test", "password": "pw", "client_id": "cid", "refresh_token": "rt"},
            ])
            db.import_generic_api_emails([
                {"email": "g1@gen.test", "code_url": "http://127.0.0.1:5055/code?email=g1@gen.test"},
            ])
            db.import_imap_emails([
                {"email": "i1@imap.test", "imap_password": "pw", "imap_server": "imap.example.test", "imap_port": 993},
            ])

            with closing(db._sqlite_conn()) as conn, conn:
                conn.executescript(f"""
                    CREATE TRIGGER protect_acc1_update BEFORE UPDATE ON accounts WHEN OLD.id = {acc1}
                    BEGIN SELECT RAISE(ABORT, 'unrelated account updated'); END;
                    CREATE TRIGGER protect_acc1_delete BEFORE DELETE ON accounts WHEN OLD.id = {acc1}
                    BEGIN SELECT RAISE(ABORT, 'unrelated account deleted'); END;
                    CREATE TRIGGER protect_pool_delete BEFORE DELETE ON email_pool
                    BEGIN SELECT RAISE(ABORT, 'email_pool must not be rewritten'); END;
                """)

            with patch.object(db, "_load_accounts", side_effect=AssertionError("must not load all accounts")), \
                 patch.object(db, "_save_accounts", side_effect=AssertionError("must not rewrite accounts")), \
                 patch.object(db, "_load_outlook", side_effect=AssertionError("must not load all outlook")), \
                 patch.object(db, "_save_outlook", side_effect=AssertionError("must not rewrite outlook")), \
                 patch.object(db, "_load_generic_api_emails", side_effect=AssertionError("must not load all generic")), \
                 patch.object(db, "_save_generic_api_emails", side_effect=AssertionError("must not rewrite generic")), \
                 patch.object(db, "_load_imap_emails", side_effect=AssertionError("must not load all imap")), \
                 patch.object(db, "_save_imap_emails", side_effect=AssertionError("must not rewrite imap")):
                # 2FA lifecycle
                self.assertTrue(db.claim_account_totp_setup(acc2))
                self.assertFalse(db.claim_account_totp_setup(acc2))
                self.assertTrue(db.mark_account_totp_setup_running(acc2))
                self.assertTrue(db.update_account_totp_secret(acc2, {"ok": True, "status": "success", "totp_secret": "SECRET2FA"}))
                self.assertEqual(db.get_account(acc2)["totp_secret"], "SECRET2FA")

                # Extract link lifecycle
                self.assertTrue(db.claim_account_extract(acc2, link_type="upi"))
                self.assertTrue(db.mark_account_extract_running(acc2))
                self.assertTrue(db.update_account_extract(acc2, {"ok": True, "status": "success", "result": {"long_url": "https://pay.test/1"}}))
                self.assertEqual(db.get_account(acc2)["extract_link_long_url"], "https://pay.test/1")

                # Codex status & agent lifecycle
                self.assertTrue(db.update_account_codex_status("TARGET@EXAMPLE.TEST", "success", None))
                self.assertEqual(db.get_account(acc2)["codex_status"], "success")
                self.assertTrue(db.claim_account_codex_agent(acc2))
                self.assertTrue(db.mark_account_codex_agent_running(acc2))
                self.assertTrue(db.update_account_codex_agent(acc2, {"ok": True, "status": "success", "auth_json": {"token": "ag1"}}))
                self.assertIsNotNone(db.get_codex_agent_credential(acc2))

                # Note / Archive
                self.assertTrue(db.update_account_note(acc2, "single-note"))
                updated, skipped = db.update_accounts_note([acc2, 99999], "bulk-note")
                self.assertEqual(len(updated), 1)
                self.assertEqual(len(skipped), 1)
                self.assertEqual(db.get_account(acc2)["note"], "bulk-note")

                self.assertTrue(db.archive_account(acc2, True))
                self.assertTrue(db.get_account(acc2)["archived"])
                updated, skipped = db.archive_accounts([acc2, 99999], False)
                self.assertEqual(len(updated), 1)
                self.assertEqual(len(skipped), 1)
                self.assertFalse(db.get_account(acc2)["archived"])

                # Startup recovery (with active queued item and without)
                self.assertTrue(db.claim_account_totp_setup(acc2))
                self.assertEqual(db.recover_interrupted_totp_setups(), 1)
                self.assertEqual(db.recover_interrupted_totp_setups(), 0)
                self.assertEqual(db.recover_interrupted_plan_checks(), 0)
                self.assertEqual(db.recover_interrupted_live_checks(), 0)
                self.assertEqual(db.recover_interrupted_extract_links(), 0)
                self.assertEqual(db.recover_interrupted_codex_agents(), 0)
                self.assertEqual(db.recover_interrupted_email_changes(), 0)

                # Email pool single-row claim / release / unconsumed release
                o_claimed = db.claim_next_outlook()
                self.assertEqual(o_claimed["email"], "o1@outlook.test")
                self.assertTrue(db.release_unconsumed_outlook("o1@outlook.test", note="retry"))
                self.assertEqual(db.get_outlook_by_email("o1@outlook.test")["status"], "available")

                g_claimed = db.claim_next_generic_api_email()
                self.assertEqual(g_claimed["email"], "g1@gen.test")
                self.assertTrue(db.release_unconsumed_generic_api_email("g1@gen.test"))
                self.assertEqual(db.get_generic_api_email_by_email("g1@gen.test")["status"], "available")

                i_claimed = db.claim_next_imap_email()
                self.assertEqual(i_claimed["email"], "i1@imap.test")
                self.assertTrue(db.release_unconsumed_imap_email("i1@imap.test"))
                self.assertEqual(db.get_imap_email_by_email("i1@imap.test")["status"], "available")

                # External session cleanup on delete_account + watermark preservation
                save_browser_session(acc2, "target@example.test", {"schema_version": 1, "storage_state": {"cookies": [], "origins": []}})
                self.assertIsNotNone(get_browser_session(account_id=acc2))
                self.assertTrue(db.delete_account(acc_id=acc2))
                self.assertIsNone(db.get_account(acc2))
                self.assertIsNone(db.get_codex_agent_credential(acc2))
                self.assertIsNone(get_browser_session(account_id=acc2))
                acc3 = db.insert_account(email="new@example.test", access_token="tok-new")
                self.assertGreater(acc3, acc2)

    def test_expression_indexes_are_used_for_account_filters(self):
        with isolated_db():
            db.insert_account(email="a@example.test", access_token="t1", plan_type="free", codex_status="success", totp_secret="SEC")
            with closing(db._sqlite_conn()) as conn:
                plan_q = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT id FROM accounts WHERE archived=0 AND "
                    "lower(COALESCE(NULLIF(CAST(json_extract(payload, '$.current_plan_type') AS TEXT), ''), "
                    "CAST(json_extract(payload, '$.plan_type') AS TEXT), '')) = 'free' ORDER BY id DESC"
                ).fetchall()
                detail = " ".join(str(r[3]) for r in plan_q)
                self.assertIn("idx_accounts_plan_expr", detail)

    def test_webui_secret_bulk_uses_batch_query_without_n_plus_1(self):
        from webui.app import create_app

        with isolated_db():
            db.import_generic_api_emails([
                {"email": "g1@gen.test", "code_url": "http://127.0.0.1:5055/code?email=g1@gen.test"},
                {"email": "g2@gen.test", "code_url": "http://127.0.0.1:5055/code?email=g2@gen.test"},
            ])
            id1 = db.insert_account(
                email="g1@gen.test",
                access_token="tok-1",
                totp_secret="TOTP1",
                email_source="generic_api",
                extra={"registration_password": "pw1"},
            )
            id2 = db.insert_account(
                email="g2@gen.test",
                access_token="tok-2",
                totp_secret="TOTP2",
                email_source="generic_api",
                extra={"registration_password": "pw2"},
            )
            app = create_app(auth_code="test-secret-code")
            client = app.test_client()
            headers = {"X-Auth-Code": "test-secret-code"}

            with patch.object(db, "get_account", side_effect=AssertionError("secret-bulk must not call N+1 get_account")), \
                 patch.object(db, "_load_generic_api_emails", side_effect=AssertionError("full_export must not full-scan generic_api pool")):
                resp = client.post(
                    "/api/accounts/secret-bulk",
                    json={"account_ids": [id2, id1, id2, "bad", 99999], "field": "full_export"},
                    headers=headers,
                )
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["count"], 2)
            self.assertEqual([v["id"] for v in body["values"]], [id2, id1])
            self.assertEqual(
                body["values"][0]["value"],
                "g2@gen.test---http://127.0.0.1:5055/code?email=g2@gen.test---pw2---https://2fa.run/----2FA:TOTP2",
            )
            self.assertEqual(
                body["values"][1]["value"],
                "g1@gen.test---http://127.0.0.1:5055/code?email=g1@gen.test---pw1---https://2fa.run/----2FA:TOTP1",
            )
            self.assertEqual(len(body["skipped"]), 2)

            bad = client.post(
                "/api/accounts/secret-bulk",
                json={"account_ids": [id1], "field": "unknown_field"},
                headers=headers,
            )
            self.assertEqual(bad.status_code, 400)

    def test_compact_accounts_db_splits_sessions_prunes_statsig_and_shrinks_file(self):
        with isolated_db() as root:
            huge_snapshot = {
                "schema_version": 1,
                "captured_at": "2026-11-06T06:51:36+00:00",
                "format": "playwright-storage-state",
                "storage_state": {
                    "cookies": [{"name": "__cflb", "value": "cookie-val", "domain": "chatgpt.com"}],
                    "origins": [
                        {
                            "origin": "https://auth.openai.com",
                            "localStorage": [
                                {"name": "statsig.cached.evaluations.123", "value": "A" * 200_000},
                                {"name": "statsig.stable_id.123", "value": "keep-me"},
                            ],
                        }
                    ],
                },
            }
            pruned_preview = prune_browser_session(huge_snapshot)
            self.assertEqual(
                [x["name"] for x in pruned_preview["storage_state"]["origins"][0]["localStorage"]],
                ["statsig.stable_id.123"],
            )

            acc_big = db.insert_account(
                email="big@example.test",
                access_token="tok-big",
                totp_secret="TOTP_BIG",
                extra={"gptaccount": {"profile_id": "p1"}, "registration_password": "pw!", "browser_session": huge_snapshot},
            )
            acc_small = db.insert_account(
                email="small@example.test",
                access_token="tok-small",
                extra={"registration_password": "pw2"},
            )
            main_db = db._active_sqlite_path()
            size_before = main_db.stat().st_size

            dry = compact_accounts_db(main_db, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["migrated_count"], 1)

            backup_dir = root / "backup"
            res = compact_accounts_db(main_db, backup_dir=backup_dir)
            self.assertFalse(res["dry_run"])
            self.assertEqual(res["migrated_count"], 1)
            self.assertEqual(res["sessions_total"], 1)
            self.assertTrue((backup_dir / main_db.name).exists())
            self.assertLess(main_db.stat().st_size, size_before)

            # 主库账号字段完整，且 browser_session 改为轻量外部指针
            reloaded_big = db.get_account(acc_big)
            self.assertEqual(reloaded_big["access_token"], "tok-big")
            self.assertEqual(reloaded_big["totp_secret"], "TOTP_BIG")
            extra = json.loads(reloaded_big["extra_json"])
            self.assertEqual(extra["registration_password"], "pw!")
            self.assertEqual(extra["browser_session"]["storage"], "external")
            self.assertEqual(extra["browser_session"]["store"], SESSION_DB_FILENAME)
            self.assertEqual(extra["browser_session"]["cookies_count"], 1)
            self.assertNotIn("storage_state", extra["browser_session"])

            # 普通账号未受影响
            self.assertEqual(db.get_account(acc_small)["access_token"], "tok-small")

            # 分库完整保留 Cookies 和非 statsig localStorage
            ext_session = get_browser_session(account_id=acc_big)
            self.assertIsNotNone(ext_session)
            self.assertEqual(ext_session["storage_state"]["cookies"][0]["value"], "cookie-val")
            self.assertEqual(
                ext_session["storage_state"]["origins"][0]["localStorage"],
                [{"name": "statsig.stable_id.123", "value": "keep-me"}],
            )

            # 再次运行保持幂等（0 条待迁移）
            res2 = compact_accounts_db(main_db, create_backup=False)
            self.assertEqual(res2["migrated_count"], 0)
            self.assertEqual(res2["sessions_total"], 1)


if __name__ == "__main__":
    unittest.main()
