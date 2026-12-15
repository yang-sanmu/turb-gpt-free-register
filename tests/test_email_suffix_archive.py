# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from core import (
    account_inspection_service,
    batch_extract_link_service,
    db,
    email_suffix_archive_ext as ext,
)
from webui.app import create_app


class EmailSuffixArchiveUnitTests(unittest.TestCase):
    def test_extract_and_normalize_suffixes(self):
        self.assertEqual(ext.extract_email_suffix("User+tag@iCloud.COM "), "icloud.com")
        self.assertEqual(ext.extract_email_suffix("no-at-sign"), "")
        self.assertEqual(ext.extract_email_suffix(None), "")

        self.assertEqual(ext.normalize_email_suffixes("@iCloud.com"), ("icloud.com",))
        self.assertEqual(
            ext.normalize_email_suffixes(" @iCloud.com, 522eeff.tech ; icloud.com \n zhiaojiyun.com "),
            ("icloud.com", "522eeff.tech", "zhiaojiyun.com"),
        )
        self.assertEqual(
            ext.normalize_email_suffixes(["@A.COM", "b.com", "all", "*", ""]),
            ("a.com", "b.com"),
        )
        self.assertEqual(ext.normalize_email_suffixes("all"), ())
        self.assertEqual(ext.normalize_email_suffixes(""), ())

    def test_build_one_click_archive_where_validation(self):
        # 邮箱后缀和日期均留空合法（全部为可选项）
        where, params, spec = ext.build_one_click_archive_where(archived=True)
        self.assertEqual(where, ["archived=?"])
        self.assertEqual(params, [0])
        self.assertFalse(spec["has_conditions"])
        self.assertEqual(spec["email_suffixes"], [])

        # 仅截止日期时自动加 created_at != '' 防止空时间戳误命中
        where, params, spec = ext.build_one_click_archive_where(archived=True, date_to="2026-10-15")
        self.assertIn("created_at != ''", where)
        self.assertIn("created_at <= ?", where)
        self.assertIn("2026-10-15T23:59:59.999999", params)
        self.assertTrue(spec["has_conditions"])

        # 非法参数校验
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived="true")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, date_from="2026-02-31")
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, date_to="not-a-date")
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, date_to="20261001")
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, date_from="2026-W40-1")
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, date_from=20261001)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, email_suffix={"a": 1})
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, email_suffix=["a.com", 123])
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, email_suffix="x" * 260 + ".com")
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(
                archived=True,
                email_suffix=[f"d{i}.example" for i in range(201)],
            )
        with self.assertRaises(ValueError):
            ext.build_one_click_archive_where(archived=True, date_from="2026-10-20", date_to="2026-10-10")


