# -*- coding: utf-8 -*-
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from config import email as email_cfg, twofa as twofa_cfg
from core import account_inspection_service as service, db, twofa_service
from webui.app import create_app


class _FakeSession:
    def __init__(self, proxy=None, fingerprint_seed=None):
        self.proxy = proxy
        self.proxy_target = proxy
        self.device_id = "dev-test-1"
        self.fingerprint_seed = fingerprint_seed

    def fingerprint_summary_text(self):
        return "fake-fp"


class TotpSetupInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        ts = "2026-12-15T09:00:00"
        (root / "accounts.json").write_text(json.dumps([
            # id=1: 未开启 2FA、有 AT（可执行）
            {"id": 1, "email": "user1@alpha.test", "access_token": "at-1", "created_at": ts},
            # id=2: 未开启 2FA、有 AT、最近一次开 2FA 失败（可执行，且命中 scope='failed'）
            {"id": 2, "email": "user2@beta.test", "access_token": "at-2", "totp_setup_status": "failed", "totp_setup_error": "旧失败", "created_at": ts},
            # id=3: 已开启 2FA（排除）
            {"id": 3, "email": "enabled@alpha.test", "access_token": "at-3", "totp_secret": "JBSWY3DPEHPK3PXP", "created_at": ts},
            # id=4: 无 AT（排除）
            {"id": 4, "email": "notoken@alpha.test", "access_token": "", "created_at": ts},
            # id=5: 已废账号（排除）
            {"id": 5, "email": "dead@alpha.test", "access_token": "at-5", "live_check_status": "deactivated", "created_at": ts},
            # id=6: 正在开启 2FA（排除，且其他批量任务也排除）
            {"id": 6, "email": "busy@alpha.test", "access_token": "at-6", "totp_setup_status": "running", "created_at": ts},
            # id=7: 已归档、未开启 2FA、有 AT
            {"id": 7, "email": "archived@alpha.test", "access_token": "at-7", "archived": True, "created_at": ts},
            # id=8: 邮箱为空（排除）
            {"id": 8, "email": "", "access_token": "at-8", "created_at": ts},
        ]), encoding="utf-8")
        paths = {name: root / (name + ".missing") for name in (
            "_OUTLOOK_JSON", "_GENERIC_API_EMAIL_JSON", "_DOMAIN_EMAIL_JSON", "_JOBS_JSON",
            "_LEGACY_ACCOUNTS_JSON", "_LEGACY_OUTLOOK_JSON", "_LEGACY_JOBS_JSON",
            "_LEGACY_SQLITE", "_LEGACY_CODEX_EXPORT_STATE", "_CODEX_DIR", "_CODEX_AGENT_DIR",
            "_TOKENS_TXT", "_ACCOUNTS_TXT",
        )}
        paths.update(_ACCOUNTS_JSON=root / "accounts.json", _SQLITE_READY=False, _SQLITE_READY_PATH=None)
        p = patch.multiple(db, **paths)
        p.start()
        self.addCleanup(p.stop)

        log_patch = patch.object(twofa_service, "_LOG_DIR", root / "logs")
        log_patch.start()
        self.addCleanup(log_patch.stop)

        acquire = service.acquire_inspection_lease

        def tracked_acquire():
            lease = acquire()
            if lease is not None:
                self.addCleanup(lease.close)
            return lease

        lp = patch.object(service, "acquire_inspection_lease", side_effect=tracked_acquire)
        lp.start()
        self.addCleanup(lp.stop)

    def test_preview_selects_only_unenabled_with_token_and_excludes_busy_and_deactivated(self):
        # 未归档：仅命中 id=1 和 id=2
        self.assertEqual(service.preview_inspection(archived="0", mode="totp_setup", scope="all")["total_count"], 2)
        # 已归档：仅命中 id=7
        self.assertEqual(service.preview_inspection(archived="only", mode="totp_setup", scope="all")["total_count"], 1)
        # 全部：命中 id=1, 2, 7
        self.assertEqual(service.preview_inspection(archived="all", mode="totp_setup", scope="all")["total_count"], 3)

        # selected 范围自动排除不可执行项
        self.assertEqual(
            service.preview_inspection(archived="0", mode="totp_setup", scope="selected", account_ids=[1, 2, 3, 4, 5, 6, 7, 8])["total_count"],
            2,
        )
        self.assertEqual(
            service.preview_inspection(archived="all", mode="totp_setup", scope="selected", account_ids=[1, 2, 3, 4, 5, 6, 7, 8])["total_count"],
            3,
        )

        # filtered 范围与邮箱后缀/关键字组合筛选
        self.assertEqual(
            service.preview_inspection(archived="0", mode="totp_setup", scope="filtered", filters={"email_suffix": "alpha.test"})["total_count"],
            1,
        )
        self.assertEqual(
            service.preview_inspection(archived="0", mode="totp_setup", scope="filtered", filters={"q": "user2"})["total_count"],
            1,
        )

        # failed 范围仅命中最近一次 2FA 失败的 id=2
        self.assertEqual(service.preview_inspection(archived="0", mode="totp_setup", scope="failed")["total_count"], 1)

        # 其他批量模式（如 live）也会排除正在开启 2FA 的 id=6
        live_all = service.preview_inspection(archived="0", mode="live", scope="all")["total_count"]
        # 未归档共 7 个（id=1..6, 8），排除已废 id=5 和 totp running id=6 -> 5 个
        self.assertEqual(live_all, 5)

    def test_start_requires_use_email_service(self):
        with patch.object(email_cfg, "USE_EMAIL_SERVICE", False):
            # 预览仍可正常统计
            self.assertEqual(service.preview_inspection(archived="0", mode="totp_setup", scope="all")["total_count"], 2)
            # 启动必须立即拒绝且不落库
            with self.assertRaisesRegex(ValueError, "USE_EMAIL_SERVICE"):
                service.start_inspection(workers=2, archived="0", mode="totp_setup", scope="all")
            self.assertIsNone(db.list_account_inspections()["active"])

    def test_run_uses_stage_executor_parallelism_and_supports_history_failed_retry(self):
        barrier = threading.Barrier(2, timeout=3)

        def fake_setup_2fa(session, email, access_token=None, prefer_inline=False):
            barrier.wait()
            if email == "user1@alpha.test":
                return "SECRET111122223333"
            raise RuntimeError("邮箱验证码超时")

        with patch.object(email_cfg, "USE_EMAIL_SERVICE", True), \
             patch.object(twofa_cfg, "TWOFA_WORKERS", 1), \
             patch.object(twofa_cfg, "TWOFA_QUEUE_LIMIT", 1), \
             patch.object(twofa_service, "_RUNNING", set()), \
             patch.object(twofa_service, "_OUTSTANDING", 0), \
             patch.object(twofa_service, "_resolve_twofa_proxy", return_value=(None, None, "pool")), \
             patch.object(twofa_service, "BrowserSession", _FakeSession), \
             patch.object(twofa_service, "close_browser_session"), \
             patch.object(twofa_service, "setup_2fa", side_effect=fake_setup_2fa):
            run, created = db.create_account_inspection(
                workers=2, archived="0", mode="totp_setup", selection={"scope": "all"},
            )
            self.assertTrue(created)
            self.assertEqual(set(run["account_ids"]), {1, 2})

            service._run(run)

            self.assertEqual(run["status"], "completed")
            self.assertEqual(run["processed_count"], 2)
            self.assertEqual(run["checked_count"], 2)
            self.assertEqual(run["totp_setup_success_count"], 1)
            self.assertEqual(run["totp_setup_failed_count"], 1)
            self.assertEqual(run["failure_count"], 1)
            self.assertEqual(twofa_service._RUNNING, set())
            self.assertEqual(twofa_service._OUTSTANDING, 0)

            acc1 = db.get_account(1)
            acc2 = db.get_account(2)
            self.assertEqual(acc1["totp_secret"], "SECRET111122223333")
            self.assertEqual(acc1["totp_setup_status"], "success")
            self.assertEqual(acc1["totp_setup_trigger"], "one_click_totp_setup")
            self.assertEqual(acc2["totp_setup_status"], "failed")
            self.assertIn("邮箱验证码超时", acc2["totp_setup_error"])

            failures = db.list_account_inspection_failures(run["id"])
            self.assertEqual(failures["total"], 1)
            self.assertEqual(failures["items"][0]["account_id"], 2)
            self.assertEqual(failures["items"][0]["status"], "totp_setup_failed")
            self.assertIn("邮箱验证码超时", failures["items"][0]["error"])

            # 跨模式历史重试校验
            with self.assertRaisesRegex(ValueError, "不是开启 2FA 任务"):
                live_run, _ = db.create_account_inspection(account_ids=[1], workers=1, archived="0", mode="live")
                live_run["status"] = "completed"
                db.save_account_inspection(live_run)
                service.preview_inspection(archived="0", mode="totp_setup", scope="history_failed", source_inspection_id=live_run["id"])

            # 历史失败重试仅命中失败的 id=2
            retry_preview = service.preview_inspection(
                archived="0", mode="totp_setup", scope="history_failed", source_inspection_id=run["id"],
            )
            self.assertEqual(retry_preview["total_count"], 1)

            # 第二次重试成功
            retry_run, created2 = db.create_account_inspection(
                workers=1, archived="0", mode="totp_setup",
                selection={"scope": "history_failed", "source_inspection_id": run["id"]},
            )
            self.assertTrue(created2)
            self.assertEqual(retry_run["account_ids"], [2])

            with patch.object(twofa_service, "setup_2fa", return_value="SECRET222233334444"):
                service._run(retry_run)

            self.assertEqual(retry_run["status"], "completed")
            self.assertEqual(retry_run["totp_setup_success_count"], 1)
            self.assertEqual(retry_run["totp_setup_failed_count"], 0)
            self.assertEqual(db.get_account(2)["totp_secret"], "SECRET222233334444")

            # 成功后历史失败重试不再包含 id=2
            self.assertEqual(
                service.preview_inspection(
                    archived="0", mode="totp_setup", scope="history_failed", source_inspection_id=run["id"],
                )["total_count"],
                0,
            )

    def test_runtime_skips_newly_enabled_and_supports_stop_queue(self):
        run, created = db.create_account_inspection(
            workers=1, archived="all", mode="totp_setup", selection={"scope": "all"},
        )
        self.assertTrue(created)
        # 快照倒序：[7, 2, 1]
        self.assertEqual(run["account_ids"], [7, 2, 1])

        # 在执行前让 id=7 已经有了 totp_secret，运行时必须跳过
        db.update_account_totp_secret(7, {"ok": True, "status": "success", "totp_secret": "ALREADYSET"})

        entered = threading.Event()
        release = threading.Event()
        called = []

        def fake_setup(account, executor):
            called.append(account["id"])
            entered.set()
            release.wait(5)
            return {"ok": True, "status": "success", "totp_secret": "NEWSECRET"}

        progress = service._LiveInspectionProgress()
        with service._CLAIM_LOCK:
            service._LIVE_PROGRESS[run["id"]] = progress
        try:
            with patch.object(service, "_setup_totp", side_effect=fake_setup):
                t = threading.Thread(target=service._run, args=(run, progress))
                t.start()
                self.assertTrue(entered.wait(5))
                # 正在执行 id=2，此时请求停止排队
                self.assertTrue(service.stop_queued_live_checks(run["id"]))
                release.set()
                t.join(5)
        finally:
            with service._CLAIM_LOCK:
                service._LIVE_PROGRESS.pop(run["id"], None)

        self.assertEqual(called, [2])
        self.assertEqual(run["status"], "stopped")
        self.assertEqual(run["skipped_count"], 1)
        self.assertEqual(run["totp_setup_success_count"], 1)
        self.assertEqual(run["processed_count"], 2)
        self.assertEqual(run["cancelled_count"], 1)

    def test_api_preview_start_and_non_totp_counters(self):
        app = create_app(auth_code="totp-test")
        client = app.test_client()
        headers = {"X-Auth-Code": "totp-test"}

        # create_app() 启动恢复会把上次中断的 id=6(running) 恢复为 failed，因此此时未归档可执行为 3 个（1, 2, 6）
        recovered_resp = client.post("/api/accounts/inspections/preview", headers=headers, json={
            "archived": "0", "mode": "totp_setup", "scope": "all",
        })
        self.assertEqual(recovered_resp.status_code, 200)
        self.assertEqual(recovered_resp.get_json()["total_count"], 3)

        # 若 id=6 重新进入运行中的 2FA 任务，则自动排除，剩余 2 个（1, 2）
        self.assertTrue(db.claim_account_totp_setup(6, trigger="manual"))
        self.assertTrue(db.mark_account_totp_setup_running(6))
        resp = client.post("/api/accounts/inspections/preview", headers=headers, json={
            "archived": "0", "mode": "totp_setup", "scope": "all",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["total_count"], 2)

        with patch.object(email_cfg, "USE_EMAIL_SERVICE", False):
            denied = client.post("/api/accounts/inspections", headers=headers, json={
                "workers": 2, "archived": "0", "mode": "totp_setup", "scope": "all",
            })
        self.assertEqual(denied.status_code, 400)
        self.assertIn("USE_EMAIL_SERVICE", denied.get_json()["error"])

        with patch.object(email_cfg, "USE_EMAIL_SERVICE", True), \
             patch.object(service._EXECUTOR, "submit") as submit:
            started = client.post("/api/accounts/inspections", headers=headers, json={
                "workers": 2, "archived": "0", "mode": "totp_setup", "scope": "all",
            })
        self.assertEqual(started.status_code, 202)
        task = started.get_json()["task"]
        self.assertEqual(task["mode"], "totp_setup")
        self.assertEqual(task["total_count"], 2)
        self.assertEqual(task["totp_setup_success_count"], 0)
        self.assertEqual(task["totp_setup_failed_count"], 0)
        submit.assert_called_once()
        # list_inspections 暴露可停止排队和 running_count
        listing = service.list_inspections()
        self.assertIsNotNone(listing["active"])
        self.assertTrue(listing["active"]["can_stop"])
        self.assertEqual(listing["active"]["running_count"], 0)
        # 清理活跃状态与内存进度
        with service._CLAIM_LOCK:
            service._LIVE_PROGRESS.pop(task["id"], None)
        db.recover_interrupted_account_inspections()

        # 非 totp_setup 任务不持久化 totp_setup 计数
        plan_run, created = db.create_account_inspection(account_ids=[1], workers=1, archived="0", mode="plan")
        self.assertTrue(created)
        with patch.object(service, "_check_plan", return_value={"ok": True}):
            service._run(plan_run)
        saved = db.list_account_inspections()["items"][0]
        self.assertNotIn("totp_setup_success_count", saved)
        self.assertNotIn("totp_setup_failed_count", saved)


if __name__ == "__main__":
    unittest.main()
