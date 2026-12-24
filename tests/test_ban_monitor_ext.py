# -*- coding: utf-8 -*-
"""Cloud Mail 封号邮件监控、自动标废、小铺删库亏损、补发预警与分段条件封号率测试。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from config import ban_monitor as ban_cfg
from config import wzyp_shop as wzyp_cfg
from core import account_sale_status_ext as sale_ext
from core import ban_monitor_ext as ban_ext
from core import db
from core import wzyp_shop_ext as shop_ext
from core.wzyp_client import WzypClient, WzypError
from webui.app import create_app


class _FakeWzypShopClient(WzypClient):
    """纯内存模拟链动小铺，用于测试全商品未售卡密匹配、删库及订单拉取。"""

    def __init__(self):
        super().__init__(base_url="https://wzyp.cn", merchant_token="FAKE_TOKEN", request_delay_ms=0)
        self.goods = [
            {
                "id": 1001,
                "goods_key": "g_plus_a",
                "name": "Plus 商品 A",
                "category_id": 1,
                "price": 20.0,
                "cost_price": 0,
                "status": 1,
                "sell_count": 5,
                "extend": {"stock_count": 3},
            },
            {
                "id": 1002,
                "goods_key": "g_plus_b",
                "name": "Plus 商品 B（未勾选同步）",
                "category_id": 1,
                "price": 12.0,
                "cost_price": 0,
                "status": 1,
                "sell_count": 2,
                "extend": {"stock_count": 1},
            },
            {
                "id": 1003,
                "goods_key": "g_empty",
                "name": "空库存商品 C",
                "category_id": 1,
                "price": 10.0,
                "cost_price": 0,
                "status": 1,
                "sell_count": 0,
                "extend": {"stock_count": 0},
            },
        ]
        self.unsold_cards: dict[int, list[dict]] = {1001: [], 1002: [], 1003: []}
        self.orders_list: list[dict] = []
        self.order_details: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.fail_batch_delete = False

    def check_token(self) -> bool:
        self.calls.append(("check_token", {}))
        return True

    def list_all_goods(self, *, max_pages: int = 20) -> list[dict]:
        self.calls.append(("list_all_goods", {}))
        out = []
        for g in self.goods:
            item = dict(g)
            item["extend"] = {"stock_count": len(self.unsold_cards.get(int(g["id"]), []))}
            out.append(item)
        return out

    def list_all_cards_with_meta(self, goods_id: int, *, status: str = "0", page_size: int = 200, max_pages: int = 50):
        self.calls.append(("list_all_cards", {"goods_id": goods_id, "status": status}))
        return list(self.unsold_cards.get(int(goods_id), [])), True

    def batch_delete_cards(self, goods_id: int, card_ids: list[int]) -> dict:
        self.calls.append(("batch_delete_cards", {"goods_id": goods_id, "ids": list(card_ids)}))
        if self.fail_batch_delete:
            raise WzypError("模拟批量删除接口不支持")
        id_set = set(int(x) for x in card_ids)
        self.unsold_cards[int(goods_id)] = [
            c for c in self.unsold_cards.get(int(goods_id), []) if int(c["id"]) not in id_set
        ]
        return {"code": 1, "msg": "ok"}

    def delete_card(self, goods_id: int, card_id: int) -> dict:
        self.calls.append(("delete_card", {"goods_id": goods_id, "id": int(card_id)}))
        self.unsold_cards[int(goods_id)] = [
            c for c in self.unsold_cards.get(int(goods_id), []) if int(c["id"]) != int(card_id)
        ]
        return {"code": 1, "msg": "ok"}

    def list_orders(self, *, current: int = 1, page_size: int = 50, status: int = 999, start_time: int = 0, end_time: int = 0, **kwargs):
        self.calls.append(("list_orders", {"status": status, "start_time": start_time, "end_time": end_time}))
        matched = [
            o for o in self.orders_list
            if (status == 999 or int(o.get("status", 1)) == status)
            and (start_time <= 0 or int(o.get("create_time", 0)) >= start_time)
            and (end_time <= 0 or int(o.get("create_time", 0)) <= end_time)
        ]
        return {"total": len(matched), "list": matched}

    def get_order_info(self, trade_no: str, *, throttle: bool = True) -> dict:
        self.calls.append(("get_order_info", {"trade_no": trade_no}))
        return dict(self.order_details[trade_no])


class BanMonitorExtTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self._orig_accounts_json = db._ACCOUNTS_JSON
        self._orig_outlook_json = db._OUTLOOK_JSON
        self._orig_jobs_json = db._JOBS_JSON
        db._ACCOUNTS_JSON = self.tmp_dir / "accounts.json"
        db._OUTLOOK_JSON = self.tmp_dir / "outlook.json"
        db._JOBS_JSON = self.tmp_dir / "jobs.json"
        db._SQLITE_READY = False
        db._SQLITE_READY_PATH = None
        shop_ext._reset_state_for_tests()
        ban_ext._reset_state_for_tests()
        db._ensure_sqlite()
        ban_ext.ensure_ban_schema(db)

        self._orig_ban_cfg = {
            "BAN_MONITOR_ENABLED": ban_cfg.BAN_MONITOR_ENABLED,
            "BAN_MONITOR_INTERVAL_MINUTES": ban_cfg.BAN_MONITOR_INTERVAL_MINUTES,
            "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK": ban_cfg.BAN_MONITOR_AUTO_DELETE_WZYP_STOCK,
            "BAN_MONITOR_REISSUE_WINDOW_MINUTES": ban_cfg.BAN_MONITOR_REISSUE_WINDOW_MINUTES,
            "BAN_MONITOR_DEFAULT_PLUS_COST": ban_cfg.BAN_MONITOR_DEFAULT_PLUS_COST,
        }
        self._orig_wzyp_token = wzyp_cfg.WZYP_MERCHANT_TOKEN
        ban_cfg.BAN_MONITOR_AUTO_DELETE_WZYP_STOCK = True
        ban_cfg.BAN_MONITOR_REISSUE_WINDOW_MINUTES = 30
        ban_cfg.BAN_MONITOR_DEFAULT_PLUS_COST = ""
        wzyp_cfg.WZYP_MERCHANT_TOKEN = "FAKE_TOKEN"

    def tearDown(self):
        for k, v in self._orig_ban_cfg.items():
            setattr(ban_cfg, k, v)
        wzyp_cfg.WZYP_MERCHANT_TOKEN = self._orig_wzyp_token
        db._ACCOUNTS_JSON = self._orig_accounts_json
        db._OUTLOOK_JSON = self._orig_outlook_json
        db._JOBS_JSON = self._orig_jobs_json
        db._SQLITE_READY = False
        db._SQLITE_READY_PATH = None
        shop_ext._reset_state_for_tests()
        ban_ext._reset_state_for_tests()
        self._tmp.cleanup()

    def _insert_account(
        self,
        acc_id: int,
        email: str,
        *,
        plan: str = "plus",
        paid_at: str | None = None,
        sale_status: str = "unlisted",
        sale_cost: float | None = None,
        sale_goods_id: int | None = None,
        live_status: str = "live",
        live_checked_at: str | None = None,
        archived: int = 0,
    ) -> None:
        now = db._now()
        payload = {
            "id": acc_id,
            "email": email,
            "status": "success",
            "current_plan_type": plan,
            "plan_type": plan,
            "live_check_status": live_status,
            "live_check_ok": live_status == "live",
            "sale_status": sale_status,
            "sold": sale_status == "sold",
            "listed": sale_status == "listed",
            "created_at": now,
            "updated_at": now,
        }
        if paid_at:
            payload["one_stop_paid_at"] = paid_at
        if sale_cost is not None:
            payload["sale_cost"] = sale_cost
        if sale_goods_id is not None:
            payload["sale_goods_id"] = sale_goods_id
        if live_checked_at:
            payload["live_checked_at"] = live_checked_at
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            conn.execute(
                """
                INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload)
                VALUES(?, ?, 'success', ?, ?, ?, ?)
                """,
                (acc_id, email, archived, now, now, json.dumps(payload, ensure_ascii=False)),
            )

    def _insert_goods(self, goods_id: int, name: str, *, default_cost: float | None = None, sync_enabled: int = 1, stock_count: int = 0):
        now = db._now()
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO wzyp_goods(
                    goods_id, goods_key, name, category_id, price, cost_price,
                    remote_status, stock_count, sell_count, sync_enabled, default_cost, synced_at, updated_at
                )
                VALUES(?, ?, ?, 1, 20.0, 0, 1, ?, 0, ?, ?, ?, ?)
                """,
                (goods_id, f"k_{goods_id}", name, stock_count, sync_enabled, default_cost, now, now),
            )

    def _insert_completed_order(
        self,
        trade_no: str,
        goods_id: int,
        emails: list[str],
        *,
        sold_ts: int,
        total_amount: float = 20.0,
        fee: float = 0.6,
        remote_status: int = 1,
    ) -> None:
        now = db._now()
        detail = {
            "trade_no": trade_no,
            "goods": {"id": goods_id, "goods_key": f"k_{goods_id}", "name": f"商品#{goods_id}"},
            "goods_name": f"商品#{goods_id}",
            "quantity": len(emails),
            "sendout": len(emails),
            "reissue_sendout": 0,
            "total_amount": total_amount,
            "fee": fee,
            "fee_payer": 1,
            "coupon_price": 0,
            "parent_id": 0,
            "parent_amount": 0,
            "status": remote_status,
            "create_time": sold_ts - 5,
            "success_time": sold_ts,
            "response": {"cards": [f"{em}---pw---totp---https://otp.test" for em in emails]},
        }
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            shop_ext._ingest_order_detail_in_conn(conn, list_row=None, detail=detail, now=now)

    def test_classify_multilingual_ban_emails_and_extract_target(self):
        samples = [
            ("trustandsafety@tm.openai.com", "OpenAI - Access Deactivated [C-0dc8RPpJa9rP]", True),
            ("trustandsafety@tm1.openai.com", "OpenAI - Accès désactivé[C-bWFiUJwLIiMw]", True),
            ("trustandsafety@tm.openai.com", "OpenAI - Accesso disattivato [C-8oC2oF4JLyIl]", True),
            ("trustandsafety@tm.openai.com", "OpenAI – Acesso desativado [C-1a2b3c4d5e]", True),
            ("trustandsafety@tm.openai.com", "OpenAI – Zugriff deaktiviert [C-9z8y7x6w]", True),
            ("trustandsafety@tm.openai.com", "OpenAI - Akses Dinyahaktifkan [C-abcd1234]", True),
            ("trustandsafety@tm.openai.com", "Your ChatGPT account has been closed  [C-tHDkyVyGfyfu]", True),
            ("trustandsafety_at_tm_openai_com_z5b97a34_21vz@icloud.com", "OpenAI - Accès désactivé [C-QblUZzskGvn2]", True),
            ("noreply@tm.openai.com", "Your ChatGPT code is 654321", False),
            ("support@other-vendor.com", "Ticket received [C-12345678]", False),
        ]
        for sender, subject, expected in samples:
            res = ban_ext.classify_ban_email({"sendEmail": sender, "subject": subject, "recipientHeaders": ""})
            self.assertEqual(bool(res), expected, f"sender={sender!r} subject={subject!r}")

        # 1) Direct domain email
        em, src = ban_ext.extract_target_email({
            "toEmail": "UserA@zhiaojiyun.com",
            "recipient": '[{"address":"UserA@zhiaojiyun.com","name":""}]',
            "recipientHeaders": "",
        })
        self.assertEqual(em, "usera@zhiaojiyun.com")
        self.assertEqual(src, "direct_to_email")

        # 2) iCloud SendGrid VERP +suffix
        em, src = ban_ext.extract_target_email({
            "toEmail": "icloud-515137599@zhiaojiyun.com",
            "recipient": '[{"address":"stilt.sappy.8t@icloud.com","name":"Hide My Email"}]',
            "recipientHeaders": (
                "Received-SPF: pass (spf.icloud.com: domain of "
                "bounces+20216706-4619-stilt.sappy.8t+xxxc11wcv=icloud.com@em7877.tm.openai.com)\n"
                "To: Hide My Email <stilt.sappy.8t@icloud.com>\n"
                "X-ICLOUD-HME: p=stilt.sappy.8t@icloud.com; f=icloud-515137599@zhiaojiyun.com; s=trustandsafety@tm.openai.com"
            ),
        })
        self.assertEqual(em, "stilt.sappy.8t+xxxc11wcv@icloud.com")
        self.assertEqual(src, "icloud_verp")

        # 3) iCloud Mailgun VERP +suffix
        em, src = ban_ext.extract_target_email({
            "toEmail": "icloud-999@zhiaojiyun.com",
            "recipient": '[{"address":"alice.demo@icloud.com"}]',
            "recipientHeaders": "spf=pass domain of bounce+6e40ad.b462b7-alice.demo+tag99=icloud.com@v5101.send.mailgun.net",
        })
        self.assertEqual(em, "alice.demo+tag99@icloud.com")
        self.assertEqual(src, "icloud_verp")

        # 4) iCloud bare address without VERP
        em, src = ban_ext.extract_target_email({
            "toEmail": "icloud-1559851905@zhiaojiyun.com",
            "recipient": '[{"address":"roe_client.6z@icloud.com","name":"Hide My Email"}]',
            "recipientHeaders": "X-ICLOUD-HME: p=roe_client.6z@icloud.com; s=trustandsafety@tm.openai.com",
        })
        self.assertEqual(em, "roe_client.6z@icloud.com")
        self.assertEqual(src, "icloud_recipient")

    def test_incremental_sync_auto_deactivate_delete_all_goods_and_reissue_alerts(self):
        # 准备账号与商品
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.5, sync_enabled=1, stock_count=2)
        self._insert_goods(1002, "Plus 商品 B（未勾选同步）", default_cost=4.0, sync_enabled=0, stock_count=1)
        self._insert_goods(1003, "空库存商品 C", default_cost=3.0, sync_enabled=1, stock_count=0)

        now_utc = datetime(2026, 12, 21, 4, 0, 0, tzinfo=timezone.utc)
        ban_ts_base = int(now_utc.timestamp())
        ban_utc_str = now_utc.strftime("%Y-%m-%d %H:%M:%S")
        local_paid = (now_utc.astimezone().replace(tzinfo=None) - timedelta(days=2)).isoformat(timespec="seconds")

        # acc 1: 在售于商品 1001，有明确账号成本 3.2
        self._insert_account(1, "listed1@zhiaojiyun.com", plan="plus", paid_at=local_paid, sale_status="listed", sale_cost=3.2, sale_goods_id=1001)
        # acc 2: 在售于未勾选同步的商品 1002，无账号成本（应自动删库并回退商品默认成本 4.0）
        self._insert_account(2, "stilt.sappy.8t+tag2@icloud.com", plan="plus", paid_at=local_paid, sale_status="listed", sale_cost=None)
        # acc 3: 未上架小铺的 Plus 号（应计入封号亏损，使用全局默认 Plus 成本 2.5）
        self._insert_account(3, "unlisted_plus@zhiaojiyun.com", plan="plus", paid_at=local_paid, sale_status="unlisted", sale_cost=None)
        # acc 4: 封号后 10 分钟才售出的订单（必须触发补发提醒，且不重复计未售封号亏损）
        self._insert_account(4, "sold_after_ban@zhiaojiyun.com", plan="plus", paid_at=local_paid, sale_status="sold", sale_cost=3.0, sale_goods_id=1001)
        # acc 5: 售出后 20 分钟内封号的订单（必须触发补发提醒）
        self._insert_account(5, "ban_in_20m@zhiaojiyun.com", plan="plus", paid_at=local_paid, sale_status="sold", sale_cost=3.0, sale_goods_id=1001)
        # acc 6: 售出后 60 分钟才封号的订单（超出 30 分钟窗口，不应触发补发提醒）
        self._insert_account(6, "ban_after_60m@zhiaojiyun.com", plan="plus", paid_at=local_paid, sale_status="sold", sale_cost=3.0, sale_goods_id=1001)

        self._insert_completed_order("ORD_AFTER_BAN", 1001, ["sold_after_ban@zhiaojiyun.com"], sold_ts=ban_ts_base + 600, total_amount=20.0, fee=0.6)
        self._insert_completed_order("ORD_IN_20M", 1001, ["ban_in_20m@zhiaojiyun.com"], sold_ts=ban_ts_base - 1200, total_amount=20.0, fee=0.6)
        self._insert_completed_order("ORD_AFTER_60M", 1001, ["ban_after_60m@zhiaojiyun.com"], sold_ts=ban_ts_base - 3600, total_amount=20.0, fee=0.6)

        ban_cfg.BAN_MONITOR_DEFAULT_PLUS_COST = "2.5"

        fake_shop = _FakeWzypShopClient()
        fake_shop.unsold_cards[1001] = [
            {"id": 9001, "secret": "listed1@zhiaojiyun.com---pw---totp---url"},
            {"id": 9002, "secret": "keep_alive@zhiaojiyun.com---pw---totp---url"},
        ]
        fake_shop.unsold_cards[1002] = [
            {"id": 9101, "secret": "stilt.sappy.8t+tag2@icloud.com---pw---totp---url"},
        ]

        # 模拟新版 Cloud Mail 元数据响应（不含 content/text）
        mailbox = [
            {"emailId": 100, "createTime": ban_utc_str, "sendEmail": "noreply@tm.openai.com", "subject": "Your ChatGPT code is 123456", "toEmail": "keep_alive@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
            {"emailId": 101, "createTime": ban_utc_str, "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Access Deactivated [C-AAA111]", "toEmail": "listed1@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
            {"emailId": 102, "createTime": ban_utc_str, "sendEmail": "trustandsafety_at_tm_openai_com_x@icloud.com", "subject": "OpenAI - Accès désactivé[C-BBB222]", "toEmail": "icloud-1@zhiaojiyun.com", "recipient": '[{"address":"stilt.sappy.8t@icloud.com"}]', "recipientHeaders": "spf=pass bounces+1-aa-stilt.sappy.8t+tag2=icloud.com@em7877.tm.openai.com"},
            {"emailId": 103, "createTime": ban_utc_str, "sendEmail": "trustandsafety@tm.openai.com", "subject": "Your ChatGPT account has been closed  [C-CCC333]", "toEmail": "unlisted_plus@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
            {"emailId": 104, "createTime": ban_utc_str, "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Accesso disattivato [C-DDD444]", "toEmail": "sold_after_ban@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
            {"emailId": 105, "createTime": ban_utc_str, "sendEmail": "trustandsafety@tm1.openai.com", "subject": "OpenAI – Zugriff deaktiviert [C-EEE555]", "toEmail": "ban_in_20m@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
            {"emailId": 106, "createTime": ban_utc_str, "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Access Deactivated [C-FFF666]", "toEmail": "ban_after_60m@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
        ]
        cm_calls: list[dict] = []

        def fake_fetch(body: dict):
            cm_calls.append(dict(body))
            after_id = int(body.get("afterEmailId") or 0)
            size = int(body.get("size") or 200)
            return [m for m in mailbox if m["emailId"] > after_id][:size]

        res = ban_ext.run_ban_sync(
            trigger="manual",
            db_module=db,
            fetch_emails_fn=fake_fetch,
            wzyp_client=fake_shop,
            now_ts=ban_ts_base + 700,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["emails_scanned"], 7)
        self.assertEqual(res["ban_emails_found"], 6)
        self.assertEqual(res["accounts_deactivated"], 6)
        self.assertEqual(res["stock_deleted"], 2)
        self.assertEqual(res["reissue_alerts_added"], 2)
        self.assertEqual(res["meta_mode"], "1")

        # 确认全商品（含 sync_enabled=0 的商品 1002）均已删除对应未售卡密，且未误删 keep_alive，且跳过空库存 1003
        self.assertEqual([c["id"] for c in fake_shop.unsold_cards[1001]], [9002])
        self.assertEqual(fake_shop.unsold_cards[1002], [])
        scanned_gids = [c[1]["goods_id"] for c in fake_shop.calls if c[0] == "list_all_cards"]
        self.assertEqual(scanned_gids, [1001, 1002])

        # 确认本地账号已全部变 deactivated，且删库账号从 listed 转为 unlisted
        with closing(db._sqlite_conn()) as conn:
            for aid in (1, 2, 3, 4, 5, 6):
                pl = json.loads(conn.execute("SELECT payload FROM accounts WHERE id = ?", (aid,)).fetchone()["payload"])
                self.assertEqual(pl["live_check_status"], "deactivated")
                self.assertFalse(pl["live_check_ok"])
            pl1 = json.loads(conn.execute("SELECT payload FROM accounts WHERE id = 1").fetchone()["payload"])
            self.assertEqual(pl1["sale_status"], "unlisted")
            self.assertTrue(pl1["ban_stock_deleted"])

        # 确认补发预警只包含 ORD_AFTER_BAN 与 ORD_IN_20M，不含 ORD_AFTER_60M
        reissues = ban_ext.list_reissue_alerts(status="pending", db_module=db)
        self.assertEqual(reissues["pending_order_count"], 2)
        pending_tns = {o["trade_no"] for o in reissues["orders"]}
        self.assertEqual(pending_tns, {"ORD_AFTER_BAN", "ORD_IN_20M"})

        # 标记 ORD_AFTER_BAN 为已补发后，待补发数立刻降为 1，且再次同步不会复活
        r_res = ban_ext.resolve_reissue_alert(trade_no="ORD_AFTER_BAN", action="reissued", db_module=db)
        self.assertEqual(r_res["pending_order_count"], 1)

        # 验证利润统计：3 笔订单净利 = 3 * (19.4 - 3.0) = 49.2；未售封号亏损 = 3.2(acc1) + 4.0(acc2商品默认) + 2.5(acc3默认Plus) = 9.7
        # 扣减后净利润 = 49.2 - 9.7 = 39.5；已售封号(acc4/5/6)不重复计亏
        stats = shop_ext.get_profit_stats(db_module=db)
        kpi = stats["kpi"]
        self.assertAlmostEqual(kpi["order_profit"], 49.2, places=2)
        self.assertAlmostEqual(kpi["ban_loss"], 9.7, places=2)
        self.assertEqual(kpi["ban_count"], 3)
        self.assertEqual(kpi["ban_stock_deleted_count"], 2)
        self.assertAlmostEqual(kpi["net_profit"], 39.5, places=2)
        self.assertEqual(kpi["pending_reissue_count"], 1)

        # 第二次增量同步：只发 afterEmailId=106 且不带 startTime，0 新邮件 -> 0 次链动小铺请求！
        fake_shop.calls.clear()
        cm_calls.clear()
        res2 = ban_ext.run_ban_sync(
            trigger="scheduled",
            db_module=db,
            fetch_emails_fn=fake_fetch,
            wzyp_client=fake_shop,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["emails_scanned"], 0)
        self.assertEqual(len(cm_calls), 1)
        self.assertEqual(cm_calls[0].get("afterEmailId"), 106)
        self.assertNotIn("startTime", cm_calls[0])
        self.assertEqual(fake_shop.calls, [])
        # 已补发的订单依然保持不在待补发列表中
        self.assertEqual(ban_ext.list_reissue_alerts(status="pending", db_module=db)["pending_order_count"], 1)

    def test_reverse_hook_order_ingested_after_ban_triggers_reissue_and_refund_clears_it(self):
        now_utc = datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc)
        ban_ts = int(now_utc.timestamp())
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.0)
        self._insert_account(10, "late_sold@zhiaojiyun.com", plan="plus", sale_status="listed", sale_cost=3.0)

        # 先收到封号邮件
        res = ban_ext.run_ban_sync(
            trigger="manual",
            cleanup_stock=False,
            db_module=db,
            fetch_emails_fn=lambda body: [
                {
                    "emailId": 500,
                    "createTime": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
                    "sendEmail": "trustandsafety@tm.openai.com",
                    "subject": "OpenAI - Access Deactivated [C-LATE001]",
                    "toEmail": "late_sold@zhiaojiyun.com",
                    "recipient": "[]",
                    "recipientHeaders": "",
                }
            ] if int(body.get("afterEmailId") or 0) < 500 else [],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(ban_ext.list_reissue_alerts(status="pending", db_module=db)["pending_order_count"], 0)

        # 5 分钟后客户买走了这张卡，链动小铺订单入库 -> 反向钩子自动生成补发提醒！
        self._insert_completed_order("ORD_LATE", 1001, ["late_sold@zhiaojiyun.com"], sold_ts=ban_ts + 300)
        pending = ban_ext.list_reissue_alerts(status="pending", db_module=db)
        self.assertEqual(pending["pending_order_count"], 1)
        self.assertEqual(pending["items"][0]["trigger_reason"], "banned_before_sale")

        # 若该订单后续退款（remote_status=3），自动消解待补发提醒
        self._insert_completed_order("ORD_LATE", 1001, ["late_sold@zhiaojiyun.com"], sold_ts=ban_ts + 300, remote_status=3)
        self.assertEqual(ban_ext.list_reissue_alerts(status="pending", db_module=db)["pending_order_count"], 0)

    def test_legacy_cloudmail_fallback_without_after_email_id(self):
        # 模拟旧版 Cloud Mail Worker（忽略 afterEmailId、返回带 content/text、按 startTime 过滤）
        raw_emails = [
            {"emailId": 201, "createTime": "2026-12-20 10:00:00", "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Access Deactivated [C-OLD1]", "toEmail": "a@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": "", "content": "<p>x</p>", "text": "x"},
            {"emailId": 202, "createTime": "2026-12-20 10:05:00", "sendEmail": "noreply@tm.openai.com", "subject": "Your ChatGPT code is 111222", "toEmail": "b@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": "", "content": "<p>x</p>", "text": "x"},
        ]
        legacy_calls: list[dict] = []

        def legacy_fetch(body: dict):
            legacy_calls.append(dict(body))
            st = str(body.get("startTime") or "")
            return [m for m in raw_emails if not st or m["createTime"] >= st]

        r1 = ban_ext.run_ban_sync(trigger="manual", cleanup_stock=False, db_module=db, fetch_emails_fn=legacy_fetch)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["meta_mode"], "0")
        self.assertEqual(r1["ban_emails_found"], 1)

        # 追加一封新邮件，第二次同步必带 startTime 且不会重复入库 201
        raw_emails.append(
            {"emailId": 203, "createTime": "2026-12-20 10:10:00", "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Access Deactivated [C-OLD2]", "toEmail": "c@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": "", "content": "<p>x</p>", "text": "x"}
        )
        legacy_calls.clear()
        r2 = ban_ext.run_ban_sync(trigger="manual", cleanup_stock=False, db_module=db, fetch_emails_fn=legacy_fetch)
        self.assertTrue(r2["ok"])
        self.assertEqual(legacy_calls[0].get("startTime"), "2026-12-20 10:05:00")
        self.assertEqual(r2["ban_emails_found"], 1)
        self.assertEqual(len(ban_ext.list_ban_events(db_module=db)), 2)

    def test_cohort_ban_rates_5stage_conditional_no_leaks(self):
        ref_now = datetime(2026, 12, 21, 12, 0, 0)
        d6 = ref_now - timedelta(days=6)                  # 2026-12-15：满足全部 5 档满期
        d5 = ref_now - timedelta(days=5)                  # 2026-12-16：全员 1 天内封，验证后续档位 0 存活分母
        d3_6 = ref_now - timedelta(days=3, hours=14)      # 2026-12-17：满 1/2/3 天，未满 4 天
        d1_5 = ref_now - timedelta(days=1, hours=12)      # 2026-12-20：仅满 1 天，未满 2 天
        d0 = ref_now - timedelta(hours=6)                 # 2026-12-21：未满 1 天

        # Cohort A (6天前, 7个 Plus, 含 1 个已归档)：逐档递减剔除前序已封 + 4+天覆盖 >5 天不漏算
        # - acc 101: 12h 封 -> 仅 1d (0-1)
        self._insert_account(101, "p1@t.com", plan="plus", paid_at=d6.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d6 + timedelta(hours=12)).isoformat(timespec="seconds"), archived=1)
        # - acc 102: 1.5d 封 -> 仅 2d (1-2)
        self._insert_account(102, "p2@t.com", plan="plus", paid_at=d6.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d6 + timedelta(days=1, hours=12)).isoformat(timespec="seconds"))
        # - acc 103: 2.5d 封 -> 仅 3d (2-3)
        self._insert_account(103, "p3@t.com", plan="plus", paid_at=d6.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d6 + timedelta(days=2, hours=12)).isoformat(timespec="seconds"))
        # - acc 104: 3.5d 封 -> 仅 4d (3-4)
        self._insert_account(104, "p4@t.com", plan="plus", paid_at=d6.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d6 + timedelta(days=3, hours=12)).isoformat(timespec="seconds"))
        # - acc 105: 4.5d 封 -> 仅 4d_plus (>4)
        self._insert_account(105, "p5@t.com", plan="plus", paid_at=d6.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d6 + timedelta(days=4, hours=12)).isoformat(timespec="seconds"))
        # - acc 106: 5.6d 封 -> 仅 4d_plus (>4，验证 >5 天绝不漏算)
        self._insert_account(106, "p6@t.com", plan="plus", paid_at=d6.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d6 + timedelta(days=5, hours=14)).isoformat(timespec="seconds"))
        # - acc 107: 至今存活 -> 进入全部 5 档分母
        self._insert_account(107, "p7@t.com", plan="plus", paid_at=d6.isoformat(timespec="seconds"), live_status="live")

        # Cohort E (5天前, 1个 Plus, 8h 已封 -> 后续 2d/3d/4d/4d_plus 分母均为 0 且 age_mature=True)
        self._insert_account(501, "p8@t.com", plan="plus", paid_at=d5.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d5 + timedelta(hours=8)).isoformat(timespec="seconds"))

        # Cohort B (3.58天前, 2个 Plus): 1个在 3.4d 封(落入 4d 未满期已封，不稀释 4d 满期也不进 3d)，1个存活
        self._insert_account(201, "p9@t.com", plan="plus", paid_at=d3_6.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d3_6 + timedelta(days=3, hours=10)).isoformat(timespec="seconds"))
        self._insert_account(202, "p10@t.com", plan="plus", paid_at=d3_6.isoformat(timespec="seconds"), live_status="live")

        # Cohort C (1.5天前, 2个 Plus): 仅满 1d（1个 10h 封，1个存活）
        self._insert_account(301, "p11@t.com", plan="plus", paid_at=d1_5.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d1_5 + timedelta(hours=10)).isoformat(timespec="seconds"))
        self._insert_account(302, "p12@t.com", plan="plus", paid_at=d1_5.isoformat(timespec="seconds"), live_status="live")

        # Cohort D (6小时前, 1个 Plus, 2h 已封 -> 1d 未满期已封，不稀释 1d 满期分母)
        self._insert_account(401, "p13@t.com", plan="plus", paid_at=d0.isoformat(timespec="seconds"), live_status="deactivated", live_checked_at=(d0 + timedelta(hours=2)).isoformat(timespec="seconds"))

        # Free 账号（无论是否封号，一律排除！）
        self._insert_account(901, "free1@t.com", plan="free", paid_at=None, live_status="deactivated", live_checked_at=d6.isoformat(timespec="seconds"))

        rates = ban_ext.get_ban_rate_stats(now_dt=ref_now, db_module=db)
        self.assertEqual(rates["mode"], "conditional_interval")
        self.assertEqual(rates["bucket_keys"], ["1d", "2d", "3d", "4d", "4d_plus"])
        self.assertEqual(rates["total_paid_accounts"], 13)
        self.assertEqual(rates["total_banned_paid_accounts"], 10)

        # 守恒断言：所有档位（满期封 + 未满期封）之和严格等于总封号数，零重算、零漏算
        total_partitioned = sum(w["banned_count"] + w["immature_banned"] for w in rates["windows"].values())
        self.assertEqual(total_partitioned, rates["total_banned_paid_accounts"])

        # 1d (0-1]: 满期 = A(7)+E(1)+B(2)+C(2) = 12; 被封 = acc101+acc501+acc301 = 3 -> 25.0%; 未满期封 = 1 (acc401)
        w1 = rates["windows"]["1d"]
        self.assertEqual(w1["mature_total"], 12)
        self.assertEqual(w1["banned_count"], 3)
        self.assertAlmostEqual(w1["rate_pct"], 25.0, places=2)
        self.assertEqual(w1["immature_banned"], 1)

        # 2d (1-2]: 剔除 <=1d 已封后，满期存活 = A(6)+E(0)+B(2) = 8; 被封 = acc102 = 1 -> 12.5%
        w2 = rates["windows"]["2d"]
        self.assertEqual(w2["mature_total"], 8)
        self.assertEqual(w2["banned_count"], 1)
        self.assertAlmostEqual(w2["rate_pct"], 12.5, places=2)
        self.assertEqual(w2["immature_banned"], 0)

        # 3d (2-3]: 剔除 <=2d 已封后，满期存活 = A(5)+B(2) = 7; 被封 = acc103 = 1 -> 14.29%
        w3 = rates["windows"]["3d"]
        self.assertEqual(w3["mature_total"], 7)
        self.assertEqual(w3["banned_count"], 1)
        self.assertAlmostEqual(w3["rate_pct"], 14.29, places=2)
        self.assertEqual(w3["immature_banned"], 0)

        # 4d (3-4]: 剔除 <=3d 已封后，满期存活 = A(4); 被封 = acc104 = 1 -> 25.0%; 未满期封 = 1 (acc201)
        w4 = rates["windows"]["4d"]
        self.assertEqual(w4["mature_total"], 4)
        self.assertEqual(w4["banned_count"], 1)
        self.assertAlmostEqual(w4["rate_pct"], 25.0, places=2)
        self.assertEqual(w4["immature_banned"], 1)
        self.assertEqual(w4["immature_total"], 2)

        # 4d_plus (>4): 剔除 <=4d 已封后，满4天存活 = A(3); 被封 = acc105(4.5d)+acc106(5.6d) = 2 -> 66.67%
        w4p = rates["windows"]["4d_plus"]
        self.assertEqual(w4p["mature_total"], 3)
        self.assertEqual(w4p["banned_count"], 2)
        self.assertAlmostEqual(w4p["rate_pct"], 66.67, places=2)
        self.assertEqual(w4p["immature_banned"], 0)

        # 按开通日期明细检查：倒序 5 天；2026-12-16 全员1d封 -> 2d mature=0 且 age_mature_2d=True
        by_date = {r["paid_date"]: r for r in rates["by_paid_date"]}
        self.assertEqual(
            [r["paid_date"] for r in rates["by_paid_date"]],
            ["2026-12-21", "2026-12-20", "2026-12-17", "2026-12-16", "2026-12-15"],
        )
        self.assertEqual(by_date["2026-12-16"]["mature_2d"], 0)
        self.assertTrue(by_date["2026-12-16"]["age_mature_2d"])
        self.assertEqual(by_date["2026-12-17"]["immature_banned_4d"], 1)
        self.assertIsNone(by_date["2026-12-17"]["rate_4d_pct"])
        self.assertAlmostEqual(by_date["2026-12-15"]["rate_4d_plus_pct"], 66.67, places=2)

    def test_batch_delete_fallback_to_single_delete_and_routes(self):
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.0, stock_count=2)
        now_utc = datetime(2026, 12, 21, 6, 0, 0, tzinfo=timezone.utc)
        self._insert_account(11, "b1@zhiaojiyun.com", plan="plus", sale_status="listed", sale_cost=3.0)
        self._insert_account(12, "b2@zhiaojiyun.com", plan="plus", sale_status="listed", sale_cost=3.0)

        fake_shop = _FakeWzypShopClient()
        fake_shop.fail_batch_delete = True
        fake_shop.unsold_cards[1001] = [
            {"id": 8001, "secret": "b1@zhiaojiyun.com---pw---totp---url"},
            {"id": 8002, "secret": "b2@zhiaojiyun.com---pw---totp---url"},
        ]

        res = ban_ext.run_ban_sync(
            trigger="manual",
            db_module=db,
            wzyp_client=fake_shop,
            fetch_emails_fn=lambda body: [
                {"emailId": 601, "createTime": now_utc.strftime("%Y-%m-%d %H:%M:%S"), "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Access Deactivated [C-FB1]", "toEmail": "b1@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
                {"emailId": 602, "createTime": now_utc.strftime("%Y-%m-%d %H:%M:%S"), "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Access Deactivated [C-FB2]", "toEmail": "b2@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
            ] if int(body.get("afterEmailId") or 0) < 601 else [],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["stock_deleted"], 2)
        self.assertEqual(fake_shop.unsold_cards[1001], [])
        self.assertEqual(sum(1 for c in fake_shop.calls if c[0] == "delete_card"), 2)

        # 验证 WebUI 独立路由鉴权与接口行为
        app = create_app(auth_code="test-ban-code")
        app.config["TESTING"] = True
        client = app.test_client()
        headers = {"X-Auth-Code": "test-ban-code", "Accept-Encoding": "identity"}

        # 未鉴权必须拦截 401
        self.assertEqual(client.get("/api/ban-monitor/status").status_code, 401)
        self.assertEqual(client.post("/api/ban-monitor/sync", json={}).status_code, 401)
        self.assertEqual(client.get("/api/ban-monitor/rates").status_code, 401)

        # 鉴权后正常返回且带 no-store
        for path in (
            "/api/ban-monitor/status",
            "/api/ban-monitor/rates",
            "/api/ban-monitor/reissues",
            "/api/ban-monitor/events",
            "/api/ban-monitor/logs",
        ):
            r = client.get(path, headers=headers)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("no-store", r.headers.get("Cache-Control", ""))

        # 单条修改封号亏损成本并校验统计立即重算
        edit_resp = client.post("/api/ban-monitor/loss-cost", json={"account_id": 11, "unit_cost": 5.5}, headers=headers)
        self.assertEqual(edit_resp.status_code, 200)
        stats_resp = client.get("/api/wzyp/stats", headers=headers).get_json()
        self.assertAlmostEqual(stats_resp["kpi"]["ban_loss"], 8.5, places=2)

        # 非法参数校验（布尔 ID 与非法日期必须返回 400）
        self.assertEqual(
            client.post("/api/ban-monitor/loss-cost", json={"account_id": True, "unit_cost": 1.0}, headers=headers).status_code,
            400,
        )
        self.assertEqual(client.get("/api/ban-monitor/rates?paid_from=2026-99-99", headers=headers).status_code, 400)
        self.assertEqual(client.get("/api/ban-monitor/events?date_from=not-a-date", headers=headers).status_code, 400)

    def test_review_regressions_partial_403_preserves_deleted_cards_and_dedups_duplicate_emails(self):
        from core.wzyp_client import WzypRateLimitError

        self._insert_goods(1001, "Plus 商品 A", default_cost=3.5, stock_count=2)
        self._insert_goods(1002, "Plus 商品 B", default_cost=4.0, stock_count=1)
        now_utc = datetime(2026, 12, 21, 7, 0, 0, tzinfo=timezone.utc)
        paid_local = (now_utc.astimezone().replace(tzinfo=None) - timedelta(days=2)).isoformat(timespec="seconds")

        self._insert_account(21, "g1_ban@zhiaojiyun.com", plan="plus", paid_at=paid_local, sale_status="listed", sale_cost=None)
        self._insert_account(22, "g2_ban@zhiaojiyun.com", plan="plus", paid_at=paid_local, sale_status="listed", sale_cost=None)
        # 构造同邮箱的历史归档 + 活跃双条 deactivated 记录，验证不重复计亏、不重复计封号率
        self._insert_account(23, "dup_legacy@zhiaojiyun.com", plan="plus", paid_at=paid_local, live_status="deactivated", live_checked_at=now_utc.astimezone().replace(tzinfo=None).isoformat(timespec="seconds"), sale_cost=3.0, archived=0)
        self._insert_account(24, "dup_legacy@zhiaojiyun.com", plan="plus", paid_at=paid_local, live_status="deactivated", live_checked_at=now_utc.astimezone().replace(tzinfo=None).isoformat(timespec="seconds"), sale_cost=3.0, archived=1)

        class _PartialFailClient(_FakeWzypShopClient):
            def list_all_cards_with_meta(self, goods_id: int, **kwargs):
                if goods_id == 1002:
                    raise WzypRateLimitError("模拟商品 1002 触发 403 限频")
                return super().list_all_cards_with_meta(goods_id, **kwargs)

        fake_shop = _PartialFailClient()
        fake_shop.unsold_cards[1001] = [
            {"id": 7001, "secret": "g1_ban@zhiaojiyun.com---pw---totp---url"},
            {"id": 7002, "secret": "keep@zhiaojiyun.com---pw---totp---url"},
        ]
        fake_shop.unsold_cards[1002] = [
            {"id": 7101, "secret": "g2_ban@zhiaojiyun.com---pw---totp---url"},
        ]

        res = ban_ext.run_ban_sync(
            trigger="manual",
            db_module=db,
            wzyp_client=fake_shop,
            fetch_emails_fn=lambda body: [
                {"emailId": 701, "createTime": now_utc.strftime("%Y-%m-%d %H:%M:%S"), "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Access Deactivated [C-P1]", "toEmail": "g1_ban@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
                {"emailId": 702, "createTime": now_utc.strftime("%Y-%m-%d %H:%M:%S"), "sendEmail": "trustandsafety@tm.openai.com", "subject": "OpenAI - Access Deactivated [C-P2]", "toEmail": "g2_ban@zhiaojiyun.com", "recipient": "[]", "recipientHeaders": ""},
            ] if int(body.get("afterEmailId") or 0) < 701 else [],
        )
        # 商品 1001 已删卡必须原子落库，不能因商品 1002 的 403 而丢失！
        self.assertTrue(res["ok"])
        self.assertEqual(res["stock_deleted"], 1)
        self.assertIn("403", res["cleanup"]["error"])

        events = {e["target_email"]: e for e in ban_ext.list_ban_events(db_module=db)}
        self.assertEqual(events["g1_ban@zhiaojiyun.com"]["stock_cleanup_status"], "deleted")
        self.assertEqual(events["g1_ban@zhiaojiyun.com"]["deleted_goods_id"], 1001)
        self.assertEqual(events["g2_ban@zhiaojiyun.com"]["stock_cleanup_status"], "failed")

        # 验证商品 1001 即使 0 订单也正确保留剩余库存数(1)并统计封号亏损 3.5；同邮箱 dup_legacy 只计 1 次(3.0)
        stats = shop_ext.get_profit_stats(db_module=db)
        g1001 = next(g for g in stats["by_goods"] if g["goods_id"] == 1001)
        self.assertEqual(g1001["stock_count"], 1)
        self.assertAlmostEqual(g1001["ban_loss"], 3.5, places=2)
        # g1_ban(3.5) + dup_legacy(3.0) = 6.5 (g2_ban 尚未删库且无默认 Plus 成本 -> 缺成本 1)
        self.assertAlmostEqual(stats["kpi"]["ban_loss"], 6.5, places=2)
        self.assertEqual(stats["kpi"]["ban_missing_cost_count"], 1)

        # 封号率按邮箱去重：共 3 个不重复 Plus 邮箱（g1_ban, g2_ban, dup_legacy）
        rates = ban_ext.get_ban_rate_stats(now_dt=now_utc.astimezone().replace(tzinfo=None) + timedelta(hours=1), db_module=db)
        self.assertEqual(rates["total_paid_accounts"], 3)
        self.assertEqual(rates["total_banned_paid_accounts"], 3)

        # 修改商品 1001 默认成本 3.5 -> 9.0 后，历史封号亏损与历史净利润不得变动
        shop_ext.update_goods_config(1001, default_cost=9.0, db_module=db)
        stats_after = shop_ext.get_profit_stats(db_module=db)
        g1001_after = next(g for g in stats_after["by_goods"] if g["goods_id"] == 1001)
        self.assertAlmostEqual(g1001_after["ban_loss"], 3.5, places=2)
        self.assertAlmostEqual(stats_after["kpi"]["ban_loss"], 6.5, places=2)

        # 延迟删库场景：g2_ban 封号发生在改价之前，先改商品 1002 成本 4.0 -> 11.0，再恢复删库 -> 必须按 ban_ts 固化旧成本 4.0
        shop_ext.update_goods_config(1002, default_cost=11.0, db_module=db)
        retry_wzyp = _FakeWzypShopClient()
        retry_wzyp.unsold_cards[1001] = [{"id": 7002, "secret": "keep@zhiaojiyun.com---pw---totp---url"}]
        retry_wzyp.unsold_cards[1002] = [{"id": 7101, "secret": "g2_ban@zhiaojiyun.com---pw---totp---url"}]
        c_res = ban_ext.cleanup_banned_wzyp_stock(db_module=db, client=retry_wzyp)
        self.assertTrue(c_res["ok"])
        self.assertEqual(c_res["cards_deleted"], 1)
        stats_delayed = shop_ext.get_profit_stats(db_module=db)
        g1002_delayed = next(g for g in stats_delayed["by_goods"] if g["goods_id"] == 1002)
        self.assertAlmostEqual(g1002_delayed["ban_loss"], 4.0, places=2)
        # g1_ban(3.5) + dup_legacy(3.0) + g2_ban(4.0, 绝非新价 11.0) = 10.5
        self.assertAlmostEqual(stats_delayed["kpi"]["ban_loss"], 10.5, places=2)

    def test_live_check_deactivated_targeted_keyword_fast_path_and_loss(self):
        ban_ext.install_db(db)
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.0, stock_count=2)
        self._insert_goods(1002, "无关商品 B", default_cost=5.0, stock_count=50)
        now_local = datetime.now().isoformat(timespec="seconds")

        # 账号 101：已上架在售（应入队并走定向 keywords 精准删除，绝不扫描商品 1002）
        self._insert_account(101, "listed_dead@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)
        # 账号 102：未上架（绝不入队、0 小铺调用）
        self._insert_account(102, "unlisted_dead@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="unlisted", sale_cost=3.0)

        class _KeywordFakeWzyp(_FakeWzypShopClient):
            def list_cards(self, goods_id: int, *, current: int = 1, page_size: int = 100, status: str = "0", keywords: str = "", first: str = "", throttle: bool = False):
                self.calls.append(("list_cards", {"goods_id": goods_id, "keywords": keywords, "status": status}))
                kw = str(keywords or "").strip().lower()
                items = [
                    c for c in self.unsold_cards.get(int(goods_id), [])
                    if (not kw or kw in str(c.get("secret") or "").lower())
                ]
                return {"total": len(items), "list": items[:page_size]}

        kw_cli = _KeywordFakeWzyp()
        kw_cli.unsold_cards[1001] = [
            {"id": 9001, "secret": "listed_dead@zhiaojiyun.com---pw---totp---url"},
            {"id": 9002, "secret": "keep_alive@zhiaojiyun.com---pw---totp---url"},
        ]
        kw_cli.unsold_cards[1002] = [
            {"id": 9101, "secret": "other@zhiaojiyun.com---pw---totp---url"},
        ]

        # 触发查活标废钩子（不阻塞、不发网络）
        self.assertTrue(db.update_account_liveness(101, {"ok": False, "status": "deactivated", "error": "account_deactivated", "checked_at": now_local}))
        self.assertTrue(db.update_account_liveness(102, {"ok": False, "status": "deactivated", "error": "account_deactivated", "checked_at": now_local}))

        # 仅 101 入队，102（未上架）不入队
        with closing(db._sqlite_conn()) as conn:
            q_rows = [dict(r) for r in conn.execute("SELECT account_id, email, status, goods_id, source FROM ban_deactivated_cleanups ORDER BY account_id").fetchall()]
        self.assertEqual(len(q_rows), 1)
        self.assertEqual(q_rows[0]["account_id"], 101)
        self.assertEqual(q_rows[0]["status"], "pending")
        self.assertEqual(q_rows[0]["goods_id"], 1001)
        self.assertEqual(q_rows[0]["source"], "live_check")
        self.assertEqual(ban_ext.get_ban_monitor_status(db_module=db)["pending_stock_cleanup"], 1)

        # 执行定向快路径删库：0 次 list_all_goods、0 次 list_all_cards、仅 1 次 list_cards(1001) + 1 次 delete_card
        res = ban_ext.cleanup_banned_wzyp_stock(db_module=db, client=kw_cli, only_pending_deactivated=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["cards_deleted"], 1)
        self.assertEqual(res["goods_scanned"], 1)
        call_names = [c[0] for c in kw_cli.calls]
        self.assertNotIn("list_all_goods", call_names)
        self.assertNotIn("list_all_cards", call_names)
        self.assertEqual(call_names.count("list_cards"), 1)
        self.assertEqual(call_names.count("delete_card"), 1)
        self.assertEqual([c["id"] for c in kw_cli.unsold_cards[1001]], [9002])

        # 本地账号 101 状态回退为未上架并保留商品/成本与删库标记
        acc101 = db.get_account(101)
        self.assertEqual(sale_ext.resolve_account_sale_status(acc101), sale_ext.SALE_STATUS_UNLISTED)
        self.assertIsNone(acc101.get("sale_card_id"))
        self.assertTrue(acc101.get("ban_stock_deleted"))
        self.assertEqual(acc101.get("sale_cost"), 3.0)

        # 统计中准确计亏且来源区分「查活标废」
        stats = shop_ext.get_profit_stats(db_module=db)
        self.assertAlmostEqual(stats["kpi"]["ban_loss"], 6.0, places=2)
        self.assertEqual(stats["kpi"]["ban_stock_deleted_count"], 1)
        by_em = {it["email"]: it for it in stats["ban_summary"]["loss_items"]}
        self.assertEqual(by_em["listed_dead@zhiaojiyun.com"]["source"], "live_check_deactivated")
        self.assertEqual(by_em["listed_dead@zhiaojiyun.com"]["stock_deleted_count"], 1)
        self.assertEqual(by_em["unlisted_dead@zhiaojiyun.com"]["source"], "live_check_deactivated")
        self.assertEqual(ban_ext.get_ban_monitor_status(db_module=db)["total_stock_deleted"], 1)
        self.assertEqual(ban_ext.get_ban_monitor_status(db_module=db)["pending_stock_cleanup"], 0)

    def test_manual_deleted_and_just_sold_deactivated_reconciliation(self):
        ban_ext.install_db(db)
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.0, stock_count=2)
        now_ts = int(datetime.now().timestamp())
        now_local = datetime.now().isoformat(timespec="seconds")

        # 账号 201：卡密已被手工删除（不在售、也无已完成订单）-> 应自动回退未上架且不误报差异
        self._insert_account(201, "manual_del@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)
        # 账号 202：刚刚在卡网售出，查活时本地尚未同步订单 -> 应反查订单入库并标为已售，不重复计未售亏损
        self._insert_account(202, "just_sold@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)

        class _OrderAwareFakeWzyp(_FakeWzypShopClient):
            def list_cards(self, goods_id: int, *, current: int = 1, page_size: int = 100, status: str = "0", keywords: str = "", first: str = "", throttle: bool = False):
                self.calls.append(("list_cards", {"goods_id": goods_id, "keywords": keywords}))
                return {"total": 0, "list": []}

            def list_orders(self, *, current: int = 1, page_size: int = 50, status: int = 999, start_time: int = 0, end_time: int = 0, card_no: str = "", **kwargs):
                self.calls.append(("list_orders", {"card_no": card_no, "status": status}))
                if card_no == "just_sold@zhiaojiyun.com":
                    return {"total": 1, "list": [{"trade_no": "T_JUST_SOLD", "status": 1, "create_time": now_ts - 60, "success_time": now_ts - 50, "goods": {"id": 1001, "name": "Plus 商品 A"}}]}
                return {"total": 0, "list": []}

        cli = _OrderAwareFakeWzyp()
        cli.order_details["T_JUST_SOLD"] = {
            "trade_no": "T_JUST_SOLD",
            "goods": {"id": 1001, "goods_key": "g_plus_a", "name": "Plus 商品 A"},
            "goods_name": "Plus 商品 A",
            "quantity": 1,
            "sendout": 1,
            "reissue_sendout": 0,
            "total_amount": 20.0,
            "fee": 0.6,
            "fee_payer": 1,
            "coupon_price": 0,
            "parent_id": 0,
            "parent_amount": 0,
            "status": 1,
            "create_time": now_ts - 60,
            "success_time": now_ts - 50,
            "response": {"cards": ["just_sold@zhiaojiyun.com---pw---totp---url"]},
        }

        db.update_account_liveness(201, {"ok": False, "status": "deactivated", "error": "account_deactivated", "checked_at": now_local})
        db.update_account_liveness(202, {"ok": False, "status": "deactivated", "error": "account_deactivated", "checked_at": now_local})

        res = ban_ext.cleanup_banned_wzyp_stock(db_module=db, client=cli, only_pending_deactivated=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["cards_deleted"], 0)
        self.assertEqual(res["deactivated_reverted"], 1)
        self.assertEqual(res["recent_orders_synced"], 1)

        acc201 = db.get_account(201)
        self.assertEqual(sale_ext.resolve_account_sale_status(acc201), sale_ext.SALE_STATUS_UNLISTED)
        self.assertEqual(acc201.get("sale_goods_id"), 1001)
        self.assertEqual(sale_ext.resolve_account_sale_status(db.get_account(202)), sale_ext.SALE_STATUS_SOLD)

        stats = shop_ext.get_profit_stats(db_module=db)
        # 仅 201 计未售封号亏损 3.0，且保留归属商品 1001；202 已在订单成本扣除，绝不重复计封号亏损
        self.assertEqual(stats["kpi"]["ban_count"], 1)
        self.assertAlmostEqual(stats["kpi"]["ban_loss"], 3.0, places=2)
        self.assertEqual(stats["ban_summary"]["loss_items"][0]["goods_id"], 1001)

    def test_live_check_delete_then_late_ban_email_preserves_deleted_count_no_double_loss(self):
        ban_ext.install_db(db)
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.0, stock_count=1)
        now_utc = datetime.now(timezone.utc)
        now_local = now_utc.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
        self._insert_account(301, "early_live@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)

        fake_shop = _FakeWzypShopClient()
        fake_shop.unsold_cards[1001] = [{"id": 9301, "secret": "early_live@zhiaojiyun.com---pw---totp---url"}]

        # 先查活标废并删库
        db.update_account_liveness(301, {"ok": False, "status": "deactivated", "error": "account_deactivated", "checked_at": now_local})
        c_res = ban_ext.cleanup_banned_wzyp_stock(db_module=db, client=fake_shop)
        self.assertEqual(c_res["cards_deleted"], 1)

        # 随后收到 OpenAI 延迟发来的封号邮件
        sync_res = ban_ext.run_ban_sync(
            trigger="manual",
            db_module=db,
            wzyp_client=fake_shop,
            fetch_emails_fn=lambda body: [
                {
                    "emailId": 901,
                    "createTime": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
                    "sendEmail": "trustandsafety@tm.openai.com",
                    "subject": "OpenAI - Access Deactivated [C-LATE1]",
                    "toEmail": "early_live@zhiaojiyun.com",
                    "recipient": "[]",
                    "recipientHeaders": "",
                }
            ] if int(body.get("afterEmailId") or 0) < 901 else [],
        )
        self.assertTrue(sync_res["ok"])
        self.assertEqual(sync_res["stock_deleted"], 0)

        stats = shop_ext.get_profit_stats(db_module=db)
        self.assertEqual(stats["kpi"]["ban_count"], 1)
        self.assertAlmostEqual(stats["kpi"]["ban_loss"], 3.0, places=2)
        self.assertEqual(stats["kpi"]["ban_stock_deleted_count"], 1)
        self.assertEqual(ban_ext.get_ban_monitor_status(db_module=db)["total_stock_deleted"], 1)

    def test_wzyp_sync_auto_reverts_deleted_deactivated_and_enqueues_on_shop_deactivated(self):
        ban_ext.install_db(db)
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.0, stock_count=1)
        now_local = datetime.now().isoformat(timespec="seconds")
        # 401：已废且本地已上架，但卡密已被手动删除 -> run_sync 应自动回退未上架，不生成 missing_from_shop 差异
        self._insert_account(401, "sync_gone@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001, live_status="deactivated", live_checked_at=now_local)
        # 402：已废且卡密仍在小铺在售 -> run_sync 应自动入队待清理
        self._insert_account(402, "sync_still_on@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001, live_status="deactivated", live_checked_at=now_local)

        fake_shop = _FakeWzypShopClient()
        fake_shop.unsold_cards[1001] = [{"id": 9402, "secret": "sync_still_on@zhiaojiyun.com---pw---totp---url"}]

        sres = shop_ext.run_sync(trigger="manual", db_module=db, client=fake_shop)
        self.assertTrue(sres["ok"])
        self.assertEqual(sres["discrepancies_added"], 0)
        self.assertEqual(sale_ext.resolve_account_sale_status(db.get_account(401)), sale_ext.SALE_STATUS_UNLISTED)
        self.assertEqual(ban_ext.get_ban_monitor_status(db_module=db)["pending_deactivated_cleanup"], 1)

    def test_codex_and_password_setup_deactivated_hooks_and_sweep(self):
        from core import password_setup_service

        ban_ext.install_db(db)
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.0, stock_count=3)
        now_local = datetime.now().isoformat(timespec="seconds")
        self._insert_account(501, "codex_dead@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)
        self._insert_account(502, "pw_dead@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)
        # 历史已废已上架（有 goods_id -> 应被 sweep 扫入；无 goods_id -> 默认不重复扫入）
        self._insert_account(503, "sweep_with_gid@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001, live_status="deactivated", live_checked_at=now_local)
        self._insert_account(504, "legacy_no_gid@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=None, sale_goods_id=None, live_status="deactivated", live_checked_at=now_local)

        self.assertTrue(db.update_account_codex_status("codex_dead@zhiaojiyun.com", "deactivated", "account_deactivated"))
        self.assertTrue(password_setup_service.finish_account_password_setup_failure(502, error="account_deactivated", deactivated=True))

        swept = ban_ext.enqueue_listed_deactivated_accounts(db, include_without_goods_id=False)
        self.assertEqual(swept, 1)

        with closing(db._sqlite_conn()) as conn:
            rows = {int(r["account_id"]): str(r["source"]) for r in conn.execute("SELECT account_id, source FROM ban_deactivated_cleanups").fetchall()}
        self.assertEqual(rows, {501: "codex", 502: "password_setup", 503: "live_check"})

    def test_review_fixes_no_false_revert_on_cap_or_error_and_no_double_stock_decrement(self):
        ban_ext.install_db(db)
        now_utc = datetime.now(timezone.utc)
        now_local = now_utc.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")

        # --- 1) P0-1: 超过反查上限或远程查单报错时，绝不误回退为未上架 ---
        self._insert_goods(1001, "Plus 商品 A", default_cost=3.0, stock_count=5)
        self._insert_account(601, "u1_ok@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)
        self._insert_account(602, "u2_err@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)
        self._insert_account(603, "u3_cap@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1001)

        class _MixedOrderErrWzyp(_FakeWzypShopClient):
            def list_cards(self, goods_id: int, *, current: int = 1, page_size: int = 100, status: str = "0", keywords: str = "", first: str = "", throttle: bool = False):
                return {"total": 0, "list": []}

            def list_orders(self, *, current: int = 1, page_size: int = 50, status: int = 999, start_time: int = 0, end_time: int = 0, card_no: str = "", **kwargs):
                if card_no == "u2_err@zhiaojiyun.com":
                    raise WzypError("临时网络错误")
                return {"total": 0, "list": []}

        for aid in (601, 602, 603):
            db.update_account_liveness(aid, {"ok": False, "status": "deactivated", "error": "account_deactivated", "checked_at": now_local})

        with patch.object(ban_ext, "_MAX_DEACT_ORDER_FALLBACK_LOOKUPS", 2):
            res_cap = ban_ext.cleanup_banned_wzyp_stock(db_module=db, client=_MixedOrderErrWzyp(), only_pending_deactivated=True)
        self.assertTrue(res_cap["ok"])
        self.assertEqual(res_cap["deactivated_reverted"], 1)
        # 仅 u1_ok 经确认无订单回退未上架；u2_err(查单报错) 与 u3_cap(超限延后) 必须保持 listed 不误改！
        self.assertEqual(sale_ext.resolve_account_sale_status(db.get_account(601)), sale_ext.SALE_STATUS_UNLISTED)
        self.assertEqual(sale_ext.resolve_account_sale_status(db.get_account(602)), sale_ext.SALE_STATUS_LISTED)
        self.assertEqual(sale_ext.resolve_account_sale_status(db.get_account(603)), sale_ext.SALE_STATUS_LISTED)
        with closing(db._sqlite_conn()) as conn:
            dc_st = {int(r["account_id"]): (str(r["status"]), str(r["source"])) for r in conn.execute("SELECT account_id, status, source FROM ban_deactivated_cleanups WHERE account_id IN (601, 602, 603)").fetchall()}
        self.assertEqual(dc_st[601][0], "not_in_stock")
        self.assertEqual(dc_st[602][0], "failed")
        self.assertEqual(dc_st[603][0], "pending")

        # --- 2) P1-2: shop_sync 不覆盖 live_check 来源，且不把 failed 同卡密反复重置为 pending ---
        r_sync_fail = ban_ext.on_account_deactivated(account_id=602, email="u2_err@zhiaojiyun.com", source="shop_sync", goods_id_hint=1001, db_module=db)
        self.assertFalse(r_sync_fail["enqueued"])
        ban_ext.on_account_deactivated(account_id=603, email="u3_cap@zhiaojiyun.com", source="shop_sync", goods_id_hint=1001, db_module=db)
        with closing(db._sqlite_conn()) as conn:
            src_603 = conn.execute("SELECT source FROM ban_deactivated_cleanups WHERE account_id = 603").fetchone()[0]
        self.assertEqual(src_603, "live_check")

        # 清理 602/603 避免干扰后续双队列扣减校验
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            conn.execute("DELETE FROM ban_deactivated_cleanups WHERE account_id IN (601, 602, 603)")

        # --- 3) P1-1: 同邮箱同时位于封号邮件与查活队列 + 另一邮箱仅在查活队列 -> 库存与删库数绝不双倍扣减 ---
        self._insert_goods(1002, "双队列测试商品", default_cost=3.0, stock_count=5)
        self._insert_account(611, "both_queues@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1002)
        self._insert_account(612, "only_deact@zhiaojiyun.com", plan="plus", paid_at=now_local, sale_status="listed", sale_cost=3.0, sale_goods_id=1002)

        # 611 与 612 先经查活入队
        db.update_account_liveness(611, {"ok": False, "status": "deactivated", "error": "account_deactivated", "checked_at": now_local})
        db.update_account_liveness(612, {"ok": False, "status": "deactivated", "error": "account_deactivated", "checked_at": now_local})
        # 同时 611 也插入一条待清理的封号邮件记录
        with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
            conn.execute(
                """
                INSERT INTO ban_email_events(
                    cloudmail_email_id, target_email, account_id, ban_ts, ban_at_local, ban_date,
                    sale_status_at_ban, stock_cleanup_status, created_at, updated_at
                )
                VALUES(9611, 'both_queues@zhiaojiyun.com', 611, ?, ?, ?, 'listed', 'pending', ?, ?)
                """,
                (int(now_utc.timestamp()), now_local, now_local[:10], now_local, now_local),
            )

        fake_both = _FakeWzypShopClient()
        fake_both.goods = [
            {"id": 1002, "goods_key": "k_1002", "name": "双队列测试商品", "category_id": 1, "price": 20.0, "cost_price": 0, "status": 1, "sell_count": 0, "extend": {"stock_count": 5}},
        ]
        fake_both.unsold_cards = {
            1002: [
                {"id": 9611, "secret": "both_queues@zhiaojiyun.com---pw---totp---url"},
                {"id": 9612, "secret": "only_deact@zhiaojiyun.com---pw---totp---url"},
                {"id": 9613, "secret": "keep1@zhiaojiyun.com---pw---totp---url"},
                {"id": 9614, "secret": "keep2@zhiaojiyun.com---pw---totp---url"},
                {"id": 9615, "secret": "keep3@zhiaojiyun.com---pw---totp---url"},
            ]
        }

        res_both = ban_ext.cleanup_banned_wzyp_stock(db_module=db, client=fake_both)
        self.assertTrue(res_both["ok"])
        self.assertEqual(res_both["cards_deleted"], 2)

        with closing(db._sqlite_conn()) as conn:
            # 初始 5 件删除 2 件 -> 必须精确剩余 3 件（绝非双倍扣减成 1 件！）
            stock_after = conn.execute("SELECT stock_count FROM wzyp_goods WHERE goods_id = 1002").fetchone()[0]
            dc_611 = conn.execute("SELECT status, deleted_count FROM ban_deactivated_cleanups WHERE account_id = 611").fetchone()
            dc_612 = conn.execute("SELECT status, deleted_count FROM ban_deactivated_cleanups WHERE account_id = 612").fetchone()
        self.assertEqual(stock_after, 3)
        self.assertEqual((dc_611["status"], dc_611["deleted_count"]), ("deleted", 0))
        self.assertEqual((dc_612["status"], dc_612["deleted_count"]), ("deleted", 1))
        self.assertEqual(ban_ext.get_ban_monitor_status(db_module=db)["total_stock_deleted"], 2)


if __name__ == "__main__":
    unittest.main()
