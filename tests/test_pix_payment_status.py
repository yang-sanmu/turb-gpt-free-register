# -*- coding: utf-8 -*-
import base64
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import batch_extract_link_service as batch_svc
from core import db
from core import pix_payment_status_service as svc
from webui.app import create_app


def _make_stripe_html(payload: dict) -> str:
    b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return f'<html><head><meta id="payload" data-message="{b64}" /></head><body></body></html>'


class _FakeResp:
    def __init__(self, status_code: int, text: str = "", json_data=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


class PixPaymentStatusTests(unittest.TestCase):
    PIX_URL_1 = "https://payments.stripe.com/qr/instructions/CDQQ_TEST_TOKEN_1"
    PIX_URL_2 = "https://payments.stripe.com/qr/instructions/CDQQ_TEST_TOKEN_2"
    PIX_URL_NEW = "https://payments.stripe.com/qr/instructions/CDQQ_TEST_TOKEN_NEW"
    CLIENT_SECRET = "seti_1TestIntentId123_secret_SecretValueABC999"
    PUB_KEY = "pk_live_51TestPubKey1234567890"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        accounts = [
            {
                "id": 1,
                "email": "paid1@example.test",
                "access_token": "tok-1",
                "extract_link_status": "success",
                "extract_link_type": "pix",
                "extract_link_long_url": self.PIX_URL_1,
                "extract_link_expires_at": "1797390000",
            },
            {
                "id": 2,
                "email": "reextracted@example.test",
                "access_token": "tok-2",
                "extract_link_status": "success",
                "extract_link_type": "pix",
                "extract_link_long_url": self.PIX_URL_NEW,
                "extract_link_expires_at": "1797390000",
            },
            {
                "id": 3,
                "email": "ideal@example.test",
                "access_token": "tok-3",
                "extract_link_status": "success",
                "extract_link_type": "ideal",
                "extract_link_long_url": "https://pay.int31.space/live/3",
            },
        ]
        (root / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
        paths = {
            name: root / (name + ".missing")
            for name in (
                "_OUTLOOK_JSON", "_GENERIC_API_EMAIL_JSON", "_DOMAIN_EMAIL_JSON", "_JOBS_JSON",
                "_LEGACY_ACCOUNTS_JSON", "_LEGACY_OUTLOOK_JSON", "_LEGACY_JOBS_JSON",
                "_LEGACY_SQLITE", "_LEGACY_CODEX_EXPORT_STATE", "_CODEX_DIR", "_CODEX_AGENT_DIR",
                "_TOKENS_TXT", "_ACCOUNTS_TXT",
            )
        }
        paths.update(_ACCOUNTS_JSON=root / "accounts.json", _SQLITE_READY=False, _SQLITE_READY_PATH=None)
        self.db_patch = patch.multiple(db, **paths)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        batch_svc._reset_schema_cache()
        self.addCleanup(batch_svc._reset_schema_cache)

    def test_is_supported_pix_link_strict_validation(self):
        self.assertTrue(svc.is_supported_pix_link(self.PIX_URL_1, "pix"))
        self.assertTrue(svc.is_supported_pix_link(self.PIX_URL_1, "PIX"))
        self.assertTrue(svc.is_supported_pix_link(self.PIX_URL_1, ""))
        self.assertFalse(svc.is_supported_pix_link(self.PIX_URL_1, "ideal"))
        self.assertFalse(svc.is_supported_pix_link(self.PIX_URL_1, "upi"))
        self.assertFalse(svc.is_supported_pix_link("http://payments.stripe.com/qr/instructions/abc", "pix"))
        self.assertFalse(svc.is_supported_pix_link("https://payments.stripe.com:8443/qr/instructions/abc", "pix"))
        self.assertFalse(svc.is_supported_pix_link("https://user:pass@payments.stripe.com/qr/instructions/abc", "pix"))
        self.assertFalse(svc.is_supported_pix_link("https://payments.stripe.com.evil.com/qr/instructions/abc", "pix"))
        self.assertFalse(svc.is_supported_pix_link("https://payments.stripe.com/qr/instructions/", "pix"))
        self.assertFalse(svc.is_supported_pix_link("https://payments.stripe.com/qr/instructions/a/b", "pix"))
        self.assertFalse(svc.is_supported_pix_link("https://pay.int31.space/live/1", "pix"))

    def test_check_pix_payment_url_states_and_secret_redaction(self):
        # 1. succeeded -> no secondary API call needed
        paid_html = _make_stripe_html({
            "type": "qr_instructions",
            "payment_method_type": "pix",
            "intent_state": "succeeded",
            "server_timestamp": 1797340200,
            "client_secret": self.CLIENT_SECRET,
            "publishable_key": self.PUB_KEY,
        })
        calls = []

        def fake_get_paid(url, **kwargs):
            calls.append(url)
            return _FakeResp(200, paid_html)

        with patch.object(svc, "_http_get_with_fallback", side_effect=fake_get_paid):
            res = svc.check_pix_payment_url(self.PIX_URL_1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["payment_status"], "succeeded")
        self.assertEqual(res["payment_status_label"], "已支付")
        self.assertEqual(len(calls), 1)
        self.assertNotIn(self.CLIENT_SECRET, json.dumps(res))
        self.assertNotIn(self.PUB_KEY, json.dumps(res))

        # 2. requires_action + active QR via Stripe setup_intents API -> 待支付
        unpaid_html = _make_stripe_html({
            "type": "qr_instructions",
            "payment_method_type": "pix",
            "intent_state": "requires_action",
            "server_timestamp": 1797340200,
            "client_secret": self.CLIENT_SECRET,
            "publishable_key": self.PUB_KEY,
        })

        def fake_get_unpaid(url, **kwargs):
            if "payments.stripe.com" in url:
                return _FakeResp(200, unpaid_html)
            self.assertIn("api.stripe.com/v1/setup_intents/seti_1TestIntentId123", url)
            return _FakeResp(200, json_data={
                "status": "requires_action",
                "next_action": {"pix_display_qr_code": {"expires_at": 1797390000}},
            })

        with patch.object(svc, "_http_get_with_fallback", side_effect=fake_get_unpaid):
            res_unpaid = svc.check_pix_payment_url(self.PIX_URL_1)
        self.assertTrue(res_unpaid["ok"])
        self.assertEqual(res_unpaid["payment_status"], "requires_action")
        self.assertEqual(res_unpaid["payment_status_label"], "待支付")
        self.assertEqual(res_unpaid["expires_at"], "1797390000")

        # 3. requires_action + expired QR -> 已过期
        def fake_get_expired(url, **kwargs):
            if "payments.stripe.com" in url:
                return _FakeResp(200, unpaid_html)
            return _FakeResp(200, json_data={
                "status": "requires_action",
                "next_action": {"pix_display_qr_code": {"expires_at": 1797340000}},
            })

        with patch.object(svc, "_http_get_with_fallback", side_effect=fake_get_expired):
            res_exp = svc.check_pix_payment_url(self.PIX_URL_1)
        self.assertTrue(res_exp["ok"])
        self.assertEqual(res_exp["payment_status"], "expired")
        self.assertEqual(res_exp["payment_status_label"], "已过期")

        # 4. canceled -> 已取消
        canceled_html = _make_stripe_html({
            "type": "qr_instructions",
            "payment_method_type": "pix",
            "intent_state": "canceled",
            "server_timestamp": 1797340200,
        })
        with patch.object(svc, "_http_get_with_fallback", return_value=_FakeResp(200, canceled_html)):
            res_cancel = svc.check_pix_payment_url(self.PIX_URL_1)
        self.assertEqual(res_cancel["payment_status"], "canceled")
        self.assertEqual(res_cancel["payment_status_label"], "已取消")

        # 5. processing -> 支付处理中
        proc_html = _make_stripe_html({
            "type": "qr_instructions",
            "payment_method_type": "pix",
            "intent_state": "processing",
            "server_timestamp": 1797340200,
        })
        with patch.object(svc, "_http_get_with_fallback", return_value=_FakeResp(200, proc_html)):
            res_proc = svc.check_pix_payment_url(self.PIX_URL_1)
        self.assertEqual(res_proc["payment_status"], "processing")

        # 6. non-PIX payment_method_type in payload -> check_failed
        upi_html = _make_stripe_html({
            "type": "qr_instructions",
            "payment_method_type": "upi",
            "intent_state": "succeeded",
        })
        with patch.object(svc, "_http_get_with_fallback", return_value=_FakeResp(200, upi_html)):
            res_upi = svc.check_pix_payment_url(self.PIX_URL_1)
        self.assertFalse(res_upi["ok"])
        self.assertEqual(res_upi["payment_status"], "check_failed")

        # 7. HTTP 404 -> check_failed
        with patch.object(svc, "_http_get_with_fallback", return_value=_FakeResp(404, "")):
            res_404 = svc.check_pix_payment_url(self.PIX_URL_1)
        self.assertFalse(res_404["ok"])
        self.assertEqual(res_404["payment_status"], "check_failed")

    def _seed_batch_run(self) -> tuple[int, list[int]]:
        conn = batch_svc._conn()
        try:
            with conn:
                run_payload = {
                    "id": 10, "status": "completed", "provider": "pix", "provider_label": "Colorarr PIX",
                    "link_type": "pix", "created_at": "2026-12-15T20:40:00", "finished_at": "2026-12-15T20:45:00",
                    "total_count": 3, "succeeded_count": 3, "processed_count": 3,
                }
                conn.execute(
                    "INSERT INTO batch_extract_link_runs(id, status, provider, link_type, created_at, finished_at, payload) VALUES (10, 'completed', 'pix', 'pix', '2026-12-15T20:40:00', '2026-12-15T20:45:00', ?)",
                    (json.dumps(run_payload),),
                )
                rows = [
                    (10, 1, "paid1@example.test", "succeeded", "pix", self.PIX_URL_1, "", "2026-12-15T20:41:00", "2026-12-15T20:41:00"),
                    (10, 2, "reextracted@example.test", "succeeded", "pix", self.PIX_URL_2, "requires_action", "2026-12-15T20:42:00", "2026-12-15T20:42:00"),
                    (10, 3, "ideal@example.test", "succeeded", "ideal", "https://pay.int31.space/live/3", "", "2026-12-15T20:43:00", "2026-12-15T20:43:00"),
                ]
                item_ids = []
                for r in rows:
                    cur = conn.execute(
                        """INSERT INTO batch_extract_link_items
                           (run_id, account_id, email, status, link_type, long_url, payment_status, updated_at, completed_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        r,
                    )
                    item_ids.append(int(cur.lastrowid))
                return 10, item_ids
        finally:
            conn.close()

    def test_batch_and_account_routes_sync_and_stale_url_guard(self):
        run_id, item_ids = self._seed_batch_run()
        app = create_app(auth_code="test-auth-code")
        client = app.test_client()

        # 未登录请求应被鉴权拦截
        unauth = client.post(
            f"/api/accounts/extract-link-batch/{run_id}/check-payment-status",
            json={},
            headers={"Accept-Encoding": "identity"},
        )
        self.assertEqual(unauth.status_code, 401)

        login = client.post("/login", data={"auth_code": "test-auth-code", "next": "/"})
        self.assertEqual(login.status_code, 302)

        def fake_check(url, **kwargs):
            if url == self.PIX_URL_1:
                return {
                    "ok": True, "payment_status": "succeeded", "payment_status_label": "已支付",
                    "intent_state": "succeeded", "checked_at": "2026-12-15T21:10:00",
                    "expires_at": "", "detail": "Stripe 状态: succeeded", "error": "",
                }
            return {
                "ok": True, "payment_status": "requires_action", "payment_status_label": "待支付",
                "intent_state": "requires_action", "checked_at": "2026-12-15T21:10:01",
                "expires_at": "1797390000", "detail": "Stripe 状态: requires_action", "error": "",
            }

        with patch.object(svc, "check_pix_payment_url", side_effect=fake_check):
            resp = client.post(
                f"/api/accounts/extract-link-batch/{run_id}/check-payment-status",
                json={},
                headers={"Accept-Encoding": "identity"},
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["checked_count"], 2)
        self.assertEqual(body["unsupported_count"], 1)
        self.assertEqual(body["paid_count"], 1)
        self.assertEqual(body["unpaid_count"], 1)

        # Verify persisted in batch detail
        detail_resp = client.get(f"/api/accounts/extract-link-batch/{run_id}", headers={"Accept-Encoding": "identity"})
        self.assertEqual(detail_resp.status_code, 200)
        by_acc = {it["account_id"]: it for it in detail_resp.get_json()["succeeded"]}
        self.assertEqual(by_acc[1]["payment_status"], "succeeded")
        self.assertEqual(by_acc[1]["payment_status_checked_at"], "2026-12-15T21:10:00")
        self.assertEqual(by_acc[2]["payment_status"], "requires_action")
        self.assertEqual(by_acc[2]["expires_at"], "1797390000")

        # Verify account 1 synced (same URL), account 2 NOT overwritten (has newer URL)
        acc1 = db.get_account(1)
        acc2 = db.get_account(2)
        self.assertEqual(acc1.get("extract_link_payment_status"), "succeeded")
        self.assertIsNone(acc2.get("extract_link_payment_status"))

        # Verify /api/accounts hides stale payment status if account later extracts a new URL
        db.update_account_extract(1, {
            "ok": True, "status": "success", "link_type": "pix",
            "result": {"payment_method": "pix", "long_url": self.PIX_URL_NEW},
        })
        accs_resp = client.get("/api/accounts?page=1&page_size=20", headers={"Accept-Encoding": "identity"})
        self.assertEqual(accs_resp.status_code, 200)
        pub_by_id = {a["id"]: a for a in accs_resp.get_json()["items"]}
        self.assertNotIn("extract_link_payment_status", pub_by_id[1])

        # Single account check on account 2 (PIX) succeeds; account 3 (IDEAL) returns 400
        with patch.object(svc, "check_pix_payment_url", return_value={
            "ok": True, "payment_status": "succeeded", "payment_status_label": "已支付",
            "intent_state": "succeeded", "checked_at": "2026-12-15T21:12:00",
            "expires_at": "", "detail": "Stripe 状态: succeeded", "error": "",
        }):
            r2 = client.post("/api/accounts/2/check-payment-status", headers={"Accept-Encoding": "identity"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["payment_status"], "succeeded")
        self.assertEqual(db.get_account(2).get("extract_link_payment_status"), "succeeded")

        r3 = client.post("/api/accounts/3/check-payment-status", headers={"Accept-Encoding": "identity"})
        self.assertEqual(r3.status_code, 400)

        # Transient check_failed does not clobber already-verified succeeded status in batch item
        with patch.object(svc, "check_pix_payment_url", return_value={
            "ok": False, "payment_status": "check_failed", "payment_status_label": "检查失败",
            "intent_state": "", "checked_at": "2026-12-15T21:15:00",
            "expires_at": "", "detail": "Stripe HTTP 503", "error": "Stripe HTTP 503",
        }):
            rf = client.post(
                f"/api/accounts/extract-link-batch/{run_id}/check-payment-status",
                json={"item_ids": [item_ids[0]]},
                headers={"Accept-Encoding": "identity"},
            )
        self.assertEqual(rf.status_code, 200)
        self.assertEqual(rf.get_json()["failed_count"], 1)
        detail_after = batch_svc.get_run_detail(run_id)
        item1_after = next(it for it in detail_after["succeeded"] if it["id"] == item_ids[0])
        self.assertEqual(item1_after["payment_status"], "succeeded")

    def test_legacy_schema_migration_adds_payment_check_columns(self):
        # Simulate pre-existing DB missing payment_status_checked_at & payment_status_detail
        db._ensure_sqlite()
        conn = sqlite3.connect(str(db._active_sqlite_path()))
        with conn:
            conn.execute("""CREATE TABLE batch_extract_link_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                account_id INTEGER NOT NULL,
                email TEXT NOT NULL,
                status TEXT NOT NULL,
                payment_status TEXT DEFAULT '',
                updated_at TEXT NOT NULL,
                completed_at TEXT DEFAULT ''
            )""")
        conn.close()
        batch_svc._reset_schema_cache()
        c2 = batch_svc._conn()
        try:
            cols = {r["name"] for r in c2.execute("PRAGMA table_info(batch_extract_link_items)").fetchall()}
            self.assertIn("payment_status_checked_at", cols)
            self.assertIn("payment_status_detail", cols)
        finally:
            c2.close()


if __name__ == "__main__":
    unittest.main()
