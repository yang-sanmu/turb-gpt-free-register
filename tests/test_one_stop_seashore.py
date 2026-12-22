# -*- coding: utf-8 -*-
"""Seashore 一条龙（seashore.lol）子渠道、远端控制与 WebUI 路由完整单元与集成测试。"""
from __future__ import annotations

import base64
import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from config import one_stop as one_stop_cfg
from core import batch_extract_link_service, db, one_stop_providers, one_stop_service
from core.one_stop_providers import seashore_upi
from webui import config_editor
from webui.app import create_app


def _make_jwt(email: str, *, exp_offset: int = 3600) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload_obj = {
        "exp": int(time.time()) + exp_offset,
        "https://api.openai.com/profile": {"email": email},
    }
    payload = base64.urlsafe_b64encode(json.dumps(payload_obj).encode()).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(b"sig-placeholder").rstrip(b"=").decode()
    return f"{header}.{payload}.{sig}"


SAMPLE_ME = {
    "code": "YTL-TEST-1111-2222-3333",
    "kind": "onestop",
    "uses_total": 100,
    "uses_used": 10,
    "uses_held": 2,
    "uses_consumed": 8,
    "remaining_uses": 90,
}

SAMPLE_CHAIN_RATES = {
    "window_1h": {
        "success": 120,
        "total_submitted": 800,
        "effective_total": 620,
        "gross_rate_pct": 15.0,
        "effective_rate_pct": 19.35,
    },
    "window_24h": {
        "success": 2400,
        "total_submitted": 15000,
        "effective_total": 12000,
        "gross_rate_pct": 16.0,
        "effective_rate_pct": 20.0,
    },
    "updated_at": 1796190600,
}


class SeashoreUnitTests(unittest.TestCase):
    def test_registry_and_config_editor(self):
        names = [p["name"] for p in one_stop_providers.list_providers()]
        self.assertIn("sboai_upi", names)
        self.assertIn("seashore_upi", names)
        prov = one_stop_providers.get_provider("seashore_upi")
        self.assertTrue(prov.supports_remote_stop)
        self.assertTrue(prov.supports_resume)
        self.assertTrue(prov.supports_sync)

        fields = [f for f in config_editor.EDITABLE_FIELDS if f["group"] == "一条龙"]
        keys = {f["key"] for f in fields}
        self.assertIn("ONE_STOP_SEASHORE_UPI_API_BASE", keys)
        self.assertIn("ONE_STOP_SEASHORE_UPI_CDK", keys)
        self.assertIn("ONE_STOP_SEASHORE_UPI_SUBMIT_MODE", keys)
        cdk_field = next(f for f in fields if f["key"] == "ONE_STOP_SEASHORE_UPI_CDK")
        self.assertTrue(cdk_field.get("secret"))
        self.assertEqual(cdk_field.get("storage"), "env")
        prov_field = next(f for f in fields if f["key"] == "ONE_STOP_PROVIDER")
        choice_vals = {c["value"] for c in prov_field["choices"]}
        self.assertIn("seashore_upi", choice_vals)

    def test_base_url_cdk_and_jwt_validation(self):
        self.assertEqual(
            seashore_upi._normalize_base_url("https://seashore.lol"),
            "https://seashore.lol/api/publisher",
        )
        self.assertEqual(
            seashore_upi._normalize_base_url("https://seashore.lol/api/publisher/"),
            "https://seashore.lol/api/publisher",
        )
        with self.assertRaises(ValueError):
            seashore_upi._normalize_base_url("ftp://seashore.lol")
        with self.assertRaises(ValueError):
            seashore_upi._configured_cdk("PBK-1111-2222-3333-4444")

        valid_jwt = _make_jwt("alice@example.com", exp_offset=3600)
        ok, code, reason, email = seashore_upi._inspect_jwt_local(valid_jwt)
        self.assertTrue(ok)
        self.assertEqual(code, "")
        self.assertEqual(email, "alice@example.com")

        expired_jwt = _make_jwt("bob@example.com", exp_offset=-120)
        ok2, code2, _, _ = seashore_upi._inspect_jwt_local(expired_jwt)
        self.assertFalse(ok2)
        self.assertEqual(code2, "EXPIRED_AT")

        ok3, code3, _, _ = seashore_upi._inspect_jwt_local("not-a-jwt----bad")
        self.assertFalse(ok3)
        self.assertEqual(code3, "INVALID_AT")

    def test_error_formatting_and_normalization(self):
        self.assertIn("04:00", seashore_upi._format_api_error(403, "outside_submit_window", ""))
        self.assertIn("YTL-", seashore_upi._format_api_error(403, "cdk_kind_mismatch", ""))
        self.assertIn("活跃批次", seashore_upi._format_api_error(409, "batch_already_active", ""))
        self.assertIn("5000", seashore_upi._format_api_error(429, "queue_full", ""))

        ov = {
            "pool": {"available_count": 320, "max_cap": 100000},
            "active_batch": {
                "id": 42,
                "note": "batch-test",
                "target_count": 50,
                "status": "running",
                "pause_reason": "",
                "dispatched_at_count": 120,
                "paid_count": 20,
                "paying_count": 4,
                "pay_failed_count": 2,
                "chain_queued": 60,
                "chain_running": 8,
                "chain_failed": 26,
                "quota_remaining": 26,
                "created_at": 1796190000,
                "updated_at": 1796190600,
                "finished_at": 0,
            },
            "batches": [],
            "cdk_remaining": 80,
            "chain_rates": SAMPLE_CHAIN_RATES,
        }
        bal = seashore_upi.normalize_balance(SAMPLE_ME, ov)
        self.assertEqual(bal["payable_orders"], 80)
        self.assertEqual(bal["pool_available"], 320)
        self.assertIn("剩余 80 次", bal["display_text"])
        self.assertIn("AT 池 320 / 100000", bal["display_text"])

        summary = seashore_upi.normalize_batch_summary(ov, batch_id=42)
        self.assertEqual(summary["in_flight_count"], 60 + 8 + 4)
        self.assertEqual(summary["active_processing_count"], 8 + 4)
        self.assertEqual(summary["progress"]["done"], 20)
        self.assertEqual(summary["progress"]["total"], 50)
        self.assertEqual(summary["progress"]["pct"], 40)
        self.assertEqual(summary["chain_rates"]["window_1h"]["effective_rate_pct"], 19.35)
        self.assertEqual(len(summary["stage_items"]), 7)