class EmailSuffixArchiveDbAndApiTests(unittest.TestCase):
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
        p_ready = patch.object(db, "_SQLITE_READY", False)
        p_path = patch.object(db, "_SQLITE_READY_PATH", None)
        p_idx = patch.object(ext, "_INDEXED_PATH", None)
        return td, patcher, p_ready, p_path, p_idx

    def _fixture_rows(self) -> list[dict]:
        return [
            {
                "id": 1,
                "email": "a1@zhiaojiyun.com",
                "created_at": "2026-10-01T10:00:00",
                "current_plan_type": "free",
                "plus_trial_eligible": True,
                "access_token": "tok-1",
                "note": "中文备注-1",
                "archived": False,
            },
            {
                "id": 2,
                "email": "A2+sub@iCloud.COM",
                "created_at": "2026-10-05T12:30:00",
                "current_plan_type": "free",
                "plus_trial_eligible": True,
                "access_token": "tok-2",
                "note": "中文备注-2",
                "archived": False,
            },
            {
                "id": 3,
                "email": "a3@522eeff.tech",
                "created_at": "2026-10-10T08:00:00",
                "current_plan_type": "plus",
                "access_token": "tok-3",
                "archived": False,
            },
            {
                "id": 4,
                "email": "a4@522eeff.tech",
                "created_at": "2026-10-15T23:59:59",
                "current_plan_type": "free",
                "access_token": "tok-4",
                "archived": False,
            },
            {
                "id": 5,
                "email": "a5@zhiaojiyun.com",
                "created_at": "",
                "current_plan_type": "free",
                "access_token": "tok-5",
                "archived": False,
            },
            {
                "id": 6,
                "email": "malformed-no-at",
                "created_at": "2026-10-10T09:00:00",
                "current_plan_type": "free",
                "access_token": "tok-6",
                "archived": False,
            },
            {
                "id": 7,
                "email": "arch1@zhiaojiyun.com",
                "created_at": "2026-09-20T10:00:00",
                "current_plan_type": "free",
                "access_token": "tok-7",
                "archived": True,
                "archived_at": "2026-09-25T10:00:00",
            },
            {
                "id": 8,
                "email": "arch2@icloud.com",
                "created_at": "2026-10-05T14:00:00",
                "current_plan_type": "free",
                "access_token": "tok-8",
                "archived": True,
                "archived_at": "2026-10-06T10:00:00",
            },
        ]

    def test_suffix_filter_db_parity_and_index_plan(self):
        rows = self._fixture_rows()
        td, patcher, p_ready, p_path, p_idx = self._isolated_db(rows)
        with td, patcher, p_ready, p_path, p_idx:
            # 1) 单后缀、前导 @、大小写与多后缀过滤
            unarchived_rows = [r for r in rows if not r.get("archived")]
            for arg in ("icloud.com", "@ICLOUD.COM", "522eeff.tech", "icloud.com,522eeff.tech", "malformed-no-at"):
                page = db.list_accounts_page(limit=50, archived="0", email_suffix=arg)
                got_ids = sorted(int(r["id"]) for r in page["items"])
                exp_ids = sorted(
                    int(r["id"])
                    for r in unarchived_rows
                    if ext.account_matches_email_suffix(r, arg)
                )
                self.assertEqual(got_ids, exp_ids, f"mismatch for email_suffix={arg!r}")
                self.assertEqual(page["total"], len(exp_ids))

                list_ids = sorted(int(r["id"]) for r in db.list_accounts(limit=50, archived="0", email_suffix=arg))
                self.assertEqual(list_ids, exp_ids)

                snap = db.list_account_plan_check_statuses(limit=50, archived="0", email_suffix=arg)
                self.assertEqual(sorted(int(r["id"]) for r in snap["items"]), exp_ids)
                self.assertEqual(snap["total"], len(exp_ids))

            # 2) 验证与 plan/date 筛选叠加
            combo = db.list_accounts_page(
                limit=50,
                archived="0",
                plan_filter="plus",
                email_suffix="522eeff.tech",
            )
            self.assertEqual([int(r["id"]) for r in combo["items"]], [3])

            # 3) 验证表达式索引已创建并被 SQLite 命中
            with closing(db._sqlite_conn()) as conn:
                plan_rows = conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT id FROM accounts WHERE archived=0 AND {ext.EMAIL_SUFFIX_SQL_EXPR} = ? ORDER BY id DESC",
                    ("icloud.com",),
                ).fetchall()
            plan_text = " ".join(str(r["detail"]) for r in plan_rows)
            self.assertIn("idx_accounts_archived_email_suffix", plan_text)

            # 4) 后缀统计（按归档范围区分，自动排除无 @ 的异常行）
            unarchived_stats = ext.list_account_email_suffixes(db, archived="0")
            self.assertEqual(unarchived_stats["total_accounts"], 6)
            self.assertEqual(
                unarchived_stats["items"],
                [
                    {"suffix": "522eeff.tech", "count": 2},
                    {"suffix": "zhiaojiyun.com", "count": 2},
                    {"suffix": "icloud.com", "count": 1},
                ],
            )
            archived_stats = ext.list_account_email_suffixes(db, archived="only")
            self.assertEqual(archived_stats["total_accounts"], 2)
            self.assertEqual(
                archived_stats["items"],
                [
                    {"suffix": "icloud.com", "count": 1},
                    {"suffix": "zhiaojiyun.com", "count": 1},
                ],
            )

    def test_one_click_archive_and_restore_combinations(self):
        # 组合 1：仅按邮箱后缀归档（不传日期）
        rows = self._fixture_rows()
        td, patcher, p_ready, p_path, p_idx = self._isolated_db(rows)
        with td, patcher, p_ready, p_path, p_idx:
            preview = ext.preview_one_click_archive(db, archived=True, email_suffix=["@522eeff.tech", "icloud.com"])
            self.assertEqual(preview["total_count"], 3)
            self.assertTrue(preview["has_conditions"])
            self.assertEqual(
                preview["suffix_breakdown"],
                [{"suffix": "522eeff.tech", "count": 2}, {"suffix": "icloud.com", "count": 1}],
            )

            res = ext.archive_accounts_one_click(db, archived=True, email_suffix=["@522eeff.tech", "icloud.com"])
            self.assertEqual(res["updated_count"], 3)
            self.assertTrue(res["archived_at"])

            # 校验目标行 payload 字段类型与中文备注无损，未命中行和原已归档行保持原样
            acc2 = db.get_account(2)
            self.assertIs(acc2["archived"], True)
            self.assertEqual(acc2["archived_at"], res["archived_at"])
            self.assertEqual(acc2["note"], "中文备注-2")

            acc1 = db.get_account(1)
            self.assertIs(acc1["archived"], False)

            acc7 = db.get_account(7)
            self.assertEqual(acc7["archived_at"], "2026-09-25T10:00:00")

        # 组合 2：仅按截止日期归档（不传邮箱后缀），验证空 created_at 不被误归档
        td, patcher, p_ready, p_path, p_idx = self._isolated_db(self._fixture_rows())
        with td, patcher, p_ready, p_path, p_idx:
            preview = ext.preview_one_click_archive(db, archived=True, date_to="2026-10-05")
            # 命中 id=1 (10-01), id=2 (10-05)；跳过 id=5 (created_at='') 及 10-10/10-15
            self.assertEqual(preview["total_count"], 2)
            res = ext.archive_accounts_one_click(db, archived=True, date_to="2026-10-05")
            self.assertEqual(res["updated_count"], 2)
            self.assertIs(db.get_account(1)["archived"], True)
            self.assertIs(db.get_account(2)["archived"], True)
            self.assertIs(db.get_account(5)["archived"], False)
            self.assertIs(db.get_account(3)["archived"], False)

        # 组合 3：同时按邮箱后缀 + 日期范围归档
        td, patcher, p_ready, p_path, p_idx = self._isolated_db(self._fixture_rows())
        with td, patcher, p_ready, p_path, p_idx:
            res = ext.archive_accounts_one_click(
                db,
                archived=True,
                email_suffix="522eeff.tech",
                date_from="2026-10-11",
                date_to="2026-10-20",
            )
            self.assertEqual(res["updated_count"], 1)
            self.assertIs(db.get_account(4)["archived"], True)
            self.assertIs(db.get_account(3)["archived"], False)

        # 组合 4：邮箱后缀与日期全部留空（一键归档全部未归档）+ 一键恢复按后缀恢复
        td, patcher, p_ready, p_path, p_idx = self._isolated_db(self._fixture_rows())
        with td, patcher, p_ready, p_path, p_idx:
            preview_all = ext.preview_one_click_archive(db, archived=True)
            self.assertEqual(preview_all["total_count"], 6)
            self.assertFalse(preview_all["has_conditions"])
            res_all = ext.archive_accounts_one_click(db, archived=True)
            self.assertEqual(res_all["updated_count"], 6)
            self.assertEqual(db.list_accounts_page(limit=50, archived="0")["total"], 0)

            # 一键恢复 icloud.com 且日期 >= 2026-10-01（命中 id=2 和 id=8）
            restore_preview = ext.preview_one_click_archive(
                db,
                archived=False,
                email_suffix="icloud.com",
                date_from="2026-10-01",
            )
            self.assertEqual(restore_preview["total_count"], 2)
            restore_res = ext.archive_accounts_one_click(
                db,
                archived=False,
                email_suffix="icloud.com",
                date_from="2026-10-01",
            )
            self.assertEqual(restore_res["updated_count"], 2)
            self.assertIsNone(restore_res["archived_at"])
            self.assertIs(db.get_account(2)["archived"], False)
            self.assertIsNone(db.get_account(2)["archived_at"])
            self.assertIs(db.get_account(8)["archived"], False)
            self.assertIsNone(db.get_account(8)["archived_at"])
            self.assertIs(db.get_account(7)["archived"], True)

    def test_webui_api_auth_inspection_and_batch_extract_integration(self):
        rows = self._fixture_rows()
        td, patcher, p_ready, p_path, p_idx = self._isolated_db(rows)
        with td, patcher, p_ready, p_path, p_idx:
            app = create_app(auth_code="test-secret-code")
            client = app.test_client()
            headers = {"X-Auth-Code": "test-secret-code"}

            # 1) 未授权访问新接口必须返回 401
            self.assertEqual(client.get("/api/accounts/email-suffixes").status_code, 401)
            self.assertEqual(client.post("/api/accounts/archive-one-click/preview", json={}).status_code, 401)
            self.assertEqual(client.post("/api/accounts/archive-one-click", json={}).status_code, 401)

            # 2) 内容过滤接口：/api/accounts 与 /api/accounts/plan-check-status
            r_list = client.get("/api/accounts?paged=1&archived=0&email_suffix=522eeff.tech", headers=headers)
            self.assertEqual(r_list.status_code, 200)
            body_list = r_list.get_json()
            self.assertEqual(body_list["total"], 2)
            self.assertEqual(sorted(int(x["id"]) for x in body_list["items"]), [3, 4])

            r_stat = client.get("/api/accounts/plan-check-status?page=1&page_size=20&archived=0&email_suffix=@ICLOUD.COM", headers=headers)
            self.assertEqual(r_stat.status_code, 200)
            body_stat = r_stat.get_json()
            self.assertEqual(body_stat["total"], 1)
            self.assertEqual([int(x["id"]) for x in body_stat["items"]], [2])

            # 3) 后缀统计接口
            r_sfx = client.get("/api/accounts/email-suffixes?archived=0", headers=headers)
            self.assertEqual(r_sfx.status_code, 200)
            body_sfx = r_sfx.get_json()
            self.assertTrue(body_sfx["ok"])
            self.assertEqual(body_sfx["items"][0], {"suffix": "522eeff.tech", "count": 2})

            # 4) 巡检预览（scope=filtered）支持 email_suffix
            insp_preview = account_inspection_service.preview_inspection(
                archived="0",
                mode="plan",
                scope="filtered",
                filters={"email_suffix": "522eeff.tech"},
            )
            self.assertEqual(insp_preview["total_count"], 2)

            # 5) 一键提链预览（scope=filtered）支持 email_suffix（自动排除已开通 plus 的 id=3，仅命中 free 的 id=4）
            eb_preview = batch_extract_link_service.preview_batch_extract(
                archived="0",
                eligibility="all",
                scope="filtered",
                filters={"email_suffix": "522eeff.tech"},
            )
            self.assertEqual(eb_preview["total_count"], 1)

            # 6) 一键归档接口参数校验与实际执行
            for bad_payload in (
                {"archived": True, "date_from": "2026-10-20", "date_to": "2026-10-01"},
                {"archived": True, "date_to": "20261001"},
                {"archived": True, "date_from": 20261001},
                {"archived": True, "email_suffixes": [123]},
                {"archived": True, "email_suffix": {"domain": "a.com"}},
            ):
                r_bad = client.post(
                    "/api/accounts/archive-one-click/preview",
                    json=bad_payload,
                    headers=headers,
                )
                self.assertEqual(r_bad.status_code, 400, f"expected 400 for {bad_payload!r}")
                self.assertFalse(r_bad.get_json()["ok"])

            # 6b) 与 paid_from/paid_to 组合筛选互不干扰
            r_combo = client.get(
                "/api/accounts?paged=1&archived=0&email_suffix=522eeff.tech&paid_from=2026-10-01",
                headers=headers,
            )
            self.assertEqual(r_combo.status_code, 200)
            self.assertEqual(r_combo.get_json()["total"], 0)

            r_prev = client.post(
                "/api/accounts/archive-one-click/preview",
                json={"archived": True, "email_suffixes": ["522eeff.tech"], "date_from": "2026-10-01", "date_to": "2026-10-12"},
                headers=headers,
            )
            self.assertEqual(r_prev.status_code, 200)
            self.assertEqual(r_prev.get_json()["total_count"], 1)

            r_exec = client.post(
                "/api/accounts/archive-one-click",
                json={"archived": True, "email_suffixes": ["522eeff.tech"], "date_from": "2026-10-01", "date_to": "2026-10-12"},
                headers=headers,
            )
            self.assertEqual(r_exec.status_code, 200)
            self.assertEqual(r_exec.get_json()["updated_count"], 1)
            self.assertIs(db.get_account(3)["archived"], True)
            self.assertIs(db.get_account(4)["archived"], False)


if __name__ == "__main__":
    unittest.main()
