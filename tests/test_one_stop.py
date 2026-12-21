# -*- coding: utf-8 -*-
"""一条龙模块（配置 / 子渠道 / 编排服务 / 付款日期联动 / WebUI 路由）完整单元测试。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from config import one_stop as one_stop_cfg
from core import (
    account_inspection_service,
    batch_extract_link_service,
    db,
    one_stop_providers,
    one_stop_service,
    paid_date_filter_ext as paid_ext,
)
from core.one_stop_providers import sboai_upi
from webui import config_editor
from webui.app import create_app


REAL_V2_STATUS_SAMPLE = {
    "balance": {
        "billing": {
            "available": "330",
            "chargedOrders": "0",
            "groups": [
                {
                    "available": "330",
                    "expiresAt": 0,
                    "payableOrders": 9,
                    "pointsPerOrder": "34",
                    "protectionRate": "0",
                    "reserved": "0",
                }
            ],
            "payableOrders": 9,
            "primaryRate": {"points": "34", "source": "global", "version": "7"},
            "rate": {"points": "34", "source": "global", "version": "7"},
            "remaining": "330",
            "reserved": "0",
            "reservedOrders": "0",
            "total": "330",
            "unit": "points",
            "used": "0",
        },
        "billingUnit": "points",
        "expires_at": 0,
        "status": "active",
        "unlimited": False,
    },
    "customer_id": "23023287",
    "loop_enabled": False,
    "loop_round": 1,
    "next_round_after": 0,
    "ok": True,
    "paused": False,
    "poll_after_seconds": 3,
    "running": True,
    "scope": "current-cdk-all-time",
    "summary": {
        "at_stages": {
            "available": 0,
            "expired": 0,
            "failed": 0,
            "pending_scan": 0,
            "scanning": 0,
            "settling": 0,
            "submitting": 0,
            "succeeded": 0,
            "verifying": 0,
        },
        "at_stages_confirming": 0,
        "at_stages_other": 0,
        "awaiting_credit": 0,
        "confirming": 0,
        "expired": 0,
        "extracted_at": 0,
        "extracting": 0,
        "extraction_failed_at": 0,
        "failed": 0,
        "flow": True,
        "other": 0,
        "ready": 0,
        "scanning": 0,
        "settling": 0,
        "status_counts": {},
        "succeeded": 0,
        "total": 0,
        "waiting_submission": 0,
    },
}


def _local_iso_to_utc_iso(local_iso: str) -> str:
    local_tz = datetime.now().astimezone().tzinfo
    dt = datetime.fromisoformat(local_iso).replace(tzinfo=local_tz)
    return dt.astimezone(timezone.utc).isoformat()


class OneStopProviderUnitTests(unittest.TestCase):
    def test_registry_and_config_editor_fields(self):
        prov = one_stop_providers.active_provider()
        self.assertEqual(prov.name, "sboai_upi")
        names = [p["name"] for p in one_stop_providers.list_providers()]
        self.assertIn("sboai_upi", names)
        with self.assertRaises(ValueError):
            one_stop_providers.get_provider("unknown_provider")

        fields = [f for f in config_editor.EDITABLE_FIELDS if f["group"] == "一条龙"]
        keys = {f["key"] for f in fields}
        self.assertIn("ONE_STOP_PROVIDER", keys)
        self.assertIn("ONE_STOP_SBOAI_UPI_API_VERSION", keys)
        self.assertIn("ONE_STOP_SBOAI_UPI_CDK", keys)
        cdk_field = next(f for f in fields if f["key"] == "ONE_STOP_SBOAI_UPI_CDK")
        self.assertTrue(cdk_field.get("secret"))
        self.assertEqual(cdk_field.get("storage"), "env")

    def test_normalize_balance_v2_v1_and_unlimited(self):
        v2 = sboai_upi.normalize_balance(REAL_V2_STATUS_SAMPLE, api_version="v2")
        self.assertEqual(v2["billing_unit"], "points")
        self.assertEqual(v2["available"], "330")
        self.assertEqual(v2["points_per_order"], "34")
        self.assertEqual(v2["payable_orders"], 9)
        self.assertIn("330", v2["display_text"])
        self.assertIn("34 积分/单", v2["display_text"])
        self.assertIn("9 单", v2["display_text"])

        v1 = sboai_upi.normalize_balance(
            {"balance": {"remaining": 18, "used": 2, "total": 20, "status": "active", "unlimited": False}},
            api_version="v1",
        )
        self.assertEqual(v1["billing_unit"], "uses")
        self.assertEqual(v1["payable_orders"], 18)
        self.assertIn("剩余 18 次", v1["display_text"])

        unlim = sboai_upi.normalize_balance({"balance": {"unlimited": True, "status": "active"}}, api_version="v2")
        self.assertTrue(unlim["unlimited"])
        self.assertIn("无限额度", unlim["display_text"])

    def test_normalize_summary_counts_settling_and_at_stages(self):
        payload = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
        payload["summary"]["settling"] = 2
        s1 = sboai_upi.normalize_summary(payload)
        self.assertEqual(s1["in_flight_count"], 2)

        payload2 = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
        payload2["summary"]["at_stages"]["verifying"] = 3
        s2 = sboai_upi.normalize_summary(payload2)
        self.assertEqual(s2["in_flight_count"], 3)

    def test_error_formatting_and_idempotent_retry(self):
        msg_upgrade = sboai_upi._format_api_error(409, "cdk_points_upgrade_required", "v1")
        self.assertIn("v2", msg_upgrade)
        msg_auth = sboai_upi._format_api_error(401, "partner_key_invalid", "v2")
        self.assertIn("partner_key_invalid", msg_auth)

        settings = sboai_upi.SboaiUpiSettings(
            api_base="https://upi.sboai.xyz",
            api_version="v2",
            cdk="SECRET-CDK-XYZ",
        )
        seen_bodies: list[dict] = []

        def fake_http(_settings, method, path, *, json_body=None, expect_text=False, secrets=()):
            seen_bodies.append(dict(json_body or {}))
            if len(seen_bodies) == 1:
                raise sboai_upi.SboaiUpiApiError("HTTP 502", status_code=502)
            return 202, {}, {"ok": True, "accepted": True, "job_id": "job-1", "status_url": "/api/customer/v2/status?job_id=job-1"}

        with patch.object(sboai_upi, "_http_request", side_effect=fake_http), patch("time.sleep"):
            resp = sboai_upi.submit_import_chunk(
                settings,
                request_id="os1-imp1-abcdef12",
                tokens=["AT-1", "AT-2"],
                batch_name="",
            )
        self.assertEqual(resp["job_id"], "job-1")
        self.assertEqual(len(seen_bodies), 2)
        self.assertEqual(seen_bodies[0], seen_bodies[1])
        self.assertNotIn("batch_name", seen_bodies[0])


class OneStopEndToEndAndPaidDateTests(unittest.TestCase):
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
        one_stop_service._reset_schema_cache()
        batch_extract_link_service._reset_schema_cache()
        return td, patcher, p_ready, p_path

    def _base_rows(self) -> list[dict]:
        return [
            {
                "id": 1,
                "email": "acc1@example.test",
                "created_at": "2026-12-01T10:00:00",
                "current_plan_type": "free",
                "access_token": "tok-1",
            },
            {
                "id": 2,
                "email": "acc2@example.test",
                "created_at": "2026-12-01T10:01:00",
                "current_plan_type": "free",
                "access_token": "tok-2",
            },
            {
                "id": 3,
                "email": "acc3-bad@example.test",
                "created_at": "2026-12-01T10:02:00",
                "current_plan_type": "free",
                "access_token": "tok-3",
            },
            {
                "id": 4,
                "email": "acc4-already-plus@example.test",
                "created_at": "2026-12-01T10:03:00",
                "current_plan_type": "plus",
                "billing_period": "monthly",
                "plan_renews_at": _local_iso_to_utc_iso("2027-01-10T12:00:00"),
                "access_token": "tok-4",
            },
            {
                "id": 5,
                "email": "acc5-deactivated@example.test",
                "created_at": "2026-12-01T10:04:00",
                "current_plan_type": "free",
                "live_check_status": "deactivated",
                "access_token": "tok-5",
            },
        ]

    def test_paid_date_priority_and_plus_filter_exclusivity(self):
        rows = [
            # 1: 一条龙已到账（2026-12-18），尚未查套餐（仍为 free）
            {
                "id": 1,
                "email": "os-unverified@example.test",
                "created_at": "2026-12-01T10:00:00",
                "current_plan_type": "free",
                "one_stop_status": "succeeded",
                "one_stop_paid_at": "2026-12-18T14:30:00",
                "access_token": "tok-1",
            },
            # 2: 一条龙已到账（2026-12-18），手动查套餐确认为 plus（续费周期倒算为 12-19，但应优先按实际到账 12-18）
            {
                "id": 2,
                "email": "os-confirmed-plus@example.test",
                "created_at": "2026-12-01T10:01:00",
                "current_plan_type": "plus",
                "billing_period": "monthly",
                "plan_renews_at": _local_iso_to_utc_iso("2027-01-19T09:00:00"),
                "one_stop_status": "succeeded",
                "one_stop_paid_at": "2026-12-18T15:00:00",
                "access_token": "tok-2",
            },
            # 3: 一条龙标记到账（2026-12-18），但实际查套餐确认为 free（未实际到账）
            {
                "id": 3,
                "email": "os-actually-free@example.test",
                "created_at": "2026-12-01T10:02:00",
                "current_plan_type": "free",
                "plan_check_status": "success",
                "plan_check_ok": True,
                "plan_checked_at": "2026-12-18T16:00:00",
                "one_stop_status": "succeeded",
                "one_stop_paid_at": "2026-12-18T14:45:00",
                "access_token": "tok-3",
            },
            # 4: 传统提链付款开通 Plus（无 one_stop_paid_at，走周期倒算 2026-12-12）
            {
                "id": 4,
                "email": "legacy-plus@example.test",
                "created_at": "2026-12-01T10:03:00",
                "current_plan_type": "plus",
                "billing_period": "monthly",
                "plan_renews_at": _local_iso_to_utc_iso("2027-01-12T10:00:00"),
                "access_token": "tok-4",
            },
            # 5: 普通 free 账号（仅提链成功，非一条龙）
            {
                "id": 5,
                "email": "plain-free@example.test",
                "created_at": "2026-12-01T10:04:00",
                "current_plan_type": "free",
                "extract_link_status": "success",
                "extract_link_completed_at": "2026-12-18T14:00:00",
                "access_token": "tok-5",
            },
        ]

        # Unit check
        self.assertEqual(paid_ext.compute_account_paid_time(rows[0]), ("2026-12-18T14:30:00", "one_stop"))
        self.assertEqual(paid_ext.compute_account_paid_time(rows[1]), ("2026-12-18T15:00:00", "one_stop"))
        self.assertEqual(paid_ext.compute_account_paid_time(rows[2]), ("2026-12-18T14:45:00", "one_stop"))
        self.assertEqual(paid_ext.compute_account_paid_time(rows[3]), ("2026-12-12T10:00:00", "billing_cycle"))
        self.assertEqual(paid_ext.compute_account_paid_time(rows[4]), (None, None))

        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            # 1) 仅按支付日期 2026-12-18 筛选：所有一条龙已到账账号（#1, #2, #3）均可被筛出；普通 free (#5) 不命中
            page_dec18 = db.list_accounts_page(limit=50, paid_from="2026-12-18", paid_to="2026-12-18")
            self.assertEqual([x["id"] for x in page_dec18["items"]], [3, 2, 1])

            # 2) 按「已开通套餐（plan=plus）」筛选：只命中真正为 plus 的 #2 和 #4；#1（待查）和 #3（查出 free）绝不命中！
            page_plus = db.list_accounts_page(limit=50, plan_filter="plus")
            self.assertEqual([x["id"] for x in page_plus["items"]], [4, 2])

            # 3) 「已开通套餐 + 支付日期 2026-12-18」组合筛选：仅命中 #2（实际到账 12-18 且确认为 plus）
            page_plus_dec18 = db.list_accounts_page(
                limit=50, plan_filter="plus", paid_from="2026-12-18", paid_to="2026-12-18"
            )
            self.assertEqual([x["id"] for x in page_plus_dec18["items"]], [2])

            # 4) 「支付日期 2026-12-19」：#2 不会按倒算日期 12-19 被误匹配（因为实际到账是 12-18）
            page_dec19 = db.list_accounts_page(limit=50, paid_from="2026-12-19", paid_to="2026-12-19")
            self.assertEqual([x["id"] for x in page_dec19["items"]], [])

            # 5) 历史提链/倒算日期兼容：2026-12-12 仍正确命中 #4
            page_dec12 = db.list_accounts_page(limit=50, paid_from="2026-12-12", paid_to="2026-12-12")
            self.assertEqual([x["id"] for x in page_dec12["items"]], [4])

            # 6) Python parity check
            for pf, pt in [("2026-12-18", "2026-12-18"), ("2026-12-12", "2026-12-12"), ("2026-12-12", "2026-12-18")]:
                sql_ids = [x["id"] for x in db.list_accounts_page(limit=50, paid_from=pf, paid_to=pt)["items"]]
                py_ids = sorted(
                    [r["id"] for r in rows if paid_ext.account_matches_paid_date_filter(r, pf, pt)],
                    reverse=True,
                )
                self.assertEqual(sql_ids, py_ids)

    def test_full_flow_run_api_sync_and_manual_plan_check(self):
        td, patcher, p_ready, p_path = self._isolated_db(self._base_rows())
        with td, patcher, p_ready, p_path:
            app = create_app(auth_code="one-stop-test")
            client = app.test_client()
            headers = {"X-Auth-Code": "one-stop-test", "Accept-Encoding": "identity"}

            calls: list[tuple[str, str, dict | None]] = []
            status_poll_count = {"n": 0}
            email_poll_count = {"n": 0}

            def fake_http(settings, method, path, *, json_body=None, expect_text=False, secrets=()):
                calls.append((method, path, json_body))
                if method == "POST" and path.endswith("/imports"):
                    return 202, {}, {
                        "ok": True,
                        "accepted": True,
                        "job_id": "imp-job-1",
                        "status": "queued",
                        "pending": True,
                        "request_id": json_body["request_id"],
                        "status_url": f"{settings.api_prefix}/status?job_id=imp-job-1&request_id={json_body['request_id']}",
                    }
                if method == "GET" and "job_id=imp-job-1" in path:
                    snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                    snap["import"] = {
                        "status": "succeeded",
                        "pending": False,
                        "created": 2,
                        "requeued": 0,
                        "duplicates": 0,
                        "errors": [{"email": "acc3-bad@example.test", "detail": "token_expired"}],
                    }
                    return 200, {}, snap
                if method == "POST" and path.endswith("/work/start"):
                    return 200, {}, {"ok": True, "request_id": json_body["request_id"], "paused": False, "running": True}
                if method == "GET" and path.endswith("/success-emails"):
                    email_poll_count["n"] += 1
                    # Preflight (1): empty; after work starts (>=2): acc1 arrives; acc2 never arrives
                    if email_poll_count["n"] == 1:
                        return 200, {"X-Export-Count": "0"}, ""
                    return 200, {"X-Export-Count": "1"}, "acc1@example.test\n"
                if method == "GET" and path.endswith("/status"):
                    status_poll_count["n"] += 1
                    snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                    # 1: preflight status (idle)
                    # 2: first work poll -> acc1 succeeded, 1 still scanning
                    # 3 & 4: two consecutive 0 in-flight -> run completes!
                    if status_poll_count["n"] == 2:
                        snap["summary"]["scanning"] = 1
                        snap["summary"]["succeeded"] = 1
                        snap["summary"]["total"] = 2
                    elif status_poll_count["n"] >= 3:
                        snap["summary"]["succeeded"] = 1
                        snap["summary"]["failed"] = 1
                        snap["summary"]["total"] = 2
                    return 200, {}, snap
                raise AssertionError(f"Unexpected HTTP call: {method} {path}")

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK-V2"), \
                 patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_API_VERSION", "v2"), \
                 patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_POLL_INTERVAL", 3), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_http), \
                 patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False):

                # 0) Remote status API
                st_resp = client.get("/api/one-stop/status?include_remote=1", headers=headers)
                self.assertEqual(st_resp.status_code, 200)
                st_data = st_resp.get_json()
                self.assertEqual(st_data["provider"], "sboai_upi")
                self.assertEqual(st_data["remote_balance"]["payable_orders"], 9)
                self.assertEqual(st_data["remote_balance"]["points_per_order"], "34")
                status_poll_count["n"] = 0

                # 1) Preview
                prev = client.post(
                    "/api/one-stop/preview",
                    json={"archived": "0", "eligibility": "all", "scope": "all"},
                    headers=headers,
                )
                self.assertEqual(prev.status_code, 200)
                prev_data = prev.get_json()
                # Excludes #4 (already plus) and #5 (deactivated) -> 3 accounts (#1, #2, #3)
                self.assertEqual(prev_data["total_count"], 3)
                self.assertEqual(prev_data["skipped_subscribed_count"], 1)

                # 2) Start run
                start = client.post("/api/one-stop/runs", json={
                    "archived": "0",
                    "eligibility": "all",
                    "scope": "all",
                    "provider_options": {"batch_name": "test-batch-1", "target_count": 5},
                }, headers=headers)
                self.assertEqual(start.status_code, 202)
                run_id = start.get_json()["run"]["id"]

                # Wait for background run to finish
                deadline = time.monotonic() + 10
                detail = None
                while time.monotonic() < deadline:
                    resp = client.get(f"/api/one-stop/runs/{run_id}", headers=headers)
                    detail = resp.get_json()
                    if detail["run"]["status"] not in ("queued", "running"):
                        break
                    time.sleep(0.05)

                self.assertIsNotNone(detail)
                self.assertEqual(detail["run"]["status"], "completed")
                self.assertEqual(detail["run"]["succeeded_count"], 1)
                self.assertEqual(detail["run"]["failed_count"], 2)  # acc3 import_failed + acc2 not_credited
                self.assertEqual([x["email"] for x in detail["succeeded"]], ["acc1@example.test"])
                self.assertFalse(detail["succeeded"][0]["is_confirmed_plus"])
                self.assertTrue(bool(detail["succeeded"][0]["paid_at"]))

                # Verify acc1 account state: one_stop_paid_at written, current_plan_type STILL free!
                acc1 = db.get_account(1)
                self.assertEqual(acc1["current_plan_type"], "free")
                self.assertEqual(acc1["one_stop_status"], "succeeded")
                self.assertTrue(bool(acc1["one_stop_paid_at"]))
                self.assertEqual(acc1["plan_paid_at"], acc1["one_stop_paid_at"])
                self.assertEqual(acc1["plan_paid_at_source"], "one_stop")

                # Verify /api/accounts?paid_from=TODAY hits acc1, while /api/accounts?plan=plus does NOT hit acc1!
                today = acc1["one_stop_paid_at"][:10]
                r_paid = client.get(f"/api/accounts?paged=1&paid_from={today}&paid_to={today}", headers=headers).get_json()
                self.assertIn(1, [x["id"] for x in r_paid["items"]])
                r_plus = client.get("/api/accounts?paged=1&plan=plus", headers=headers).get_json()
                self.assertNotIn(1, [x["id"] for x in r_plus["items"]])
                self.assertIn(4, [x["id"] for x in r_plus["items"]])

                # Verify export endpoint
                exp = client.get(f"/api/one-stop/runs/{run_id}/export?format=emails&raw=1", headers=headers).get_json()
                self.assertEqual(exp["count"], 1)
                self.assertEqual(exp["text"].strip(), "acc1@example.test")

                # Verify manual bulk plan check preview & start
                pc_prev = client.post(
                    f"/api/one-stop/runs/{run_id}/check-plans/preview",
                    json={"only_unconfirmed_plus": True},
                    headers=headers,
                ).get_json()
                self.assertEqual(pc_prev["succeeded_count"], 1)
                self.assertEqual(pc_prev["already_plus_count"], 0)
                self.assertEqual(pc_prev["eligible_count"], 1)

                with patch.object(account_inspection_service, "start_inspection", return_value=({"id": 99, "mode": "plan"}, True)) as m_insp:
                    pc_start = client.post(
                        f"/api/one-stop/runs/{run_id}/check-plans",
                        json={"only_unconfirmed_plus": True, "workers": 4},
                        headers=headers,
                    )
                    self.assertEqual(pc_start.status_code, 202)
                    m_insp.assert_called_once_with(
                        workers=4, archived="all", mode="plan", scope="selected", account_ids=[1]
                    )

                # Verify mode='live' (refresh AT + auto check plan) preview, start, and invalid mode rejection
                live_prev = client.post(
                    f"/api/one-stop/runs/{run_id}/check-plans/preview",
                    json={"only_unconfirmed_plus": True, "mode": "live"},
                    headers=headers,
                )
                self.assertEqual(live_prev.status_code, 200)
                self.assertEqual(live_prev.get_json()["mode"], "live")
                self.assertEqual(live_prev.get_json()["eligible_count"], 1)

                bad_mode = client.post(
                    f"/api/one-stop/runs/{run_id}/check-plans/preview",
                    json={"mode": "invalid"},
                    headers=headers,
                )
                self.assertEqual(bad_mode.status_code, 400)

                with patch.object(account_inspection_service, "start_inspection", return_value=({"id": 100, "mode": "live"}, True)) as m_live:
                    live_start = client.post(
                        f"/api/one-stop/runs/{run_id}/check-plans",
                        json={"only_unconfirmed_plus": True, "workers": 3, "mode": "live"},
                        headers=headers,
                    )
                    self.assertEqual(live_start.status_code, 202)
                    self.assertEqual(live_start.get_json()["mode"], "live")
                    m_live.assert_called_once_with(
                        workers=3, archived="all", mode="live", scope="selected", account_ids=[1]
                    )

                # Verify bulk quota check route for succeeded one-stop accounts
                from core import quota_check_service
                with patch.object(
                    quota_check_service,
                    "enqueue_accounts_quota_bulk",
                    return_value={
                        "ok": True,
                        "started": [{"id": 1}],
                        "started_count": 1,
                        "busy": [],
                        "busy_count": 0,
                        "failed": [],
                        "failed_count": 0,
                        "skipped": [],
                        "skipped_count": 0,
                    },
                ) as m_quota:
                    q_resp = client.post(
                        f"/api/one-stop/runs/{run_id}/check-quota",
                        json={},
                        headers=headers,
                    )
                    self.assertEqual(q_resp.status_code, 202)
                    q_data = q_resp.get_json()
                    self.assertEqual(q_data["started_count"], 1)
                    self.assertEqual(q_data["total_targets"], 1)
                    m_quota.assert_called_once_with([1], trigger="one_stop_bulk", proxy=None)

                    # account_ids outside succeeded set (e.g. failed account #2) are rejected
                    q_bad = client.post(
                        f"/api/one-stop/runs/{run_id}/check-quota",
                        json={"account_ids": [2]},
                        headers=headers,
                    )
                    self.assertEqual(q_bad.status_code, 400)

                # Verify get_run_detail enriches succeeded items with quota & live_check fields
                with db._LOCK, db._account_for_update(1) as row:
                    row["quota_check_status"] = "success"
                    row["quota_type"] = "5h_weekly"
                    row["quota_type_label"] = "5h + 周限额"
                    row["quota_plan_type"] = "plus"
                    row["live_check_status"] = "ok"
                detail_q = client.get(f"/api/one-stop/runs/{run_id}", headers=headers).get_json()
                self.assertEqual(detail_q["succeeded"][0]["quota_type"], "5h_weekly")
                self.assertEqual(detail_q["succeeded"][0]["quota_type_label"], "5h + 周限额")
                self.assertEqual(detail_q["succeeded"][0]["quota_plan_type"], "plus")
                self.assertEqual(detail_q["succeeded"][0]["live_check_status"], "ok")

                # Verify tab-based account-ids endpoint for unified inspection buttons
                ids_succ = client.get(f"/api/one-stop/runs/{run_id}/account-ids?tab=succeeded", headers=headers).get_json()
                self.assertEqual(ids_succ["account_ids"], [1])
                ids_fail = client.get(f"/api/one-stop/runs/{run_id}/account-ids?tab=failed", headers=headers).get_json()
                self.assertEqual(set(ids_fail["account_ids"]), {2, 3})
                ids_all = client.get(f"/api/one-stop/runs/{run_id}/account-ids?tab=all", headers=headers).get_json()
                self.assertEqual(set(ids_all["account_ids"]), {1, 2, 3})
                self.assertEqual(
                    client.get(f"/api/one-stop/runs/{run_id}/account-ids?tab=bogus", headers=headers).status_code,
                    400,
                )

                # Verify late arrival found via manual /sync!
                def fake_http_late(settings, method, path, *, json_body=None, expect_text=False, secrets=()):
                    if path.endswith("/success-emails"):
                        return 200, {"X-Export-Count": "2"}, "acc1@example.test\nacc2@example.test\n"
                    snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                    snap["summary"]["succeeded"] = 2
                    return 200, {}, snap

                with patch.object(sboai_upi, "_http_request", side_effect=fake_http_late):
                    sync_resp = client.post(f"/api/one-stop/runs/{run_id}/sync", headers=headers)
                    self.assertEqual(sync_resp.status_code, 200)
                    sync_data = sync_resp.get_json()
                    self.assertEqual(sync_data["newly_succeeded"], 1)
                    self.assertEqual(sync_data["run"]["succeeded_count"], 2)
                    acc2 = db.get_account(2)
                    self.assertEqual(acc2["one_stop_status"], "succeeded")
                    self.assertEqual(acc2["current_plan_type"], "free")

    def test_recover_interrupted_runs_and_template_rendering(self):
        td, patcher, p_ready, p_path = self._isolated_db(self._base_rows())
        with td, patcher, p_ready, p_path:
            # Simulate an active run left behind by process crash
            with closing(one_stop_service._conn()) as conn, conn:
                conn.execute(
                    """INSERT INTO one_stop_runs(status, provider, payment_method, created_at, finished_at, payload)
                       VALUES ('running', 'sboai_upi', 'upi', '2026-12-18T12:00:00', NULL, ?)""",
                    (json.dumps({"id": 1, "status": "running", "provider": "sboai_upi", "total_count": 3}),),
                )
                conn.executemany(
                    """INSERT INTO one_stop_items(run_id, account_id, email, status, stage, paid_at, updated_at)
                       VALUES (1, ?, ?, ?, ?, ?, '2026-12-18T12:00:00')""",
                    [
                        (1, "acc1@example.test", "succeeded", "succeeded", "2026-12-18T12:05:00"),
                        (2, "acc2@example.test", "running", "working", ""),
                        (3, "acc3-bad@example.test", "pending", "pending", ""),
                    ],
                )
            recovered = one_stop_service.recover_interrupted_runs()
            self.assertEqual(recovered, 1)
            detail = one_stop_service.get_run_detail(1)
            self.assertEqual(detail["run"]["status"], "interrupted")
            self.assertEqual(detail["run"]["succeeded_count"], 1)
            self.assertEqual(detail["run"]["unknown_count"], 1)
            self.assertEqual(detail["run"]["canceled_count"], 1)
            self.assertEqual(db.get_account(2)["one_stop_status"], "result_unknown")

            # Verify both modern & legacy Jinja2 templates render without syntax/include errors
            app = create_app(auth_code="tpl-test")
            client = app.test_client()
            headers = {"X-Auth-Code": "tpl-test", "Accept-Encoding": "identity"}
            r_modern = client.get("/", headers=headers)
            self.assertEqual(r_modern.status_code, 200)
            self.assertIn("oneStopStartDialog", r_modern.get_data(as_text=True))
            r_legacy = client.get("/?ui=legacy", headers=headers)
            self.assertEqual(r_legacy.status_code, 200)
            self.assertIn("oneStopStartDialog", r_legacy.get_data(as_text=True))

    def test_v1_count_card_endpoint_prefix(self):
        settings = sboai_upi.SboaiUpiSettings(
            api_base="https://upi.sboai.xyz",
            api_version="v1",
            cdk="COUNT-CDK-V1",
        )
        seen_paths: list[str] = []

        def fake_http(_s, method, path, *, json_body=None, expect_text=False, secrets=()):
            seen_paths.append(path)
            return 200, {}, {"ok": True, "balance": {"remaining": 10, "total": 50}, "summary": {}}

        with patch.object(sboai_upi, "_http_request", side_effect=fake_http):
            sboai_upi.fetch_status(settings)
        self.assertEqual(seen_paths, ["/api/customer/v1/status"])

    def test_secret_redaction_in_errors(self):
        cdk = "CDK-SUPER-SECRET-999"
        tok = "eyJhbGciOiJSUzI1NiJ9.SECRET_AT_PAYLOAD.SIG"
        scrubbed = sboai_upi._sanitize_text(f"invalid bearer {cdk} and token {tok}", cdk, tok)
        self.assertNotIn(cdk, scrubbed)
        self.assertNotIn(tok, scrubbed)
        self.assertIn("***", scrubbed)

    def test_multichunk_failure_releases_later_chunks_and_sync_ignores_unsubmitted_canceled(self):
        rows = self._base_rows()[:3]  # #1, #2, #3 all free with AT
        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            imp_calls = {"n": 0}

            def fake_http(settings, method, path, *, json_body=None, expect_text=False, secrets=()):
                if method == "GET" and path.endswith("/status"):
                    return 200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                if method == "GET" and path.endswith("/success-emails"):
                    return 200, {"X-Export-Count": "0"}, ""
                if method == "POST" and path.endswith("/imports"):
                    imp_calls["n"] += 1
                    if imp_calls["n"] == 1:
                        return 202, {}, {
                            "ok": True,
                            "accepted": True,
                            "job_id": "imp-chunk-1",
                            "status_url": f"{settings.api_prefix}/status?job_id=imp-chunk-1",
                        }
                    raise sboai_upi.SboaiUpiApiError("invalid_token", status_code=422, detail="invalid_token")
                if method == "GET" and "job_id=imp-chunk-1" in path:
                    snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                    snap["import"] = {"status": "succeeded", "pending": False, "created": 1, "errors": []}
                    return 200, {}, snap
                raise AssertionError(f"Unexpected HTTP: {method} {path}")

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_BATCH_SIZE", 1), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_http), \
                 patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False):
                run, created = one_stop_service.start_run(archived="0", eligibility="all", scope="all")
                self.assertTrue(created)
                run_id = run["id"]
                deadline = time.monotonic() + 10
                detail = None
                while time.monotonic() < deadline:
                    detail = one_stop_service.get_run_detail(run_id)
                    if detail["run"]["status"] not in ("queued", "running"):
                        break
                    time.sleep(0.05)

                self.assertEqual(detail["run"]["status"], "failed")
                self.assertEqual(detail["run"]["active_count"], 0)
                self.assertEqual(detail["run"]["pending_count"], 0)
                # _select_accounts orders by id DESC: #3 imported (result_unknown), #2 rejected 422 (failed), #1 never claimed (canceled)
                self.assertEqual(detail["run"]["unknown_count"], 1)
                self.assertEqual(detail["run"]["failed_count"], 1)
                self.assertEqual(detail["run"]["canceled_count"], 1)
                self.assertEqual(db.get_account(3)["one_stop_status"], "result_unknown")
                self.assertEqual(db.get_account(2)["one_stop_status"], "failed")

                # Chunk 3 (#1) must NOT be locked in queued/running; preview should immediately select #1 & #2!
                self.assertNotIn(db.get_account(1).get("one_stop_status"), ("queued", "running"))
                prev_all = one_stop_service.preview_run(archived="0", eligibility="all", scope="all")
                self.assertEqual(prev_all["total_count"], 2)  # #2 (failed) and #1 (canceled); #3 is result_unknown

                # history_skipped_canceled retries ONLY #1 (canceled), NEVER #3 (result_unknown)
                prev_other = one_stop_service.preview_run(
                    archived="0",
                    eligibility="all",
                    scope="history_skipped_canceled",
                    source_run_id=run_id,
                )
                self.assertEqual(prev_other["total_count"], 1)

                # Sync when remote is idle and acc1 (unsubmitted canceled) happens to be in /success-emails (from some other run):
                # acc1 was NEVER submitted in this run, so sync MUST ignore acc1; acc3 wasn't credited -> resolved failed (unlocked)
                def fake_http_sync(_s, method, path, *, json_body=None, expect_text=False, secrets=()):
                    if path.endswith("/success-emails"):
                        return 200, {"X-Export-Count": "1"}, "acc1@example.test\n"
                    return 200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))

                with patch.object(sboai_upi, "_http_request", side_effect=fake_http_sync):
                    sync_res = one_stop_service.sync_run(run_id)
                self.assertEqual(sync_res["newly_succeeded"], 0)
                self.assertEqual(sync_res["resolved_failed"], 1)
                self.assertEqual(db.get_account(3)["one_stop_status"], "failed")
                self.assertNotEqual(db.get_account(1).get("one_stop_status"), "succeeded")

    def test_import_missing_job_id_fails_fast_and_byte_limit_overflow_splits_cleanly(self):
        rows = self._base_rows()[:2]
        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            # Case A: missing job_id & status_url fails fast without spinning in _poll_import_job
            status_calls = {"n": 0}

            def fake_http_no_job(_s, method, path, *, json_body=None, expect_text=False, secrets=()):
                if method == "GET" and path.endswith("/status"):
                    status_calls["n"] += 1
                    return 200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                if method == "GET" and path.endswith("/success-emails"):
                    return 200, {"X-Export-Count": "0"}, ""
                if method == "POST" and path.endswith("/imports"):
                    return 202, {}, {"ok": True, "accepted": True}
                raise AssertionError(f"Unexpected HTTP: {method} {path}")

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_http_no_job), \
                 patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False):
                run, _ = one_stop_service.start_run(archived="0", eligibility="all", scope="selected", account_ids=[1])
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    d = one_stop_service.get_run_detail(run["id"])
                    if d["run"]["status"] not in ("queued", "running"):
                        break
                    time.sleep(0.05)
                self.assertEqual(d["run"]["status"], "failed")
                self.assertEqual(d["run"]["unknown_count"], 1)
                self.assertEqual(status_calls["n"], 1)  # only preflight status, zero import polling!

            # Unlock #1 via sync so Case B can use both #1 and #2
            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(
                     sboai_upi,
                     "_http_request",
                     side_effect=lambda _s, m, p, **kw: (200, {"X-Export-Count": "0"}, "")
                     if p.endswith("/success-emails")
                     else (200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))),
                 ):
                one_stop_service.sync_run(run["id"])

            # Case B: byte limit forces split between #1 and #2 via release_item_to_pending
            chunk_sizes: list[int] = []
            email_calls = {"n": 0}

            def fake_http_split(settings, method, path, *, json_body=None, expect_text=False, secrets=()):
                if method == "GET" and path.endswith("/status"):
                    return 200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                if method == "GET" and path.endswith("/success-emails"):
                    email_calls["n"] += 1
                    if email_calls["n"] == 1:
                        return 200, {"X-Export-Count": "0"}, ""
                    return 200, {"X-Export-Count": "2"}, "acc1@example.test\nacc2@example.test\n"
                if method == "POST" and path.endswith("/imports"):
                    chunk_sizes.append(len(json_body["tokens"]))
                    return 200, {}, {
                        "ok": True,
                        "pending": False,
                        "import": {"status": "succeeded", "pending": False, "created": len(json_body["tokens"]), "errors": []},
                    }
                if method == "POST" and path.endswith("/work/start"):
                    return 200, {}, {"ok": True}
                raise AssertionError(f"Unexpected HTTP: {method} {path}")

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(sboai_upi, "SAFE_IMPORT_BODY_BYTES", 270), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_http_split), \
                 patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False):
                run2, _ = one_stop_service.start_run(archived="0", eligibility="all", scope="all")
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    d2 = one_stop_service.get_run_detail(run2["id"])
                    if d2["run"]["status"] not in ("queued", "running"):
                        break
                    time.sleep(0.05)
                self.assertEqual(d2["run"]["status"], "completed")
                self.assertEqual(d2["run"]["succeeded_count"], 2)
                self.assertEqual(chunk_sizes, [1, 1])

                # Also verify batched export formats (tokens & login_credentials)
                app = create_app(auth_code="exp-test")
                client = app.test_client()
                headers = {"X-Auth-Code": "exp-test", "Accept-Encoding": "identity"}
                exp_tok = client.get(
                    f"/api/one-stop/runs/{run2['id']}/export?format=tokens&raw=1",
                    headers=headers,
                ).get_json()
                self.assertEqual(exp_tok["count"], 2)
                self.assertIn("tok-1", exp_tok["text"])
                self.assertIn("tok-2", exp_tok["text"])

    def test_sync_run_resolves_interrupted_polling_import_chunk(self):
        rows = self._base_rows()[:2]
        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            payload = {
                "id": 1,
                "status": "interrupted",
                "provider": "sboai_upi",
                "provider_options": {"api_version": "v2"},
                "total_count": 2,
                "checkpoint": {
                    "api_version": "v2",
                    "chunks": [
                        {
                            "index": 0,
                            "request_id": "os1-imp1-abc12345",
                            "account_ids": [1, 2],
                            "emails": ["acc1@example.test", "acc2@example.test"],
                            "state": "polling_import",
                            "job_id": "imp-job-99",
                            "status_url": "/api/customer/v2/status?job_id=imp-job-99",
                        }
                    ],
                },
            }
            with closing(one_stop_service._conn()) as conn, conn:
                conn.execute(
                    """INSERT INTO one_stop_runs(status, provider, payment_method, created_at, finished_at, payload)
                       VALUES ('interrupted', 'sboai_upi', 'upi', '2026-12-18T12:00:00', '2026-12-18T12:01:00', ?)""",
                    (json.dumps(payload, ensure_ascii=False),),
                )
                conn.executemany(
                    """INSERT INTO one_stop_items(run_id, account_id, email, status, stage, paid_at, updated_at)
                       VALUES (1, ?, ?, 'result_unknown', 'import_unconfirmed', '', '2026-12-18T12:01:00')""",
                    [(1, "acc1@example.test"), (2, "acc2@example.test")],
                )

            # 1) Import still pending -> stays result_unknown, must NOT prematurely fail
            def fake_still_pending(_s, method, path, **kw):
                snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                if "job_id=imp-job-99" in path:
                    snap["import"] = {"status": "running", "pending": True}
                    return 200, {}, snap
                if path.endswith("/success-emails"):
                    return 200, {"X-Export-Count": "0"}, ""
                return 200, {}, snap

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_still_pending):
                s1 = one_stop_service.sync_run(1)
            self.assertEqual(s1["still_unknown"], 2)
            self.assertEqual(s1["resolved_failed"], 0)

            # 2) Import finishes with error on acc2; acc1 arrives in /success-emails
            def fake_resolved(_s, method, path, **kw):
                snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                if "job_id=imp-job-99" in path:
                    snap["import"] = {
                        "status": "succeeded",
                        "pending": False,
                        "created": 1,
                        "errors": [{"email": "acc2@example.test", "detail": "bad_at"}],
                    }
                    return 200, {}, snap
                if path.endswith("/success-emails"):
                    return 200, {"X-Export-Count": "1"}, "acc1@example.test\n"
                snap["summary"]["succeeded"] = 1
                return 200, {}, snap

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_resolved):
                s2 = one_stop_service.sync_run(1)
            self.assertEqual(s2["resolved_failed"], 1)
            self.assertEqual(s2["newly_succeeded"], 1)
            self.assertEqual(s2["still_unknown"], 0)
            self.assertEqual(db.get_account(1)["one_stop_status"], "succeeded")
            self.assertEqual(db.get_account(2)["one_stop_status"], "failed")

    def test_auto_stops_when_balance_exhausted_and_blocks_zero_balance_start(self):
        rows = self._base_rows()[:2]
        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            # 1) 启动前余额为 0（payableOrders=0, reserved=0）直接拒发，不导入不锁账号
            empty_snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
            empty_snap["balance"]["billing"]["available"] = "14"
            empty_snap["balance"]["billing"]["payableOrders"] = 0
            empty_snap["balance"]["billing"]["groups"][0]["payableOrders"] = 0
            empty_snap["summary"]["waiting_submission"] = 2901

            def fake_empty(_s, method, path, **kw):
                if method == "GET" and path.endswith("/status"):
                    return 200, {}, empty_snap
                raise AssertionError(f"Should not call {method} {path} when balance exhausted")

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_empty):
                r0, created = one_stop_service.start_run(archived="0", eligibility="all", scope="all")
                self.assertTrue(created)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    d0 = one_stop_service.get_run_detail(r0["id"])
                    if d0["run"]["status"] not in ("queued", "running"):
                        break
                    time.sleep(0.05)
                self.assertEqual(d0["run"]["status"], "failed")
                self.assertIn("余额不足", d0["run"]["error"])
                self.assertIsNone(db.get_account(1).get("one_stop_status"))
                self.assertIsNone(db.get_account(2).get("one_stop_status"))

            # 2) 运行中途积分耗尽（running=True, paused=False, waiting_submission=2901）：
            #    poll 1: 仍有 reserved=34 & scanning=1 -> 不应停止
            #    poll 2 & 3: reserved=0 & active=0 & payableOrders=0 -> 连续 2 次后自动停止并收口
            poll_n = {"n": 0}
            email_n = {"n": 0}

            def fake_mid_exhaust(_s, method, path, **kw):
                if method == "POST" and path.endswith("/imports"):
                    return 200, {}, {
                        "ok": True,
                        "pending": False,
                        "import": {"status": "succeeded", "pending": False, "created": 2, "errors": []},
                    }
                if method == "POST" and path.endswith("/work/start"):
                    return 200, {}, {"ok": True}
                if method == "GET" and path.endswith("/success-emails"):
                    email_n["n"] += 1
                    if email_n["n"] == 1:
                        return 200, {"X-Export-Count": "0"}, ""
                    return 200, {"X-Export-Count": "1"}, "acc1@example.test\n"
                if method == "GET" and path.endswith("/status"):
                    poll_n["n"] += 1
                    if poll_n["n"] == 1:
                        return 200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                    snap = json.loads(json.dumps(empty_snap))
                    snap["summary"]["succeeded"] = 1
                    if poll_n["n"] == 2:
                        snap["balance"]["billing"]["reserved"] = "34"
                        snap["summary"]["scanning"] = 1
                    return 200, {}, snap
                raise AssertionError(f"Unexpected {method} {path}")

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_mid_exhaust), \
                 patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False):
                r1, _ = one_stop_service.start_run(archived="0", eligibility="all", scope="all")
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    d1 = one_stop_service.get_run_detail(r1["id"])
                    if d1["run"]["status"] not in ("queued", "running"):
                        break
                    time.sleep(0.05)
                self.assertEqual(poll_n["n"], 4)  # preflight + 1 reserved/scanning + 2 exhausted
                self.assertEqual(d1["run"]["status"], "stopped")
                self.assertEqual(d1["run"]["succeeded_count"], 1)
                self.assertEqual(d1["run"]["unknown_count"], 1)
                self.assertIn("余额不足", d1["run"]["error"])
                self.assertIn("2901", d1["run"]["error"])
                self.assertEqual(db.get_account(2)["one_stop_stage"], "balance_exhausted")

                # sync_run 在远端仍有 waiting_submission=2901 且余额为 0 时，不误判 failed 并返回 notice
                with patch.object(
                    sboai_upi,
                    "_http_request",
                    side_effect=lambda _s, m, p, **kw: (200, {"X-Export-Count": "1"}, "acc1@example.test\n")
                    if p.endswith("/success-emails")
                    else (200, {}, empty_snap),
                ):
                    sr = one_stop_service.sync_run(r1["id"])
                self.assertEqual(sr["still_unknown"], 1)
                self.assertEqual(sr["resolved_failed"], 0)
                self.assertIn("余额不足", sr.get("notice", ""))

    def test_daemon_thread_shutdown_and_bulk_recovery_multichunk(self):
        total = 1205  # spans 3 chunks of _BULK_CHUNK_SIZE=500
        rows = [
            {
                "id": i,
                "email": f"bulk{i}@example.test",
                "created_at": "2026-12-01T10:00:00",
                "current_plan_type": "free",
                "access_token": f"tok-{i}",
                "one_stop_status": "running",
                "one_stop_run_id": 1,
            }
            for i in range(1, total + 1)
        ]
        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            # 1) 确认批量恢复走单连接分批，而非 1205 次独立连接/事务
            with closing(one_stop_service._conn()) as conn, conn:
                conn.execute(
                    """INSERT INTO one_stop_runs(status, provider, payment_method, created_at, finished_at, payload)
                       VALUES ('running', 'sboai_upi', 'upi', '2026-12-18T12:00:00', NULL, ?)""",
                    (json.dumps({"id": 1, "status": "running", "provider": "sboai_upi", "total_count": total}),),
                )
                conn.executemany(
                    """INSERT INTO one_stop_items(run_id, account_id, email, status, stage, paid_at, updated_at)
                       VALUES (1, ?, ?, 'running', 'working', '', '2026-12-18T12:00:00')""",
                    [(i, f"bulk{i}@example.test") for i in range(1, total + 1)],
                )
            with patch.object(db, "_sqlite_conn", wraps=db._sqlite_conn) as conn_spy:
                recovered = one_stop_service.recover_interrupted_runs()
            self.assertEqual(recovered, 1)
            self.assertLessEqual(conn_spy.call_count, 5)
            self.assertEqual(db.get_account(1)["one_stop_status"], "result_unknown")
            self.assertEqual(db.get_account(total)["one_stop_status"], "result_unknown")

            # 2) 确认后台线程为 daemon=True，且 request_shutdown() 可立即唤醒退出并保留 running 交由下次恢复
            with db._LOCK, db._account_for_update(1) as row:
                row["one_stop_status"] = None
            entered = __import__("threading").Event()

            def fake_wait(self, seconds):
                entered.set()
                return self._control.stop_event.wait(5.0)

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "TEST-CDK"), \
                 patch.object(
                     sboai_upi,
                     "_http_request",
                     side_effect=lambda _s, m, p, **kw: (200, {"X-Export-Count": "0"}, "")
                     if p.endswith("/success-emails")
                     else (
                         (200, {}, {"ok": True, "pending": False, "import": {"status": "succeeded", "pending": False, "created": 1, "errors": []}})
                         if p.endswith("/imports")
                         else ((200, {}, {"ok": True}) if p.endswith("/work/start") else (200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))))
                     ),
                 ), \
                 patch.object(one_stop_service._RunContextImpl, "wait_interruptible", fake_wait):
                r, _ = one_stop_service.start_run(archived="0", eligibility="all", scope="selected", account_ids=[1])
                self.assertTrue(entered.wait(timeout=5))
                with one_stop_service._CONTROL_LOCK:
                    ctrl = one_stop_service._ACTIVE_CONTROLS.get(r["id"])
                    self.assertIsNotNone(ctrl)
                    self.assertTrue(ctrl.thread.daemon)
                    worker_thread = ctrl.thread
                self.assertEqual(one_stop_service.request_shutdown(), 1)
                worker_thread.join(timeout=5)
                self.assertFalse(worker_thread.is_alive())
                self.assertEqual(one_stop_service.get_run_detail(r["id"])["run"]["status"], "running")
                self.assertEqual(one_stop_service.recover_interrupted_runs(), 1)
                self.assertEqual(one_stop_service.get_run_detail(r["id"])["run"]["status"], "interrupted")

    def test_resume_run_legacy_checkpoint_skips_reimport_and_guards_cdk_and_balance(self):
        rows = [
            {"id": i, "email": f"res{i}@example.test", "created_at": "2026-12-01T10:00:00", "current_plan_type": "free", "access_token": f"tok-{i}"}
            for i in range(1, 5)
        ]
        rows[0]["one_stop_status"] = "succeeded"
        rows[0]["one_stop_run_id"] = 1
        rows[0]["one_stop_paid_at"] = "2026-12-18T12:00:30"
        rows[1]["one_stop_status"] = "result_unknown"
        rows[1]["one_stop_run_id"] = 1
        rows[2]["one_stop_status"] = "stopped"
        rows[2]["one_stop_run_id"] = 1
        rows[3]["one_stop_status"] = "stopped"
        rows[3]["one_stop_run_id"] = 1
        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            # 模拟 Run #1 旧格式 checkpoint（无 customer_id，仅 remote_summary.customer_id='23023287'）
            payload = {
                "id": 1,
                "status": "interrupted",
                "provider": "sboai_upi",
                "provider_label": "Rolls-bao UPI（upi.sboai.xyz）",
                "provider_options": {"api_version": "v2", "skip_remote_succeeded": True},
                "total_count": 4,
                "succeeded_count": 1,
                "unknown_count": 1,
                "canceled_count": 2,
                "abandoned_count": 1,
                "import_stats": {"created": 2, "requeued": 0, "duplicates": 0, "errors": 0},
                "remote_summary": {"customer_id": "23023287", "succeeded": 2, "failed": 0, "expired": 0, "waiting_count": 1, "in_flight_count": 1},
                "checkpoint": {
                    "api_version": "v2",
                    "start_state": "started",
                    "baseline_succeeded_count": 1,
                    "baseline_failed_count": 0,
                    "baseline_expired_count": 0,
                    "had_remote_inflight_before": False,
                    "chunks": [{"index": 0, "request_id": "os1-imp1-old", "account_ids": [1, 2], "emails": ["res1@example.test", "res2@example.test"], "state": "succeeded"}],
                },
                "error": "旧错误提示",
            }
            with closing(one_stop_service._conn()) as conn, conn:
                conn.execute(
                    """INSERT INTO one_stop_runs(status, provider, payment_method, created_at, finished_at, payload)
                       VALUES ('interrupted', 'sboai_upi', 'upi', '2026-12-18T12:00:00', '2026-12-18T12:01:00', ?)""",
                    (json.dumps(payload, ensure_ascii=False),),
                )
                conn.executemany(
                    """INSERT INTO one_stop_items(run_id, account_id, email, status, stage, paid_at, updated_at)
                       VALUES (1, ?, ?, ?, ?, ?, '2026-12-18T12:01:00')""",
                    [
                        (1, "res1@example.test", "succeeded", "succeeded", "2026-12-18T12:00:30"),
                        (2, "res2@example.test", "result_unknown", "balance_exhausted", ""),
                        (3, "res3@example.test", "canceled", "interrupted", ""),
                        (4, "res4@example.test", "canceled", "abandoned_unknown", ""),
                    ],
                )

            def _wait_terminal(rid: int):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    d = one_stop_service.get_run_detail(rid)
                    if d["run"]["status"] not in ("queued", "running"):
                        return d
                    time.sleep(0.03)
                raise AssertionError(f"run #{rid} did not finish")

            init_detail = one_stop_service.get_run_detail(1)
            self.assertNotIn("checkpoint", init_detail["run"])
            self.assertEqual(init_detail["run"]["baseline_counts"], {"succeeded": 1, "failed": 0, "expired": 0, "had_inflight_before": False})
            self.assertTrue(init_detail["run"]["can_resume"])
            self.assertTrue(init_detail["run"]["can_unlock_unknown"])

            # 1) 换了另一张 CDK（customer_id=99999999）：sync_run 与 resume_run 均拒跑，且绝不覆盖原 remote_summary.customer_id
            wrong_snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
            wrong_snap["customer_id"] = "99999999"
            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "WRONG-CDK"), \
                 patch.object(sboai_upi, "_http_request", return_value=(200, {}, wrong_snap)):
                with self.assertRaisesRegex(ValueError, "99999999"):
                    one_stop_service.sync_run(1)
                self.assertEqual(one_stop_service.get_run_detail(1)["run"]["remote_summary"]["customer_id"], "23023287")
                _, started = one_stop_service.resume_run(1)
                self.assertTrue(started)
                d_wrong = _wait_terminal(1)
                self.assertEqual(d_wrong["run"]["status"], "stopped")
                self.assertIn("99999999", d_wrong["run"]["error"])
                self.assertEqual(d_wrong["run"]["remote_summary"]["customer_id"], "23023287")
                self.assertEqual(d_wrong["run"]["unknown_count"], 1)
                # 二次点击仍被拒，不会被第一次覆盖绕过
                one_stop_service.resume_run(1)
                d_wrong2 = _wait_terminal(1)
                self.assertEqual(d_wrong2["run"]["status"], "stopped")
                self.assertIn("99999999", d_wrong2["run"]["error"])

            # 2) 同卡但余额仍为 0：拒跑且保留 result_unknown，不调 /imports / /work/start
            zero_snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
            zero_snap["balance"]["billing"]["available"] = "14"
            zero_snap["balance"]["billing"]["payableOrders"] = 0
            zero_snap["balance"]["billing"]["groups"][0]["payableOrders"] = 0
            zero_snap["summary"]["waiting_submission"] = 1
            seen_paths_zero = []

            def fake_zero(_s, method, path, **kw):
                seen_paths_zero.append((method, path))
                return 200, {}, zero_snap

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "OK-CDK"), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_zero):
                one_stop_service.resume_run(1)
                d_zero = _wait_terminal(1)
            self.assertEqual(d_zero["run"]["status"], "stopped")
            self.assertIn("余额仍不足", d_zero["run"]["error"])
            self.assertEqual(d_zero["run"]["unknown_count"], 1)
            self.assertFalse(any(p.endswith(("/imports", "/work/start")) for _, p in seen_paths_zero))

            # 3) 同卡已充值：仅导入未导入的 res3（绝不重导 res1/res2/res4），使用新 request_id 开工并合并 import_stats
            imported_tokens = []
            start_req_ids = []
            status_calls = {"n": 0}

            def fake_recharged(_s, method, path, json_body=None, **kw):
                if path.endswith("/imports"):
                    imported_tokens.extend(json_body.get("tokens") or [])
                    return 200, {}, {"ok": True, "pending": False, "import": {"status": "succeeded", "pending": False, "created": 1, "errors": []}}
                if path.endswith("/work/start"):
                    start_req_ids.append(json_body.get("request_id"))
                    return 200, {}, {"ok": True}
                if path.endswith("/success-emails"):
                    if start_req_ids:
                        return 200, {"X-Export-Count": "3"}, "res1@example.test\nres2@example.test\nres3@example.test\n"
                    return 200, {"X-Export-Count": "1"}, "res1@example.test\n"
                status_calls["n"] += 1
                snap = json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))
                snap["summary"]["waiting_submission"] = 1 if status_calls["n"] == 1 else 0
                snap["summary"]["succeeded"] = 2 if status_calls["n"] == 1 else 4
                return 200, {}, snap

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "OK-CDK"), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_recharged), \
                 patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False):
                one_stop_service.resume_run(1)
                d_ok = _wait_terminal(1)

            self.assertEqual(imported_tokens, ["tok-3"])
            self.assertEqual(len(start_req_ids), 1)
            self.assertTrue(start_req_ids[0].startswith("os1-res1-"))
            self.assertEqual(d_ok["run"]["status"], "completed")
            self.assertEqual(d_ok["run"]["error"], "")
            self.assertEqual(d_ok["run"]["succeeded_count"], 3)
            self.assertEqual(d_ok["run"]["canceled_count"], 1)
            self.assertEqual(d_ok["run"]["abandoned_count"], 1)
            self.assertEqual(d_ok["run"]["resume_count"], 4)
            self.assertEqual(d_ok["run"]["import_stats"]["created"], 3)
            self.assertEqual(db.get_account(2)["one_stop_status"], "succeeded")
            self.assertEqual(db.get_account(3)["one_stop_status"], "succeeded")
            self.assertEqual(db.get_account(4)["one_stop_status"], "stopped")

    def test_unlock_unknown_routes_sync_isolation_and_start_failed_resume(self):
        rows = [
            {"id": i, "email": f"u{i}@example.test", "created_at": "2026-12-01T10:00:00", "current_plan_type": "free", "access_token": f"tok-{i}"}
            for i in range(1, 4)
        ]
        rows[0]["one_stop_status"] = "result_unknown"
        rows[0]["one_stop_run_id"] = 1
        rows[1]["one_stop_status"] = "succeeded"
        rows[1]["one_stop_run_id"] = 1
        rows[1]["one_stop_paid_at"] = "2026-12-18T12:00:00"
        rows[2]["one_stop_status"] = "result_unknown"
        rows[2]["one_stop_run_id"] = 2
        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            p1 = {
                "id": 1, "status": "stopped", "provider": "sboai_upi", "provider_options": {"api_version": "v2"},
                "total_count": 2, "succeeded_count": 1, "unknown_count": 1, "canceled_count": 0,
                "checkpoint": {"customer_id": "23023287", "api_version": "v2", "chunks": [{"account_ids": [1, 2], "state": "succeeded"}]},
            }
            p2 = {
                "id": 2, "status": "failed", "provider": "sboai_upi", "provider_options": {"api_version": "v2"},
                "total_count": 1, "succeeded_count": 0, "unknown_count": 1, "canceled_count": 0,
                "checkpoint": {"customer_id": "23023287", "api_version": "v2", "start_state": "start_failed", "chunks": [{"account_ids": [3], "state": "succeeded"}]},
            }
            with closing(one_stop_service._conn()) as conn, conn:
                conn.execute(
                    "INSERT INTO one_stop_runs(status, provider, payment_method, created_at, finished_at, payload) VALUES ('stopped', 'sboai_upi', 'upi', '2026-12-18T12:00:00', '2026-12-18T12:01:00', ?)",
                    (json.dumps(p1),),
                )
                conn.execute(
                    "INSERT INTO one_stop_runs(status, provider, payment_method, created_at, finished_at, payload) VALUES ('failed', 'sboai_upi', 'upi', '2026-12-18T12:02:00', '2026-12-18T12:03:00', ?)",
                    (json.dumps(p2),),
                )
                conn.executemany(
                    "INSERT INTO one_stop_items(run_id, account_id, email, status, stage, paid_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, '2026-12-18T12:01:00')",
                    [
                        (1, 1, "u1@example.test", "result_unknown", "balance_exhausted", ""),
                        (1, 2, "u2@example.test", "succeeded", "succeeded", "2026-12-18T12:00:00"),
                        (2, 3, "u3@example.test", "result_unknown", "start_unconfirmed", ""),
                    ],
                )

            app = create_app(auth_code="os-resume-test")
            client = app.test_client()
            hdrs = {"X-Auth-Code": "os-resume-test", "Accept-Encoding": "identity"}

            # 1) 正在 sync 时拒绝 resume / unlock
            one_stop_service._SYNCING_RUNS.add(1)
            try:
                self.assertEqual(client.post("/api/one-stop/runs/1/unlock-unknown", headers=hdrs).status_code, 400)
                self.assertEqual(client.post("/api/one-stop/runs/1/resume", headers=hdrs).status_code, 400)
            finally:
                one_stop_service._SYNCING_RUNS.discard(1)

            # 2) 解锁待核对：标为 canceled(abandoned_unknown)、解锁账号、不可再 resume、preview 可立即选中
            ur = client.post("/api/one-stop/runs/1/unlock-unknown", headers=hdrs)
            self.assertEqual(ur.status_code, 200)
            ub = ur.get_json()
            self.assertEqual(ub["unlocked_count"], 1)
            self.assertFalse(ub["run"]["can_resume"])
            self.assertFalse(ub["run"]["can_unlock_unknown"])
            self.assertEqual(db.get_account(1)["one_stop_status"], "stopped")
            self.assertEqual(db.get_account(1)["one_stop_stage"], "abandoned_unknown")
            self.assertEqual(db.get_account(2)["one_stop_status"], "succeeded")
            self.assertEqual(client.post("/api/one-stop/runs/1/resume", headers=hdrs).status_code, 400)
            self.assertEqual(one_stop_service.preview_run(archived="0", eligibility="all", scope="selected", account_ids=[1])["total_count"], 1)

            # 3) 解锁后即使 u1 出现在 /success-emails，sync_run 也不误标记，且保留解锁提示 error
            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "OK-CDK"), \
                 patch.object(
                     sboai_upi,
                     "_http_request",
                     side_effect=lambda _s, m, p, **kw: (200, {"X-Export-Count": "2"}, "u1@example.test\nu2@example.test\n")
                     if p.endswith("/success-emails")
                     else (200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))),
                 ):
                sr = one_stop_service.sync_run(1)
            self.assertEqual(sr["newly_succeeded"], 0)
            self.assertEqual(db.get_account(1)["one_stop_status"], "stopped")
            self.assertIn("已放弃并解锁", sr["run"]["error"])

            # 4) Run #2 start_state='start_failed' 且 waiting_count=0 时，resume 仍必须调用 /work/start
            started_calls = []

            def fake_start_failed_resume(_s, method, path, json_body=None, **kw):
                if path.endswith("/work/start"):
                    started_calls.append(json_body.get("request_id"))
                    return 200, {}, {"ok": True}
                if path.endswith("/success-emails"):
                    return 200, {"X-Export-Count": "1"}, "u3@example.test\n" if started_calls else ""
                return 200, {}, json.loads(json.dumps(REAL_V2_STATUS_SAMPLE))

            with patch.object(one_stop_cfg, "ONE_STOP_SBOAI_UPI_CDK", "OK-CDK"), \
                 patch.object(sboai_upi, "_http_request", side_effect=fake_start_failed_resume), \
                 patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False):
                rr = client.post("/api/one-stop/runs/2/resume", headers=hdrs)
                self.assertEqual(rr.status_code, 202)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    d2 = one_stop_service.get_run_detail(2)
                    if d2["run"]["status"] not in ("queued", "running"):
                        break
                    time.sleep(0.03)
            self.assertEqual(len(started_calls), 1)
            self.assertEqual(d2["run"]["status"], "completed")
            self.assertEqual(d2["run"]["succeeded_count"], 1)


if __name__ == "__main__":
    unittest.main()