class SeashoreEndToEndTests(unittest.TestCase):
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
            _SQLITE_READY=False,
            _SQLITE_READY_PATH=None,
        )
        patcher.start()
        one_stop_service._reset_schema_cache()
        batch_extract_link_service._reset_schema_cache()
        def _cleanup_threads():
            one_stop_service.request_shutdown()
            with one_stop_service._CONTROL_LOCK:
                ctrls = list(one_stop_service._ACTIVE_CONTROLS.values())
            for ctrl in ctrls:
                if ctrl.thread and ctrl.thread.is_alive():
                    ctrl.thread.join(timeout=3.0)

        self.addCleanup(td.cleanup)
        self.addCleanup(batch_extract_link_service._reset_schema_cache)
        self.addCleanup(one_stop_service._reset_schema_cache)
        self.addCleanup(patcher.stop)
        self.addCleanup(_cleanup_threads)
        return root

    def _wait_terminal(self, run_id: int, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            detail = one_stop_service.get_run_detail(run_id)
            assert detail is not None
            if detail["run"]["status"] not in ("queued", "running"):
                return detail
            time.sleep(0.05)
        self.fail(f"run #{run_id} did not finish within {timeout}s")

    def test_batch_mode_full_flow_with_auto_target_paid_at_and_failed_reasons(self):
        t_valid_1 = _make_jwt("paid1@example.com")
        t_valid_2 = _make_jwt("fail2@example.com")
        t_valid_3 = _make_jwt("leftover3@example.com")
        t_expired_4 = _make_jwt("expired4@example.com", exp_offset=-300)
        self._isolated_db([
            {"id": 1, "email": "paid1@example.com", "access_token": t_valid_1, "current_plan_type": "free"},
            {"id": 2, "email": "fail2@example.com", "access_token": t_valid_2, "current_plan_type": "free"},
            {"id": 3, "email": "leftover3@example.com", "access_token": t_valid_3, "current_plan_type": "free"},
            {"id": 4, "email": "expired4@example.com", "access_token": t_expired_4, "current_plan_type": "free"},
        ])

        now_ts = int(time.time())
        paid_unix = now_ts + 5
        expected_paid_iso = datetime.fromtimestamp(paid_unix).isoformat(timespec="seconds")
        calls: list[tuple[str, str, dict | None]] = []
        ov_calls = {"n": 0}

        def fake_http(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            calls.append((method, path, json_body))
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME, remaining_uses=2)
            if path == "/onestop/at-pool/clear":
                return 200, {}, {"cleared": 5}
            if path == "/onestop/at-pool/import":
                return 200, {}, {
                    "inserted": len((json_body or {}).get("tokens") or []),
                    "duplicates": 0,
                    "invalid": 0,
                    "expired": 0,
                    "unsupported_domain": 0,
                    "capped": 0,
                    "available_count": 3,
                    "max_cap": 100000,
                }
            if path == "/onestop/batches" and method == "POST":
                # 未填 target_count 时应自动计算 min(tracked=3, cdk_remaining=2) = 2
                self.assertEqual(json_body["target_count"], 2)
                return 200, {}, {
                    "id": 77,
                    "note": json_body.get("note", ""),
                    "target_count": 2,
                    "status": "running",
                    "pause_reason": "",
                    "dispatched_at_count": 3,
                    "paid_count": 0,
                    "paying_count": 1,
                    "pay_failed_count": 0,
                    "chain_queued": 2,
                    "chain_running": 0,
                    "chain_failed": 0,
                    "quota_remaining": 2,
                    "created_at": now_ts,
                    "updated_at": now_ts,
                    "finished_at": 0,
                }
            if path.startswith("/onestop/overview"):
                ov_calls["n"] += 1
                if ov_calls["n"] <= 1:
                    return 200, {}, {
                        "pool": {"available_count": 5, "max_cap": 100000},
                        "active_batch": None,
                        "batches": [],
                        "cdk_remaining": 2,
                        "chain_rates": SAMPLE_CHAIN_RATES,
                    }
                # 建批后的首次快照与轮询：快速进入 completed 且在途为 0
                status = "running" if ov_calls["n"] == 2 else "completed"
                batch_obj = {
                    "id": 77,
                    "note": "batch-auto",
                    "target_count": 2,
                    "status": status,
                    "pause_reason": "",
                    "dispatched_at_count": 2,
                    "paid_count": 1,
                    "paying_count": 0,
                    "pay_failed_count": 0,
                    "chain_queued": 0,
                    "chain_running": 0,
                    "chain_failed": 1,
                    "quota_remaining": 0,
                    "created_at": now_ts,
                    "updated_at": now_ts + 10,
                    "finished_at": now_ts + 10 if status == "completed" else 0,
                }
                return 200, {}, {
                    "pool": {"available_count": 1, "max_cap": 100000},
                    "active_batch": batch_obj if status == "running" else None,
                    "batches": [batch_obj],
                    "cdk_remaining": 1,
                    "chain_rates": SAMPLE_CHAIN_RATES,
                }
            if path == "/onestop/batches/77/paid-emails":
                return 200, {}, {
                    "emails": ["paid1@example.com"],
                    "items": [{"email": "paid1@example.com", "paid_at": paid_unix}],
                }
            if path.startswith("/onestop/tasks?bucket=chain_failed1"):
                return 200, {}, {
                    "tasks": [
                        {
                            "id": 502,
                            "email": "fail2@example.com",
                            "status": "chain_failed_1",
                            "failed_stage": "chain",
                            "failed_reason": "账号不符合活动资格",
                            "created_at": now_ts + 1,
                            "updated_at": now_ts + 2,
                        }
                    ]
                }
            if path.startswith("/onestop/tasks"):
                return 200, {}, {"tasks": []}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-TEST-1111-2222-3333"),
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_POLL_INTERVAL", 3),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http),
            patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False),
        ):
            run, created = one_stop_service.start_run(
                provider="seashore_upi",
                provider_options={
                    "submit_mode": "batch",
                    "note": "batch-auto",
                    "clear_pool_before_import": True,
                },
            )
            self.assertTrue(created)
            detail = self._wait_terminal(run["id"])

        self.assertEqual(detail["run"]["status"], "completed")
        self.assertEqual(detail["run"]["succeeded_count"], 1)
        # 2 个失败：expired4（本地 JWT 预检）+ fail2（远端 chain_failed_1 带中文原因）
        self.assertEqual(detail["run"]["failed_count"], 2)
        # 1 个取消：leftover3（批次达标退回 AT 池）
        self.assertEqual(detail["run"]["canceled_count"], 1)

        # 验证清池接口被调用且在导入前
        paths = [p for _, p, _ in calls]
        self.assertIn("/onestop/at-pool/clear", paths)
        self.assertLess(paths.index("/onestop/at-pool/clear"), paths.index("/onestop/at-pool/import"))

        # 验证精准 paid_at 写回且绝不伪造 current_plan_type
        acc1 = db.get_account(1)
        self.assertEqual(acc1["one_stop_paid_at"], expected_paid_iso)
        self.assertEqual(acc1["current_plan_type"], "free")
        self.assertEqual(acc1["one_stop_provider"], "seashore_upi")

        # 验证失败原因已回填
        failed_by_email = {it["email"]: it for it in detail["failed"]}
        self.assertIn("账号不符合活动资格", failed_by_email["fail2@example.com"]["error"])
        self.assertEqual(failed_by_email["fail2@example.com"]["stage"], "chain_failed")
        self.assertEqual(failed_by_email["fail2@example.com"]["remote_task_id"], "502")
        self.assertEqual(failed_by_email["expired4@example.com"]["stage"], "preflight")

        # 批次已 completed 且无待核对项，can_remote_end 与 can_resume 应为 False
        self.assertFalse(detail["run"]["can_remote_end"])
        self.assertFalse(detail["run"]["can_resume"])

    def test_batch_pause_resume_end_and_cdk_fingerprint_guard(self):
        t1 = _make_jwt("u1@example.com")
        t2 = _make_jwt("u2@example.com")
        self._isolated_db([
            {"id": 1, "email": "u1@example.com", "access_token": t1, "current_plan_type": "free"},
            {"id": 2, "email": "u2@example.com", "access_token": t2, "current_plan_type": "free"},
        ])

        now_ts = int(time.time())
        state = {"batch_status": "running", "pause_reason": "", "paid": [], "clear_calls": 0, "resume_calls": 0, "end_calls": 0}

        def fake_http(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME, remaining_uses=10)
            if path == "/onestop/at-pool/clear":
                state["clear_calls"] += 1
                return 200, {}, {"cleared": 0}
            if path == "/onestop/at-pool/import":
                return 200, {}, {"inserted": 2, "duplicates": 0, "invalid": 0, "expired": 0, "unsupported_domain": 0, "capped": 0, "available_count": 2, "max_cap": 100000}
            if path == "/onestop/batches" and method == "POST":
                state["batch_status"] = "paused"
                state["pause_reason"] = "cdk_empty"
                return 200, {}, {
                    "id": 88, "note": "p-test", "target_count": 2, "status": "running",
                    "pause_reason": "", "dispatched_at_count": 2, "paid_count": 0,
                    "paying_count": 0, "pay_failed_count": 0, "chain_queued": 2,
                    "chain_running": 0, "chain_failed": 0, "quota_remaining": 2,
                    "created_at": now_ts, "updated_at": now_ts, "finished_at": 0,
                }
            if path == "/onestop/batches/88/resume":
                state["resume_calls"] += 1
                state["batch_status"] = "paused"
                state["pause_reason"] = "manual"
                return 200, {}, {
                    "id": 88, "note": "p-test", "target_count": 2, "status": "paused",
                    "pause_reason": "manual", "dispatched_at_count": 2, "paid_count": 1,
                    "paying_count": 0, "pay_failed_count": 0, "chain_queued": 1,
                    "chain_running": 0, "chain_failed": 0, "quota_remaining": 1,
                    "created_at": now_ts, "updated_at": now_ts + 5, "finished_at": 0,
                }
            if path == "/onestop/batches/88/end":
                state["end_calls"] += 1
                state["batch_status"] = "ended"
                state["pause_reason"] = ""
                return 200, {}, {
                    "id": 88, "note": "p-test", "target_count": 2, "status": "ended",
                    "pause_reason": "", "dispatched_at_count": 2, "paid_count": 1,
                    "paying_count": 0, "pay_failed_count": 0, "chain_queued": 0,
                    "chain_running": 0, "chain_failed": 0, "quota_remaining": 1,
                    "created_at": now_ts, "updated_at": now_ts + 10, "finished_at": now_ts + 10,
                }
            if path.startswith("/onestop/overview"):
                b = None
                if state["batch_status"] != "none":
                    b = {
                        "id": 88, "note": "p-test", "target_count": 2, "status": state["batch_status"],
                        "pause_reason": state["pause_reason"], "dispatched_at_count": 2,
                        "paid_count": len(state["paid"]), "paying_count": 0, "pay_failed_count": 0,
                        "chain_queued": 0 if state["batch_status"] == "ended" else 1,
                        "chain_running": 0, "chain_failed": 0, "quota_remaining": 2 - len(state["paid"]),
                        "created_at": now_ts, "updated_at": now_ts + 5,
                        "finished_at": now_ts + 10 if state["batch_status"] == "ended" else 0,
                    }
                return 200, {}, {
                    "pool": {"available_count": 1, "max_cap": 100000},
                    "active_batch": b if b and b["status"] in ("running", "paused") else None,
                    "batches": [b] if b else [],
                    "cdk_remaining": 10,
                    "chain_rates": SAMPLE_CHAIN_RATES,
                }
            if path == "/onestop/batches/88/paid-emails":
                return 200, {}, {
                    "emails": [x["email"] for x in state["paid"]],
                    "items": list(state["paid"]),
                }
            if path.startswith("/onestop/tasks"):
                return 200, {}, {"tasks": []}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        state["batch_status"] = "none"
        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-CARD-AAAA"),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http),
            patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False),
        ):
            run, _ = one_stop_service.start_run(
                provider="seashore_upi",
                provider_options={"submit_mode": "batch", "target_count": 2, "clear_pool_before_import": True},
            )
            d1 = self._wait_terminal(run["id"])
            self.assertEqual(d1["run"]["status"], "stopped")
            self.assertEqual(d1["run"]["unknown_count"], 2)
            self.assertTrue(d1["run"]["can_resume"])
            self.assertTrue(d1["run"]["can_remote_end"])
            self.assertEqual(state["clear_calls"], 1)

            # 换卡保护：换 CDK 后 sync / remote_action 应报错拒绝
            with patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-CARD-BBBB"):
                with self.assertRaises(ValueError):
                    one_stop_service.sync_run(run["id"])
                with self.assertRaises(ValueError):
                    one_stop_service.execute_run_remote_action(run["id"], "end")

            # 同卡原地续跑：不应再次清空 AT 池，并调用 /resume
            state["paid"] = [{"email": "u1@example.com", "paid_at": now_ts + 4}]
            _, resumed = one_stop_service.resume_run(run["id"])
            self.assertTrue(resumed)
            d2 = self._wait_terminal(run["id"])
            self.assertEqual(state["clear_calls"], 1)  # 续跑绝不重清 AT 池
            self.assertEqual(state["resume_calls"], 1)
            self.assertEqual(d2["run"]["succeeded_count"], 1)
            self.assertEqual(d2["run"]["unknown_count"], 1)

            # 非运行态点击「结束批次」同步结束远端批次并收口
            res_end, is_async = one_stop_service.execute_run_remote_action(run["id"], "end")
            self.assertFalse(is_async)
            self.assertEqual(state["end_calls"], 1)
            self.assertEqual(res_end["run"]["canceled_count"], 1)
            self.assertEqual(res_end["run"]["unknown_count"], 0)
            self.assertFalse(res_end["run"]["can_remote_end"])

    def test_direct_mode_etag_304_retry_protection_and_cancel_waiting(self):
        t1 = _make_jwt("d1@example.com")
        t2 = _make_jwt("d2@example.com")
        t3 = _make_jwt("d3@example.com")
        self._isolated_db([
            {"id": 1, "email": "d1@example.com", "access_token": t1, "current_plan_type": "free"},
            {"id": 2, "email": "d2@example.com", "access_token": t2, "current_plan_type": "free"},
            {"id": 3, "email": "d3@example.com", "access_token": t3, "current_plan_type": "free"},
        ])

        now_ts = int(time.time())
        poll_tick = {"n": 0}

        def fake_http(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME, remaining_uses=50)
            if path.startswith("/onestop/overview"):
                return 200, {}, {
                    "pool": {"available_count": 0, "max_cap": 100000},
                    "active_batch": None,
                    "batches": [],
                    "cdk_remaining": 49,
                    "chain_rates": SAMPLE_CHAIN_RATES,
                }
            if path == "/onestop/submit":
                return 200, {}, {
                    "accepted": 2,
                    "rejected": 1,
                    "remaining_uses": 50,
                    "items": [
                        {"index": 0, "accepted": True, "task_id": 1001},
                        {"index": 1, "accepted": True, "task_id": 1002},
                        {"index": 2, "accepted": False, "reason_code": "live_task", "reason": "已有在途任务"},
                    ],
                }
            if path.startswith("/onestop/tasks?bucket=pay_ok"):
                poll_tick["n"] += 1
                if poll_tick["n"] >= 3:
                    return 200, {"ETag": '"ok-v2"'}, {
                        "tasks": [
                            {"id": 1001, "email": "d1@example.com", "status": "pay_ok", "created_at": now_ts, "updated_at": now_ts + 20},
                        ]
                    }
                return 200, {"ETag": '"ok-v1"'}, {"tasks": []}
            if path.startswith("/onestop/tasks?bucket=chain_waiting"):
                if poll_tick["n"] == 1:
                    return 200, {"ETag": '"wait-v1"'}, {
                        "tasks": [
                            {"id": 1001, "email": "d1@example.com", "status": "waiting_chain", "created_at": now_ts, "updated_at": now_ts + 1},
                        ]
                    }
                if poll_tick["n"] == 2 and allow_not_modified and (extra_headers or {}).get("If-None-Match") == '"wait-v1"':
                    # 模拟 304 Not Modified：应复用缓存，绝不把任务误判失踪
                    return 304, {"ETag": '"wait-v1"'}, None
                return 200, {"ETag": '"wait-v2"'}, {"tasks": []}
            if path.startswith("/onestop/tasks?bucket=pay_failed"):
                # d2 首次 chain_mark=1 pay_failed 在 tick 1 不应立刻判死，tick 2 仍在 pay_failed 才确认失败
                return 200, {"ETag": '"pf-v1"'}, {
                    "tasks": [
                        {
                            "id": 1002,
                            "email": "d2@example.com",
                            "status": "pay_failed",
                            "chain_mark": 1,
                            "failed_stage": "pay",
                            "failed_reason": "支付链提前过期",
                            "created_at": now_ts,
                            "updated_at": now_ts + 5,
                        }
                    ]
                }
            if path.startswith("/onestop/tasks"):
                return 200, {}, {"tasks": []}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-DIRECT-1111"),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http),
            patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False),
        ):
            run, created = one_stop_service.start_run(
                provider="seashore_upi",
                provider_options={"submit_mode": "direct"},
            )
            self.assertTrue(created)
            detail = self._wait_terminal(run["id"])

        self.assertEqual(detail["run"]["status"], "completed")
        self.assertEqual(detail["run"]["succeeded_count"], 1)
        self.assertEqual(detail["run"]["failed_count"], 1)
        self.assertEqual(detail["run"]["skipped_count"], 1)
        self.assertIn("支付链提前过期", detail["failed"][0]["error"])
        self.assertEqual(detail["failed"][0]["stage"], "pay_failed")
        self.assertEqual(detail["skipped_canceled"][0]["stage"], "remote_live_task")

    def test_webui_routes_status_provider_action_and_sboai_guard(self):
        self._isolated_db([
            {"id": 1, "email": "r1@example.com", "access_token": _make_jwt("r1@example.com"), "current_plan_type": "free"},
        ])
        app = create_app(auth_code="seashore-test")
        client = app.test_client()
        headers = {"X-Auth-Code": "seashore-test", "Accept-Encoding": "identity"}

        def fake_http(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME)
            if path.startswith("/onestop/overview"):
                return 200, {}, {
                    "pool": {"available_count": 42, "max_cap": 100000},
                    "active_batch": {"id": 99, "status": "running", "target_count": 10, "paid_count": 3, "dispatched_at_count": 8, "paying_count": 1, "pay_failed_count": 0, "chain_queued": 4, "chain_running": 0, "chain_failed": 0, "quota_remaining": 6, "created_at": 1796190000, "updated_at": 1796190100, "finished_at": 0},
                    "batches": [],
                    "cdk_remaining": 90,
                    "chain_rates": SAMPLE_CHAIN_RATES,
                }
            if path == "/onestop/at-pool/clear":
                return 200, {}, {"cleared": 42}
            if path == "/onestop/batches/99/end":
                return 200, {}, {"id": 99, "status": "ended", "finished_at": 1796190200}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-WEB-TEST"),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http),
        ):
            r1 = client.get("/api/one-stop/status?include_remote=1&provider=seashore_upi", headers=headers)
            self.assertEqual(r1.status_code, 200)
            d1 = r1.get_json()
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["provider"], "seashore_upi")
            self.assertEqual(d1["remote_balance"]["pool_available"], 42)
            self.assertEqual(d1["remote_summary"]["active_batch"]["id"], 99)
            self.assertEqual(d1["remote_summary"]["chain_rates"]["window_1h"]["effective_rate_pct"], 19.35)

            r2 = client.post("/api/one-stop/provider-action", json={"provider": "seashore_upi", "action": "clear_pool"}, headers=headers)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.get_json()["cleared"], 42)

            r3 = client.post("/api/one-stop/provider-action", json={"provider": "seashore_upi", "action": "end_active_batch"}, headers=headers)
            self.assertEqual(r3.status_code, 200)
            self.assertTrue(r3.get_json()["ended"])
            self.assertEqual(r3.get_json()["batch_id"], 99)

            # sboai_upi 不支持 provider-action，应返回 400
            r4 = client.post("/api/one-stop/provider-action", json={"provider": "sboai_upi", "action": "clear_pool"}, headers=headers)
            self.assertEqual(r4.status_code, 400)

    def test_active_batch_remote_pause_and_batch_already_active_guard(self):
        t1 = _make_jwt("live1@example.com")
        self._isolated_db([
            {"id": 1, "email": "live1@example.com", "access_token": t1, "current_plan_type": "free"},
        ])
        now_ts = int(time.time())
        entered_poll = {"flag": False}
        pause_called = {"n": 0}
        import_called = {"n": 0}

        def fake_http_active_pause(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME, remaining_uses=10)
            if path == "/onestop/at-pool/import":
                import_called["n"] += 1
                return 200, {}, {"inserted": 1, "duplicates": 0, "invalid": 0, "expired": 0, "unsupported_domain": 0, "capped": 0, "available_count": 1, "max_cap": 100000}
            if path == "/onestop/batches" and method == "POST":
                return 200, {}, {
                    "id": 55, "note": "pause-live", "target_count": 1, "status": "running",
                    "pause_reason": "", "dispatched_at_count": 1, "paid_count": 0,
                    "paying_count": 0, "pay_failed_count": 0, "chain_queued": 1,
                    "chain_running": 0, "chain_failed": 0, "quota_remaining": 1,
                    "created_at": now_ts, "updated_at": now_ts, "finished_at": 0,
                }
            if path == "/onestop/batches/55/pause":
                pause_called["n"] += 1
                return 200, {}, {
                    "id": 55, "note": "pause-live", "target_count": 1, "status": "paused",
                    "pause_reason": "manual", "dispatched_at_count": 1, "paid_count": 0,
                    "paying_count": 0, "pay_failed_count": 0, "chain_queued": 1,
                    "chain_running": 0, "chain_failed": 0, "quota_remaining": 1,
                    "created_at": now_ts, "updated_at": now_ts + 2, "finished_at": 0,
                }
            if path.startswith("/onestop/overview"):
                b_obj = None
                if import_called["n"] > 0:
                    st = "paused" if pause_called["n"] > 0 else "running"
                    b_obj = {
                        "id": 55, "note": "pause-live", "target_count": 1, "status": st,
                        "pause_reason": "manual" if st == "paused" else "",
                        "dispatched_at_count": 1, "paid_count": 0, "paying_count": 0,
                        "pay_failed_count": 0, "chain_queued": 1, "chain_running": 0,
                        "chain_failed": 0, "quota_remaining": 1,
                        "created_at": now_ts, "updated_at": now_ts + 2, "finished_at": 0,
                    }
                return 200, {}, {
                    "pool": {"available_count": 0, "max_cap": 100000},
                    "active_batch": b_obj,
                    "batches": [b_obj] if b_obj else [],
                    "cdk_remaining": 10,
                    "chain_rates": SAMPLE_CHAIN_RATES,
                }
            if path == "/onestop/batches/55/paid-emails":
                return 200, {}, {"emails": [], "items": []}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        orig_wait = one_stop_service._RunContextImpl.wait_interruptible

        def fast_wait(self_ctx, _seconds):
            entered_poll["flag"] = True
            return orig_wait(self_ctx, 5.0)

        app = create_app(auth_code="seashore-test")
        client = app.test_client()
        headers = {"X-Auth-Code": "seashore-test", "Accept-Encoding": "identity"}
        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-LIVE-PAUSE"),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http_active_pause),
            patch.object(one_stop_service._RunContextImpl, "wait_interruptible", fast_wait),
        ):
            run, created = one_stop_service.start_run(
                provider="seashore_upi",
                provider_options={"submit_mode": "batch", "target_count": 1},
            )
            self.assertTrue(created)
            deadline = time.monotonic() + 5.0
            while not entered_poll["flag"] and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(entered_poll["flag"])

            # 运行中触发远端暂停（应返回 202 异步唤醒线程执行 /pause）
            resp = client.post(f"/api/one-stop/runs/{run['id']}/remote-action", json={"action": "pause"}, headers=headers)
            self.assertEqual(resp.status_code, 202)
            self.assertTrue(resp.get_json()["async"])

            detail = self._wait_terminal(run["id"])
            self.assertEqual(detail["run"]["status"], "stopped")
            self.assertEqual(pause_called["n"], 1)
            self.assertEqual(detail["run"]["unknown_count"], 1)
            self.assertEqual(detail["skipped_canceled"][0]["stage"], "remote_paused")

            # 解锁后若远端仍存在活跃批次，启动新批次应在导入前直接拒绝（409 batch_already_active）
            one_stop_service.unlock_unknown_items(run["id"])
            prev_imports = import_called["n"]
            run2, created2 = one_stop_service.start_run(
                provider="seashore_upi",
                provider_options={"submit_mode": "batch", "target_count": 1},
            )
            self.assertTrue(created2)
            d2 = self._wait_terminal(run2["id"])
            self.assertEqual(d2["run"]["status"], "failed")
            self.assertIn("活跃批次", d2["run"]["error"])
            self.assertEqual(import_called["n"], prev_imports)

    def test_direct_mode_queue_full_manual_sync_preserves_unknown_and_cancel_waiting(self):
        t1 = _make_jwt("q1@example.com")
        t2 = _make_jwt("q2@example.com")
        self._isolated_db([
            {"id": 1, "email": "q1@example.com", "access_token": t1, "current_plan_type": "free"},
            {"id": 2, "email": "q2@example.com", "access_token": t2, "current_plan_type": "free"},
        ])
        now_ts = int(time.time())
        state = {"submit_n": 0, "cancel_n": 0, "task1_status": "waiting_chain"}

        def fake_http(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME, remaining_uses=0 if state["submit_n"] >= 2 else 10)
            if path.startswith("/onestop/overview"):
                return 200, {}, {
                    "pool": {"available_count": 0, "max_cap": 100000},
                    "active_batch": None,
                    "batches": [],
                    "cdk_remaining": 10 if state["submit_n"] == 0 else 0,
                    "chain_rates": SAMPLE_CHAIN_RATES,
                }
            if path == "/onestop/submit":
                state["submit_n"] += 1
                if state["submit_n"] == 1:
                    return 200, {}, {
                        "accepted": 1, "rejected": 0, "remaining_uses": 0,
                        "items": [{"index": 0, "accepted": True, "task_id": 2001}],
                    }
                raise seashore_upi.SeashoreUpiApiError("队列已满", status_code=429, error_code="queue_full")
            if path == "/onestop/cancel":
                state["cancel_n"] += 1
                state["task1_status"] = "cancelled"
                return 200, {}, {"cancelled": 1}
            if path.startswith("/onestop/tasks?bucket=chain_waiting"):
                if state["task1_status"] == "waiting_chain":
                    return 200, {}, {"tasks": [{"id": 2001, "email": "q1@example.com", "status": "waiting_chain", "created_at": now_ts, "updated_at": now_ts}]}
                return 200, {}, {"tasks": []}
            if path.startswith("/onestop/tasks?bucket=chain_cancelled"):
                if state["task1_status"] == "cancelled":
                    return 200, {}, {"tasks": [{"id": 2001, "email": "q1@example.com", "status": "cancelled", "created_at": now_ts, "updated_at": now_ts + 5}]}
                return 200, {}, {"tasks": []}
            if path.startswith("/onestop/tasks"):
                return 200, {}, {"tasks": []}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-DIRECT-Q"),
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_BATCH_SIZE", 1),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http),
            patch.object(one_stop_service._RunContextImpl, "wait_interruptible", return_value=False),
        ):
            run, created = one_stop_service.start_run(
                provider="seashore_upi",
                provider_options={"submit_mode": "direct"},
            )
            self.assertTrue(created)
            d1 = self._wait_terminal(run["id"])
            # 分片 2 命中 queue_full 被标 canceled，分片 1 因余额 0 停在 waiting_chain -> balance_exhausted -> result_unknown
            self.assertEqual(d1["run"]["status"], "stopped")
            self.assertEqual(d1["run"]["unknown_count"], 1)
            self.assertEqual(d1["run"]["canceled_count"], 1)
            self.assertTrue(d1["run"]["can_remote_cancel_waiting"])

            # 手动核对时仍在 waiting_chain 的项必须保持 result_unknown，不得被反向写回 queued/running
            sync_res = one_stop_service.sync_run(run["id"])
            self.assertEqual(sync_res["still_unknown"], 1)
            self.assertEqual(sync_res["run"]["unknown_count"], 1)
            self.assertEqual(sync_res["run"]["queued_count"], 0)
            self.assertEqual(sync_res["run"]["running_count"], 0)

            # 执行撤回远端等待任务 -> /onestop/cancel -> 项转为 canceled
            res_cancel, is_async = one_stop_service.execute_run_remote_action(run["id"], "cancel_waiting")
            self.assertFalse(is_async)
            self.assertEqual(state["cancel_n"], 1)
            self.assertEqual(res_cancel["cancelled"], 1)
            self.assertEqual(res_cancel["run"]["unknown_count"], 0)
            self.assertEqual(res_cancel["run"]["canceled_count"], 2)

    def test_review_regressions_validation_clear_pool_guard_and_remote_end_failure(self):
        # 1) 严格类型校验：clear_pool_before_import="false" / target_count=1.5 / 非字符串 action 均应 400
        with patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-VAL-TEST"):
            prov = one_stop_providers.get_provider("seashore_upi")
            with self.assertRaises(ValueError):
                prov.validate_run_options({"submit_mode": "batch", "clear_pool_before_import": "false"})
            with self.assertRaises(ValueError):
                prov.validate_run_options({"submit_mode": "batch", "target_count": 1.5})
            with self.assertRaises(ValueError):
                prov.validate_run_options({"submit_mode": "batch", "note": ["bad"]})

        # 2) 全员本地预检过期时，勾选 clear_pool_before_import=True 绝不得误清远端 AT 池
        self._isolated_db([
            {"id": 1, "email": "exp1@example.com", "access_token": _make_jwt("exp1@example.com", exp_offset=-60), "current_plan_type": "free"},
        ])
        clear_called = {"n": 0}

        def fake_http_no_clear(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME, remaining_uses=10)
            if path.startswith("/onestop/overview"):
                return 200, {}, {"pool": {"available_count": 99, "max_cap": 100000}, "active_batch": None, "batches": [], "cdk_remaining": 10, "chain_rates": SAMPLE_CHAIN_RATES}
            if path == "/onestop/at-pool/clear":
                clear_called["n"] += 1
                return 200, {}, {"cleared": 99}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-NOCLEAR"),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http_no_clear),
        ):
            r_exp, _ = one_stop_service.start_run(
                provider="seashore_upi",
                provider_options={"submit_mode": "batch", "clear_pool_before_import": True},
            )
            d_exp = self._wait_terminal(r_exp["id"])
            self.assertEqual(d_exp["run"]["status"], "completed")
            self.assertEqual(d_exp["run"]["failed_count"], 1)
            self.assertEqual(clear_called["n"], 0)

        # 3) 运行中错误模式的 remote-action 应 400 拒绝且不误停任务；远端 /end 失败时不得假报已结束或核销明细
        self._isolated_db([
            {"id": 1, "email": "err1@example.com", "access_token": _make_jwt("err1@example.com"), "current_plan_type": "free"},
        ])
        now_ts = int(time.time())
        entered_poll = threading.Event()

        def fake_http_end_fail(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME, remaining_uses=10)
            if path == "/onestop/at-pool/import":
                return 200, {}, {"inserted": 1, "duplicates": 0, "invalid": 0, "expired": 0, "unsupported_domain": 0, "capped": 0, "available_count": 1, "max_cap": 100000}
            if path == "/onestop/batches" and method == "POST":
                return 200, {}, {
                    "id": 66, "note": "end-fail", "target_count": 1, "status": "running",
                    "pause_reason": "", "dispatched_at_count": 1, "paid_count": 0,
                    "paying_count": 0, "pay_failed_count": 0, "chain_queued": 1,
                    "chain_running": 0, "chain_failed": 0, "quota_remaining": 1,
                    "created_at": now_ts, "updated_at": now_ts, "finished_at": 0,
                }
            if path == "/onestop/batches/66/end":
                raise seashore_upi.SeashoreUpiApiError("网关故障", status_code=500, detail="bad gateway")
            if path.startswith("/onestop/overview"):
                b_obj = {
                    "id": 66, "note": "end-fail", "target_count": 1, "status": "running",
                    "pause_reason": "", "dispatched_at_count": 1, "paid_count": 0,
                    "paying_count": 0, "pay_failed_count": 0, "chain_queued": 1,
                    "chain_running": 0, "chain_failed": 0, "quota_remaining": 1,
                    "created_at": now_ts, "updated_at": now_ts, "finished_at": 0,
                } if entered_poll.is_set() else None
                return 200, {}, {"pool": {"available_count": 0, "max_cap": 100000}, "active_batch": b_obj, "batches": [b_obj] if b_obj else [], "cdk_remaining": 10, "chain_rates": SAMPLE_CHAIN_RATES}
            if path == "/onestop/batches/66/paid-emails":
                return 200, {}, {"emails": [], "items": []}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        orig_wait = one_stop_service._RunContextImpl.wait_interruptible

        def slow_wait(self_ctx, _sec):
            entered_poll.set()
            return orig_wait(self_ctx, 5.0)

        app = create_app(auth_code="seashore-review")
        client = app.test_client()
        headers = {"X-Auth-Code": "seashore-review", "Accept-Encoding": "identity"}

        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-END-FAIL"),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http_end_fail),
            patch.object(one_stop_service._RunContextImpl, "wait_interruptible", slow_wait),
            patch.object(seashore_upi, "_sleep_maybe_interruptible", return_value=False),
        ):
            r_run, _ = one_stop_service.start_run(
                provider="seashore_upi",
                provider_options={"submit_mode": "batch", "target_count": 1},
            )
            self.assertTrue(entered_poll.wait(timeout=5.0))

            # 批次模式调 cancel_waiting -> 必须 400 拒绝且任务仍保持 running
            r_bad = client.post(f"/api/one-stop/runs/{r_run['id']}/remote-action", json={"action": "cancel_waiting"}, headers=headers)
            self.assertEqual(r_bad.status_code, 400)
            r_bad_type = client.post(f"/api/one-stop/runs/{r_run['id']}/remote-action", json={"action": ["end"]}, headers=headers)
            self.assertEqual(r_bad_type.status_code, 400)
            self.assertEqual(one_stop_service.get_run_detail(r_run["id"])["run"]["status"], "running")

            # 触发 end，远端返回 500：不得误标 canceled，必须保留 result_unknown 并透出真实错误
            r_end = client.post(f"/api/one-stop/runs/{r_run['id']}/remote-action", json={"action": "end"}, headers=headers)
            self.assertEqual(r_end.status_code, 202)
            self.assertEqual(r_end.headers.get("Cache-Control"), "no-store")
            d_after = self._wait_terminal(r_run["id"])
            self.assertEqual(d_after["run"]["status"], "stopped")
            self.assertEqual(d_after["run"]["unknown_count"], 1)
            self.assertEqual(d_after["run"]["canceled_count"], 0)
            self.assertIn("远端结束批次 #66 失败", d_after["run"]["error"])
            self.assertTrue(d_after["run"]["can_remote_end"])

            # status 接口返回 Cache-Control: no-store
            r_st = client.get("/api/one-stop/status?include_remote=0&provider=seashore_upi", headers=headers)
            self.assertEqual(r_st.status_code, 200)
            self.assertEqual(r_st.headers.get("Cache-Control"), "no-store")

    def test_review_regression_resume_batch_stop_mid_import_never_creates_batch(self):
        self._isolated_db([
            {"id": 1, "email": "s1@example.com", "access_token": _make_jwt("s1@example.com"), "current_plan_type": "free"},
            {"id": 2, "email": "s2@example.com", "access_token": _make_jwt("s2@example.com"), "current_plan_type": "free"},
        ])
        create_called = {"n": 0}
        import_count = {"n": 0}
        active_run_ref = {"id": None}

        def fake_http(_settings, method, path, *, json_body=None, extra_headers=None, allow_not_modified=False, secrets=()):
            if path == "/me":
                return 200, {}, dict(SAMPLE_ME, remaining_uses=10)
            if path.startswith("/onestop/overview"):
                return 200, {}, {"pool": {"available_count": 1, "max_cap": 100000}, "active_batch": None, "batches": [], "cdk_remaining": 10, "chain_rates": SAMPLE_CHAIN_RATES}
            if path == "/onestop/at-pool/import":
                import_count["n"] += 1
                # 首次执行第 1 片导入完成后触发停止（不建批）；续跑第 2 片导入完成后再次触发停止（同样绝不得建批）
                if active_run_ref["id"] is not None:
                    one_stop_service.stop_run(active_run_ref["id"])
                return 200, {}, {"inserted": 1, "duplicates": 0, "invalid": 0, "expired": 0, "unsupported_domain": 0, "capped": 0, "available_count": import_count["n"], "max_cap": 100000}
            if path == "/onestop/batches" and method == "POST":
                create_called["n"] += 1
                return 200, {}, {"id": 999, "status": "running", "target_count": 2, "created_at": int(time.time())}
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")

        with (
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_CDK", "YTL-STOP-MID"),
            patch.object(one_stop_cfg, "ONE_STOP_SEASHORE_UPI_BATCH_SIZE", 1),
            patch.object(seashore_upi, "_http_request", side_effect=fake_http),
        ):
            r1, _ = one_stop_service.start_run(provider="seashore_upi", provider_options={"submit_mode": "batch"})
            active_run_ref["id"] = r1["id"]
            d1 = self._wait_terminal(r1["id"])
            self.assertEqual(d1["run"]["status"], "stopped")
            self.assertEqual(create_called["n"], 0)
            self.assertTrue(d1["run"]["can_resume"])

            # 续跑：导入剩余项时再次收到停止，绝不得调用 POST /onestop/batches
            _, resumed = one_stop_service.resume_run(r1["id"])
            self.assertTrue(resumed)
            d2 = self._wait_terminal(r1["id"])
            self.assertEqual(d2["run"]["status"], "stopped")
            self.assertEqual(create_called["n"], 0)
            self.assertEqual(d2["run"]["unknown_count"], 2)


if __name__ == "__main__":
    unittest.main()
