# -*- coding: utf-8 -*-
"""账号售出/上架状态扩展模块与 WebUI API 测试。"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import (
    account_inspection_service,
    account_sale_status_ext as ext,
    batch_extract_link_service,
    db,
    otp_gateway_ext,
)
from webui.app import create_app


class AccountSaleStatusParserTest(unittest.TestCase):
    def test_extract_email_formats(self):
        cases = [
            ("user@example.com", "user@example.com"),
            ("  UPPER.User+tag@Sub.Example.COM  ", "upper.user+tag@sub.example.com"),
            ("\ufeffzero\u200b@example.com", "zero@example.com"),
            ("a@example.com---MyPass123---JBSWY3DPEHPK3PXP", "a@example.com"),
            (
                "b@example.com---p@ss---word---JBSWY3DPEHPK3PXP---https://otp.example.com/view?email=other@x.com&sig=SECRET",
                "b@example.com",
            ),
            (
                "c@example.com----https://otp.example.com/code?email=c%40example.com&sig=SECRET",
                "c@example.com",
            ),
            (
                "d@example.com---https://otp.example.com/view?e=d---pw---https://2fa.run/----2FA:ABCDEF",
                "d@example.com",
            ),
            ("e@example.com---pw", "e@example.com"),
            ("1. f@example.com---pw---2fa", "f@example.com"),
            ("邮箱：g@example.com---pw---2fa", "g@example.com"),
            ("h@example.com:pw:extra", "h@example.com"),
            ("i@example.com\tpw\t2fa", "i@example.com"),
            ("j@example.com|pw", "j@example.com"),
            ("<k@example.com>", "k@example.com"),
            ("1.user@example.com", "1.user@example.com"),
            ("1、m@example.com---pw---2fa", "m@example.com"),
            ("n@example.com（备注）", "n@example.com"),
            ("o@example.com，pw，2fa", "o@example.com"),
            ("p@example.com；pw", "p@example.com"),
            ("q@example.com——pw——2fa", "q@example.com"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(ext.extract_email_from_line(raw), expected)

    def test_extract_email_rejects_invalid_and_never_grabs_url_query(self):
        invalid_cases = [
            "",
            "   \t  ",
            "---password---2fa---https://otp.example.com/view?email=victim@example.com&sig=SECRET",
            "https://otp.example.com/view?email=victim@example.com&sig=SECRET",
            "邮箱---密码---2FA---取码链接",
            "not-an-email---pw---2fa",
            "foo.com/bar@baz.com",
            "bad@localhost",
            "a@-b.com",
            "a@b-.com",
            "a@b.c",
        ]
        for raw in invalid_cases:
            with self.subTest(raw=raw):
                self.assertIsNone(ext.extract_email_from_line(raw))

    def test_parse_account_lines_dedup_and_secret_redaction(self):
        text = "\n".join([
            "",
            "a@example.com---TOP_SECRET_PW_1---TOTP_SECRET_1",
            "A@EXAMPLE.COM---TOP_SECRET_PW_2---TOTP_SECRET_2---https://otp.test/view?sig=SIG_SECRET",
            "baduser---LEAK_PW_3---LEAK_2FA_3",
            "baduser2:LEAK_COLON_PW",
            "baduser3,LEAK_COMMA_PW",
            "baduser4 LEAK_SPACE_PW",
            "baduser5——LEAK_DASH_PW",
            ":LEAK_LEADING_COLON",
            "https://otp.test/view?email=x@y.com&sig=LEAK_URL_SIG",
            "b@example.com",
        ])
        parsed = ext.parse_account_lines(text)
        self.assertEqual(parsed["total_lines"], 11)
        self.assertEqual(parsed["blank_count"], 1)
        self.assertEqual(parsed["non_empty_lines"], 10)
        self.assertEqual(parsed["emails"], ["a@example.com", "b@example.com"])
        self.assertEqual(parsed["unique_email_count"], 2)
        self.assertEqual(parsed["duplicate_count"], 1)
        self.assertEqual(parsed["invalid_count"], 7)
        dumped = json.dumps(parsed["invalid_lines"], ensure_ascii=False)
        for secret in (
            "TOP_SECRET", "TOTP_SECRET", "SIG_SECRET", "LEAK_PW_3", "LEAK_2FA_3",
            "LEAK_COLON_PW", "LEAK_COMMA_PW", "LEAK_SPACE_PW", "LEAK_DASH_PW",
            "LEAK_LEADING_COLON", "LEAK_URL_SIG",
        ):
            self.assertNotIn(secret, dumped)
        self.assertIn("仅包含链接", dumped)
        self.assertIn("格式无法识别", dumped)

    def test_parse_account_lines_limits(self):
        with self.assertRaises(ValueError):
            ext.parse_account_lines("a@b.com\n" * 6, max_lines=5)
        with self.assertRaises(ValueError):
            ext.parse_account_lines("\n" * 60000)
        with self.assertRaises(ValueError):
            ext.parse_account_lines(12345)


class AccountSaleStatusDbAndWebuiTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        accounts_path = root / "accounts.json"
        accounts_path.write_text(json.dumps(self._fixture_rows(), ensure_ascii=False), encoding="utf-8")
        missing = root / "missing.json"
        self._patches = [
            patch.multiple(
                db,
                _ACCOUNTS_JSON=accounts_path,
                _LEGACY_ACCOUNTS_JSON=missing,
                _OUTLOOK_JSON=missing,
                _GENERIC_API_EMAIL_JSON=missing,
                _JOBS_JSON=missing,
                _DOMAIN_EMAIL_JSON=missing,
            ),
            patch.object(db, "_SQLITE_READY", False),
            patch.object(db, "_SQLITE_READY_PATH", None),
            patch.object(ext, "_INDEXED_PATH", None),
            patch.object(otp_gateway_ext, "_INDEXED_PATH", None),
        ]
        for p in self._patches:
            p.start()
        ext.install_db(db)
        db._ensure_sqlite()
        batch_extract_link_service._reset_schema_cache()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()

    def _fixture_rows(self) -> list[dict]:
        return [
            {"id": 1, "email": "fresh@example.com", "access_token": "tok1", "archived": False, "created_at": "2026-12-01T10:00:00"},
            {"id": 2, "email": "listed@example.com", "access_token": "tok2", "archived": False, "listed": True, "listed_at": "2026-12-02T10:00:00", "created_at": "2026-12-02T10:00:00"},
            {"id": 3, "email": "sold@example.com", "access_token": "tok3", "archived": False, "sold": True, "sold_at": "2026-12-03T10:00:00", "created_at": "2026-12-03T10:00:00"},
            {"id": 4, "email": "both@example.com", "access_token": "tok4", "archived": False, "sold": True, "sold_at": "2026-12-04T09:00:00", "listed": True, "listed_at": "2026-12-04T08:00:00", "created_at": "2026-12-04T10:00:00"},
            {"id": 5, "email": "arch@example.com", "access_token": "tok5", "archived": True, "created_at": "2026-12-05T10:00:00"},
            {"id": 6, "email": "explicit_false@example.com", "access_token": "tok6", "archived": False, "sold": False, "listed": False, "created_at": "2026-12-06T10:00:00"},
        ]

    def _client(self):
        app = create_app(auth_code="test-secret-code")
        return app.test_client()

    def test_indexes_created_and_query_plan(self):
        with closing(db._sqlite_conn()) as conn:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            plan_rows = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT id FROM accounts WHERE archived=0 "
                f"AND {ext.SALE_STATUS_SQL_EXPR}=? ORDER BY id DESC LIMIT 50",
                ("unlisted",),
            ).fetchall()
        self.assertIn("idx_accounts_unified_sale_status_expr", names)
        self.assertIn("idx_accounts_sale_status_expr", names)
        self.assertIn("idx_accounts_sold_status_expr", names)
        self.assertIn("idx_accounts_listed_status_expr", names)
        plan_text = " ".join(str(r["detail"]) for r in plan_rows)
        self.assertIn("idx_accounts_unified_sale_status_expr", plan_text)

    def test_filter_combinations_and_sql_python_parity(self):
        all_rows = db.list_accounts(archived="0")
        self.assertEqual([r["id"] for r in all_rows], [6, 4, 3, 2, 1])

        # Legacy row #4 (sold=True, listed=True) normalizes to unified 'sold' (mutually exclusive!)
        for uv in [None, "", "all", "unlisted", "listed", "unsold", "sold", "bogus"]:
            sql_ids = [r["id"] for r in db.list_accounts(archived="0", sale_status=uv)]
            py_ids = [r["id"] for r in all_rows if ext.account_matches_sale_status_filter(r, uv)]
            self.assertEqual(sql_ids, py_ids, f"mismatch for sale_status={uv!r}")
        self.assertEqual([r["id"] for r in db.list_accounts(archived="0", sale_status="unlisted")], [6, 1])
        self.assertEqual([r["id"] for r in db.list_accounts(archived="0", sale_status="listed")], [2])
        self.assertEqual([r["id"] for r in db.list_accounts(archived="0", sale_status="unsold")], [6, 2, 1])
        self.assertEqual([r["id"] for r in db.list_accounts(archived="0", sale_status="sold")], [4, 3])
        self.assertEqual(db.list_accounts(archived="0", sale_status="unknown"), [])

        sold_vals = [None, "", "all", "unsold", "sold", "0", "1", "true", "false", "bogus"]
        listed_vals = [None, "", "all", "unlisted", "listed", "0", "1", "bogus"]
        for sv in sold_vals:
            for lv in listed_vals:
                sql_ids = [r["id"] for r in db.list_accounts(archived="0", sold_status=sv, listed_status=lv)]
                py_ids = [
                    r["id"]
                    for r in all_rows
                    if ext.account_matches_sold_filter(r, sv) and ext.account_matches_listed_filter(r, lv)
                ]
                self.assertEqual(sql_ids, py_ids, f"mismatch for sold={sv!r}, listed={lv!r}")

        # Default UI filter pair: unsold + unlisted == unlisted
        default_ids = [r["id"] for r in db.list_accounts(archived="0", sold_status="unsold", listed_status="unlisted")]
        self.assertEqual(default_ids, [6, 1])

        # Unknown filter fails closed
        self.assertEqual(db.list_accounts(archived="0", sold_status="unknown"), [])
        self.assertEqual(db.list_accounts(archived="0", listed_status="unknown"), [])

    def test_bulk_update_mutually_exclusive_and_timestamp_preservation(self):
        res = ext.update_accounts_sale_status_by_ids(
            db,
            status="sold",
            account_ids=[1, 2, 3, 999, 1],
            sale_cost=2.5,
        )
        self.assertEqual(res["requested_count"], 4)
        # #3 also updates because sale_cost changed from None -> 2.5
        self.assertEqual(res["updated_count"], 3)
        self.assertEqual(res["updated_ids"], [1, 2, 3])
        self.assertEqual(res["not_found_count"], 1)
        self.assertEqual(res["not_found_ids"], [999])

        # Existing sold_at on #3 is preserved
        acc3 = db.get_account(3)
        self.assertEqual(acc3["sold_at"], "2026-12-03T10:00:00")
        self.assertEqual(acc3["sale_cost"], 2.5)
        # Transitioning #2 from listed -> sold clears listed flag (mutually exclusive!) while preserving listed_at history
        acc2 = db.get_account(2)
        self.assertEqual(acc2["sale_status"], "sold")
        self.assertTrue(acc2["sold"])
        self.assertFalse(acc2["listed"])
        self.assertEqual(acc2["listed_at"], "2026-12-02T10:00:00")
        # #1 is now sold with listed=False
        acc1 = db.get_account(1)
        self.assertEqual(acc1["sale_status"], "sold")
        self.assertTrue(acc1["sold"])
        self.assertFalse(ext.is_truthy_flag(acc1.get("listed")))

        # Revert #1 back to unlisted clears sold_at & listed_at
        rev = ext.update_accounts_sale_status_by_ids(db, status="unlisted", account_ids=[1])
        self.assertEqual(rev["updated_count"], 1)
        acc1_after = db.get_account(1)
        self.assertEqual(acc1_after["sale_status"], "unlisted")
        self.assertFalse(acc1_after["sold"])
        self.assertIsNone(acc1_after["sold_at"])

        # Independent cost update preserves status
        cost_res = ext.update_accounts_sale_cost_by_ids(db, account_ids=[1], sale_cost=1.8)
        self.assertEqual(cost_res["updated_count"], 1)
        self.assertEqual(db.get_account(1)["sale_cost"], 1.8)
        self.assertEqual(db.get_account(1)["sale_status"], "unlisted")

        # Concurrent email-change & archive guards
        guarded = ext.update_accounts_sale_status_by_ids(
            db,
            field="sold",
            value=True,
            account_ids=[1, 5, 6],
            expected_emails={"1": "old-name@example.com", "6": "explicit_false@example.com"},
            exclude_archived=True,
        )
        self.assertEqual(guarded["email_changed_ids"], [1])
        self.assertEqual(guarded["archived_skipped_ids"], [5])
        self.assertEqual(guarded["updated_ids"], [6])
        self.assertFalse(ext.is_truthy_flag(db.get_account(1).get("sold")))
        self.assertFalse(ext.is_truthy_flag(db.get_account(5).get("sold")))
        self.assertTrue(db.get_account(6)["sold"])

    def test_preview_and_apply_by_text_with_archived_toggle(self):
        text = "\n".join([
            "FRESH@example.com---pw1---2fa1",
            "sold@example.com---pw3---2fa3---https://otp.test/view?email=sold&sig=S",
            "arch@example.com",
            "missing@example.com---pw---2fa",
            "badline---pw_secret",
            "fresh@example.com",
        ])

        p_inc = ext.preview_accounts_sale_status_by_text(db, field="sold", value=True, text=text, include_archived=True)
        self.assertEqual(p_inc["will_update_ids"], [1, 5])
        self.assertEqual(p_inc["will_update_count"], 2)
        self.assertEqual(p_inc["already_target_count"], 1)
        self.assertEqual(p_inc["archived_matched_count"], 1)
        self.assertEqual(p_inc["archived_excluded_count"], 0)
        self.assertEqual(p_inc["not_found"], ["missing@example.com"])
        self.assertEqual(p_inc["invalid_count"], 1)
        self.assertEqual(p_inc["duplicate_count"], 1)

        p_exc = ext.preview_accounts_sale_status_by_text(db, field="sold", value=True, text=text, include_archived=False)
        self.assertEqual(p_exc["will_update_ids"], [1])
        self.assertEqual(p_exc["archived_excluded"], ["arch@example.com"])
        self.assertEqual(p_exc["archived_excluded_count"], 1)
        self.assertEqual(p_exc["not_found"], ["missing@example.com"])

        # Preview must not mutate DB
        self.assertFalse(ext.is_truthy_flag(db.get_account(1).get("sold")))

        applied = ext.apply_accounts_sale_status_by_text(db, field="sold", value=True, text=text, include_archived=False)
        self.assertEqual(applied["updated_count"], 1)
        self.assertEqual(applied["updated_ids"], [1])
        self.assertTrue(db.get_account(1)["sold"])
        self.assertFalse(ext.is_truthy_flag(db.get_account(5).get("sold")))

    def test_inspection_batch_extract_and_otp_gateway_filters(self):
        # Inspection _validate_selection + _inspection_selection_ids
        _, archived, mode, sel = account_inspection_service._validate_selection(
            scope="filtered",
            archived="0",
            mode="plan",
            filters={"sold_status": "unsold", "listed_status": "listed"},
        )
        with closing(db._sqlite_conn()) as conn:
            ids = db._inspection_selection_ids(conn, archived=archived, mode=mode, selection=sel)
        self.assertEqual(ids, [2])

        # Batch extract link: under unified status, sold (#3 and legacy #4) both match sold_status='sold'
        req = batch_extract_link_service._validate_request(
            scope="filtered",
            archived="0",
            filters={"sold_status": "sold", "listed_status": "unlisted"},
        )
        with closing(db._sqlite_conn()) as conn:
            w, p = batch_extract_link_service._selection_where(
                conn,
                archived=req["archived"],
                scope=req["scope"],
                account_ids=req["account_ids"],
                filters=req["filters"],
                source_run_id=req["source_run_id"],
                eligibility=req["eligibility"],
                include_succeeded=True,
            )
            e_ids = [r[0] for r in conn.execute(f"SELECT id FROM accounts WHERE {' AND '.join(w)} ORDER BY id", p).fetchall()]
        self.assertEqual(e_ids, [3, 4])

        # OTP gateway
        gw_rows = otp_gateway_ext.resolve_scope_accounts(
            scope="filtered",
            archived="0",
            filters={"sold_status": "unsold", "listed_status": "unlisted"},
        )
        self.assertEqual([r["id"] for r in gw_rows], [6, 1])

    def test_webui_endpoints_auth_filters_polling_and_validation(self):
        client = self._client()
        headers = {"X-Auth-Code": "test-secret-code", "Accept-Encoding": "identity"}

        # Auth guard
        unauth = client.post("/api/accounts/sale-status/bulk", json={"field": "sold", "value": True, "account_ids": [1]})
        self.assertEqual(unauth.status_code, 401)
        unauth_p = client.post("/api/accounts/sale-status/preview-by-text", json={"field": "sold", "value": True, "text": "a@b.com"})
        self.assertEqual(unauth_p.status_code, 401)
        unauth_a = client.post("/api/accounts/sale-status/apply-by-text", json={"field": "sold", "value": True, "text": "a@b.com"})
        self.assertEqual(unauth_a.status_code, 401)

        # GET / renders Jinja2 index.html + unified saleStatusFilterV2 + dialogs cleanly
        page = client.get("/", headers=headers)
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('id="saleStatusFilterV2"', html)
        self.assertIn('id="pasteMarkSoldDialog"', html)
        self.assertIn('id="pasteMarkListedDialog"', html)
        self.assertIn('id="saleStatusConfirmDialog"', html)
        self.assertIn('id="wzypAutoListDialog"', html)

        # GET /api/accounts with unified sale_status=unlisted
        r = client.get("/api/accounts?paged=1&sale_status=unlisted", headers=headers)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual([it["id"] for it in data["items"]], [6, 1])
        self.assertEqual(data["items"][0]["sale_status"], "unlisted")
        self.assertIs(data["items"][0]["sold"], False)
        self.assertIs(data["items"][0]["listed"], False)

        # GET /api/accounts/plan-check-status includes sold/listed and updates revision
        snap1 = client.get("/api/accounts/plan-check-status?page=1&page_size=50&sold_status=all&listed_status=all", headers=headers).get_json()
        by_id1 = {it["id"]: it for it in snap1["items"]}
        self.assertIs(by_id1[1]["sold"], False)
        self.assertIs(by_id1[3]["sold"], True)
        self.assertIs(by_id1[2]["listed"], True)

        # POST bulk
        rb = client.post(
            "/api/accounts/sale-status/bulk",
            json={"field": "listed", "value": True, "account_ids": [1]},
            headers=headers,
        )
        self.assertEqual(rb.status_code, 200)
        self.assertIn("no-store", rb.headers.get("Cache-Control", ""))
        self.assertEqual(rb.get_json()["updated_count"], 1)

        snap2 = client.get("/api/accounts/plan-check-status?page=1&page_size=50&sold_status=all&listed_status=all", headers=headers).get_json()
        self.assertNotEqual(snap1["revision"], snap2["revision"])
        self.assertIs({it["id"]: it for it in snap2["items"]}[1]["listed"], True)

        # POST preview-by-text (no-store + no secret echo)
        rp = client.post(
            "/api/accounts/sale-status/preview-by-text",
            json={
                "field": "sold",
                "value": True,
                "text": "fresh@example.com---MY_PW---MY_2FA---https://otp.test/view?sig=MY_SIG\ninvalid---MY_PW2",
                "include_archived": True,
            },
            headers=headers,
        )
        self.assertEqual(rp.status_code, 200)
        self.assertIn("no-store", rp.headers.get("Cache-Control", ""))
        raw_text = rp.get_data(as_text=True)
        for secret in ("MY_PW", "MY_2FA", "MY_SIG", "MY_PW2"):
            self.assertNotIn(secret, raw_text)
        pj = rp.get_json()
        self.assertEqual(pj["will_update_ids"], [1])
        self.assertEqual(pj["will_update_expected_emails"], {"1": "fresh@example.com"})
        self.assertEqual(pj["invalid_count"], 1)

        # POST apply-by-text
        ra = client.post(
            "/api/accounts/sale-status/apply-by-text",
            json={
                "field": "sold",
                "value": True,
                "text": "fresh@example.com---MY_PW---MY_2FA---https://otp.test/view?sig=MY_SIG",
                "include_archived": True,
            },
            headers=headers,
        )
        self.assertEqual(ra.status_code, 200)
        self.assertIn("no-store", ra.headers.get("Cache-Control", ""))
        self.assertEqual(ra.get_json()["updated_count"], 1)
        self.assertTrue(db.get_account(1)["sold"])

        # Polling explicitly returns sold_at: None after reverting so Object.assign clears stale values
        client.post("/api/accounts/sale-status/bulk", json={"field": "sold", "value": False, "account_ids": [1]}, headers=headers)
        snap3 = client.get("/api/accounts/plan-check-status?page=1&page_size=50&sold_status=all&listed_status=all", headers=headers).get_json()
        item1 = {it["id"]: it for it in snap3["items"]}[1]
        self.assertIn("sold_at", item1)
        self.assertIsNone(item1["sold_at"])

        # HTTP request sold_status=all overrides ambient ContextVar
        tok = ext._ACTIVE_SOLD_STATUS.set("sold")
        try:
            r_all = client.get("/api/accounts?paged=1&sold_status=all&listed_status=all", headers=headers).get_json()
            self.assertEqual(len(r_all["items"]), 5)
        finally:
            ext._ACTIVE_SOLD_STATUS.reset(tok)

        # Validation errors
        for payload in (
            {"field": "other", "value": True, "account_ids": [1]},
            {"field": "sold", "value": "true", "account_ids": [1]},
            {"field": "sold", "value": True, "account_ids": []},
            {"field": "sold", "value": True, "account_ids": [True]},
            {"field": "sold", "value": True, "account_ids": [1.5]},
            {"field": "sold", "value": True, "account_ids": [0]},
            {"field": "sold", "value": True, "account_ids": [1], "expected_emails": ["bad"]},
            {"field": "sold", "value": True, "account_ids": [1], "expected_emails": {"abc": "a@b.com"}},
            {"field": "sold", "value": True, "account_ids": [1], "expected_emails": {"1": ""}},
            {"field": "sold", "value": True, "account_ids": [1], "exclude_archived": "yes"},
        ):
            bad = client.post("/api/accounts/sale-status/bulk", json=payload, headers=headers)
            self.assertEqual(bad.status_code, 400, f"expected 400 for {payload!r}")

        bad_apply = client.post(
            "/api/accounts/sale-status/apply-by-text",
            json={"field": "sold", "value": True, "text": "   \n  "},
            headers=headers,
        )
        self.assertEqual(bad_apply.status_code, 400)


if __name__ == "__main__":
    unittest.main()
