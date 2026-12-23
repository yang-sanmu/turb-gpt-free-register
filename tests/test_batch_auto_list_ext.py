# -*- coding: utf-8 -*-
"""一键提链 / 一条龙 联动链动小铺验活自动上架扩展模块测试。"""
from __future__ import annotations

import base64
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from config import otp_gateway as otp_cfg
from config import wzyp_shop as wzyp_cfg
from core import account_sale_status_ext as sale_ext
from core import batch_auto_list_ext as bal
from core import batch_extract_link_service, db, one_stop_service, otp_gateway_ext, wzyp_shop_ext as shop
from core.wzyp_client import WzypClient, WzypRateLimitError
from webui.app import create_app


def _make_jwt(exp_offset_sec: int = 3600) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    payload = {"exp": int(time.time()) + exp_offset_sec, "sub": "u1"}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


def _done_future(value):
    fut: Future = Future()
    fut.set_result(value)
    return fut


class _FakeWzypClient(WzypClient):
    """纯内存模拟链动小铺，记录 add_cards 与 list_cards（关键词查询）调用。"""

    def __init__(self):
        super().__init__(base_url="https://wzyp.cn", merchant_token="FAKE_TOKEN", request_delay_ms=0)
        self.goods = [
            {
                "id": 1001,
                "goods_key": "g1001",
                "name": "ChatGPT Plus 成品号",
                "category_id": 10,
                "price": 18.0,
                "cost_price": 0,
                "status": 1,
                "sell_count": 0,
                "extend": {"stock_count": 0},
            }
        ]
        self.unsold_cards: dict[int, list[dict]] = {1001: []}
        self.calls: list[tuple[str, dict]] = []
        self._next_card_id = 700000
        self.raise_on_add: Exception | None = None

    def post_api(self, *args, **kwargs):
        raise AssertionError(f"FakeWzypClient must not make real network calls: {args!r}")

    def list_all_goods(self, *, max_pages: int = 20):
        self.calls.append(("list_all_goods", {}))
        return list(self.goods)

    def get_goods_info(self, goods_id: int):
        for g in self.goods:
            if g["id"] == goods_id:
                return dict(g)
        return {}

    def list_cards(self, goods_id: int, *, current: int = 1, page_size: int = 100, status: str = "0", keywords: str = "", first: str = "", throttle: bool = False):
        self.calls.append(("list_cards", {"goods_id": goods_id, "keywords": keywords, "status": status}))
        kw = str(keywords or "").strip().lower()
        rows = [c for c in self.unsold_cards.get(goods_id, []) if (not kw or kw in c["secret"].lower())]
        return {"total": len(rows), "list": rows[:page_size]}

    def list_all_cards_with_meta(self, goods_id: int, *, status: str = "0", page_size: int = 200, max_pages: int = 50):
        self.calls.append(("list_all_cards", {"goods_id": goods_id, "status": status}))
        return list(self.unsold_cards.get(goods_id, [])), True

    def add_cards(self, goods_id: int, content: str, *, first: int = 0, remove_repeat: int = 1):
        self.calls.append(("add_cards", {"goods_id": goods_id, "content": content, "first": first, "remove_repeat": remove_repeat}))
        if self.raise_on_add is not None:
            raise self.raise_on_add
        lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
        existing = {c["secret"] for c in self.unsold_cards.setdefault(goods_id, [])}
        added = 0
        dup = 0
        for ln in lines:
            if remove_repeat and ln in existing:
                dup += 1
                continue
            self._next_card_id += 1
            self.unsold_cards[goods_id].append({"id": self._next_card_id, "secret": ln, "status": 0})
            existing.add(ln)
            added += 1
        return {
            "code": 1,
            "msg": f"共{len(lines)}张卡密，去除重复{dup}张，成功添加{added}张",
            "total": len(lines),
            "duplicate": dup,
            "added": added,
            "all_duplicate": added == 0 and dup > 0,
        }


class BatchAutoListTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._root = Path(self._tmp.name)
        accounts_json = self._root / "accounts.json"
        accounts_json.write_text("[]", encoding="utf-8")
        missing = self._root / "missing.json"

        self._patches = [
            patch.multiple(
                db,
                _ACCOUNTS_JSON=accounts_json,
                _LEGACY_ACCOUNTS_JSON=missing,
                _OUTLOOK_JSON=missing,
                _GENERIC_API_EMAIL_JSON=missing,
                _JOBS_JSON=missing,
                _DOMAIN_EMAIL_JSON=missing,
            ),
            patch.object(db, "_SQLITE_READY", False),
            patch.object(db, "_SQLITE_READY_PATH", None),
            patch.object(sale_ext, "_INDEXED_PATH", None),
            patch.object(otp_gateway_ext, "_INDEXED_PATH", None),
            patch.object(bal, "DISPATCH_MIN_GAP_SEC", 0.0),
            patch.object(bal, "SHOP_PUSH_MIN_GAP_SEC", 0.0),
            patch.object(bal, "RETRY_JITTER_RATIO", 0.0),
            patch.multiple(
                wzyp_cfg,
                WZYP_BASE_URL="https://wzyp.cn",
                WZYP_MERCHANT_TOKEN="FAKE_TOKEN",
                WZYP_SYNC_ENABLED=False,
                WZYP_REQUEST_DELAY_MS=0,
            ),
            patch.multiple(
                otp_cfg,
                OTP_GATEWAY_BASE_URL="https://otp.example.test",
                OTP_GATEWAY_SIGNING_SECRET="test-secret-key-123456",
                OTP_GATEWAY_ALLOWED_DOMAINS=["example.test"],
            ),
        ]
        for p in self._patches:
            p.start()

        self.assertEqual(db._active_sqlite_path(), self._root / "turb.sqlite3")
        shop._reset_state_for_tests()
        bal._reset_state_for_tests()
        batch_extract_link_service._reset_schema_cache()
        one_stop_service._reset_schema_cache()

        sale_ext.install_db(db)
        shop.install_db(db)
        bal.install_db(db)
        db._ensure_sqlite()
        shop.ensure_wzyp_schema(db)
        bal.ensure_schema(db)

        self.fake_cli = _FakeWzypClient()
        shop.refresh_goods_catalog(db_module=db, client=self.fake_cli)
        shop.update_goods_config(1001, default_cost=4.2, db_module=db)

    def tearDown(self):
        bal._reset_state_for_tests()
        shop._reset_state_for_tests()
        batch_extract_link_service._reset_schema_cache()
        one_stop_service._reset_schema_cache()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _insert_account(
        self,
        email: str,
        *,
        password: str = "Pass#123456",
        totp: str = "JBSWY3DPEHPK3PXP",
        otp_url: str = "",
        plan: str = "free",
        live_status: str = "",
        live_ok: bool = False,
        live_checked_at: str = "",
        access_token: str | None = None,
        sale_status: str = "unlisted",
    ) -> int:
        tok = _make_jwt(3600) if access_token is None else access_token
        now = db._now()
        payload = {
            "email": email,
            "status": "registered",
            "archived": False,
            "created_at": now,
            "updated_at": now,
            "access_token": tok,
            "totp_secret": totp,
            "extra_json": json.dumps({"registration_password": password}, ensure_ascii=False) if password else "{}",
            "current_plan_type": plan,
            "plan_type": plan,
            "live_check_status": live_status,
            "live_check_ok": live_ok,
            "live_checked_at": live_checked_at,
            "sale_status": sale_status,
            "listed": sale_status == "listed",
            "sold": sale_status == "sold",
        }
        if otp_url:
            payload["otp_link"] = otp_url
            payload["otp_link_email"] = email
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO accounts(email, status, archived, created_at, updated_at, payload) VALUES(?, 'registered', 0, ?, ?, ?)",
                (email, now, now, json.dumps(payload, ensure_ascii=False)),
            )
            aid = int(cur.lastrowid)
            payload["id"] = aid
            conn.execute("UPDATE accounts SET payload = ? WHERE id = ?", (json.dumps(payload, ensure_ascii=False), aid))
        return aid

    def _seed_extract_run(self, account_pairs: list[tuple[int, str]]) -> int:
        now = db._now()
        with closing(batch_extract_link_service._conn()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO batch_extract_link_runs(status, provider, link_type, created_at, finished_at, payload) VALUES('completed', 'pix', 'pix', ?, ?, ?)",
                (now, now, json.dumps({"status": "completed", "provider": "pix", "link_type": "pix", "succeeded_count": len(account_pairs)})),
            )
            rid = int(cur.lastrowid)
            payload = {"id": rid, "status": "completed", "provider": "pix", "link_type": "pix", "succeeded_count": len(account_pairs)}
            conn.execute("UPDATE batch_extract_link_runs SET payload = ? WHERE id = ?", (json.dumps(payload), rid))
            for aid, em in account_pairs:
                conn.execute(
                    "INSERT INTO batch_extract_link_items(run_id, account_id, email, status, link_type, long_url, updated_at, completed_at) VALUES(?, ?, ?, 'succeeded', 'pix', 'https://payments.stripe.com/qr/instructions/test', ?, ?)",
                    (rid, aid, em, now, now),
                )
        return rid

    def _seed_one_stop_run(self, account_pairs: list[tuple[int, str]], *, status: str = "running", succeeded_ids: set[int] | None = None) -> int:
        now = db._now()
        succ = succeeded_ids or set()
        with closing(one_stop_service._conn()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO one_stop_runs(status, provider, payment_method, created_at, finished_at, payload) VALUES(?, 'sboai_upi', 'upi', ?, NULL, ?)",
                (status, now, json.dumps({"status": status, "provider": "sboai_upi", "payment_method": "upi"})),
            )
            rid = int(cur.lastrowid)
            payload = {"id": rid, "status": status, "provider": "sboai_upi", "payment_method": "upi", "total_count": len(account_pairs), "succeeded_count": len(succ)}
            conn.execute("UPDATE one_stop_runs SET payload = ? WHERE id = ?", (json.dumps(payload), rid))
            for aid, em in account_pairs:
                st = "succeeded" if aid in succ else "running"
                conn.execute(
                    "INSERT INTO one_stop_items(run_id, account_id, email, status, stage, updated_at, completed_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (rid, aid, em, st, st, now, now if st == "succeeded" else ""),
                )
        return rid

    def _get_item(self, job_id: int, account_id: int) -> dict:
        with closing(db._sqlite_conn()) as conn:
            row = conn.execute(
                "SELECT * FROM wzyp_batch_list_items WHERE job_id = ? AND account_id = ?",
                (job_id, account_id),
            ).fetchone()
        self.assertIsNotNone(row)
        return dict(row)

    def _get_job_row(self, job_id: int) -> dict:
        with closing(db._sqlite_conn()) as conn:
            row = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (job_id,)).fetchone()
        self.assertIsNotNone(row)
        return dict(row)

    def test_preflight_skips_invalid_and_dynamic_cost_inheritance_works(self):
        # a1: 正常待刷 AT 后变 Plus；a2: 缺 2FA 前置跳过；a3: 已上架前置跳过；a4: 已废前置跳过
        a1 = self._insert_account("ok1@example.test", otp_url="https://otp.example.test/view?e=1")
        a2 = self._insert_account("no2fa@example.test", totp="")
        a3 = self._insert_account("listed@example.test", sale_status="listed", otp_url="https://otp.example.test/view?e=3")
        a4 = self._insert_account("dead@example.test", live_status="deactivated", otp_url="https://otp.example.test/view?e=4")
        rid = self._seed_extract_run([(a1, "ok1@example.test"), (a2, "no2fa@example.test"), (a3, "listed@example.test"), (a4, "dead@example.test")])

        live_calls = []

        def fake_live(**kwargs):
            live_calls.append(kwargs["account_id"])
            with db._LOCK, db._account_for_update(kwargs["account_id"]) as row:
                row["current_plan_type"] = "plus"
                row["live_check_status"] = "live"
                row["live_check_ok"] = True
            return {"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": True, "current_plan_type": "plus"}})}

        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "unit_cost": None},  # 留空 -> 动态继承商品默认成本 4.2
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        self.assertEqual(res["enqueue_stats"]["enqueued"], 1)
        self.assertEqual(res["enqueue_stats"]["skipped"], 3)
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_SKIPPED)
        self.assertEqual(self._get_item(jid, a3)["status"], bal.ITEM_STATUS_SKIPPED)
        self.assertEqual(self._get_item(jid, a4)["status"], bal.ITEM_STATUS_SKIPPED)

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=fake_live):
            st = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
        self.assertEqual(st, bal.ITEM_STATUS_QUEUED_LIST)
        self.assertEqual(live_calls, [a1])  # 仅 a1 消耗了查活刷新 AT

        bal._process_shop_batch(self._get_job_row(jid), [self._get_item(jid, a1)], db_module=db, client=self.fake_cli)
        item1 = self._get_item(jid, a1)
        self.assertEqual(item1["status"], bal.ITEM_STATUS_LISTED)
        self.assertIsNotNone(item1["remote_card_id"])
        # 小批量走关键词单查，不走全量 list_all_cards
        call_names = [c[0] for c in self.fake_cli.calls]
        self.assertIn("list_cards", call_names)
        self.assertNotIn("list_all_cards", call_names)

        # 上架时快照固化当前商品默认成本 4.2：accounts.payload.sale_cost、wzyp_listings.unit_cost 与明细 unit_cost 均为 4.2
        acc1 = db.get_account(a1)
        self.assertEqual(acc1["sale_status"], "listed")
        self.assertEqual(acc1.get("sale_cost"), 4.2)
        self.assertEqual(item1["unit_cost"], 4.2)
        with closing(db._sqlite_conn()) as conn:
            lrow = conn.execute("SELECT unit_cost FROM wzyp_listings WHERE account_id = ? AND status = 'listed'", (a1,)).fetchone()
        self.assertEqual(lrow["unit_cost"], 4.2)

    def test_explicit_batch_cost_persisted_on_account_and_listing(self):
        a1 = self._insert_account(
            "cost1@example.test",
            otp_url="https://otp.example.test/view?e=c1",
            plan="plus",
            live_status="live",
            live_ok=True,
            live_checked_at=datetime.now().isoformat(timespec="seconds"),
        )
        rid = self._seed_extract_run([(a1, "cost1@example.test")])

        # 选项 4A：勾选 skip_confirmed_plus 时跳过刷新 AT 直接进入 queued_list
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "unit_cost": 3.75, "skip_confirmed_plus": True},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_LIST)

        bal._process_shop_batch(self._get_job_row(jid), [self._get_item(jid, a1)], db_module=db, client=self.fake_cli)
        acc1 = db.get_account(a1)
        self.assertEqual(acc1["sale_status"], "listed")
        self.assertEqual(acc1["sale_cost"], 3.75)

    def test_at_ok_but_plan_failed_retries_plan_only_without_relogin_unless_401(self):
        """验证核心坑点：AT 刷新成功但套餐查失败时，后续重试只查套餐不重复登录；仅 401 才回退重刷 AT。"""
        a1 = self._insert_account("planretry@example.test", otp_url="https://otp.example.test/view?e=pr")
        rid = self._seed_extract_run([(a1, "planretry@example.test")])

        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "max_retries": 3, "retry_base_delay_sec": 5},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        live_calls = []
        plan_calls = []

        # 第 1 步：AT 刷新成功，但套餐查询返回 502（非 401）
        def fake_live(**kwargs):
            live_calls.append(kwargs["account_id"])
            return {
                "accepted": True,
                "future": _done_future({
                    "ok": True,
                    "status": "live",
                    "access_token": _make_jwt(3600),
                    "plan_result": {"ok": False, "http_status": 502, "error": "HTTP 502"},
                }),
            }

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=fake_live):
            st1 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
        self.assertEqual(st1, bal.ITEM_STATUS_WAITING_DELAY)
        it1 = self._get_item(jid, a1)
        self.assertEqual(it1["next_action"], bal.ACTION_RECHECK_PLAN)
        self.assertEqual(it1["at_refreshed"], 1)
        self.assertEqual(len(live_calls), 1)

        # 第 2 步：延时到期重试 -> 只调用 plan_check_service，绝不调用 live_check_service！
        plan_responses = [
            {"ok": False, "http_status": 401, "needs_live_check": True, "error": "AT已过期/失效，请手动查活刷新"},
        ]

        def fake_plan(**kwargs):
            plan_calls.append(kwargs["account_id"])
            return {"accepted": True, "future": _done_future(plan_responses.pop(0))}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=AssertionError("401前不应重刷AT")), \
             patch("core.plan_check_service.enqueue_account_plan_check", side_effect=fake_plan):
            st2 = bal._run_refresh_step_for_item(self._get_job_row(jid), it1, db_module=db)
        self.assertEqual(len(plan_calls), 1)
        self.assertEqual(st2, bal.ITEM_STATUS_WAITING_DELAY)
        # 收到 401 后，下一次重试切回 refresh_at
        it2 = self._get_item(jid, a1)
        self.assertEqual(it2["next_action"], bal.ACTION_REFRESH_AT)
        self.assertEqual(it2["at_refreshed"], 0)

        # 第 3 步：回退重刷 AT 后返回 Plus -> 进入 queued_list
        def fake_live_plus(**kwargs):
            live_calls.append(kwargs["account_id"])
            return {
                "accepted": True,
                "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": True, "current_plan_type": "plus"}}),
            }

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=fake_live_plus):
            st3 = bal._run_refresh_step_for_item(self._get_job_row(jid), it2, db_module=db)
        self.assertEqual(st3, bal.ITEM_STATUS_QUEUED_LIST)
        self.assertEqual(len(live_calls), 2)

    def test_free_triggers_single_delayed_plan_recheck_without_relogin(self):
        """选项 2A：首次刷新 AT 查出 free -> 60s 后仅用新 AT 复查 1 次套餐，仍非 Plus 标 not_plus。"""
        a1 = self._insert_account("free1@example.test", otp_url="https://otp.example.test/view?e=f1")
        a2 = self._insert_account("free2plus@example.test", otp_url="https://otp.example.test/view?e=f2")
        rid = self._seed_extract_run([(a1, "free1@example.test"), (a2, "free2plus@example.test")])

        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "free_recheck_delay_sec": 60},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]

        def fake_live_free(**kwargs):
            return {"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": True, "current_plan_type": "free"}})}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=fake_live_free):
            st_a1 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
            st_a2 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a2), db_module=db)
        self.assertEqual(st_a1, bal.ITEM_STATUS_WAITING_DELAY)
        self.assertEqual(st_a2, bal.ITEM_STATUS_WAITING_DELAY)
        self.assertEqual(self._get_item(jid, a1)["next_action"], bal.ACTION_RECHECK_FREE_PLAN)

        # 复查时：a1 仍为 free -> not_plus；a2 变为 plus -> queued_list；均不触发登录！
        def fake_plan_recheck(**kwargs):
            plan = "plus" if kwargs["account_id"] == a2 else "free"
            return {"accepted": True, "future": _done_future({"ok": True, "current_plan_type": plan})}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=AssertionError("复查不应重新登录")), \
             patch("core.plan_check_service.enqueue_account_plan_check", side_effect=fake_plan_recheck):
            st_a1_2 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
            st_a2_2 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a2), db_module=db)
        self.assertEqual(st_a1_2, bal.ITEM_STATUS_NOT_PLUS)
        self.assertEqual(st_a2_2, bal.ITEM_STATUS_QUEUED_LIST)

    def test_retry_exhaustion_and_manual_retry_plus_circuit_breaker(self):
        a1 = self._insert_account("fail1@example.test", otp_url="https://otp.example.test/view?e=x1")
        rid = self._seed_extract_run([(a1, "fail1@example.test")])

        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "max_retries": 1, "retry_base_delay_sec": 5},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]

        def fake_live_fail(**kwargs):
            return {"accepted": True, "future": _done_future({"ok": False, "status": "failed", "error": "proxy 403"})}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=fake_live_fail):
            st1 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
            self.assertEqual(st1, bal.ITEM_STATUS_WAITING_DELAY)
            st2 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
            self.assertEqual(st2, bal.ITEM_STATUS_FAILED)

        # 手动一键重试失败项
        retry_res = bal.retry_failed_items(jid, start_workers=False, db_module=db)
        self.assertEqual(retry_res["retried_count"], 1)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_REFRESH)

        def fake_live_ok(account_id=None, **kwargs):
            if account_id:
                db.update_account_plan_check(account_id, result={"ok": True, "current_plan_type": "plus"})
            return {"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": True, "current_plan_type": "plus"}})}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=fake_live_ok):
            st3 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
        self.assertEqual(st3, bal.ITEM_STATUS_QUEUED_LIST)

        # 模拟小铺触发频率限制 -> 立即熔断暂停，账号回退 queued_list
        self.fake_cli.raise_on_add = WzypRateLimitError("触发频率校验")
        bal._process_shop_batch(self._get_job_row(jid), [self._get_item(jid, a1)], db_module=db, client=self.fake_cli)
        j_paused = bal.get_job(jid, include_items=False, db_module=db)
        self.assertEqual(j_paused["status"], bal.JOB_STATUS_PAUSED)
        self.assertIn("频率校验", j_paused["pause_reason"])
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_LIST)

        # 恢复后重新推送成功
        self.fake_cli.raise_on_add = None
        bal.resume_job(jid, start_workers=False, db_module=db)
        bal._process_shop_batch(self._get_job_row(jid), [self._get_item(jid, a1)], db_module=db, client=self.fake_cli)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_LISTED)

    def test_one_stop_streaming_triggers_immediately_per_succeeded_account(self):
        """需求 3：一条龙预设自动上架，成功一个立即触发一个，无需等待整批完成。"""
        a1 = self._insert_account("os1@example.test", otp_url="https://otp.example.test/view?e=os1")
        a2 = self._insert_account("os2@example.test", otp_url="https://otp.example.test/view?e=os2")
        rid = self._seed_one_stop_run([(a1, "os1@example.test"), (a2, "os2@example.test")], status="running")

        job = bal.ensure_one_stop_stream_job(
            rid,
            {"goods_id": 1001, "unit_cost": 5.0, "initial_delay_sec": 10},
            db_module=db,
            start_workers=False,
        )
        jid = job["id"]
        self.assertEqual(job["mode"], bal.JOB_MODE_AUTO_STREAM)
        self.assertEqual(job["total_count"], 0)

        # 一条龙期间仅 a1 到账，a2 仍在 running -> 立即触发 a1 入队（带 10s 缓冲）
        ctx = one_stop_service._RunContextImpl(
            run_id=rid,
            provider_name="sboai_upi",
            items=[],
            options={},
            provider_options={},
            control=None,
        )
        with patch.object(bal, "ensure_workers_started"):
            marked = ctx.mark_item_succeeded(a1, paid_at=db._now())
        self.assertTrue(marked)

        it1 = self._get_item(jid, a1)
        self.assertEqual(it1["status"], bal.ITEM_STATUS_WAITING_DELAY)
        self.assertEqual(it1["unit_cost"], 5.0)
        self.assertGreater(it1["next_attempt_at"], time.time())

        # get_run_detail 应携带 wzyp_list_job 及已到账行上的 wzyp_list_item
        detail = one_stop_service.get_run_detail(rid)
        self.assertIsNotNone(detail["wzyp_list_job"])
        self.assertEqual(detail["wzyp_list_job"]["id"], jid)
        self.assertEqual(detail["succeeded"][0]["wzyp_list_item"]["status"], bal.ITEM_STATUS_WAITING_DELAY)

    def test_restart_recovery_resets_inflight_safely(self):
        a1 = self._insert_account("rec1@example.test", otp_url="https://otp.example.test/view?e=r1")
        a2 = self._insert_account("rec2@example.test", otp_url="https://otp.example.test/view?e=r2")
        rid = self._seed_extract_run([(a1, "rec1@example.test"), (a2, "rec2@example.test")])
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            conn.execute("UPDATE wzyp_batch_list_items SET status = ? WHERE job_id = ? AND account_id = ?", (bal.ITEM_STATUS_REFRESHING_AT, jid, a1))
            conn.execute("UPDATE wzyp_batch_list_items SET status = ? WHERE job_id = ? AND account_id = ?", (bal.ITEM_STATUS_LISTING, jid, a2))

        recovered = bal.recover_interrupted_jobs(db_module=db, start_workers=False)
        self.assertEqual(recovered, 2)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_REFRESH)
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_FAILED)
        self.assertEqual(self._get_item(jid, a2)["next_action"], bal.ACTION_LIST_SHOP)

    def test_webui_routes_preview_start_pause_resume_retry_stop(self):
        a1 = self._insert_account("api1@example.test", otp_url="https://otp.example.test/view?e=api1")
        rid = self._seed_extract_run([(a1, "api1@example.test")])

        app = create_app(auth_code="test-auth")
        app.config["TESTING"] = True
        client = app.test_client()
        headers = {"X-Auth-Code": "test-auth", "Accept-Encoding": "identity"}

        r_prev = client.post(
            "/api/wzyp/batch-list/preview",
            json={"source_type": "extract_link", "source_run_id": rid, "goods_id": 1001},
            headers=headers,
        )
        self.assertEqual(r_prev.status_code, 200)
        d_prev = r_prev.get_json()
        self.assertTrue(d_prev["ok"])
        self.assertEqual(d_prev["eligible_count"], 1)
        self.assertEqual(d_prev["will_refresh_count"], 1)

        with patch.object(bal, "ensure_workers_started"):
            r_start = client.post(
                "/api/wzyp/batch-list/start",
                json={"source_type": "extract_link", "source_run_id": rid, "goods_id": 1001, "unit_cost": None},
                headers=headers,
            )
        self.assertEqual(r_start.status_code, 202)
        jid = r_start.get_json()["job"]["id"]

        r_get = client.get(f"/api/wzyp/batch-list/by-source/extract_link/{rid}", headers=headers)
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(r_get.get_json()["job"]["id"], jid)
        self.assertTrue(r_get.get_json()["job"]["inherit_goods_cost"])

        r_pause = client.post(f"/api/wzyp/batch-list/jobs/{jid}/pause", json={}, headers=headers)
        self.assertEqual(r_pause.status_code, 200)
        self.assertEqual(r_pause.get_json()["job"]["status"], "paused")

        with patch.object(bal, "ensure_workers_started"):
            r_resume = client.post(f"/api/wzyp/batch-list/jobs/{jid}/resume", json={}, headers=headers)
        self.assertEqual(r_resume.status_code, 200)
        self.assertEqual(r_resume.get_json()["job"]["status"], "active")

        r_stop = client.post(f"/api/wzyp/batch-list/jobs/{jid}/stop", json={}, headers=headers)
        self.assertEqual(r_stop.status_code, 200)
        self.assertEqual(r_stop.get_json()["job"]["status"], "stopped")

        with patch.object(bal, "ensure_workers_started"):
            r_retry = client.post(f"/api/wzyp/batch-list/jobs/{jid}/retry-failed", json={}, headers=headers)
        self.assertEqual(r_retry.status_code, 202)
        self.assertEqual(r_retry.get_json()["retried_count"], 1)

        # 一键提链详情接口附带 wzyp_list_job 与 wzyp_list_item
        r_det = client.get(f"/api/accounts/extract-link-batch/{rid}", headers=headers)
        self.assertEqual(r_det.status_code, 200)
        det = r_det.get_json()
        self.assertEqual(det["wzyp_list_job"]["id"], jid)
        self.assertEqual(det["succeeded"][0]["wzyp_list_item"]["account_id"], a1)

    def test_stop_while_inflight_avoids_ghost_queue_and_preserves_next_action(self):
        a1 = self._insert_account("stop1@example.test", otp_url="https://otp.example.test/view?e=st1")
        rid = self._seed_extract_run([(a1, "stop1@example.test")])
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        job, item = bal._claim_next_due_refresh_item(db)
        self.assertEqual(item["status"], bal.ITEM_STATUS_REFRESHING_AT)

        # 用户在刷新 AT 执行期间点击停止
        bal.stop_job(jid, db_module=db)

        def _fake_live(account_id, **kwargs):
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                p = json.loads(conn.execute("SELECT payload FROM accounts WHERE id = ?", (account_id,)).fetchone()["payload"])
                p["access_token"] = _make_jwt(3600)
                p["live_check_status"] = "live"
                p["live_check_ok"] = True
                p["current_plan_type"] = "plus"
                p["plan_type"] = "plus"
                conn.execute("UPDATE accounts SET payload = ? WHERE id = ?", (json.dumps(p), account_id))
            return {"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": True, "plan_type": "plus"}})}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=_fake_live):
            st = bal._run_refresh_step_for_item(job, item, db_module=db)

        self.assertEqual(st, bal.ITEM_STATUS_FAILED)
        j_after = bal.get_job(jid, include_items=True, db_module=db)
        self.assertEqual(j_after["status"], bal.JOB_STATUS_STOPPED)
        self.assertEqual(j_after["inflight_count"], 0)
        it_after = self._get_item(jid, a1)
        self.assertEqual(it_after["next_action"], bal.ACTION_LIST_SHOP)
        self.assertEqual(it_after["at_refreshed"], 1)

        # 后续手动一键重试：直接复用已验 Plus 状态进入 queued_list，不重复刷 AT
        r_retry = bal.retry_failed_items(jid, start_workers=False, db_module=db)
        self.assertEqual(r_retry["enqueue_stats"]["fast_list"], 1)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_LIST)

    def test_one_stop_start_run_auto_list_failure_does_not_leave_stuck_queued_run(self):
        from core import one_stop_providers

        a1 = self._insert_account(
            "osfail1@example.test",
            access_token=_make_jwt(3600),
            otp_url="https://otp.example.test/view?e=osf1",
        )
        prov = one_stop_providers.active_provider()
        with patch.object(prov, "validate_run_options", return_value={"skip_remote_succeeded": True}), \
             patch.object(bal, "ensure_one_stop_stream_job", side_effect=RuntimeError("模拟小铺初始化异常")):
            with self.assertRaises(RuntimeError):
                one_stop_service.start_run(
                    scope="selected",
                    account_ids=[a1],
                    skip_succeeded=False,
                    auto_list={"enabled": True, "goods_id": 1001},
                )
        # 不得残留 status IN ('queued','running') 的僵尸一条龙任务
        with closing(db._sqlite_conn()) as conn:
            active_cnt = conn.execute(
                "SELECT COUNT(*) FROM one_stop_runs WHERE status IN ('queued', 'running')"
            ).fetchone()[0]
            failed_cnt = conn.execute(
                "SELECT COUNT(*) FROM one_stop_runs WHERE status = 'failed'"
            ).fetchone()[0]
        self.assertEqual(active_cnt, 0)
        self.assertEqual(failed_cnt, 1)

    def test_p0_single_account_manual_on_active_one_stop_does_not_enable_auto_stream(self):
        """P0-01：运行中一条龙点单行上架，不得静默开启整批 auto_stream 订阅。"""
        a1 = self._insert_account("p0a@example.test", plan="plus", otp_url="https://otp.example.test/view?e=p0a")
        a2 = self._insert_account("p0b@example.test", plan="plus", otp_url="https://otp.example.test/view?e=p0b")
        rid = self._seed_one_stop_run([(a1, "p0a@example.test"), (a2, "p0b@example.test")], status="running", succeeded_ids={a1})

        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_ONE_STOP,
            source_run_id=rid,
            options={"goods_id": 1001},
            account_ids=[a1],
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        self.assertEqual(res["job"]["mode"], bal.JOB_MODE_MANUAL)

        ctx = one_stop_service._RunContextImpl(
            run_id=rid, provider_name="sboai_upi", items=[], options={}, provider_options={}, control=None,
        )
        with patch.object(bal, "ensure_workers_started"):
            self.assertTrue(ctx.mark_item_succeeded(a2, paid_at=db._now()))

        job_detail = bal.get_job(jid, include_items=True, db_module=db)
        self.assertEqual([it["account_id"] for it in job_detail["items"]], [a1])

    def test_p1_02_grouped_goods_and_cost_do_not_overwrite_inflight_items(self):
        """强P1-02：同批次先后对子集 A/B 选择不同商品与成本，实际推送分别按各自商品与成本执行。"""
        self.fake_cli.goods.append({
            "id": 1002,
            "goods_key": "g1002",
            "name": "ChatGPT Plus 高价档",
            "category_id": 10,
            "price": 25.0,
            "cost_price": 0,
            "status": 1,
            "sell_count": 0,
            "extend": {"stock_count": 0},
        })
        self.fake_cli.unsold_cards[1002] = []
        shop.refresh_goods_catalog(db_module=db, client=self.fake_cli)

        a1 = self._insert_account("grp1@example.test", plan="plus", otp_url="https://otp.example.test/view?e=g1")
        a2 = self._insert_account("grp2@example.test", plan="plus", otp_url="https://otp.example.test/view?e=g2")
        rid = self._seed_extract_run([(a1, "grp1@example.test"), (a2, "grp2@example.test")])

        r1 = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "unit_cost": 1.0},
            account_ids=[a1],
            start_workers=False,
            db_module=db,
        )
        jid = r1["job"]["id"]
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a1)["id"], plan_detected="plus", at_refreshed=1)

        bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1002, "unit_cost": 2.0},
            account_ids=[a2],
            start_workers=False,
            db_module=db,
        )
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a2)["id"], plan_detected="plus", at_refreshed=1)

        # 消费器按 (goods_id, unit_cost) 分组领取并推送
        claimed1 = bal._claim_next_shop_batch(db)
        self.assertIsNotNone(claimed1)
        self.assertEqual([it["account_id"] for it in claimed1[1]], [a1])
        bal._process_shop_batch(claimed1[0], claimed1[1], db_module=db, client=self.fake_cli)

        claimed2 = bal._claim_next_shop_batch(db)
        self.assertIsNotNone(claimed2)
        self.assertEqual([it["account_id"] for it in claimed2[1]], [a2])
        bal._process_shop_batch(claimed2[0], claimed2[1], db_module=db, client=self.fake_cli)

        acc1 = db.get_account(a1)
        acc2 = db.get_account(a2)
        self.assertEqual(acc1["sale_goods_id"], 1001)
        self.assertEqual(acc1["sale_cost"], 1.0)
        self.assertEqual(acc2["sale_goods_id"], 1002)
        self.assertEqual(acc2["sale_cost"], 2.0)

    def test_p1_03_skip_confirmed_plus_never_bypasses_plan_502_or_401_or_explicit_free(self):
        """强P1-03：勾选 skip_confirmed_plus 时，历史 Plus 不得绕过本次 502/401 套餐重查，明确 free 也不被旧字段覆盖。"""
        old_ts = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
        a1 = self._insert_account(
            "skip502@example.test",
            plan="plus",
            live_status="live",
            live_ok=True,
            live_checked_at=old_ts,
            otp_url="https://otp.example.test/view?e=s502",
        )
        a2 = self._insert_account(
            "skip401@example.test",
            plan="plus",
            live_status="live",
            live_ok=True,
            live_checked_at=old_ts,
            otp_url="https://otp.example.test/view?e=s401",
        )
        rid = self._seed_extract_run([(a1, "skip502@example.test"), (a2, "skip401@example.test")])
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "skip_confirmed_plus": True, "max_retries": 2, "retry_base_delay_sec": 5},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_REFRESH)

        # 场景 1：刷新 AT 成功（写新 live_checked_at），套餐查询 502（保留历史 current_plan_type=plus）
        def _live_502(account_id, **kwargs):
            db.update_account_liveness(account_id, {"ok": True, "status": "live", "access_token": _make_jwt(3600)})
            db.update_account_plan_check(account_id, result={"ok": False, "http_status": 502, "error": "upstream 502"})
            return {"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": False, "http_status": 502, "error": "upstream 502"}})}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=_live_502):
            st1 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
        self.assertEqual(st1, bal.ITEM_STATUS_WAITING_DELAY)
        self.assertEqual(self._get_item(jid, a1)["next_action"], bal.ACTION_RECHECK_PLAN)

        # 下一次必须真正走 plan_check_service，而不是凭历史 Plus 跳过！且若本次明确返回 free，不得被旧 has_active_subscription 覆盖
        plan_calls = []

        def _plan_free(account_id, **kwargs):
            plan_calls.append(account_id)
            return {"accepted": True, "future": _done_future({"ok": True, "current_plan_type": "free", "has_active_subscription": False})}

        with patch("core.plan_check_service.enqueue_account_plan_check", side_effect=_plan_free):
            st2 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
        self.assertEqual(plan_calls, [a1])
        self.assertNotEqual(st2, bal.ITEM_STATUS_QUEUED_LIST)

        # 场景 2：刷新 AT 成功但套餐返回 401 -> 必须回退 refresh_at 重新走 live_check_service，不得凭历史 Plus 放行
        def _live_401(account_id, **kwargs):
            db.update_account_liveness(account_id, {"ok": True, "status": "live", "access_token": _make_jwt(3600)})
            db.update_account_plan_check(account_id, result={"ok": False, "http_status": 401, "error": "HTTP 401", "needs_live_check": True})
            return {"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": False, "http_status": 401, "needs_live_check": True, "error": "HTTP 401"}})}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=_live_401):
            st_401 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a2), db_module=db)
        self.assertEqual(st_401, bal.ITEM_STATUS_WAITING_DELAY)
        self.assertEqual(self._get_item(jid, a2)["next_action"], bal.ACTION_REFRESH_AT)

        relogin_calls = []

        def _live_relogin(account_id, **kwargs):
            relogin_calls.append(account_id)
            return {"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": True, "current_plan_type": "plus"}})}

        with patch("core.live_check_service.enqueue_account_live_check", side_effect=_live_relogin):
            st_ok = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a2), db_module=db)
        self.assertEqual(relogin_calls, [a2])
        self.assertEqual(st_ok, bal.ITEM_STATUS_QUEUED_LIST)

    def test_p1_04_manual_retry_preserves_free_recheck_context_no_second_delay(self):
        """强P1-04：recheck_free_plan 失败后手动补查复用同 AT 时，保留 free_rechecked=1，确认 free 直接收口 not_plus。"""
        a1 = self._insert_account("freectx@example.test", plan="free", otp_url="https://otp.example.test/view?e=fc1")
        rid = self._seed_extract_run([(a1, "freectx@example.test")])
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "max_retries": 0, "free_recheck_delay_sec": 60},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]

        with patch("core.live_check_service.enqueue_account_live_check", return_value={"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": True, "current_plan_type": "free"}})}):
            st1 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
        self.assertEqual(st1, bal.ITEM_STATUS_WAITING_DELAY)
        self.assertEqual(self._get_item(jid, a1)["next_action"], bal.ACTION_RECHECK_FREE_PLAN)
        self.assertEqual(self._get_item(jid, a1)["free_rechecked"], 1)

        # 自动复查返回 502 且 max_retries=0 -> failed
        with patch("core.plan_check_service.enqueue_account_plan_check", return_value={"accepted": True, "future": _done_future({"ok": False, "http_status": 502, "error": "502"})}):
            st2 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
        self.assertEqual(st2, bal.ITEM_STATUS_FAILED)

        # 手动补上架 -> 保留 recheck_free_plan 与 free_rechecked=1，不重新登录且不再触发第二次 60s 延时
        bal.retry_failed_items(jid, account_ids=[a1], start_workers=False, db_module=db)
        it_retried = self._get_item(jid, a1)
        self.assertEqual(it_retried["next_action"], bal.ACTION_RECHECK_FREE_PLAN)
        self.assertEqual(it_retried["free_rechecked"], 1)

        with patch("core.live_check_service.enqueue_account_live_check") as mock_live, \
             patch("core.plan_check_service.enqueue_account_plan_check", return_value={"accepted": True, "future": _done_future({"ok": True, "current_plan_type": "free"})}):
            st3 = bal._run_refresh_step_for_item(self._get_job_row(jid), self._get_item(jid, a1), db_module=db)
        mock_live.assert_not_called()
        self.assertEqual(st3, bal.ITEM_STATUS_NOT_PLUS)

    def test_p1_05_paused_stream_records_arrivals_and_midrun_enable_reconciles_race(self):
        """强P1-05：暂停期间到账不遗漏，且中途开启流式任务在写事务内补齐已到账账号。"""
        a1 = self._insert_account("strm1@example.test", otp_url="https://otp.example.test/view?e=st1")
        a2 = self._insert_account("strm2@example.test", otp_url="https://otp.example.test/view?e=st2")
        a3 = self._insert_account("strm3@example.test", otp_url="https://otp.example.test/view?e=st3")
        rid = self._seed_one_stop_run([(a1, "strm1@example.test"), (a2, "strm2@example.test"), (a3, "strm3@example.test")], status="running", succeeded_ids={a1})

        job = bal.ensure_one_stop_stream_job(rid, {"goods_id": 1001, "initial_delay_sec": 0}, db_module=db, start_workers=False)
        jid = job["id"]
        bal.pause_job(jid, reason="限流熔断", db_module=db)

        # 暂停期间 a2 到账 -> 幂等入队且保持 paused 不擅自唤醒
        ctx = one_stop_service._RunContextImpl(
            run_id=rid, provider_name="sboai_upi", items=[], options={}, provider_options={}, control=None,
        )
        with patch.object(bal, "ensure_workers_started") as mock_wake:
            self.assertTrue(ctx.mark_item_succeeded(a2, paid_at=db._now()))
        mock_wake.assert_not_called()
        self.assertEqual(bal.get_job(jid, include_items=False, db_module=db)["status"], bal.JOB_STATUS_PAUSED)
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_QUEUED_REFRESH)

        # 若 a3 直接写入 one_stop_items.succeeded（模拟极端窗口），resume_job 也会幂等补齐
        with closing(one_stop_service._conn()) as conn, conn:
            conn.execute("UPDATE one_stop_items SET status='succeeded', completed_at=? WHERE run_id=? AND account_id=?", (db._now(), rid, a3))
        bal.resume_job(jid, db_module=db, start_workers=False)
        j_after = bal.get_job(jid, include_items=True, db_module=db)
        self.assertEqual({it["account_id"] for it in j_after["items"]}, {a1, a2, a3})

    def test_p1_06_stop_pause_retry_isolation_and_stopped_restart_recovery(self):
        """强P1-06：停止/熔断隔离、单行重试不恢复旧在途项或流式订阅、stopped 重启恢复可重试。"""
        a1 = self._insert_account("iso1@example.test", plan="plus", otp_url="https://otp.example.test/view?e=i1")
        a2 = self._insert_account("iso2@example.test", plan="plus", otp_url="https://otp.example.test/view?e=i2")
        a3 = self._insert_account("iso3@example.test", plan="plus", otp_url="https://otp.example.test/view?e=i3")
        rid = self._seed_one_stop_run(
            [(a1, "iso1@example.test"), (a2, "iso2@example.test"), (a3, "iso3@example.test")],
            status="running",
            succeeded_ids={a1, a2},
        )
        job = bal.ensure_one_stop_stream_job(rid, {"goods_id": 1001, "initial_delay_sec": 0}, db_module=db, start_workers=False)
        jid = job["id"]

        # 领取 a1 进入 refreshing_at，a2 保持 queued_refresh -> 停止整个任务
        job_row, item_a1 = bal._claim_next_due_refresh_item(db)
        self.assertEqual(item_a1["account_id"], a1)
        bal.stop_job(jid, db_module=db)
        self.assertEqual(bal.get_job(jid, include_items=False, db_module=db)["mode"], bal.JOB_MODE_MANUAL)

        # 路径 A & B：在 a1 返回之前，仅对 a2 点单行重试 -> 父任务保持 manual，且 a1 返回 Plus 仍按 stop_requested 收口为 failed
        bal.retry_failed_items(jid, account_ids=[a2], start_workers=False, db_module=db)
        self.assertEqual(bal.get_job(jid, include_items=False, db_module=db)["mode"], bal.JOB_MODE_MANUAL)

        with patch("core.live_check_service.enqueue_account_live_check", return_value={"accepted": True, "future": _done_future({"ok": True, "status": "live", "plan_result": {"ok": True, "current_plan_type": "plus"}})}):
            st_a1 = bal._run_refresh_step_for_item(job_row, item_a1, db_module=db)
        self.assertEqual(st_a1, bal.ITEM_STATUS_FAILED)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_FAILED)

        # 新到账 a3 不应被静默纳入已停止后的任务
        ctx = one_stop_service._RunContextImpl(
            run_id=rid, provider_name="sboai_upi", items=[], options={}, provider_options={}, control=None,
        )
        self.assertTrue(ctx.mark_item_succeeded(a3, paid_at=db._now()))
        self.assertNotIn(a3, {it["account_id"] for it in bal.get_job(jid, include_items=True, db_module=db)["items"]})

        # 路径 C：熔断暂停后，retry_failed_items 不得静默解除暂停
        bal.pause_job(jid, reason="鉴权失效", db_module=db)
        with self.assertRaises(ValueError):
            bal.retry_failed_items(jid, account_ids=[a1], start_workers=False, db_module=db)
        self.assertEqual(bal.get_job(jid, include_items=False, db_module=db)["status"], bal.JOB_STATUS_PAUSED)

        # 路径 D：stopped 下仍在 refreshing_at 的项经进程重启恢复，应收口为可重试 failed 而非悬挂 queued_refresh
        bal.stop_job(jid, db_module=db)
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            conn.execute("UPDATE wzyp_batch_list_items SET status = ? WHERE job_id = ? AND account_id = ?", (bal.ITEM_STATUS_REFRESHING_AT, jid, a1))
        bal.recover_interrupted_jobs(db_module=db, start_workers=False)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_FAILED)
        retry_rec = bal.retry_failed_items(jid, account_ids=[a1], start_workers=False, db_module=db)
        self.assertEqual(retry_rec["retried_count"], 1)

    def test_p1_07_shop_batch_rechecks_local_deactivated_and_free_before_push(self):
        """强P1-07：排队等待期间账号变为 free 或 deactivated，推送前本地复核必须拦截不上架。"""
        a1 = self._insert_account("chg1@example.test", plan="plus", otp_url="https://otp.example.test/view?e=c1")
        a2 = self._insert_account("chg2@example.test", plan="plus", otp_url="https://otp.example.test/view?e=c2")
        rid = self._seed_extract_run([(a1, "chg1@example.test"), (a2, "chg2@example.test")])
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a1)["id"], plan_detected="plus", at_refreshed=1)
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a2)["id"], plan_detected="plus", at_refreshed=1)

        # 模拟暂停期间 a1 降为 free，a2 被标为 deactivated
        db.update_account_plan_check(a1, result={"ok": True, "current_plan_type": "free", "has_active_subscription": False})
        db.update_account_liveness(a2, {"ok": False, "status": "deactivated", "error": "account_deactivated"})

        job_row, batch_items = bal._claim_next_shop_batch(db)
        bal._process_shop_batch(job_row, batch_items, db_module=db, client=self.fake_cli)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_NOT_PLUS)
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_SKIPPED)
        self.assertEqual(self._get_item(jid, a2)["skip_code"], "deactivated")
        self.assertEqual([c for c in self.fake_cli.calls if c[0] == "add_cards"], [])

    def test_p1_08_blank_cost_snapshots_current_goods_default_and_never_alters_past_profit(self):
        """强P1-08：带旧显式 sale_cost 的账号重新上架且本批成本留空时，按上架时的商品默认成本固化；后续改价不改历史利润与旧亏损，仅新上架按新成本。"""
        a1 = self._insert_account("oldcost1@example.test", plan="plus", otp_url="https://otp.example.test/view?e=oc1")
        a2 = self._insert_account("oldcost2@example.test", plan="plus", otp_url="https://otp.example.test/view?e=oc2")
        sale_ext.update_accounts_sale_cost_by_ids(db, account_ids=[a1, a2], sale_cost=9.5)
        sale_ext.update_accounts_sale_status_by_ids(db, status="unlisted", account_ids=[a1, a2])
        self.assertEqual(db.get_account(a1)["sale_cost"], 9.5)
        self.assertEqual(db.get_account(a2)["sale_cost"], 9.5)

        rid = self._seed_extract_run([(a1, "oldcost1@example.test"), (a2, "oldcost2@example.test")])
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001, "unit_cost": None},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a1)["id"], plan_detected="plus", at_refreshed=1)
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a2)["id"], plan_detected="plus", at_refreshed=1)
        job_row, batch_items = bal._claim_next_shop_batch(db)
        bal._process_shop_batch(job_row, batch_items, db_module=db, client=self.fake_cli)

        for aid in (a1, a2):
            acc = db.get_account(aid)
            self.assertEqual(acc["sale_status"], "listed")
            self.assertEqual(acc.get("sale_cost"), 4.2)
            with closing(db._sqlite_conn()) as conn:
                lst = conn.execute("SELECT unit_cost FROM wzyp_listings WHERE account_id = ? AND status = 'listed'", (aid,)).fetchone()
            self.assertEqual(lst["unit_cost"], 4.2)

        # 联动验证：商品默认成本 4.2 -> 8.3 时，修改前上架/已售订单利润与历史未售封号亏损均保持旧成本 4.2 不变，新上架账号按新成本 8.3
        from core import ban_monitor_ext
        ban_monitor_ext._reset_state_for_tests()
        ban_monitor_ext.ensure_ban_schema(db)
        now_sec = db._now()
        now_ts_i = int(time.time())
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            conn.execute(
                """
                INSERT INTO wzyp_orders(
                    trade_no, goods_id, goods_key, goods_name, quantity, sendout, reissue_sendout,
                    total_amount, fee, fee_payer, coupon_price, parent_id, parent_amount, net_income,
                    total_cost, cost_source, profit, missing_cost_count, remote_status, refund_resolution,
                    create_time, success_time, order_date, finalized, cards_count, matched_account_count,
                    raw_meta_json, synced_at, updated_at
                ) VALUES('T_DYN_1', 1001, 'g1001', 'ChatGPT Plus 成品号', 1, 1, 0,
                         18.0, 0.0, 0, 0.0, 0, 0.0, 18.0,
                         4.2, 'exact', 13.8, 0, 1, '',
                         ?, ?, ?, 1, 1, 1, '{}', ?, ?)
                """,
                (now_ts_i, now_ts_i, now_sec[:10], now_sec, now_sec),
            )
            conn.execute(
                """
                INSERT INTO wzyp_order_items(
                    trade_no, item_index, goods_id, email, account_id, card_secret_hash,
                    unit_cost, cost_source, allocated_income, allocated_fee, allocated_profit,
                    matched, updated_at
                ) VALUES('T_DYN_1', 0, 1001, 'oldcost1@example.test', ?, 'h1',
                         4.2, 'account', 18.0, 0.0, 13.8, 1, ?)
                """,
                (a1, now_sec),
            )
            conn.execute(
                """
                INSERT INTO ban_email_events(
                    cloudmail_email_id, case_id, send_email, subject, to_email, target_email,
                    recipient_source, ban_ts, ban_at_utc, ban_at_local, ban_date, account_id,
                    account_plan, account_paid_at, sale_status_at_ban, marked_deactivated,
                    stock_cleanup_status, stock_deleted_count, deleted_goods_id, deleted_goods_name,
                    deleted_card_ids_json, stock_cleanup_error, stock_cleaned_at, manual_loss_cost,
                    raw_meta_json, created_at, updated_at
                ) VALUES(99001, 'c1', 'noreply@openai.com', 'Your account has been deactivated',
                         'oldcost2@example.test', 'oldcost2@example.test', 'to', ?, ?, ?, ?, ?,
                         'plus', '', 'listed', 1, 'skipped', 0, 1001, 'ChatGPT Plus 成品号',
                         '[]', '', '', NULL, '{}', ?, ?)
                """,
                (now_ts_i, now_sec, now_sec, now_sec[:10], a2, now_sec, now_sec),
            )

        st_before = shop.get_profit_stats(db_module=db)
        self.assertAlmostEqual(st_before["orders"][0]["profit"], 13.8, places=2)
        self.assertAlmostEqual(st_before["kpi"]["net_profit"], 9.6, places=2)  # 18.0 - 4.2(订单成本) - 4.2(未售封号亏损)
        with closing(db._sqlite_conn()) as conn:
            bl_before = ban_monitor_ext.compute_unsold_ban_loss_in_conn(conn)
        self.assertAlmostEqual(bl_before["ban_loss"], 4.2, places=2)

        shop.update_goods_config(1001, default_cost=8.3, db_module=db)
        st_after = shop.get_profit_stats(db_module=db)
        self.assertAlmostEqual(st_after["orders"][0]["profit"], 13.8, places=2)
        self.assertAlmostEqual(st_after["kpi"]["net_profit"], 9.6, places=2)
        with closing(db._sqlite_conn()) as conn:
            bl_after = ban_monitor_ext.compute_unsold_ban_loss_in_conn(conn)
        self.assertAlmostEqual(bl_after["ban_loss"], 4.2, places=2)

        # 改价后新上架的账号（本批成本仍留空）必须固化新成本 8.3
        a_new = self._insert_account("newcost_after@example.test", plan="plus", otp_url="https://otp.example.test/view?e=nc1")
        rid_new = self._seed_extract_run([(a_new, "newcost_after@example.test")])
        res_new = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid_new,
            options={"goods_id": 1001, "unit_cost": None},
            start_workers=False,
            db_module=db,
        )
        jid_new = res_new["job"]["id"]
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid_new, a_new)["id"], plan_detected="plus", at_refreshed=1)
        job_row_new, batch_new = bal._claim_next_shop_batch(db)
        bal._process_shop_batch(job_row_new, batch_new, db_module=db, client=self.fake_cli)
        self.assertEqual(db.get_account(a_new)["sale_cost"], 8.3)
        self.assertEqual(self._get_item(jid_new, a_new)["unit_cost"], 8.3)
        ban_monitor_ext._reset_state_for_tests()

    def test_p1_09_keyword_lookup_circuit_breaks_and_never_falsely_lists_unverified_dups(self):
        """强P1-09：关键词反查遇限流必须触发熔断且不得把未核实重复卡密标为已上架；单邮箱核验完整性相互独立。"""
        a1 = self._insert_account("dup1@example.test", plan="plus", otp_url="https://otp.example.test/view?e=d1")
        a2 = self._insert_account("dup2@example.test", plan="plus", otp_url="https://otp.example.test/view?e=d2")
        rid = self._seed_extract_run([(a1, "dup1@example.test"), (a2, "dup2@example.test")])
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            options={"goods_id": 1001},
            start_workers=False,
            db_module=db,
        )
        jid = res["job"]["id"]
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a1)["id"], plan_detected="plus", at_refreshed=1)

        # 场景 A：all_duplicate=True + list_cards 抛 WzypRateLimitError -> 必须熔断暂停且不得标 listed
        def _all_dup_add(goods_id, content, first=0, remove_repeat=1):
            return {"code": 0, "msg": "去重后没有可添加的卡密", "total": 1, "duplicate": 1, "added": 0, "all_duplicate": True}

        def _rate_limit_list(*args, **kwargs):
            raise WzypRateLimitError("关键词反查触发频率校验")

        job_row, batch_a1 = bal._claim_next_shop_batch(db)
        with patch.object(self.fake_cli, "add_cards", side_effect=_all_dup_add), \
             patch.object(self.fake_cli, "list_cards", side_effect=_rate_limit_list):
            bal._process_shop_batch(job_row, batch_a1, db_module=db, client=self.fake_cli)

        self.assertEqual(bal.get_job(jid, include_items=False, db_module=db)["status"], bal.JOB_STATUS_PAUSED)
        self.assertIn("频率校验", bal.get_job(jid, include_items=False, db_module=db)["pause_reason"])
        # 未核实项安全标 failed 待人工核对，避免恢复暂停后无条件重复推送
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_FAILED)
        self.assertEqual(self._get_item(jid, a1)["next_action"], bal.ACTION_LIST_SHOP)
        self.assertEqual(db.get_account(a1)["sale_status"], "unlisted")

        # 场景 B：同一批 [a1, a2] 全重复，a1 核验完整为空，a2 分页不完整 -> a1 标 skipped，a2 标 failed，均不得误标 listed
        bal.resume_job(jid, db_module=db, start_workers=False)
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a1)["id"], plan_detected="plus", at_refreshed=1)
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid, a2)["id"], plan_detected="plus", at_refreshed=1)

        def _partial_list(goods_id, *, keywords="", **kwargs):
            if "dup1@example.test" in keywords:
                return {"total": 0, "list": []}
            return {"total": 30, "list": [{"id": 999, "secret": "other@example.test---p---t---u"}]}

        job_row2, batch_both = bal._claim_next_shop_batch(db)
        with patch.object(self.fake_cli, "add_cards", side_effect=_all_dup_add), \
             patch.object(self.fake_cli, "list_cards", side_effect=_partial_list):
            bal._process_shop_batch(job_row2, batch_both, db_module=db, client=self.fake_cli)

        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_SKIPPED)
        self.assertEqual(self._get_item(jid, a1)["skip_code"], "remote_duplicate_not_in_stock")
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_FAILED)
        self.assertEqual(db.get_account(a1)["sale_status"], "unlisted")
        self.assertEqual(db.get_account(a2)["sale_status"], "unlisted")

        # 场景 C（P0-R2-01）：部分重复（added=1, duplicate=1, all_duplicate=False）+ 成本留空 + B 反查限流中断
        # -> A 正常上架且清成本动态继承；B 绝不误标 listed、绝不清除原有显式 sale_cost=9.5、不写虚假库存；恢复不重推 A
        from core.wzyp_client import parse_add_cards_message

        a3 = self._insert_account("pdup_ok@example.test", plan="plus", otp_url="https://otp.example.test/view?e=pd3")
        a4 = self._insert_account("pdup_keep@example.test", plan="plus", otp_url="https://otp.example.test/view?e=pd4")
        sale_ext.update_accounts_sale_cost_by_ids(db, account_ids=[a4], sale_cost=9.5)
        sale_ext.update_accounts_sale_status_by_ids(db, status="unlisted", account_ids=[a4])
        rid_c = self._seed_extract_run([(a3, "pdup_ok@example.test"), (a4, "pdup_keep@example.test")])
        res_c = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=rid_c,
            options={"goods_id": 1001, "unit_cost": None},
            start_workers=False,
            db_module=db,
        )
        jid_c = res_c["job"]["id"]
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid_c, a3)["id"], plan_detected="plus", at_refreshed=1)
        bal._mark_item_queued_list_in_db(db, item_id=self._get_item(jid_c, a4)["id"], plan_detected="plus", at_refreshed=1)

        def _partial_dup_add(goods_id, content, first=0, remove_repeat=1):
            # 仅将 a3 写入在售库存，a4 为去重且不在在售库存
            for ln in content.splitlines():
                if "pdup_ok@example.test" in ln:
                    self.fake_cli.unsold_cards[goods_id].append({"id": 777001, "secret": ln, "status": 0})
            msg = "共2张卡密，去除重复1张，成功添加1张"
            return {"code": 1, "msg": msg, **parse_add_cards_message(msg)}

        def _lookup_a3_ok_a4_ratelimit(goods_id, *, keywords="", **kwargs):
            if "pdup_ok@example.test" in keywords:
                rows = [c for c in self.fake_cli.unsold_cards[goods_id] if "pdup_ok@example.test" in c["secret"]]
                return {"total": len(rows), "list": rows}
            raise WzypRateLimitError("部分重复反查触发频率校验")

        job_row_c, batch_c = bal._claim_next_shop_batch(db)
        # 固定批次顺序为 [a3, a4]，精确复现“A 反查成功、随后 B 反查触发限流”的部分重复场景
        batch_c = sorted(batch_c, key=lambda it: 0 if int(it["account_id"]) == a3 else 1)
        with patch.object(self.fake_cli, "add_cards", side_effect=_partial_dup_add), \
             patch.object(self.fake_cli, "list_cards", side_effect=_lookup_a3_ok_a4_ratelimit):
            out_c = bal._process_shop_batch(job_row_c, batch_c, db_module=db, client=self.fake_cli)

        self.assertEqual(out_c["listed_ids"], [a3])
        self.assertEqual(self._get_item(jid_c, a3)["status"], bal.ITEM_STATUS_LISTED)
        self.assertEqual(db.get_account(a3)["sale_status"], "listed")
        self.assertEqual(db.get_account(a3).get("sale_cost"), 4.2)

        # B(a4) 原有显式成本 9.5 完整保留，状态仍为 unlisted，且绝无虚假 listed 库存记录
        self.assertEqual(self._get_item(jid_c, a4)["status"], bal.ITEM_STATUS_FAILED)
        self.assertEqual(self._get_item(jid_c, a4)["next_action"], bal.ACTION_LIST_SHOP)
        self.assertEqual(db.get_account(a4)["sale_status"], "unlisted")
        self.assertEqual(db.get_account(a4)["sale_cost"], 9.5)
        with closing(db._sqlite_conn()) as conn:
            a4_listings = conn.execute("SELECT COUNT(*) FROM wzyp_listings WHERE account_id = ?", (a4,)).fetchone()[0]
        self.assertEqual(a4_listings, 0)

        # 父任务正确触发熔断暂停；恢复后不得重复推送已明确成功的 a3，也不无条件重推未核实的 a4
        self.assertEqual(bal.get_job(jid_c, include_items=False, db_module=db)["status"], bal.JOB_STATUS_PAUSED)
        bal.resume_job(jid_c, db_module=db, start_workers=False)
        self.assertIsNone(bal._claim_next_shop_batch(db))

    def test_p1_10_one_stop_start_wzyp_config_error_returns_http_400(self):
        """强P1-10：一条龙启动时小铺未配置或商品不存在，接口必须返回 HTTP 400 而非 500。"""
        from core import one_stop_providers

        a1 = self._insert_account("os400@example.test", access_token=_make_jwt(3600), otp_url="https://otp.example.test/view?e=400")
        app = create_app(auth_code="test-auth")
        app.config["TESTING"] = True
        client = app.test_client()
        headers = {"X-Auth-Code": "test-auth", "Accept-Encoding": "identity"}
        prov = one_stop_providers.active_provider()

        with patch.object(prov, "validate_run_options", return_value={"skip_remote_succeeded": True}):
            # 商品不存在 -> 400
            r_missing_goods = client.post(
                "/api/one-stop/runs",
                json={"scope": "selected", "account_ids": [a1], "skip_succeeded": False, "auto_list": {"enabled": True, "goods_id": 999999}},
                headers=headers,
            )
            self.assertEqual(r_missing_goods.status_code, 400)
            self.assertFalse(r_missing_goods.get_json()["ok"])

            # 未配置小铺凭证 -> 400
            with patch.object(wzyp_cfg, "WZYP_MERCHANT_TOKEN", ""):
                r_no_cfg = client.post(
                    "/api/one-stop/runs",
                    json={"scope": "selected", "account_ids": [a1], "skip_succeeded": False, "auto_list": {"enabled": True, "goods_id": 1001}},
                    headers=headers,
                )
            self.assertEqual(r_no_cfg.status_code, 400)
            self.assertFalse(r_no_cfg.get_json()["ok"])

    def test_mode1_direct_plus_one_stop_and_preset_quota(self):
        """模式 1（默认 Plus 直接上架）：一条龙成功即跳过刷 AT、标 Plus + 写入预选限额并直接入队上架，不伪造查活/查套餐字段。"""
        a1 = self._insert_account("dp1@example.test", plan="free", otp_url="https://otp.example.test/view?e=dp1")
        a2 = self._insert_account("dp2@example.test", plan="plus", otp_url="https://otp.example.test/view?e=dp2")
        # a2 已有实测 Plus 限额 weekly -> 默认模式 1 不覆写已有实测限额
        with db._LOCK, db._account_for_update(a2) as row:
            row["quota_check_status"] = "success"
            row["quota_plan_type"] = "plus"
            row["quota_type"] = "weekly"
            row["quota_type_label"] = "周限"

        rid = self._seed_one_stop_run([(a1, "dp1@example.test"), (a2, "dp2@example.test")], status="running")
        job = bal.ensure_one_stop_stream_job(
            rid,
            {
                "goods_id": 1001,
                "verify_mode": bal.VERIFY_MODE_DIRECT_PLUS,
                "preset_quota_type": "5h_weekly",
                "unit_cost": 5.5,
            },
            db_module=db,
            start_workers=False,
        )
        jid = int(job["id"])
        self.assertEqual(job["verify_mode"], bal.VERIFY_MODE_DIRECT_PLUS)
        self.assertEqual(job["preset_quota_type"], "5h_weekly")
        self.assertEqual(job["preset_quota_label"], "5小时+周限")

        # 一条龙单账号成功触发钩子 -> 立即跳过刷 AT 直接进入 queued_list
        with patch("core.batch_auto_list_ext.ensure_workers_started"):
            self.assertTrue(bal.on_one_stop_item_succeeded(rid, a1, db_module=db))
            self.assertTrue(bal.on_one_stop_item_succeeded(rid, a2, db_module=db))

        it1 = self._get_item(jid, a1)
        it2 = self._get_item(jid, a2)
        self.assertEqual(it1["status"], bal.ITEM_STATUS_QUEUED_LIST)
        self.assertEqual(it1["verify_mode"], bal.VERIFY_MODE_DIRECT_PLUS)
        self.assertEqual(it2["status"], bal.ITEM_STATUS_QUEUED_LIST)
        # 绝不进入刷 AT 队列
        self.assertIsNone(bal._claim_next_due_refresh_item(db))

        acc1 = db.get_account(a1)
        self.assertEqual(acc1["current_plan_type"], "plus")
        self.assertEqual(acc1["plan_type"], "plus")
        self.assertEqual(acc1["subscription_plan"], "chatgptplusplan")
        self.assertTrue(acc1["has_active_subscription"])
        self.assertEqual(acc1["quota_type"], "5h_weekly")
        self.assertEqual(acc1["quota_type_label"], "5小时+周限")
        self.assertEqual(acc1["plan_confirm_source"], "auto_list_direct")
        self.assertFalse(acc1.get("live_check_ok"))
        self.assertNotEqual(acc1.get("plan_check_status"), "success")

        acc2 = db.get_account(a2)
        self.assertEqual(acc2["quota_type"], "weekly")  # 保留已有实测限额
        self.assertEqual(acc2["quota_type_label"], "周限")

        # 串行推送链动小铺直接成功
        job_row, batch = bal._claim_next_shop_batch(db)
        out = bal._process_shop_batch(job_row, batch, db_module=db, client=self.fake_cli)
        self.assertEqual(set(out["listed_ids"]), {a1, a2})
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_LISTED)
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_LISTED)

    def test_extract_link_pix_payment_trigger_and_non_pix_reject(self):
        """提链仅 PIX 支持模式 1/2 且由查支付成功触发（支持批量查与单号查），非 PIX 明确拒绝。"""
        from core import pix_payment_status_service as pix_svc

        url1 = "https://payments.stripe.com/qr/instructions/CDQQ_AUTO_LIST_1"
        url2 = "https://payments.stripe.com/qr/instructions/CDQQ_AUTO_LIST_2"
        a1 = self._insert_account("pix1@example.test", plan="free", otp_url="https://otp.example.test/view?e=p1")
        a2 = self._insert_account("pix2@example.test", plan="free", otp_url="https://otp.example.test/view?e=p2")
        for aid, u in ((a1, url1), (a2, url2)):
            with db._LOCK, db._account_for_update(aid) as row:
                row["extract_link_status"] = "success"
                row["extract_link_type"] = "pix"
                row["extract_link_long_url"] = u
                row["extract_link_expires_at"] = "1797390000"

        now = db._now()
        with closing(batch_extract_link_service._conn()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO batch_extract_link_runs(status, provider, link_type, created_at, finished_at, payload) VALUES('completed', 'pix', 'pix', ?, ?, ?)",
                (now, now, json.dumps({"status": "completed", "provider": "pix", "link_type": "pix", "succeeded_count": 2})),
            )
            pix_rid = int(cur.lastrowid)
            conn.execute(
                "UPDATE batch_extract_link_runs SET payload = ? WHERE id = ?",
                (json.dumps({"id": pix_rid, "status": "completed", "provider": "pix", "link_type": "pix", "succeeded_count": 2}), pix_rid),
            )
            for aid, em, u in ((a1, "pix1@example.test", url1), (a2, "pix2@example.test", url2)):
                conn.execute(
                    "INSERT INTO batch_extract_link_items(run_id, account_id, email, status, link_type, long_url, updated_at, completed_at) VALUES(?, ?, ?, 'succeeded', 'pix', ?, ?, ?)",
                    (pix_rid, aid, em, u, now, now),
                )

            cur2 = conn.execute(
                "INSERT INTO batch_extract_link_runs(status, provider, link_type, created_at, finished_at, payload) VALUES('completed', 'lumen_flow', 'ideal', ?, ?, ?)",
                (now, now, json.dumps({"status": "completed", "provider": "lumen_flow", "link_type": "ideal", "succeeded_count": 1})),
            )
            ideal_rid = int(cur2.lastrowid)
            conn.execute(
                "INSERT INTO batch_extract_link_items(run_id, account_id, email, status, link_type, long_url, updated_at, completed_at) VALUES(?, ?, ?, 'succeeded', 'ideal', 'https://pay.int31.space/live/1', ?, ?)",
                (ideal_rid, a1, "pix1@example.test", now, now),
            )

        # 非 PIX 提链拒绝开启模式 1 / 2
        with self.assertRaises(ValueError):
            bal.ensure_extract_link_stream_job(ideal_rid, {"goods_id": 1001, "verify_mode": bal.VERIFY_MODE_DIRECT_PLUS}, db_module=db, start_workers=False)
        with self.assertRaises(ValueError):
            bal.start_batch_auto_list(
                source_type=bal.SOURCE_EXTRACT_LINK,
                source_run_id=ideal_rid,
                options={"goods_id": 1001, "verify_mode": bal.VERIFY_MODE_EMAIL_CONFIRM},
                db_module=db,
                start_workers=False,
            )

        # PIX 提链开启模式 1 监听（初始 0 个已查支付成功 -> 不把未支付项提前刷成 skipped，保持 auto_stream 监听）
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=pix_rid,
            options={"goods_id": 1001, "verify_mode": bal.VERIFY_MODE_DIRECT_PLUS, "preset_quota_type": "weekly"},
            db_module=db,
            start_workers=False,
        )
        jid = int(res["job"]["id"])
        self.assertEqual(res["job"]["mode"], bal.JOB_MODE_AUTO_STREAM)
        self.assertEqual(res["enqueue_stats"]["enqueued"], 0)
        self.assertEqual(res["enqueue_stats"]["skipped"], 0)

        def _stripe_html(state: str) -> str:
            b64 = base64.b64encode(json.dumps({
                "type": "qr_instructions",
                "payment_method_type": "pix",
                "intent_state": state,
                "server_timestamp": int(time.time()),
                "client_secret": "seti_1Test_secret_abc",
                "publishable_key": "pk_live_123",
            }).encode("utf-8")).decode("ascii")
            return f'<html><head><meta id="payload" data-message="{b64}" /></head></html>'

        class _Resp:
            def __init__(self, text: str = "", json_data=None):
                self.status_code = 200
                self.text = text
                self._json = json_data

            def json(self):
                if self._json is None:
                    raise ValueError("not json")
                return self._json

        # 第 1 次批量查支付：a1 succeeded，a2 仍未支付 -> 仅 a1 自动触发标 Plus + 周限 + 入队上架
        def fake_get_batch(url, **kwargs):
            if url == url1:
                return _Resp(_stripe_html("succeeded"))
            if url == url2:
                return _Resp(_stripe_html("requires_action"))
            return _Resp(json_data={"status": "requires_action"})

        with patch.object(pix_svc, "_http_get_with_fallback", side_effect=fake_get_batch), \
             patch("core.batch_auto_list_ext.ensure_workers_started"):
            chk1 = pix_svc.check_batch_run_payment_status(pix_rid)
        self.assertEqual(chk1["paid_count"], 1)
        self.assertEqual(bal.get_job(jid, include_items=False, db_module=db)["status"], bal.JOB_STATUS_ACTIVE)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_LIST)
        self.assertEqual(db.get_account(a1)["current_plan_type"], "plus")
        self.assertEqual(db.get_account(a1)["quota_type"], "weekly")
        with closing(db._sqlite_conn()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM wzyp_batch_list_items WHERE job_id = ? AND account_id = ?", (jid, a2)).fetchone())

        # 推送 a1 上架
        job_row, batch = bal._claim_next_shop_batch(db)
        bal._process_shop_batch(job_row, batch, db_module=db, client=self.fake_cli)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_LISTED)

        # 第 2 次单账号查支付：a2 变为 succeeded -> 自动唤醒任务并推送 a2 上架
        with patch.object(pix_svc, "_http_get_with_fallback", return_value=_Resp(_stripe_html("succeeded"))), \
             patch("core.batch_auto_list_ext.ensure_workers_started"):
            chk2 = pix_svc.check_account_payment_status(a2)
        self.assertEqual(chk2["payment_status"], "succeeded")
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_QUEUED_LIST)
        self.assertEqual(db.get_account(a2)["current_plan_type"], "plus")
        self.assertEqual(db.get_account(a2)["quota_type"], "weekly")

    def test_mode2_email_confirm_delay_retries_match_timeout_and_fallbacks(self):
        """模式 2（查邮箱确认后变 Plus 上架）：首查 30s -> 每 60s 重试 3 次（共 4 次）-> 命中标 Plus 上架 / 超时可手动确认或转刷 AT。"""
        from datetime import timezone
        from config import email as email_cfg
        from core import plan_confirm_email_ext as pce

        pce._reset_state_for_tests()
        self.addCleanup(pce._reset_state_for_tests)

        now_ts = int(time.time())
        uuid1 = "11111111-1111-1111-1111-111111111111"
        uuid2 = "22222222-2222-2222-2222-222222222222"
        a1 = self._insert_account("ic+01@icloud.com", plan="free", otp_url="https://otp.example.test/view?e=m1")
        a2 = self._insert_account("ic+02@icloud.com", plan="free", otp_url="https://otp.example.test/view?e=m2")
        a3 = self._insert_account("deadmail@example.test", plan="free", otp_url="https://otp.example.test/view?e=m3")
        for aid, uid in ((a1, uuid1), (a2, uuid2)):
            with db._LOCK, db._account_for_update(aid) as row:
                row["account_id"] = uid

        rid = self._seed_one_stop_run(
            [(a1, "ic+01@icloud.com"), (a2, "ic+02@icloud.com"), (a3, "deadmail@example.test")],
            status="running",
        )

        with patch.multiple(email_cfg, CLOUDMAIL_API_BASE="https://mail.example.test", CLOUDMAIL_AUTH_TOKEN="tok"), \
             patch.object(pce, "SYNC_MIN_COOLDOWN_SEC", 0.0):
            job = bal.ensure_one_stop_stream_job(
                rid,
                {
                    "goods_id": 1001,
                    "verify_mode": bal.VERIFY_MODE_EMAIL_CONFIRM,
                    "preset_quota_type": "5w",
                    "email_initial_delay_sec": 30,
                    "email_retry_interval_sec": 60,
                    "email_max_retries": 3,
                },
                db_module=db,
                start_workers=False,
            )
            jid = int(job["id"])

            with patch("core.batch_auto_list_ext.ensure_workers_started"):
                with db._LOCK, closing(one_stop_service._conn()) as conn, conn:
                    for x in (a1, a2, a3):
                        conn.execute(
                            "UPDATE one_stop_items SET status = 'succeeded', stage = 'succeeded' WHERE run_id = ? AND account_id = ?",
                            (rid, x),
                        )
                bal.on_one_stop_item_succeeded(rid, a1, db_module=db)
                bal.on_one_stop_item_succeeded(rid, a2, db_module=db)
                bal.on_one_stop_item_succeeded(rid, a3, db_module=db)

            # 刚到账 -> waiting_delay（首查延时 ~30s）
            it1 = self._get_item(jid, a1)
            self.assertEqual(it1["status"], bal.ITEM_STATUS_WAITING_DELAY)
            self.assertEqual(it1["next_action"], bal.ACTION_CONFIRM_EMAIL)
            self.assertGreater(float(it1["next_attempt_at"]), time.time() + 15)

            # a3 在等待期间被标记为 deactivated -> 查邮箱时自动跳过，不标记 Plus
            with db._LOCK, db._account_for_update(a3) as row:
                row["live_check_status"] = "deactivated"

            def _make_due(*acc_ids):
                with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                    for x in acc_ids:
                        conn.execute(
                            "UPDATE wzyp_batch_list_items SET next_attempt_at = ? WHERE job_id = ? AND account_id = ?",
                            (time.time() - 1, jid, x),
                        )

            mailbox: list[dict] = []

            def fake_cm_fetch(body: dict) -> list[dict]:
                after_id = int(body.get("afterEmailId") or 0)
                return [m for m in mailbox if int(m["emailId"]) > after_id]

            # 第 1 次查（首查）：邮箱暂无邮件 -> a1/a2 进 waiting_delay (attempt_count=1, +60s)，a3 被 skipped(deactivated)
            _make_due(a1, a2, a3)
            self.assertEqual(bal._process_due_email_confirm_items(db, fetch_emails_fn=fake_cm_fetch), 3)
            self.assertEqual(self._get_item(jid, a3)["status"], bal.ITEM_STATUS_SKIPPED)
            self.assertEqual(self._get_item(jid, a3)["skip_code"], "deactivated")
            self.assertEqual(self._get_item(jid, a1)["attempt_count"], 1)
            self.assertEqual(self._get_item(jid, a2)["attempt_count"], 1)

            # 第 2 次查：阿拉伯语 Plus 邮件到达（仅匹配 a1 的 UUID，iCloud 剥离 +01），a2 仍无
            utc_now = datetime.fromtimestamp(int(time.time()), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            mailbox.append({
                "emailId": 9001,
                "sendEmail": "noreply_at_tm_openai_com_x@icloud.com",
                "toEmail": "icloud-fwd@domain.test",
                "recipient": json.dumps([{"address": "ic@icloud.com", "name": ""}]),
                "recipientHeaders": "X-ICLOUD-HME: d=icloud.com p=ic@icloud.com s=noreply@tm.openai.com\nReceived: from mail.mandrillapp.com",
                "subject": "ChatGPT - خطتك الجديدة",
                "createTime": utc_now,
                "text": f"ChatGPT Plus Subscription\nsub_1TArabConfirm01\nhttps://chatgpt.com/account/subscription?account_id={uuid1}",
                "content": f"<p>ChatGPT Plus Subscription sub_1TArabConfirm01 {uuid1}</p>",
            })
            _make_due(a1, a2)
            self.assertEqual(bal._process_due_email_confirm_items(db, fetch_emails_fn=fake_cm_fetch), 2)

            it1_hit = self._get_item(jid, a1)
            self.assertEqual(it1_hit["status"], bal.ITEM_STATUS_QUEUED_LIST)
            self.assertEqual(it1_hit["confirm_email_id"], 9001)
            self.assertEqual(it1_hit["confirm_sub_id"], "sub_1TArabConfirm01")
            acc1 = db.get_account(a1)
            self.assertEqual(acc1["current_plan_type"], "plus")
            self.assertEqual(acc1["quota_type"], "5w")
            self.assertEqual(acc1["quota_type_label"], "5周限")
            self.assertEqual(acc1["plan_confirm_source"], "auto_list_email")
            self.assertEqual(acc1["plan_confirm_sub_id"], "sub_1TArabConfirm01")
            # a2 未被串号
            self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_WAITING_DELAY)
            self.assertEqual(self._get_item(jid, a2)["attempt_count"], 2)

            # 第 3 次查（attempt 2 -> 3）和第 4 次查（attempt 3 >= max_retries=3 -> failed email_confirm_timeout）
            _make_due(a2)
            bal._process_due_email_confirm_items(db, fetch_emails_fn=fake_cm_fetch)
            self.assertEqual(self._get_item(jid, a2)["attempt_count"], 3)
            self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_WAITING_DELAY)

            _make_due(a2)
            bal._process_due_email_confirm_items(db, fetch_emails_fn=fake_cm_fetch)
            it2_fail = self._get_item(jid, a2)
            self.assertEqual(it2_fail["status"], bal.ITEM_STATUS_FAILED)
            self.assertEqual(it2_fail["skip_code"], "email_confirm_timeout")
            self.assertEqual(db.get_account(a2)["current_plan_type"], "free")

            # 兜底 1：超时项可手动「转刷 AT 上架」
            r_at = bal.retry_failed_items(
                jid,
                account_ids=[a2],
                override_verify_mode=bal.VERIFY_MODE_REFRESH_AT,
                db_module=db,
                start_workers=False,
            )
            self.assertEqual(r_at["retried_count"], 1)
            self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_QUEUED_REFRESH)
            self.assertEqual(self._get_item(jid, a2)["next_action"], bal.ACTION_REFRESH_AT)

    def test_standard_manual_confirm_plus_on_refresh_at_mode_and_routes(self):
        """全模式标配：现有刷新 AT 模式下的 failed / not_plus 项支持单行与批量手动「确认Plus上架」，且遵守暂停熔断与废号拦截。"""
        a1 = self._insert_account("m0_fail@example.test", plan="free", otp_url="https://otp.example.test/view?e=f1")
        a2 = self._insert_account("m0_notplus@example.test", plan="free", otp_url="https://otp.example.test/view?e=f2")
        a3 = self._insert_account("m0_dead@example.test", plan="free", otp_url="https://otp.example.test/view?e=f3")
        rid = self._seed_one_stop_run(
            [(a1, "m0_fail@example.test"), (a2, "m0_notplus@example.test"), (a3, "m0_dead@example.test")],
            status="completed",
            succeeded_ids={a1, a2, a3},
        )
        res = bal.start_batch_auto_list(
            source_type=bal.SOURCE_ONE_STOP,
            source_run_id=rid,
            options={"goods_id": 1001, "verify_mode": bal.VERIFY_MODE_REFRESH_AT},
            db_module=db,
            start_workers=False,
        )
        jid = int(res["job"]["id"])

        # 模拟模式 0 执行后：a1 failed，a2 not_plus，a3 failed 且后续账号变为 deactivated
        now = db._now()
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            conn.execute("UPDATE wzyp_batch_list_items SET status = 'failed', last_error = 'proxy err', updated_at = ? WHERE job_id = ? AND account_id = ?", (now, jid, a1))
            conn.execute("UPDATE wzyp_batch_list_items SET status = 'not_plus', last_error = 'free', updated_at = ? WHERE job_id = ? AND account_id = ?", (now, jid, a2))
            conn.execute("UPDATE wzyp_batch_list_items SET status = 'failed', last_error = 'err', updated_at = ? WHERE job_id = ? AND account_id = ?", (now, jid, a3))
        with db._LOCK, db._account_for_update(a3) as row:
            row["live_check_status"] = "deactivated"

        app = create_app(auth_code="test-auth")
        app.config["TESTING"] = True
        client = app.test_client()
        headers = {"X-Auth-Code": "test-auth", "Accept-Encoding": "identity"}

        # 1) 预览接口返回新模式字段
        r_prev = client.post(
            "/api/wzyp/batch-list/preview",
            json={"source_type": "one_stop", "source_run_id": rid, "verify_mode": "direct_plus", "preset_quota_type": "5h_weekly"},
            headers=headers,
        )
        self.assertEqual(r_prev.status_code, 200)
        prev_json = r_prev.get_json()
        self.assertEqual(prev_json["verify_mode"], "direct_plus")
        self.assertEqual(prev_json["preset_quota_type"], "5h_weekly")
        self.assertGreaterEqual(prev_json["will_fast_list_count"], 2)

        # 2) 任务暂停时，confirm-plus 必须遵守熔断返回 400
        bal.pause_job(jid, reason="测试风控暂停", db_module=db)
        r_paused = client.post(
            f"/api/wzyp/batch-list/jobs/{jid}/confirm-plus",
            json={"account_ids": [a1], "preset_quota_type": "5h_weekly"},
            headers=headers,
        )
        self.assertEqual(r_paused.status_code, 400)
        bal.resume_job(jid, db_module=db, start_workers=False)

        # 3) 单行手动确认 Plus（a1: failed -> queued_list + Plus + 5h_weekly，零刷 AT）
        with patch("core.batch_auto_list_ext.ensure_workers_started"):
            r_one = client.post(
                f"/api/wzyp/batch-list/jobs/{jid}/confirm-plus",
                json={"account_ids": [a1], "preset_quota_type": "5h_weekly"},
                headers=headers,
            )
        self.assertEqual(r_one.status_code, 202)
        self.assertEqual(r_one.get_json()["confirmed_count"], 1)
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_LIST)
        acc1 = db.get_account(a1)
        self.assertEqual(acc1["current_plan_type"], "plus")
        self.assertEqual(acc1["quota_type"], "5h_weekly")
        self.assertEqual(acc1["plan_confirm_source"], "auto_list_manual_plus")

        # 4) 批量手动确认剩余失败/非 Plus（a2: not_plus 正常确认上架；a3: deactivated 被拦截跳过且绝不标 Plus）
        with patch("core.batch_auto_list_ext.ensure_workers_started"):
            r_all = client.post(
                f"/api/wzyp/batch-list/jobs/{jid}/confirm-plus",
                json={"include_not_plus": True, "preset_quota_type": ""},
                headers=headers,
            )
        self.assertEqual(r_all.status_code, 202)
        self.assertEqual(r_all.get_json()["confirmed_count"], 1)
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_QUEUED_LIST)
        self.assertEqual(db.get_account(a2)["current_plan_type"], "plus")
        self.assertEqual(self._get_item(jid, a3)["status"], bal.ITEM_STATUS_SKIPPED)
        self.assertEqual(self._get_item(jid, a3)["skip_code"], "deactivated")
        self.assertEqual(db.get_account(a3)["current_plan_type"], "free")

        # 推送到假链动小铺，a1/a2 成功上架
        job_row, batch = bal._claim_next_shop_batch(db)
        out = bal._process_shop_batch(job_row, batch, db_module=db, client=self.fake_cli)
        self.assertEqual(set(out["listed_ids"]), {a1, a2})
        self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_LISTED)
        self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_LISTED)

    def test_review_fixes_cooldown_rollback_scoped_email_retry_and_pix_stream_refresh_at(self):
        """Review 修复回归：同步冷却不消耗重试次数、查邮箱异常回滚不卡 checking_email、only_email_failed 不误伤小铺失败项、PIX 流式刷AT不预入队未支付项。"""
        from config import email as email_cfg
        from core import plan_confirm_email_ext as pce

        pce._reset_state_for_tests()
        self.addCleanup(pce._reset_state_for_tests)

        a1 = self._insert_account("rev1@example.test", plan="free", otp_url="https://otp.example.test/view?e=r1")
        a2 = self._insert_account("rev2@example.test", plan="plus", otp_url="https://otp.example.test/view?e=r2")
        rid = self._seed_one_stop_run([(a1, "rev1@example.test"), (a2, "rev2@example.test")], status="completed", succeeded_ids={a1, a2})

        with patch.multiple(email_cfg, CLOUDMAIL_API_BASE="https://mail.example.test", CLOUDMAIL_AUTH_TOKEN="tok"):
            res = bal.start_batch_auto_list(
                source_type=bal.SOURCE_ONE_STOP,
                source_run_id=rid,
                options={
                    "goods_id": 1001,
                    "verify_mode": bal.VERIFY_MODE_EMAIL_CONFIRM,
                    "email_retry_interval_sec": 60,
                    "email_max_retries": 2,
                },
                account_ids=[a1],
                db_module=db,
                start_workers=False,
            )
            jid = int(res["job"]["id"])

            # 1) 同步命中短冷却（skipped_cooldown=True）-> 不消耗 attempt_count，且仅短延后而非 60s
            with patch.object(pce, "SYNC_MIN_COOLDOWN_SEC", 3.0), \
                 patch.object(pce, "sync_plan_confirm_emails", return_value={"ok": True, "skipped_cooldown": True, "emails_scanned": 0, "matched_inserted": 0}):
                bal._process_due_email_confirm_items(db)
            it1 = self._get_item(jid, a1)
            self.assertEqual(it1["status"], bal.ITEM_STATUS_WAITING_DELAY)
            self.assertEqual(it1["attempt_count"], 0)
            self.assertLess(float(it1["next_attempt_at"]) - time.time(), 10.0)

            # 2) 查邮箱领取后意外抛异常 -> 必须回滚为 queued_email，绝不卡死在 checking_email
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("UPDATE wzyp_batch_list_items SET status = 'queued_email', next_attempt_at = 0 WHERE job_id = ? AND account_id = ?", (jid, a1))
            with patch.object(bal, "_load_accounts_map", side_effect=RuntimeError("db hiccup")):
                with self.assertRaises(RuntimeError):
                    bal._process_due_email_confirm_items(db)
            self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_EMAIL)

            # 3) only_email_failed=True 仅将邮件超时项转为刷新 AT，绝不误伤已确认 Plus 仅小铺推送失败的 a2
            now = db._now()
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute(
                    "UPDATE wzyp_batch_list_items SET status = 'failed', next_action = 'confirm_email', skip_code = 'email_confirm_timeout', updated_at = ? WHERE job_id = ? AND account_id = ?",
                    (now, jid, a1),
                )
                conn.execute(
                    """
                    INSERT INTO wzyp_batch_list_items(
                        job_id, account_id, email, status, next_action, verify_mode, preset_quota_type,
                        at_refreshed, free_rechecked, attempt_count, next_attempt_at, plan_detected,
                        last_error, skip_code, goods_id, goods_name, unit_cost, created_at, updated_at, completed_at
                    ) VALUES(?, ?, 'rev2@example.test', 'failed', 'list_shop', 'email_confirm', '',
                             1, 0, 1, 0, 'plus', 'shop err', '', 1001, 'ChatGPT Plus 成品号', NULL, ?, ?, ?)
                    """,
                    (jid, a2, now, now, now),
                )
            r_scoped = bal.retry_failed_items(
                jid,
                override_verify_mode=bal.VERIFY_MODE_REFRESH_AT,
                only_email_failed=True,
                db_module=db,
                start_workers=False,
            )
            self.assertEqual(r_scoped["retried_count"], 1)
            self.assertEqual(self._get_item(jid, a1)["status"], bal.ITEM_STATUS_QUEUED_REFRESH)
            self.assertEqual(self._get_item(jid, a2)["status"], bal.ITEM_STATUS_FAILED)
            self.assertEqual(self._get_item(jid, a2)["next_action"], bal.ACTION_LIST_SHOP)

        # 4) PIX 提链 auto_stream 即使处于 refresh_at 模式，调整配置也不会把未支付链接提前刷进 AT 刷新队列
        pix_rid = self._seed_extract_run([(a1, "rev1@example.test"), (a2, "rev2@example.test")])
        bal.ensure_extract_link_stream_job(
            pix_rid,
            {"goods_id": 1001, "verify_mode": bal.VERIFY_MODE_REFRESH_AT},
            db_module=db,
            start_workers=False,
        )
        res_adj = bal.start_batch_auto_list(
            source_type=bal.SOURCE_EXTRACT_LINK,
            source_run_id=pix_rid,
            mode=bal.JOB_MODE_AUTO_STREAM,
            options={"goods_id": 1001, "verify_mode": bal.VERIFY_MODE_REFRESH_AT, "unit_cost": 6.0},
            db_module=db,
            start_workers=False,
        )
        self.assertEqual(res_adj["enqueue_stats"]["enqueued"], 0)
        self.assertEqual(res_adj["enqueue_stats"]["skipped"], 0)


if __name__ == "__main__":
    unittest.main()
