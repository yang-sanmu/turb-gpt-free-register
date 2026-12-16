# -*- coding: utf-8 -*-
"""「未开通套餐」与「提链成功」快捷过滤扩展测试。"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import (
    account_inspection_service,
    account_quick_filters_ext as ext,
    batch_extract_link_service,
    db,
    email_suffix_archive_ext,
)
from webui.app import create_app


class AccountQuickFiltersTest(unittest.TestCase):
    def _isolated_db(self, rows: list[dict]):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        accounts_path = root / "accounts.json"
        accounts_path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        missing = root / "missing.json"
        patcher = patch.multiple(
            db,
            _ACCOUNTS_JSON=accounts_path,
            _LEGACY_ACCOUNTS_JSON=missing,
            _OUTLOOK_JSON=missing,
            _GENERIC_API_EMAIL_JSON=missing,
            _JOBS_JSON=missing,
            _DOMAIN_EMAIL_JSON=missing,
        )
        patch_ready = patch.object(db, "_SQLITE_READY", False)
        patch_ready_path = patch.object(db, "_SQLITE_READY_PATH", None)
        patch_idx = patch.object(ext, "_INDEXED_PATH", None)
        patch_sfx_idx = patch.object(email_suffix_archive_ext, "_INDEXED_PATH", None)

        patcher.start()
        patch_ready.start()
        patch_ready_path.start()
        patch_idx.start()
        patch_sfx_idx.start()
        try:
            db._ensure_sqlite()
            batch_extract_link_service._reset_schema_cache()
        except Exception:
            patch_sfx_idx.stop()
            patch_idx.stop()
            patch_ready_path.stop()
            patch_ready.stop()
            patcher.stop()
            td.cleanup()
            raise
        return td, patcher, patch_ready, patch_ready_path, patch_idx, patch_sfx_idx

    def _fixture_rows(self) -> list[dict]:
        return [
            # 1: free + 提链成功（核心组合：未开通套餐 + 提链成功）
            {
                "id": 1,
                "email": "free_succ@a.example",
                "archived": False,
                "access_token": "at-1",
                "current_plan_type": "free",
                "plan_type": "free",
                "subscription_plan": "chatgptfreeplan",
                "has_active_subscription": False,
                "extract_link_status": "success",
                "extract_link_ok": True,
                "created_at": "2026-12-10T09:00:00",
            },
            # 2: 未查套餐（空 plan_type）+ 未提链 -> 属于未开通套餐，不属于提链成功
            {
                "id": 2,
                "email": "unchecked_none@a.example",
                "archived": False,
                "access_token": "at-2",
                "created_at": "2026-12-11T09:00:00",
            },
            # 3: free(可Plus试用) + 提链失败 -> 属于未开通套餐，不属于提链成功
            {
                "id": 3,
                "email": "free_trial_fail@b.example",
                "archived": False,
                "access_token": "at-3",
                "current_plan_type": "free(可Plus试用)",
                "plan_type": "free(可Plus试用)",
                "plus_trial_eligible": True,
                "extract_link_status": "failed",
                "extract_link_ok": False,
                "created_at": "2026-12-12T09:00:00",
            },
            # 4: 已开通 Plus + 提链成功 -> 不属于未开通套餐，属于提链成功
            {
                "id": 4,
                "email": "plus_succ@a.example",
                "archived": False,
                "access_token": "at-4",
                "current_plan_type": "plus",
                "plan_type": "plus",
                "subscription_plan": "chatgptplusplan",
                "has_active_subscription": True,
                "billing_period": "monthly",
                "plan_renews_at": "2027-01-12T10:00:00+08:00",
                "extract_link_status": "success",
                "extract_link_ok": True,
                "created_at": "2026-12-12T10:00:00",
            },
            # 5: 已开通 Pro + 提链成功（大小写混合带空格） -> 不属于未开通套餐，属于提链成功
            {
                "id": 5,
                "email": "pro_succ@b.example",
                "archived": False,
                "access_token": "at-5",
                "current_plan_type": "pro",
                "plan_type": "pro",
                "extract_link_status": " SUCCESS ",
                "extract_link_ok": True,
                "created_at": "2026-12-13T10:00:00",
            },
            # 6: 仅 has_active_subscription=True -> 不属于未开通套餐
            {
                "id": 6,
                "email": "flag_sub@b.example",
                "archived": False,
                "access_token": "at-6",
                "current_plan_type": "free",
                "plan_type": "free",
                "has_active_subscription": True,
                "extract_link_status": "running",
                "created_at": "2026-12-13T11:00:00",
            },
            # 7: 限额查出最新 plus（quota_checked_at > plan_checked_at） -> 不属于未开通套餐
            {
                "id": 7,
                "email": "quota_paid@b.example",
                "archived": False,
                "access_token": "at-7",
                "current_plan_type": "free",
                "plan_type": "free",
                "plan_check_status": "success",
                "plan_checked_at": "2026-12-10T10:00:00",
                "quota_plan_type": "plus",
                "quota_check_status": "success",
                "quota_checked_at": "2026-12-14T10:00:00",
                "extract_link_status": "success",
                "extract_link_ok": True,
                "created_at": "2026-12-14T10:00:00",
            },
            # 8: 旧限额为 plus，但较新的套餐查询确认已退回 free -> 属于未开通套餐 + 提链成功
            {
                "id": 8,
                "email": "reverted_free_succ@b.example",
                "archived": False,
                "access_token": "at-8",
                "current_plan_type": "free",
                "plan_type": "free",
                "plan_check_status": "success",
                "plan_checked_at": "2026-12-15T10:00:00",
                "quota_plan_type": "plus",
                "quota_check_status": "success",
                "quota_checked_at": "2026-12-11T10:00:00",
                "extract_link_status": "success",
                "extract_link_ok": True,
                "created_at": "2026-12-15T10:00:00",
            },
            # 9: 已归档 + free + 提链成功
            {
                "id": 9,
                "email": "arch_free_succ@a.example",
                "archived": True,
                "access_token": "at-9",
                "current_plan_type": "free",
                "plan_type": "free",
                "extract_link_status": "success",
                "extract_link_ok": True,
                "created_at": "2026-12-15T11:00:00",
            },
            # 10: 已归档 + team + 提链成功
            {
                "id": 10,
                "email": "arch_team_succ@a.example",
                "archived": True,
                "access_token": "at-10",
                "current_plan_type": "team",
                "plan_type": "team",
                "extract_link_status": "success",
                "extract_link_ok": True,
                "created_at": "2026-12-15T12:00:00",
            },
        ]

    def test_python_helpers_and_parity_with_batch_extract_service(self):
        rows = self._fixture_rows()
        for row in rows:
            with self.subTest(id=row["id"], email=row["email"]):
                ext_sub = ext.is_account_subscribed(row)
                svc_sub = batch_extract_link_service._subscribed_plan_label(row) is not None
                self.assertEqual(ext_sub, svc_sub)
                self.assertEqual(ext.account_matches_unsubscribed_filter(row), not ext_sub)
                self.assertEqual(db._account_matches_plan_filter(row, "unsubscribed"), not ext_sub)

        self.assertEqual(ext.normalize_extract_link_filter(None), None)
        self.assertEqual(ext.normalize_extract_link_filter(""), None)
        self.assertEqual(ext.normalize_extract_link_filter("all"), None)
        self.assertEqual(ext.normalize_extract_link_filter("*"), None)
        self.assertEqual(ext.normalize_extract_link_filter("SUCCESS"), "success")
        self.assertEqual(ext.normalize_extract_link_filter(" succeeded "), "success")
        self.assertEqual(ext.normalize_extract_link_filter("ok"), "success")
        self.assertEqual(ext.normalize_extract_link_filter("none"), "none")
        self.assertEqual(ext.normalize_extract_link_filter("pending"), "pending")
        self.assertEqual(ext.normalize_extract_link_filter("Failed"), "failed")

    def test_db_filtering_sql_python_parity_and_indexes(self):
        rows = self._fixture_rows()
        td, p1, p2, p3, p4, p5 = self._isolated_db(rows)
        try:
            unarchived = [r for r in rows if not r["archived"]]

            # 1) 未开通套餐（含别名）
            for alias in ("unsubscribed", "not_subscribed", "not_paid", "unpaid", "no_plan"):
                expected = sorted([r["id"] for r in unarchived if ext.account_matches_unsubscribed_filter(r)], reverse=True)
                self.assertEqual(expected, [8, 3, 2, 1])
                page = db.list_accounts_page(limit=50, archived="0", plan_filter=alias)
                self.assertEqual([int(x["id"]) for x in page["items"]], expected)
                self.assertEqual(page["total"], len(expected))
                flat = db.list_accounts(limit=50, archived="0", plan_filter=alias)
                self.assertEqual([int(x["id"]) for x in flat], expected)
                snap = db.list_account_plan_check_statuses(limit=50, archived="0", plan_filter=alias)
                self.assertEqual([int(x["id"]) for x in snap["items"]], expected)

            # 2) 提链成功（及常规提链状态）
            for ext_val, expected in (
                ("success", [8, 7, 5, 4, 1]),
                ("succeeded", [8, 7, 5, 4, 1]),
                ("failed", [3]),
                ("pending", [6]),
                ("none", [2]),
            ):
                py_expected = sorted(
                    [r["id"] for r in unarchived if ext.account_matches_extract_link_filter(r, ext_val)],
                    reverse=True,
                )
                self.assertEqual(py_expected, expected)
                page = db.list_accounts_page(limit=50, archived="0", extract_link_status=ext_val)
                self.assertEqual([int(x["id"]) for x in page["items"]], expected)
                self.assertEqual(page["total"], len(expected))
                snap = db.list_account_plan_check_statuses(limit=50, archived="0", extract_link_status=ext_val)
                self.assertEqual([int(x["id"]) for x in snap["items"]], expected)

            # 3) 核心组合：未开通套餐 + 提链成功
            combo = db.list_accounts_page(limit=50, archived="0", plan_filter="unsubscribed", extract_link_status="success")
            self.assertEqual([int(x["id"]) for x in combo["items"]], [8, 1])
            self.assertEqual(combo["total"], 2)

            # 4) 组合：已开通套餐 + 提链成功
            paid_succ = db.list_accounts_page(limit=50, archived="0", plan_filter="plus", extract_link_status="success")
            self.assertEqual([int(x["id"]) for x in paid_succ["items"]], [4])

            # 5) 组合：邮箱后缀 + 未开通套餐 + 提链成功
            sfx_combo = db.list_accounts_page(
                limit=50,
                archived="0",
                plan_filter="unsubscribed",
                extract_link_status="success",
                email_suffix="a.example",
            )
            self.assertEqual([int(x["id"]) for x in sfx_combo["items"]], [1])

            # 6) 互斥：未开通套餐 + 支付日期范围 -> 0
            contradiction = db.list_accounts_page(
                limit=50,
                archived="0",
                plan_filter="unsubscribed",
                paid_from="2026-12-01",
            )
            self.assertEqual(contradiction["total"], 0)

            # 7) 归档范围：archived="only" + 未开通套餐 + 提链成功
            arch_combo = db.list_accounts_page(limit=50, archived="only", plan_filter="unsubscribed", extract_link_status="success")
            self.assertEqual([int(x["id"]) for x in arch_combo["items"]], [9])

            # 8) 验证表达式索引已创建并被 SQLite 查询计划命中
            with closing(db._sqlite_conn()) as conn:
                idx_names = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA index_list(accounts)").fetchall()
                }
                self.assertIn("idx_accounts_subscribed_expr", idx_names)
                self.assertIn("idx_accounts_extract_link_expr", idx_names)
                self.assertIn("idx_accounts_extract_link_sub_expr", idx_names)

                plan_unsub = " ".join(
                    str(r["detail"])
                    for r in conn.execute(
                        f"EXPLAIN QUERY PLAN SELECT id FROM accounts WHERE archived=? AND {ext.SUBSCRIBED_FLAG_SQL_EXPR} = ? ORDER BY id DESC LIMIT 20",
                        (0, 0),
                    ).fetchall()
                )
                self.assertIn("idx_accounts_subscribed_expr", plan_unsub)

                plan_ext = " ".join(
                    str(r["detail"])
                    for r in conn.execute(
                        f"EXPLAIN QUERY PLAN SELECT id FROM accounts WHERE archived=? AND {ext.EXTRACT_LINK_STATUS_SQL_EXPR} = ? ORDER BY id DESC LIMIT 20",
                        (0, "success"),
                    ).fetchall()
                )
                self.assertIn("idx_accounts_extract_link_expr", plan_ext)

                plan_both = " ".join(
                    str(r["detail"])
                    for r in conn.execute(
                        f"EXPLAIN QUERY PLAN SELECT id FROM accounts WHERE archived=? AND {ext.SUBSCRIBED_FLAG_SQL_EXPR} = ? AND {ext.EXTRACT_LINK_STATUS_SQL_EXPR} = ? ORDER BY id DESC LIMIT 20",
                        (0, 0, "success"),
                    ).fetchall()
                )
                self.assertIn("idx_accounts_extract_link_sub_expr", plan_both)
        finally:
            p5.stop()
            p4.stop()
            p3.stop()
            p2.stop()
            p1.stop()
            td.cleanup()

    def test_webui_api_inspection_and_batch_extract_integration(self):
        rows = self._fixture_rows()
        td, p1, p2, p3, p4, p5 = self._isolated_db(rows)
        try:
            app = create_app(auth_code="quick-filter-secret")
            client = app.test_client()
            headers = {"X-Auth-Code": "quick-filter-secret", "Accept-Encoding": "identity"}

            # 1) /api/accounts: 未开通套餐
            r1 = client.get("/api/accounts?paged=1&archived=0&plan=unsubscribed", headers=headers)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual([int(x["id"]) for x in r1.get_json()["items"]], [8, 3, 2, 1])

            # 2) /api/accounts: 提链成功
            r2 = client.get("/api/accounts?paged=1&archived=0&extract_link_status=success", headers=headers)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual([int(x["id"]) for x in r2.get_json()["items"]], [8, 7, 5, 4, 1])

            # 3) /api/accounts: 未开通套餐 + 提链成功
            r3 = client.get("/api/accounts?paged=1&archived=0&plan=unsubscribed&extract_link_status=success", headers=headers)
            self.assertEqual(r3.status_code, 200)
            self.assertEqual([int(x["id"]) for x in r3.get_json()["items"]], [8, 1])

            # 4) /api/accounts/plan-check-status: 同步过滤
            r4 = client.get(
                "/api/accounts/plan-check-status?page=1&page_size=20&archived=0&plan=unsubscribed&extract_link_status=success",
                headers=headers,
            )
            self.assertEqual(r4.status_code, 200)
            body4 = r4.get_json()
            self.assertEqual(body4["total"], 2)
            self.assertEqual([int(x["id"]) for x in body4["items"]], [8, 1])

            # 5) 归档区：未开通套餐 + 提链成功
            r5 = client.get("/api/accounts?paged=1&archived=only&plan=unsubscribed&extract_link_status=success", headers=headers)
            self.assertEqual(r5.status_code, 200)
            self.assertEqual([int(x["id"]) for x in r5.get_json()["items"]], [9])

            # 6) 巡检预览（scope=filtered）支持 plan=unsubscribed 与 extract_link_status=success
            insp1 = account_inspection_service.preview_inspection(
                archived="0",
                mode="plan",
                scope="filtered",
                filters={"plan": "unsubscribed"},
            )
            self.assertEqual(insp1["total_count"], 4)

            insp2 = account_inspection_service.preview_inspection(
                archived="0",
                mode="plan",
                scope="filtered",
                filters={"plan": "unsubscribed", "extract_link_status": "success"},
            )
            self.assertEqual(insp2["total_count"], 2)

            # 7) 一键提链预览（scope=filtered）支持 plan=unsubscribed 与 extract_link_status=success
            eb1 = batch_extract_link_service.preview_batch_extract(
                archived="0",
                eligibility="all",
                scope="filtered",
                filters={"plan": "unsubscribed"},
                skip_succeeded=True,
            )
            # 未开通套餐有 4 个（1, 2, 3, 8），其中 1 和 8 已提链成功 -> 执行 2 个，跳过已提链成功 2 个
            self.assertEqual(eb1["total_count"], 2)
            self.assertEqual(eb1["skipped_succeeded_count"], 2)

            eb2 = batch_extract_link_service.preview_batch_extract(
                archived="0",
                eligibility="all",
                scope="filtered",
                filters={"plan": "unsubscribed", "extract_link_status": "success"},
                skip_succeeded=True,
            )
            self.assertEqual(eb2["total_count"], 0)
            self.assertEqual(eb2["skipped_succeeded_count"], 2)

            eb3 = batch_extract_link_service.preview_batch_extract(
                archived="0",
                eligibility="all",
                scope="filtered",
                filters={"plan": "unsubscribed", "extract_link_status": "success"},
                skip_succeeded=False,
            )
            self.assertEqual(eb3["total_count"], 2)
        finally:
            p5.stop()
            p4.stop()
            p3.stop()
            p2.stop()
            p1.stop()
            td.cleanup()


if __name__ == "__main__":
    unittest.main()
