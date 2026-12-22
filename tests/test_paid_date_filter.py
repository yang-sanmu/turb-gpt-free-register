# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from core import account_inspection_service, db, paid_date_filter_ext as ext
from webui.app import create_app


def _to_local_str(utc_iso: str) -> str:
    dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
    return dt.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")


def _local_iso_to_utc_iso(local_iso: str) -> str:
    local_tz = datetime.now().astimezone().tzinfo
    dt = datetime.fromisoformat(local_iso).replace(tzinfo=local_tz)
    return dt.astimezone(timezone.utc).isoformat()


class PaidDateFilterUnitTests(unittest.TestCase):
    def test_billing_cycle_periods_and_fallbacks(self):
        # 1) monthly: plan_renews_at UTC -> subtract 1 month in UTC -> convert to local
        renews_utc = _local_iso_to_utc_iso("2027-01-13T22:45:47")
        paid_at, src = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "billing_period": "monthly",
            "plan_renews_at": renews_utc,
            "plan_expires_at": _local_iso_to_utc_iso("2027-01-14T04:45:47"),
            "extract_link_status": "success",
            "extract_link_completed_at": "2026-12-13T21:23:37",
        })
        self.assertEqual(src, "billing_cycle")
        self.assertEqual(paid_at, "2026-12-13T22:45:47")

        # 2) yearly
        paid_at, src = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "billing_period": "yearly",
            "plan_renews_at": _local_iso_to_utc_iso("2027-12-10T09:15:00"),
        })
        self.assertEqual(src, "billing_cycle")
        self.assertEqual(paid_at, "2026-12-10T09:15:00")

        # 3) quarterly & weekly
        paid_q, _ = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "billing_period": "quarterly",
            "plan_renews_at": _local_iso_to_utc_iso("2027-03-10T10:00:00"),
        })
        self.assertEqual(paid_q, "2026-12-10T10:00:00")

        paid_w, _ = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "billing_period": "weekly",
            "plan_renews_at": _local_iso_to_utc_iso("2026-12-17T08:00:00"),
        })
        self.assertEqual(paid_w, "2026-12-10T08:00:00")

        # 4) month-end clamping (March 31 - 1 month => Feb 28 in non-leap year 2027)
        paid_clamp, _ = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "billing_period": "monthly",
            "plan_renews_at": "2027-03-31T12:00:00+00:00",
        })
        self.assertEqual(paid_clamp, _to_local_str("2027-02-28T12:00:00+00:00"))

        # 5) cancels_at fallback when renews_at is absent
        paid_cancel, src = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "billing_period": "monthly",
            "plan_cancels_at": _local_iso_to_utc_iso("2027-01-09T11:20:30"),
        })
        self.assertEqual(src, "billing_cycle")
        self.assertEqual(paid_cancel, "2026-12-09T11:20:30")

        # 6) plan_expires_at (-6h grace period) fallback when renews_at & cancels_at are absent
        paid_exp, src = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "billing_period": "monthly",
            "plan_expires_at": _local_iso_to_utc_iso("2027-01-10T06:30:00"),
        })
        self.assertEqual(src, "billing_cycle")
        self.assertEqual(paid_exp, "2026-12-10T00:30:00")

        # 7) bare session expires_at must NEVER be used as subscription expiry
        paid_sess, src = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "billing_period": "monthly",
            "expires_at": "2027-03-13T14:48:10.483Z",
        })
        self.assertIsNone(paid_sess)
        self.assertIsNone(src)

    def test_extract_link_fallback_and_old_rule_exclusivity(self):
        # Fallback to extract_link_last_success_at even if latest extract attempt failed
        paid_at, src = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "extract_link_status": "failed",
            "extract_link_ok": False,
            "extract_link_completed_at": "2026-12-14T10:00:00",
            "extract_link_last_success_at": "2026-12-11T15:00:00",
        })
        self.assertEqual(src, "extract_link")
        self.assertEqual(paid_at, "2026-12-11T15:00:00")

        # Legacy fallback when extract_link_status == 'success'
        paid_legacy, src = ext.compute_account_paid_time({
            "current_plan_type": "plus",
            "extract_link_status": "success",
            "extract_link_completed_at": "2026-12-11T16:00:00",
        })
        self.assertEqual(src, "extract_link")
        self.assertEqual(paid_legacy, "2026-12-11T16:00:00")

        # Failed extract without last_success must NOT be treated as payment time
        self.assertEqual(
            ext.compute_account_paid_time({
                "current_plan_type": "plus",
                "extract_link_status": "failed",
                "extract_link_completed_at": "2026-12-11T16:00:00",
            }),
            (None, None),
        )

        # Free account with successful extract is NOT paid
        self.assertEqual(
            ext.compute_account_paid_time({
                "current_plan_type": "free",
                "extract_link_status": "success",
                "extract_link_completed_at": "2026-12-13T21:00:00",
            }),
            (None, None),
        )

        # Non-plus plans follow the old "已开通套餐" rule (plus only)
        for plan in ("pro", "go", "team", "business", "free(可Plus试用)"):
            self.assertEqual(
                ext.compute_account_paid_time({
                    "current_plan_type": plan,
                    "billing_period": "monthly",
                    "plan_renews_at": _local_iso_to_utc_iso("2027-01-13T10:00:00"),
                }),
                (None, None),
            )


