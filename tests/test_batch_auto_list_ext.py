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

        # 动态继承商品成本：accounts.payload.sale_cost 不应被写死，wzyp_listings.unit_cost 为 NULL
        acc1 = db.get_account(a1)
        self.assertEqual(acc1["sale_status"], "listed")
        self.assertIsNone(acc1.get("sale_cost"))
        with closing(db._sqlite_conn()) as conn:
            lrow = conn.execute("SELECT unit_cost FROM wzyp_listings WHERE account_id = ? AND status = 'listed'", (a1,)).fetchone()
        self.assertIsNone(lrow["unit_cost"])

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

        def fake_live_ok(**kwargs):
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


if __name__ == "__main__":
    unittest.main()
