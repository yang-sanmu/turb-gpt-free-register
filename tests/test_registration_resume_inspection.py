# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import account_inspection_service as service, db
from webui.app import create_app


class RegistrationResumeInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        pending_extra = json.dumps({
            "registration_stage": "password_registered",
            "registration_password": "Password123!",
        })
        complete_extra = json.dumps({
            "registration_stage": "complete",
            "registration_password": "Password123!",
        })
        ts = "2026-12-03T10:00:00"
        (root / "accounts.json").write_text(json.dumps([
            # id=1: 无 token、待继续注册（可执行）
            {"id": 1, "email": "pending1@icloud.com", "access_token": "", "email_source": "remail", "created_at": ts, "extra_json": pending_extra},
            # id=2: 无 token、待继续注册（可执行）
            {"id": 2, "email": "pending2@icloud.com", "access_token": "", "email_source": "icloud", "created_at": ts, "extra_json": pending_extra},
            # id=3: 已有 token（必须排除）
            {"id": 3, "email": "done@icloud.com", "access_token": "at-valid", "email_source": "remail", "created_at": ts, "extra_json": complete_extra},
            # id=4: 无 token 但已废（必须排除）
            {"id": 4, "email": "dead@icloud.com", "access_token": "", "live_check_status": "deactivated", "created_at": ts, "extra_json": pending_extra},
            # id=5: 无 token 但不是 password_registered（例如换绑后待查活，必须排除）
            {"id": 5, "email": "changed@icloud.com", "access_token": "", "created_at": ts, "extra_json": complete_extra},
            # id=6: 归档的无 token 待继续注册账号
            {"id": 6, "email": "archived@icloud.com", "access_token": "", "archived": True, "created_at": ts, "extra_json": pending_extra},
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

        acquire = service.acquire_inspection_lease

        def tracked_acquire():
            lease = acquire()
            if lease is not None:
                self.addCleanup(lease.close)
            return lease

        lp = patch.object(service, "acquire_inspection_lease", side_effect=tracked_acquire)
        lp.start()
        self.addCleanup(lp.stop)

    def test_preview_only_selects_no_token_password_registered_and_excludes_busy_jobs(self):
        # 初始未归档仅命中 id=1 和 id=2
        preview = service.preview_inspection(archived="0", mode="registration_resume", scope="all")
        self.assertEqual(preview["total_count"], 2)

        # 归档范围仅命中 id=6
        archived_preview = service.preview_inspection(archived="only", mode="registration_resume", scope="all")
        self.assertEqual(archived_preview["total_count"], 1)

        # 如果 id=1 已有活跃继续注册任务，预览与启动必须自动排除
        job, created = db.create_registration_resume_job(1)
        self.assertTrue(created)
        preview_after = service.preview_inspection(archived="0", mode="registration_resume", scope="all")
        self.assertEqual(preview_after["total_count"], 1)

        # 结束该任务后恢复为 2
        db.update_job(job["id"], status="failed", error="超时")
        self.assertEqual(service.preview_inspection(archived="0", mode="registration_resume", scope="all")["total_count"], 2)
        # scope='failed' 只命中最近一次继续注册失败的 id=1
        self.assertEqual(service.preview_inspection(archived="0", mode="registration_resume", scope="failed")["total_count"], 1)

    def test_run_records_progress_failures_and_history_failed_retry(self):
        run, created = db.create_account_inspection(
            workers=2, archived="0", mode="registration_resume", selection={"scope": "all"},
        )
        self.assertTrue(created)
        self.assertEqual(set(run["account_ids"]), {1, 2})

        def fake_run_one_job(job_id: int, log_file: str) -> None:
            job = db.get_job(job_id)
            if job["account_id"] == 1:
                db.checkpoint_registration_account(
                    email=job["email"],
                    access_token="fresh-at-1",
                    extra={"registration_stage": "complete"},
                )
                db.update_job(job_id, status="success")
            else:
                db.update_job(job_id, status="failed", error="等待验证码超时")

        with patch("core.registration_service._run_one_job", side_effect=fake_run_one_job):
            service._run(run)

        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["processed_count"], 2)
        self.assertEqual(run["registration_resume_success_count"], 1)
        self.assertEqual(run["registration_resume_failed_count"], 1)
        self.assertEqual(run["failure_count"], 1)

        failures = db.list_account_inspection_failures(run["id"])
        self.assertEqual(failures["total"], 1)
        self.assertEqual(failures["items"][0]["account_id"], 2)
        self.assertEqual(failures["items"][0]["status"], "registration_resume_failed")
        self.assertEqual(failures["items"][0]["error"], "等待验证码超时")

        # 历史失败重试只包含仍无 token 的 id=2
        retry_preview = service.preview_inspection(
            archived="0", mode="registration_resume", scope="history_failed", source_inspection_id=run["id"],
        )
        self.assertEqual(retry_preview["total_count"], 1)

        # 一旦 id=2 拿到 token，不再出现在预览和历史重试里
        db.checkpoint_registration_account(
            email="pending2@icloud.com",
            access_token="fresh-at-2",
            extra={"registration_stage": "complete"},
        )
        self.assertEqual(
            service.preview_inspection(
                archived="0", mode="registration_resume", scope="history_failed", source_inspection_id=run["id"],
            )["total_count"],
            0,
        )

    def test_api_preview_and_start_registration_resume(self):
        app = create_app(auth_code="resume-test")
        client = app.test_client()
        headers = {"X-Auth-Code": "resume-test"}

        resp = client.post("/api/accounts/inspections/preview", headers=headers, json={
            "archived": "0", "mode": "registration_resume", "scope": "all",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["total_count"], 2)

        with patch.object(service._EXECUTOR, "submit") as submit:
            resp2 = client.post("/api/accounts/inspections", headers=headers, json={
                "workers": 2, "archived": "0", "mode": "registration_resume", "scope": "all",
            })
        self.assertEqual(resp2.status_code, 202)
        task = resp2.get_json()["task"]
        self.assertEqual(task["mode"], "registration_resume")
        self.assertEqual(task["total_count"], 2)
        submit.assert_called_once()

    def test_non_resume_mode_does_not_persist_resume_counters(self):
        run, created = db.create_account_inspection(account_ids=[3], workers=1, archived="0", mode="plan")
        self.assertTrue(created)
        with patch.object(service, "_check_plan", return_value={"ok": True}):
            service._run(run)
        saved = db.list_account_inspections()["items"][0]
        self.assertNotIn("registration_resume_success_count", saved)
        self.assertNotIn("registration_resume_failed_count", saved)


if __name__ == "__main__":
    unittest.main()