class PaidDateFilterDbAndApiTests(unittest.TestCase):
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
        return td, patcher, p_ready, p_path

    def _fixture_rows(self) -> list[dict]:
        return [
            {
                "id": 1,
                "email": "plus-dec08@example.test",
                "created_at": "2026-11-01T10:00:00",
                "current_plan_type": "plus",
                "billing_period": "monthly",
                "plan_renews_at": _local_iso_to_utc_iso("2027-01-08T13:51:58"),
                "extract_link_status": "success",
                "extract_link_completed_at": "2026-12-08T13:21:38",
                "access_token": "tok-1",
            },
            {
                "id": 2,
                "email": "plus-dec10-expires@example.test",
                "created_at": "2026-11-02T10:00:00",
                "current_plan_type": "plus",
                "billing_period": "monthly",
                "plan_expires_at": _local_iso_to_utc_iso("2027-01-10T15:00:00"),
                "access_token": "tok-2",
            },
            {
                "id": 3,
                "email": "plus-dec11-extract@example.test",
                "created_at": "2026-11-03T10:00:00",
                "current_plan_type": "plus",
                "extract_link_status": "success",
                "extract_link_completed_at": "2026-12-11T18:30:00",
                "access_token": "tok-3",
            },
            {
                "id": 4,
                "email": "plus-dec14-early@example.test",
                "created_at": "2026-11-04T10:00:00",
                "current_plan_type": "plus",
                "billing_period": "monthly",
                # Local 00:30 on Dec 14 (which is Dec 13 in UTC for UTC+8)
                "plan_renews_at": _local_iso_to_utc_iso("2027-01-14T00:30:00"),
                "access_token": "tok-4",
            },
            {
                "id": 5,
                "email": "plus-unknown-time@example.test",
                "created_at": "2026-11-05T10:00:00",
                "current_plan_type": "plus",
                "extract_link_status": "failed",
                "extract_link_completed_at": "2026-12-13T10:00:00",
                "access_token": "tok-5",
            },
            {
                "id": 6,
                "email": "free-extracted@example.test",
                "created_at": "2026-11-06T10:00:00",
                "current_plan_type": "free",
                "extract_link_status": "success",
                "extract_link_completed_at": "2026-12-13T10:00:00",
                "access_token": "tok-6",
            },
            {
                "id": 7,
                "email": "pro-dec13@example.test",
                "created_at": "2026-11-07T10:00:00",
                "current_plan_type": "pro",
                "billing_period": "monthly",
                "plan_renews_at": _local_iso_to_utc_iso("2027-01-13T12:00:00"),
                "access_token": "tok-7",
            },
        ]

    def test_db_range_queries_and_python_parity(self):
        rows = self._fixture_rows()
        td, patcher, p_ready, p_path = self._isolated_db(rows)
        with td, patcher, p_ready, p_path:
            cases = [
                ("2026-12-08", None, [4, 3, 2, 1]),
                ("2026-12-10", None, [4, 3, 2]),
                ("2026-12-10", "2026-12-11", [3, 2]),
                ("2026-12-14", "2026-12-14", [4]),
                (None, "2026-12-10", [2, 1]),
                ("2026-12-15", None, []),
            ]
            for paid_from, paid_to, expected_ids in cases:
                with self.subTest(paid_from=paid_from, paid_to=paid_to):
                    # Direct call without plan_filter still enforces old plus rule
                    page = db.list_accounts_page(limit=50, paid_from=paid_from, paid_to=paid_to)
                    self.assertEqual([item["id"] for item in page["items"]], expected_ids)
                    self.assertEqual(page["total"], len(expected_ids))

                    # Non-paged list_accounts agrees
                    flat = db.list_accounts(limit=50, paid_from=paid_from, paid_to=paid_to)
                    self.assertEqual([item["id"] for item in flat], expected_ids)

                    # Plan check status snapshot agrees and carries plan_paid_at
                    snap = db.list_account_plan_check_statuses(limit=50, paid_from=paid_from, paid_to=paid_to)
                    self.assertEqual([item["id"] for item in snap["items"]], expected_ids)
                    self.assertEqual(snap["total"], len(expected_ids))
                    for item in snap["items"]:
                        self.assertTrue(item.get("plan_paid_at"))
                        self.assertIn(item.get("plan_paid_at_source"), ("billing_cycle", "extract_link"))

                    # Python parity check
                    py_ids = sorted(
                        [r["id"] for r in rows if ext.account_matches_paid_date_filter(r, paid_from, paid_to)],
                        reverse=True,
                    )
                    self.assertEqual(py_ids, expected_ids)

            # Mutually exclusive plan=free + paid_from yields empty
            free_paid = db.list_accounts_page(limit=50, plan_filter="free", paid_from="2026-12-08")
            self.assertEqual(free_paid["items"], [])
            self.assertEqual(free_paid["total"], 0)

    def test_extract_link_last_success_preserved_across_retry_and_failure(self):
        td, patcher, p_ready, p_path = self._isolated_db([
            {"id": 10, "email": "retry-ext@example.test", "current_plan_type": "plus"},
        ])
        with td, patcher, p_ready, p_path:
            with patch.object(db, "_now", return_value="2026-12-10T11:00:00"):
                self.assertTrue(db.claim_account_extract(10))
                self.assertTrue(db.update_account_extract(10, {"ok": True, "status": "success", "result": {"long_url": "https://pay.test/1"}}))
            acc = db.get_account(10)
            self.assertEqual(acc["extract_link_last_success_at"], "2026-12-10T11:00:00")
            self.assertEqual(acc["plan_paid_at"], "2026-12-10T11:00:00")
            self.assertEqual(acc["plan_paid_at_source"], "extract_link")

            # Re-claim & fail must NOT overwrite extract_link_last_success_at
            with patch.object(db, "_now", return_value="2026-12-12T15:00:00"):
                self.assertTrue(db.claim_account_extract(10))
                self.assertTrue(db.update_account_extract(10, {"ok": False, "status": "failed", "error": "timeout"}))
            acc_after_fail = db.get_account(10)
            self.assertEqual(acc_after_fail["extract_link_status"], "failed")
            self.assertEqual(acc_after_fail["extract_link_completed_at"], "2026-12-12T15:00:00")
            self.assertEqual(acc_after_fail["extract_link_last_success_at"], "2026-12-10T11:00:00")
            self.assertEqual(acc_after_fail["plan_paid_at"], "2026-12-10T11:00:00")

            # A subsequent success updates extract_link_last_success_at to the latest success
            with patch.object(db, "_now", return_value="2026-12-13T09:30:00"):
                self.assertTrue(db.claim_account_extract(10))
                self.assertTrue(db.update_account_extract(10, {"ok": True, "status": "success", "result": {"long_url": "https://pay.test/2"}}))
            acc_second = db.get_account(10)
            self.assertEqual(acc_second["extract_link_last_success_at"], "2026-12-13T09:30:00")
            self.assertEqual(acc_second["plan_paid_at"], "2026-12-13T09:30:00")

    def test_webui_api_and_inspection_preview(self):
        td, patcher, p_ready, p_path = self._isolated_db(self._fixture_rows())
        with td, patcher, p_ready, p_path:
            app = create_app(auth_code="paid-test")
            client = app.test_client()
            headers = {"X-Auth-Code": "paid-test", "Accept-Encoding": "identity"}

            resp = client.get(
                "/api/accounts?paged=1&page=1&page_size=20&plan=plus&paid_from=2026-12-10&paid_to=2026-12-11",
                headers=headers,
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertEqual([item["id"] for item in body["items"]], [3, 2])
            self.assertEqual(body["total"], 2)
            by_id = {item["id"]: item for item in body["items"]}
            self.assertEqual(by_id[2]["plan_paid_at"], "2026-12-10T09:00:00")
            self.assertEqual(by_id[2]["plan_paid_at_source"], "billing_cycle")
            self.assertEqual(by_id[3]["plan_paid_at"], "2026-12-11T18:30:00")
            self.assertEqual(by_id[3]["plan_paid_at_source"], "extract_link")

            snap_resp = client.get(
                "/api/accounts/plan-check-status?page=1&page_size=20&plan=plus&paid_from=2026-12-10&paid_to=2026-12-11",
                headers=headers,
            )
            self.assertEqual(snap_resp.status_code, 200)
            snap = snap_resp.get_json()
            self.assertEqual([item["id"] for item in snap["items"]], [3, 2])
            self.assertEqual(snap["total"], 2)
            self.assertEqual(snap["items"][0]["plan_paid_at"], "2026-12-11T18:30:00")

            # Inspection preview with scope='filtered' supports paid_from / paid_to
            preview_resp = client.post(
                "/api/accounts/inspections/preview",
                json={
                    "mode": "plan",
                    "scope": "filtered",
                    "filters": {"plan": "plus", "paid_from": "2026-12-10", "paid_to": "2026-12-14"},
                },
                headers=headers,
            )
            self.assertEqual(preview_resp.status_code, 200)
            self.assertEqual(preview_resp.get_json()["total_count"], 3)

            # Service direct call
            direct = account_inspection_service.preview_inspection(
                mode="plan",
                scope="filtered",
                filters={"paid_from": "2026-12-14", "paid_to": "2026-12-14"},
            )
            self.assertEqual(direct["total_count"], 1)

            # Unknown filter keys are still rejected
            bad_resp = client.post(
                "/api/accounts/inspections/preview",
                json={"mode": "plan", "scope": "filtered", "filters": {"paid_bad": "2026-12-10"}},
                headers=headers,
            )
            self.assertEqual(bad_resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
