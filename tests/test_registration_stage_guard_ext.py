# -*- coding: utf-8 -*-
import json
import unittest
from unittest.mock import patch

import test_account_inspection as fixtures
from core import account_inspection_continue_ext as cont_ext
from core import account_inspection_service as service
from core import db
from core import registration_stage_guard_ext as guard

PENDING = json.dumps({"registration_stage": "password_registered", "registration_password": "pw"})


class RegistrationStageGuardTests(unittest.TestCase):
    setUp = fixtures.AccountInspectionTests.setUp

    def update(self, account_id, **values):
        rows = db._load_accounts()
        next(r for r in rows if r["id"] == account_id).update(values)
        db._save_accounts(rows)

    def stage(self, account_id):
        extra = db.get_account(account_id).get("extra_json")
        return (json.loads(extra) if isinstance(extra, str) else extra or {}).get("registration_stage")

    def test_successful_live_check_promotes_password_registered_stage(self):
        self.update(1, extra_json=PENDING)
        self.assertTrue(db._matches_codex_status_filter(db.get_account(1), "password_registered"))
        token = fixtures.jwt({"exp": 9999999999, "n": 2})
        self.assertTrue(db.update_account_liveness(1, {"ok": True, "access_token": token}))
        self.assertEqual(self.stage(1), "session_ready")
        self.assertEqual(json.loads(db.get_account(1)["extra_json"])["registration_password"], "pw")
        self.assertFalse(db._matches_codex_status_filter(db.get_account(1), "password_registered"))

    def test_failed_live_check_and_other_stages_are_untouched(self):
        self.update(1, extra_json=PENDING)
        self.assertTrue(db.update_account_liveness(1, {"ok": False, "error": "x"}))
        self.assertEqual(self.stage(1), "password_registered")
        self.update(2, extra_json=json.dumps({"registration_stage": "complete"}))
        self.assertTrue(db.update_account_liveness(2, {"ok": True, "access_token": fixtures.jwt({"exp": 9999999999})}))
        self.assertEqual(self.stage(2), "complete")

    def test_live_selection_excludes_half_registered_without_token(self):
        before = service.preview_inspection(mode="live")["total_count"]
        self.update(3, extra_json=PENDING)  # id=3 无 AT
        self.assertEqual(service.preview_inspection(mode="live")["total_count"], before - 1)
        self.assertEqual(service.preview_inspection(mode="inspection")["total_count"], before - 1)
        self.assertEqual(service.preview_inspection(mode="plan", auto_live_on_invalid=True)["total_count"], before - 1)
        # 不会触发查活的任务保持原口径；继续注册任务仍能选中。
        self.assertEqual(service.preview_inspection(mode="plan")["total_count"], before)
        self.assertEqual(service.preview_inspection(mode="registration_resume")["total_count"], 1)
        # 有 AT 的 password_registered（本次两个号的状态）仍可查活，查活后自愈。
        self.update(1, extra_json=PENDING)
        self.assertEqual(service.preview_inspection(mode="live")["total_count"], before - 1)

    def test_history_failed_at_invalid_live_retry_excludes_half_registered(self):
        # 复现 insp #150：查套餐任务的 token 为空失败项 -> 新建查活任务 history_failed + at_invalid。
        run, _ = db.create_account_inspection(mode="plan")
        for account_id in (2, 3, 4):
            self.assertTrue(db.save_account_inspection(run, failure={
                "account_id": account_id, "email": db.get_account(account_id)["email"],
                "status": "plan_failed", "error": "token 为空", "failed_at": "2026-11-01T10:00:00"}))
        run["status"] = "completed"
        db.save_account_inspection(run)
        options = dict(mode="live", scope="history_failed", source_inspection_id=run["id"], failure_category="at_invalid")
        before = service.preview_inspection(**options)["total_count"]
        self.assertGreater(before, 0)
        self.update(3, extra_json=PENDING)
        self.assertEqual(service.preview_inspection(**options)["total_count"], before - 1)

    def test_run_skips_half_registered_without_live_check(self):
        # 覆盖继续剩余项 / 旧快照：选号后才变成半成品的账号在执行期也不查活。
        run, _ = db.create_account_inspection(mode="live", selection={"scope": "all"})
        self.update(3, extra_json=PENDING)
        with patch.object(service, "_check_live", return_value={"ok": False, "error": "x"}) as live:
            service._run(dict(run), resume_ids=[3])
        live.assert_not_called()
        history = db.list_account_inspections()
        saved = next(r for r in (history.get("items") or history.get("history") or [])
                     + ([history["active"]] if history.get("active") else []) if r["id"] == run["id"])
        self.assertEqual(saved["skipped_count"], 1)
        self.assertEqual(saved["live_failed_count"], 0)

    def test_continue_precheck_skips_live_retry_for_half_registered(self):
        self.update(3, extra_json=PENDING)
        account = db.get_account(3)
        target = {"account_id": 3, "email": account["email"], "status": "plan_failed", "failed_at": "2026-01-01T00:00:00"}
        for mode, action, stage in (("plan", "at_refresh", None), ("quota", "at_refresh", None),
                                    ("live", "retry_failed", None), ("plan", "retry_failed", "live")):
            kind, reason = cont_ext._classify_retry_precheck(account, target, run={"mode": mode}, action=action, stage=stage)
            self.assertEqual((kind, reason), ("registration_pending", guard.SKIP_REASON), (mode, action, stage))
        kind, _ = cont_ext._classify_retry_precheck(account, target, run={"mode": "plan"}, action="retry_failed", stage=None)
        self.assertEqual(kind, "run")


if __name__ == "__main__":
    unittest.main()
