# -*- coding: utf-8 -*-
"""链动小铺（wzyp.cn）客户端、自动上架、增量同步、差异确认与利润统计测试。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from config import otp_gateway as otp_cfg
from config import wzyp_shop as wzyp_cfg
from core import account_sale_status_ext as sale_ext
from core import db, otp_gateway_ext, wzyp_shop_ext as shop
from core.wzyp_client import (
    WzypAuthError,
    WzypClient,
    WzypRateLimitError,
    parse_add_cards_message,
)
from webui.app import create_app


class _FakeResp:
    def __init__(self, status_code=200, json_data=None, text="", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.text = text or (json.dumps(json_data, ensure_ascii=False) if json_data is not None else "")
        self.headers = headers or {"Content-Type": "application/json"}

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


class _FakeWzypClient(WzypClient):
    """纯内存模拟链动小铺商户后台，记录所有请求以便断言零冗余拉取。"""

    def __init__(self):
        super().__init__(base_url="https://wzyp.cn", merchant_token="FAKE_TOKEN", request_delay_ms=0)
        self.token_valid = True
        self.raise_on_check = None
        self.goods = [
            {
                "id": 1054497,
                "goods_key": "h0gdzc",
                "name": "TEST",
                "category_id": 152970,
                "price": 10.0,
                "cost_price": 0,
                "status": 1,
                "sell_count": 2,
                "extend": {"stock_count": 2},
            },
            {
                "id": 2000002,
                "goods_key": "other1",
                "name": "OTHER_PRODUCT",
                "category_id": 152970,
                "price": 50.0,
                "cost_price": 0,
                "status": 1,
                "sell_count": 1,
                "extend": {"stock_count": 0},
            },
        ]
        self.unsold_cards: dict[int, list[dict]] = {1054497: [], 2000002: []}
        self.orders_list: list[dict] = []
        self.order_details: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self._next_card_id = 500001

    def check_token(self) -> bool:
        self.calls.append(("check_token", {}))
        if self.raise_on_check:
            raise self.raise_on_check
        return self.token_valid

    def list_all_goods(self, *, max_pages: int = 20) -> list[dict]:
        self.calls.append(("list_all_goods", {}))
        return list(self.goods)

    def get_goods_info(self, goods_id: int) -> dict:
        self.calls.append(("get_goods_info", {"goods_id": goods_id}))
        for g in self.goods:
            if g["id"] == goods_id:
                return dict(g)
        return {}

    def post_api(self, *args, **kwargs):
        raise AssertionError(f"FakeWzypClient must never hit real network: {args!r}")

    def list_all_cards_with_meta(self, goods_id: int, *, status: str = "0", page_size: int = 200, max_pages: int = 50) -> tuple[list[dict], bool]:
        self.calls.append(("list_all_cards", {"goods_id": goods_id, "status": status}))
        if status == "0":
            return list(self.unsold_cards.get(goods_id, [])), True
        return [], True

    def list_all_cards(self, goods_id: int, *, status: str = "0", page_size: int = 200, max_pages: int = 50) -> list[dict]:
        items, _ = self.list_all_cards_with_meta(goods_id, status=status, page_size=page_size, max_pages=max_pages)
        return items

    def add_cards(self, goods_id: int, content: str, *, first: int = 0, remove_repeat: int = 1) -> dict:
        self.calls.append(("add_cards", {"goods_id": goods_id, "content": content, "first": first, "remove_repeat": remove_repeat}))
        lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
        existing_secrets = {c["secret"] for c in self.unsold_cards.setdefault(goods_id, [])}
        added = 0
        dup = 0
        for ln in lines:
            if remove_repeat and ln in existing_secrets:
                dup += 1
                continue
            self._next_card_id += 1
            self.unsold_cards[goods_id].append({
                "id": self._next_card_id,
                "secret": ln,
                "status": 0,
                "first": first,
                "create_time": 1797815000,
            })
            existing_secrets.add(ln)
            added += 1
        if added == 0 and dup > 0:
            msg = "去重后没有可添加的卡密"
        else:
            msg = f"共 {len(lines)} 张卡密，去除重复 {dup} 张，成功添加 {added} 张卡密！"
        return {"code": 1, "msg": msg, **parse_add_cards_message(msg)}

    def list_orders(
        self,
        *,
        current: int = 1,
        page_size: int = 50,
        status: int = 999,
        start_time: int = 0,
        end_time: int = 0,
        trade_no: str = "",
        contact: str = "",
        card_no: str = "",
        throttle: bool = False,
    ) -> dict:
        self.calls.append(("list_orders", {"status": status, "start_time": start_time, "end_time": end_time, "card_no": card_no}))
        if current > 1:
            return {"total": 0, "list": []}
        matched = []
        for o in self.orders_list:
            if status != 999 and int(o.get("status", 0)) != status:
                continue
            ct = int(o.get("create_time", 0))
            if start_time and ct < start_time:
                continue
            if end_time and ct > end_time:
                continue
            if card_no:
                det = self.order_details.get(o["trade_no"], {})
                cards = ((det.get("response") or {}).get("cards") or [])
                if not any(card_no.lower() in c.lower() for c in cards):
                    continue
            matched.append(o)
        return {"total": len(matched), "list": matched}

    def get_order_info(self, trade_no: str, *, throttle: bool = True) -> dict:
        self.calls.append(("get_order_info", {"trade_no": trade_no}))
        return dict(self.order_details[trade_no])


class WzypClientUnitTest(unittest.TestCase):
    def test_parse_add_cards_message(self):
        p1 = parse_add_cards_message("共 3 张卡密，去除重复 1 张，成功添加 2 张卡密！")
        self.assertEqual(p1["total"], 3)
        self.assertEqual(p1["duplicate"], 1)
        self.assertEqual(p1["added"], 2)
        self.assertFalse(p1["all_duplicate"])

        p2 = parse_add_cards_message("去重后没有可添加的卡密")
        self.assertEqual(p2["added"], 0)
        self.assertTrue(p2["all_duplicate"])

    def test_auth_and_rate_limit_detection(self):
        class _DummySess:
            def __init__(self, resp):
                self._resp = resp
                self.cookies = {}

            def post(self, *args, **kwargs):
                return self._resp

        cli401 = WzypClient(
            merchant_token="T",
            request_delay_ms=0,
            session=_DummySess(_FakeResp(401, {"code": 401, "msg": "未登录"})),
        )
        with self.assertRaises(WzypAuthError):
            cli401.check_token()

        cli_html = WzypClient(
            merchant_token="T",
            request_delay_ms=0,
            session=_DummySess(_FakeResp(403, None, text="<html>captcha challenge</html>", headers={"Content-Type": "text/html"})),
        )
        with self.assertRaises(WzypRateLimitError):
            cli_html.list_goods()

    def test_f12_browser_headers_and_curl_cffi_http2_default(self):
        # 默认使用 curl_cffi 浏览器 HTTP/2 传输层（负责 :authority/:method/:path/:scheme 与 Content-Length）
        real_cli = WzypClient(base_url="https://wzyp.cn", merchant_token="TOK_XYZ", cookie="PHPSESSID=test1", request_delay_ms=0)
        try:
            self.assertTrue(real_cli._uses_curl_cffi)
            hdrs = real_cli._build_headers(
                require_auth=True,
                clean_path="merchantApi/GoodsCardStorage/add",
                payload={"goods_id": 1054497, "content": "x"},
            )
            expected_keys = {
                "Accept",
                "Accept-Encoding",
                "Accept-Language",
                "Content-Type",
                "Cookie",
                "Merchant-Token",
                "Origin",
                "Priority",
                "Referer",
                "Sec-Ch-Ua",
                "Sec-Ch-Ua-Mobile",
                "Sec-Ch-Ua-Platform",
                "Sec-Fetch-Dest",
                "Sec-Fetch-Mode",
                "Sec-Fetch-Site",
                "User-Agent",
            }
            self.assertTrue(expected_keys.issubset(set(hdrs.keys())), f"missing headers: {expected_keys - set(hdrs.keys())}")
            self.assertEqual(hdrs["Accept"], "application/json, text/plain, */*")
            self.assertEqual(hdrs["Accept-Encoding"], "gzip, deflate, br, zstd")
            self.assertIn("zh-CN", hdrs["Accept-Language"])
            self.assertEqual(hdrs["Content-Type"], "application/json")
            self.assertEqual(hdrs["Cookie"], "PHPSESSID=test1")
            self.assertEqual(hdrs["Merchant-Token"], "TOK_XYZ")
            self.assertEqual(hdrs["Origin"], "https://wzyp.cn")
            self.assertEqual(hdrs["Priority"], "u=1, i")
            self.assertEqual(hdrs["Referer"], "https://wzyp.cn/merchant/goods/goods_card_storage_add?goods_id=1054497")
            self.assertIn('"Google Chrome";v="146"', hdrs["Sec-Ch-Ua"])
            self.assertEqual(hdrs["Sec-Ch-Ua-Mobile"], "?0")
            self.assertEqual(hdrs["Sec-Ch-Ua-Platform"], '"Windows"')
            self.assertEqual(hdrs["Sec-Fetch-Dest"], "empty")
            self.assertEqual(hdrs["Sec-Fetch-Mode"], "cors")
            self.assertEqual(hdrs["Sec-Fetch-Site"], "same-origin")
            self.assertIn("Chrome/146.0.0.0", hdrs["User-Agent"])

            # Verify dynamic Referer per endpoint
            self.assertEqual(
                real_cli._resolve_referer("merchantApi/order/list", {}),
                "https://wzyp.cn/merchant/order/list",
            )
            self.assertEqual(
                real_cli._resolve_referer("merchantApi/Goods/list", {}),
                "https://wzyp.cn/merchant/goods/list?is_proxy=0",
            )
            self.assertEqual(
                real_cli._resolve_referer("merchantApi/user/login", {}),
                "https://wzyp.cn/merchant/login",
            )
        finally:
            real_cli.close()

        # Verify post_api sends compact UTF-8 JSON bytes + full headers
        captured = {}

        class _CapSess:
            cookies = {}

            def post(self, url, data=None, headers=None, proxies=None, timeout=None):
                captured.update({"url": url, "data": data, "headers": headers})
                return _FakeResp(200, {"code": 1, "data": {"total": 0, "list": []}, "msg": "success"})

        cli = WzypClient(base_url="https://wzyp.cn", merchant_token="TOK_XYZ", cookie="a=1", request_delay_ms=0, session=_CapSess())
        cli.list_orders(status=1)
        self.assertIsInstance(captured["data"], bytes)
        self.assertEqual(captured["headers"]["Referer"], "https://wzyp.cn/merchant/order/list")
        self.assertEqual(captured["headers"]["Sec-Fetch-Mode"], "cors")
        self.assertEqual(captured["headers"]["Priority"], "u=1, i")

        # Loopback end-to-end check with real curl_cffi session: verify wire headers + Content-Length + gzip decode
        import gzip
        import http.server
        import threading

        wire_headers: dict[str, str] = {}

        class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(n)
                wire_headers.update({k.lower(): v for k, v in self.headers.items()})
                raw = gzip.compress(json.dumps({"code": 1, "msg": "ok", "data": {"total": 0, "list": []}}).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), _LoopbackHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with WzypClient(
                base_url=f"http://127.0.0.1:{port}",
                merchant_token="TOK_LOOP",
                cookie="PHPSESSID=loop1",
                request_delay_ms=0,
            ) as loop_cli:
                res = loop_cli.post_api("GoodsCardStorage/add", {"goods_id": 1054497, "content": "abc"})
            self.assertEqual(res["code"], 1)
            for k in (
                "accept",
                "accept-encoding",
                "accept-language",
                "content-length",
                "content-type",
                "cookie",
                "merchant-token",
                "origin",
                "referer",
                "sec-ch-ua",
                "sec-ch-ua-mobile",
                "sec-ch-ua-platform",
                "sec-fetch-dest",
                "sec-fetch-mode",
                "sec-fetch-site",
                "user-agent",
            ):
                self.assertIn(k, wire_headers, f"wire header missing: {k}")
            self.assertEqual(wire_headers["accept-encoding"], "gzip, deflate, br, zstd")
            self.assertEqual(wire_headers["merchant-token"], "TOK_LOOP")
            self.assertEqual(wire_headers["cookie"], "PHPSESSID=loop1")
            self.assertGreater(int(wire_headers["content-length"]), 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_login_safe_modes(self):
        responses = []

        class _SeqSess:
            def __init__(self):
                self.cookies = {"PHPSESSID": "abc123"}

            def post(self, url, json=None, **kwargs):
                return responses.pop(0)

        # safe_mode=2 (email OTP) -> clear auth error telling user to paste token
        responses[:] = [_FakeResp(200, {"code": 1, "data": {"safe_mode": 2}})]
        cli = WzypClient(request_delay_ms=0, session=_SeqSess())
        with self.assertRaises(WzypAuthError) as ctx:
            cli.login("u", "p")
        self.assertIn("Merchant-Token", str(ctx.exception))

        # safe_mode=1 without safecode -> clear error
        responses[:] = [_FakeResp(200, {"code": 1, "data": {"safe_mode": 1}})]
        with self.assertRaises(WzypAuthError):
            cli.login("u", "p")

        # safe_mode=0 -> succeeds and returns merchant_token + cookie
        responses[:] = [
            _FakeResp(200, {"code": 1, "data": {"safe_mode": 0}}),
            _FakeResp(200, {"code": 1, "data": {"merchant_token": "NEW_TOK_123", "user": {"nickname": "ShopOwner"}}}),
        ]
        res = cli.login("u", "p")
        self.assertEqual(res["merchant_token"], "NEW_TOK_123")
        self.assertIn("PHPSESSID=abc123", res["cookie"])


class WzypShopWorkflowTest(unittest.TestCase):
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
            patch.object(sale_ext, "_INDEXED_PATH", None),
            patch.object(otp_gateway_ext, "_INDEXED_PATH", None),
            patch.multiple(
                otp_cfg,
                OTP_GATEWAY_BASE_URL="https://otp.example.test",
                OTP_GATEWAY_SIGNING_SECRET="a_very_secret_signing_key_12345",
                OTP_GATEWAY_ALLOWED_DOMAINS=["example.com"],
                OTP_GATEWAY_ALLOW_ICLOUD=True,
                OTP_GATEWAY_REQUIRE_EXP=True,
            ),
            patch.multiple(
                wzyp_cfg,
                WZYP_BASE_URL="https://wzyp.cn",
                WZYP_MERCHANT_TOKEN="SUPER_SECRET_MERCHANT_TOKEN",
                WZYP_COOKIE="SECRET_COOKIE=1",
                WZYP_PASSWORD="SECRET_LOGIN_PW",
                WZYP_SAFECODE="SECRET_SAFE",
                WZYP_SYNC_ENABLED=False,
                WZYP_SYNC_START_DATE="2026-12-19",
                WZYP_ORDER_OVERLAP_SECONDS=7200,
                WZYP_REFUND_WINDOW_HOURS=48,
                WZYP_REQUEST_DELAY_MS=0,
            ),
        ]
        for p in self._patches:
            p.start()
        shop._reset_state_for_tests()
        sale_ext.install_db(db)
        shop.install_db(db)
        db._ensure_sqlite()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        shop._reset_state_for_tests()
        self._td.cleanup()

    def _fixture_rows(self) -> list[dict]:
        return [
            {
                "id": 1,
                "email": "ready@example.com",
                "password": "PW1",
                "totp_secret": "TOTP1111",
                "otp_link": "https://otp.example.test/view?email=ready%40example.com&exp=4102444800&sig=SIG1",
                "otp_link_exp": 4102444800,
                "archived": False,
                "created_at": "2026-12-18T10:00:00",
            },
            {
                "id": 2,
                "email": "needotp@example.com",
                "password": "PW2",
                "totp_secret": "TOTP2222",
                "archived": False,
                "created_at": "2026-12-18T10:00:00",
            },
            {
                "id": 3,
                "email": "nopass@example.com",
                "password": "",
                "totp_secret": "TOTP3333",
                "archived": False,
                "created_at": "2026-12-18T10:00:00",
            },
            {
                "id": 4,
                "email": "no2fa@example.com",
                "password": "PW4",
                "totp_secret": "",
                "archived": False,
                "created_at": "2026-12-18T10:00:00",
            },
            {
                "id": 5,
                "email": "manual@example.com",
                "password": "PW5",
                "totp_secret": "TOTP5555",
                "archived": False,
                "created_at": "2026-12-18T10:00:00",
            },
            {
                "id": 6,
                "email": "missing_on_shop@example.com",
                "password": "PW6",
                "totp_secret": "TOTP6666",
                "sale_status": "listed",
                "listed": True,
                "listed_at": "2026-12-19T08:00:00",
                "sale_goods_id": 1054497,
                "sale_goods_name": "TEST",
                "sale_cost": 3.0,
                "archived": False,
                "created_at": "2026-12-18T10:00:00",
            },
            {
                "id": 7,
                "email": "reissue@example.com",
                "password": "PW7",
                "totp_secret": "TOTP7777",
                "sale_status": "listed",
                "listed": True,
                "listed_at": "2026-12-19T08:00:00",
                "sale_goods_id": 1054497,
                "sale_goods_name": "TEST",
                "sale_cost": 2.0,
                "archived": False,
                "created_at": "2026-12-18T10:00:00",
            },
        ]

    def test_auto_list_preview_execute_otp_gen_and_cost(self):
        fake = _FakeWzypClient()
        shop.refresh_goods_catalog(db_module=db, client=fake)

        # Preview: #1 ready, #2 need_otp, #3/#4 forced skipped
        prev = shop.preview_auto_list(account_ids=[1, 2, 3, 4], goods_id=1054497, auto_generate_otp=True, db_module=db)
        self.assertEqual(prev["ready_count"], 1)
        self.assertEqual(prev["need_otp_count"], 1)
        self.assertEqual(prev["need_otp_generatable_count"], 1)
        self.assertEqual(prev["skipped_count"], 2)
        self.assertEqual(prev["will_list_count"], 2)
        # Never echoes password/2FA/OTP sig
        dumped = json.dumps(prev, ensure_ascii=False)
        for secret in ("PW1", "PW2", "TOTP1111", "SIG1"):
            self.assertNotIn(secret, dumped)

        # Execute with auto_generate_otp=True + cost=2.5 + save_as_default_cost=True
        res = shop.execute_auto_list(
            account_ids=[1, 2, 3, 4],
            goods_id=1054497,
            unit_cost=2.5,
            save_as_default_cost=True,
            auto_generate_otp=True,
            db_module=db,
            client=fake,
        )
        self.assertEqual(res["listed_count"], 2)
        self.assertEqual(res["listed_ids"], [1, 2])
        self.assertEqual(res["otp_generated_count"], 1)
        self.assertEqual(res["skipped_count"], 2)
        self.assertEqual(res["bound_card_ids"], 2)

        # Check card format pushed to wzyp: email---password---2FA---otp_link
        add_calls = [c for c in fake.calls if c[0] == "add_cards"]
        self.assertEqual(len(add_calls), 1)
        pushed_lines = add_calls[0][1]["content"].splitlines()
        self.assertEqual(len(pushed_lines), 2)
        self.assertTrue(pushed_lines[0].startswith("ready@example.com---PW1---TOTP1111---https://otp.example.test/view?"))
        self.assertTrue(pushed_lines[1].startswith("needotp@example.com---PW2---TOTP2222---https://otp.example.test/view?"))

        # Local accounts transitioned to unified 'listed' with cost & card_id bound
        acc1 = db.get_account(1)
        acc2 = db.get_account(2)
        self.assertEqual(acc1["sale_status"], "listed")
        self.assertTrue(acc1["listed"])
        self.assertFalse(acc1["sold"])
        self.assertEqual(acc1["sale_cost"], 2.5)
        self.assertEqual(acc1["sale_goods_id"], 1054497)
        self.assertGreater(acc1["sale_card_id"], 0)
        self.assertEqual(acc2["sale_status"], "listed")
        self.assertEqual(acc2["sale_cost"], 2.5)
        self.assertTrue(bool(acc2.get("otp_link")))

        # Default cost saved on product
        goods = {g["goods_id"]: g for g in shop.list_local_goods(db_module=db)}
        self.assertEqual(goods[1054497]["default_cost"], 2.5)

    def test_incremental_sync_reissue_refund_discrepancies_and_stats(self):
        fake = _FakeWzypClient()
        shop.refresh_goods_catalog(db_module=db, client=fake)
        # Disable OTHER_PRODUCT so its orders are excluded
        shop.update_goods_config(2000002, sync_enabled=False, db_module=db)

        # List #1 and #2 at cost=2.5
        shop.execute_auto_list(
            account_ids=[1, 2],
            goods_id=1054497,
            unit_cost=2.5,
            auto_generate_otp=True,
            db_module=db,
            client=fake,
        )
        # Simulate #1 sold (with reissue #7 also delivered for quantity=1 -> 1 revenue, 2 costs!)
        # Keep #2 on unsold stock, add #5 (untracked_on_shop) to unsold stock, omit #6 (missing_from_shop)
        fake.unsold_cards[1054497] = [
            c for c in fake.unsold_cards[1054497] if "needotp@example.com" in c["secret"]
        ] + [
            {"id": 600001, "secret": "manual@example.com---PW5---TOTP5555---https://otp.example.test/v", "status": 0, "first": 0, "create_time": 1797815100},
        ]

        t1 = int(datetime(2026, 12, 20, 10, 0, 0).timestamp())
        t2 = int(datetime(2026, 12, 20, 12, 0, 0).timestamp())
        now_ts = int(datetime(2026, 12, 20, 14, 0, 0).timestamp())

        fake.orders_list = [
            {
                "trade_no": "LD_ORDER_1",
                "goods_name": "TEST",
                "quantity": 1,
                "sendout": 2,
                "total_amount": 10.30,
                "status": 1,
                "create_time": t1,
                "success_time": t1 + 60,
                "goods": {"id": 1054497, "goods_key": "h0gdzc", "name": "TEST"},
            },
            {
                "trade_no": "LD_DISABLED_GOODS",
                "goods_name": "OTHER_PRODUCT",
                "quantity": 1,
                "sendout": 1,
                "total_amount": 50.0,
                "status": 1,
                "create_time": t1,
                "success_time": t1 + 30,
                "goods": {"id": 2000002, "goods_key": "other1", "name": "OTHER_PRODUCT"},
            },
        ]
        fake.order_details["LD_ORDER_1"] = {
            "trade_no": "LD_ORDER_1",
            "goods_name": "TEST",
            "goods": {"id": 1054497, "goods_key": "h0gdzc"},
            "quantity": 1,
            "sendout": 2,
            "reissue_sendout": 1,
            "total_amount": 10.30,
            "fee": 0.30,
            "fee_payer": 1,
            "coupon_price": 0,
            "parent_id": 0,
            "parent_amount": 0,
            "status": 1,
            "create_time": t1,
            "success_time": t1 + 60,
            "response": {
                "cards": [
                    "ready@example.com---PW1---TOTP1111---https://otp.example.test/view?x=1",
                    "reissue@example.com---PW7---TOTP7777---https://otp.example.test/view?x=7",
                ]
            },
        }

        r1 = shop.run_sync(trigger="manual", db_module=db, client=fake, now_ts=now_ts)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["new_orders"], 1)
        self.assertEqual(r1["accounts_marked_sold"], 2)  # #1 and #7
        # Disabled product order was skipped
        fetched_order_nos = [c[1]["trade_no"] for c in fake.calls if c[0] == "get_order_info"]
        self.assertEqual(fetched_order_nos, ["LD_ORDER_1"])

        # Verify unified sold transition (sold=True, listed=False!) and split profit without double-counting revenue
        acc1 = db.get_account(1)
        acc7 = db.get_account(7)
        self.assertEqual(acc1["sale_status"], "sold")
        self.assertTrue(acc1["sold"])
        self.assertFalse(acc1["listed"])
        self.assertEqual(acc1["sale_net_income"], 5.0)  # (10.30 - 0.30) / 2 cards = 5.0 each
        self.assertEqual(acc1["sale_profit"], 2.5)      # 5.0 - 2.5 cost
        self.assertEqual(acc7["sale_status"], "sold")
        self.assertEqual(acc7["sale_net_income"], 5.0)
        self.assertEqual(acc7["sale_profit"], 3.0)      # 5.0 - 2.0 cost

        # Verify stats: net_income=10.0, total_cost=4.5 (2.5 + 2.0), net_profit=5.5 (NO double counting!)
        stats = shop.get_profit_stats(db_module=db)
        self.assertEqual(stats["kpi"]["completed_orders"], 1)
        self.assertEqual(stats["kpi"]["net_income"], 10.0)
        self.assertEqual(stats["kpi"]["total_cost"], 4.5)
        self.assertEqual(stats["kpi"]["net_profit"], 5.5)
        self.assertEqual(stats["kpi"]["profit_margin_pct"], 55.0)

        # Verify discrepancies created (NOT auto-mutating #5 or #6!)
        discs = shop.list_discrepancies(status="pending", db_module=db)
        kinds = {d["kind"]: d for d in discs}
        self.assertIn("untracked_on_shop", kinds)
        self.assertEqual(kinds["untracked_on_shop"]["account_id"], 5)
        self.assertIn("missing_from_shop", kinds)
        self.assertEqual(kinds["missing_from_shop"]["account_id"], 6)
        self.assertEqual(sale_ext.resolve_account_sale_status(db.get_account(5)), "unlisted")
        self.assertEqual(sale_ext.resolve_account_sale_status(db.get_account(6)), "listed")

        # Resolve discrepancies: adopt #5 with cost 1.5, revert #6 to unlisted
        shop.resolve_discrepancy(kinds["untracked_on_shop"]["id"], action="adopt_listed", unit_cost=1.5, db_module=db)
        shop.resolve_discrepancy(kinds["missing_from_shop"]["id"], action="revert_unlisted", db_module=db)
        self.assertEqual(db.get_account(5)["sale_status"], "listed")
        self.assertEqual(db.get_account(5)["sale_cost"], 1.5)
        self.assertEqual(db.get_account(6)["sale_status"], "unlisted")

        # Second incremental sync: LD_ORDER_1 is already cached -> MUST NOT call get_order_info again!
        fake.calls.clear()
        r2 = shop.run_sync(trigger="scheduled", db_module=db, client=fake, now_ts=now_ts + 600)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["new_orders"], 0)
        self.assertEqual([c for c in fake.calls if c[0] == "get_order_info"], [])

        # Simulate refund within 48h freeze window!
        fake.orders_list[0]["status"] = 3
        fake.order_details["LD_ORDER_1"]["status"] = 3
        r3 = shop.run_sync(trigger="scheduled", db_module=db, client=fake, now_ts=t2 + 3600)
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["refund_orders"], 1)
        discs_after_refund = shop.list_discrepancies(status="pending", db_module=db)
        ref_disc = next(d for d in discs_after_refund if d["kind"] == "order_refunded")
        self.assertEqual(ref_disc["trade_no"], "LD_ORDER_1")

        # Resolve refund as 'refund_loss' -> net_profit becomes -4.5 (sunk cost loss)
        shop.resolve_discrepancy(ref_disc["id"], action="refund_loss", db_module=db)
        stats_loss = shop.get_profit_stats(db_module=db)
        self.assertEqual(stats_loss["kpi"]["refunded_orders"], 1)
        self.assertEqual(stats_loss["kpi"]["refund_loss"], 4.5)
        self.assertEqual(stats_loss["kpi"]["net_profit"], -4.5)

        # Updating account cost recalculates profit automatically!
        sale_ext.update_accounts_sale_cost_by_ids(db, account_ids=[1], sale_cost=1.0)
        stats_recalc = shop.get_profit_stats(db_module=db)
        self.assertEqual(stats_recalc["kpi"]["refund_loss"], 3.0)  # 1.0 + 2.0
        self.assertEqual(stats_recalc["kpi"]["net_profit"], -3.0)

    def test_refund_restore_reverts_account_to_unlisted(self):
        fake = _FakeWzypClient()
        shop.refresh_goods_catalog(db_module=db, client=fake)
        t1 = int(datetime(2026, 12, 20, 10, 0, 0).timestamp())
        sale_ext.update_accounts_sale_cost_by_ids(db, account_ids=[1], sale_cost=2.0)
        fake.orders_list = [
            {
                "trade_no": "LD_REF_RESTORE",
                "goods_name": "TEST",
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.0,
                "status": 3,
                "create_time": t1,
                "success_time": t1 + 10,
                "goods": {"id": 1054497, "goods_key": "h0gdzc", "name": "TEST"},
            }
        ]
        fake.order_details["LD_REF_RESTORE"] = {
            "trade_no": "LD_REF_RESTORE",
            "goods_name": "TEST",
            "goods": {"id": 1054497, "goods_key": "h0gdzc"},
            "quantity": 1,
            "sendout": 1,
            "total_amount": 10.0,
            "fee": 0.3,
            "fee_payer": 0,
            "status": 3,
            "create_time": t1,
            "success_time": t1 + 10,
            "response": {"cards": ["ready@example.com---PW1---TOTP1111---https://otp.example.test/v"]},
        }
        shop.run_sync(trigger="manual", sync_stock=False, db_module=db, client=fake, now_ts=t1 + 3600)
        ref_disc = next(d for d in shop.list_discrepancies(status="pending", db_module=db) if d["kind"] == "order_refunded")
        shop.resolve_discrepancy(ref_disc["id"], action="refund_restore", db_module=db)
        acc1 = db.get_account(1)
        self.assertEqual(acc1["sale_status"], "unlisted")
        self.assertEqual(acc1["sale_cost"], 2.0)  # Cost preserved for next listing!
        stats = shop.get_profit_stats(db_module=db)
        self.assertEqual(stats["kpi"]["net_profit"], 0.0)

    def test_auth_or_rate_limit_pauses_sync_gracefully(self):
        fake = _FakeWzypClient()
        fake.raise_on_check = WzypRateLimitError("触发频率校验")
        res = shop.run_sync(trigger="scheduled", db_module=db, client=fake)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("paused"))
        st = shop.get_shop_status(db_module=db)
        self.assertIn("触发频率校验", st["scheduler_paused_reason"])
        self.assertEqual(st["last_sync_status"], "paused")

    def test_webui_routes_auth_secret_redaction_and_pages(self):
        app = create_app(auth_code="test-secret-code")
        app.config["TESTING"] = True
        client = app.test_client()
        headers = {"X-Auth-Code": "test-secret-code", "Accept-Encoding": "identity"}

        # Auth guard
        self.assertEqual(client.get("/api/wzyp/status").status_code, 401)
        self.assertEqual(client.get("/api/wzyp/stats").status_code, 401)
        self.assertEqual(client.post("/api/wzyp/sync", json={}).status_code, 401)

        # Main console page embeds wzyp tab & legacy /wzyp-shop redirects cleanly
        main_page = client.get("/", headers=headers)
        self.assertEqual(main_page.status_code, 200)
        html = main_page.get_data(as_text=True)
        self.assertIn('id="tab-wzyp"', html)
        self.assertIn('id="wzypPanelStats"', html)
        self.assertIn('id="wzypPanelSync"', html)
        self.assertIn('data-tab="wzyp"', html)

        redir = client.get("/wzyp-shop", headers=headers)
        self.assertEqual(redir.status_code, 302)
        self.assertTrue(str(redir.headers.get("Location") or "").endswith("/?tab=wzyp"))

        # Status endpoint MUST NEVER echo secrets
        st_resp = client.get("/api/wzyp/status", headers=headers)
        self.assertEqual(st_resp.status_code, 200)
        self.assertIn("no-store", st_resp.headers.get("Cache-Control", ""))
        raw = st_resp.get_data(as_text=True)
        for secret in ("SUPER_SECRET_MERCHANT_TOKEN", "SECRET_COOKIE", "SECRET_LOGIN_PW", "SECRET_SAFE"):
            self.assertNotIn(secret, raw)
        st_json = st_resp.get_json()
        self.assertTrue(st_json["configured"])
        self.assertTrue(st_json["has_token"])

        # Stats endpoint works out of the box & validates bad dates
        stats_resp = client.get("/api/wzyp/stats", headers=headers)
        self.assertEqual(stats_resp.status_code, 200)
        self.assertTrue(stats_resp.get_json()["ok"])
        self.assertEqual(client.get("/api/wzyp/stats?date_from=not-a-date", headers=headers).status_code, 400)
        self.assertEqual(
            client.post("/api/wzyp/auto-list/preview", json={"account_ids": [1], "goods_id": True}, headers=headers).status_code,
            400,
        )
        self.assertEqual(
            client.post("/api/wzyp/sync", json={"start_date": "2026-12-22", "end_date": "2026-12-20"}, headers=headers).status_code,
            400,
        )

    def test_review_regressions_default_cost_dup_list_truncation_and_revert(self):
        fake = _FakeWzypClient()
        shop.refresh_goods_catalog(db_module=db, client=fake)

        # 1) Default cost fallback must NOT freeze into account.sale_cost, so later updating default_cost recalculates profit
        shop.update_goods_config(1054497, default_cost=2.0, db_module=db)
        t1 = int(datetime(2026, 12, 20, 10, 0, 0).timestamp())
        fake.orders_list = [
            {
                "trade_no": "LD_DEF_COST_1",
                "goods_name": "TEST",
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.30,
                "status": 1,
                "create_time": t1,
                "success_time": t1 + 10,
                "goods": {"goods_key": "h0gdzc", "name": "TEST"},  # goods_key without numeric id!
            }
        ]
        fake.order_details["LD_DEF_COST_1"] = {
            "trade_no": "LD_DEF_COST_1",
            "goods_name": "TEST",
            "goods": {"goods_key": "h0gdzc"},
            "quantity": 1,
            "sendout": 1,
            "total_amount": 10.30,
            "fee": 0.30,
            "fee_payer": 1,
            "status": 1,
            "create_time": t1,
            "success_time": t1 + 10,
            "response": {"cards": ["ready@example.com---PW1---TOTP1111---https://otp.example.test/v"]},
        }
        r1 = shop.run_sync(trigger="manual", sync_stock=False, db_module=db, client=fake, now_ts=t1 + 60)
        self.assertTrue(r1["ok"])
        self.assertIsNone(db.get_account(1).get("sale_cost"))
        self.assertEqual(shop.get_profit_stats(db_module=db)["kpi"]["net_profit"], 8.0)

        # Updating product default_cost 2.0 -> 3.5 MUST NOT alter previously sold order profit (stays 8.0)
        upd_res = shop.update_goods_config(1054497, default_cost=3.5, db_module=db)
        self.assertEqual(upd_res["recalculated_orders"], 0)
        self.assertEqual(shop.get_profit_stats(db_module=db)["kpi"]["net_profit"], 8.0)

        # 2) Reverting sold -> unlisted clears stale sale_trade_no/sale_profit while preserving explicit sale_cost
        sale_ext.update_accounts_sale_cost_by_ids(db, account_ids=[1], sale_cost=4.0)
        sale_ext.update_accounts_sale_status_by_ids(db, status="unlisted", account_ids=[1])
        acc1 = db.get_account(1)
        self.assertEqual(acc1["sale_status"], "unlisted")
        self.assertEqual(acc1["sale_cost"], 4.0)
        self.assertIsNone(acc1["sale_trade_no"])
        self.assertIsNone(acc1["sale_profit"])

        # 3) Remote duplicate that is NOT in unsold stock must NOT be falsely marked listed
        def _fake_all_dup(goods_id, content, first=0, remove_repeat=1):
            return {"code": 0, "msg": "去重后没有可添加的卡密", **parse_add_cards_message("去重后没有可添加的卡密")}

        with patch.object(fake, "add_cards", side_effect=_fake_all_dup):
            dup_res = shop.execute_auto_list(
                account_ids=[1],
                goods_id=1054497,
                unit_cost=4.0,
                auto_generate_otp=False,
                db_module=db,
                client=fake,
            )
        self.assertEqual(dup_res["listed_count"], 0)
        self.assertEqual(dup_res["skipped"][0]["code"], "remote_duplicate_not_in_stock")
        self.assertEqual(db.get_account(1)["sale_status"], "unlisted")

        # 4) Truncated unsold stock (complete=False) must NOT create false missing_from_shop discrepancy for #6
        with patch.object(fake, "list_all_cards_with_meta", return_value=([], False)):
            shop.run_sync(trigger="manual", sync_stock=True, db_module=db, client=fake, now_ts=t1 + 120)
        missing_discs = [d for d in shop.list_discrepancies(status="pending", db_module=db) if d["kind"] == "missing_from_shop"]
        self.assertEqual(missing_discs, [])

        # 5) Invalid backfill dates reject BEFORE creating a wzyp_sync_logs entry
        before_logs = len(shop.list_sync_logs(limit=50, db_module=db))
        with self.assertRaises(Exception):
            shop.run_sync(start_date="2026-12-25", end_date="2026-12-20", db_module=db, client=fake)
        self.assertEqual(len(shop.list_sync_logs(limit=50, db_module=db)), before_logs)

        # 6) Empty string password in login_and_save_token falls back to saved WZYP_PASSWORD
        captured_login = {}

        def _cap_login(u, p, *, safecode=""):
            captured_login.update({"u": u, "p": p, "s": safecode})
            return {"merchant_token": "TOK_FALLBACK", "cookie": "", "safe_mode": 0, "user": {"nickname": "ok"}}

        with patch.object(wzyp_cfg, "WZYP_USERNAME", "saved_user"), \
             patch.object(fake, "login", side_effect=_cap_login), \
             patch("config.env_loader.write_env_values", return_value=[]), \
             patch.object(wzyp_cfg, "reload", return_value=None):
            shop.login_and_save_token(username="", password="", safecode="", client=fake, db_module=db)
        self.assertEqual(captured_login, {"u": "saved_user", "p": "SECRET_LOGIN_PW", "s": "SECRET_SAFE"})

    def test_backfill_includes_historical_refunds_and_midnight_rollover_preserves_windows(self):
        fake = _FakeWzypClient()
        shop.refresh_goods_catalog(db_module=db, client=fake)
        shop.update_goods_config(1054497, default_cost=2.0, db_module=db)

        t_old_ok = int(datetime(2026, 12, 14, 15, 0, 0).timestamp())
        t_old_ref = int(datetime(2026, 12, 15, 16, 0, 0).timestamp())
        t_recent_ok = int(datetime(2026, 12, 20, 23, 50, 0).timestamp())
        now_day2 = int(datetime(2026, 12, 21, 0, 10, 0).timestamp())

        fake.orders_list = [
            {
                "trade_no": "LD_BF_OK",
                "goods_name": "TEST",
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.30,
                "status": 1,
                "create_time": t_old_ok,
                "success_time": t_old_ok + 10,
                "goods": {"id": 1054497, "goods_key": "h0gdzc", "name": "TEST"},
            },
            {
                "trade_no": "LD_BF_REF",
                "goods_name": "TEST",
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.30,
                "status": 3,
                "create_time": t_old_ref,
                "success_time": t_old_ref + 10,
                "goods": {"id": 1054497, "goods_key": "h0gdzc", "name": "TEST"},
            },
        ]
        fake.order_details["LD_BF_OK"] = {
            "trade_no": "LD_BF_OK",
            "goods_name": "TEST",
            "goods": {"id": 1054497, "goods_key": "h0gdzc"},
            "quantity": 1,
            "sendout": 1,
            "total_amount": 10.30,
            "fee": 0.30,
            "fee_payer": 1,
            "status": 1,
            "create_time": t_old_ok,
            "success_time": t_old_ok + 10,
            "response": {"cards": ["ready@example.com---PW1---TOTP1111---https://otp.example.test/v"]},
        }
        fake.order_details["LD_BF_REF"] = {
            "trade_no": "LD_BF_REF",
            "goods_name": "TEST",
            "goods": {"id": 1054497, "goods_key": "h0gdzc"},
            "quantity": 1,
            "sendout": 1,
            "total_amount": 10.30,
            "fee": 0.30,
            "fee_payer": 1,
            "status": 3,
            "create_time": t_old_ref,
            "success_time": t_old_ref + 10,
            "response": {"cards": ["needotp@example.com---PW2---TOTP2222---https://otp.example.test/v"]},
        }

        # With empty WZYP_SYNC_START_DATE, 10-day backfill MUST pull BOTH status=1 and status=3 orders
        with patch.object(wzyp_cfg, "WZYP_SYNC_START_DATE", ""):
            bf = shop.run_sync(
                trigger="manual",
                start_date="2026-12-12",
                end_date="2026-12-21",
                sync_stock=False,
                db_module=db,
                client=fake,
                now_ts=now_day2,
            )
            self.assertTrue(bf["ok"])
            self.assertEqual(bf["new_orders"], 1)
            self.assertEqual(bf["refund_orders"], 1)
            self.assertEqual(bf["accounts_marked_sold"], 1)
            self.assertEqual(db.get_account(1)["sale_status"], "sold")

            # LD_BF_OK is >48h old -> finalized=1
            st_all = shop.get_profit_stats(db_module=db)
            ord_ok = next(o for o in st_all["orders"] if o["trade_no"] == "LD_BF_OK")
            self.assertTrue(ord_ok["finalized"])

            # Simulate watermark set at 2026-12-20 23:45 then midnight rollover at 2026-12-21 00:10
            wm_ts = int(datetime(2026, 12, 20, 23, 45, 0).timestamp())
            with closing(db._sqlite_conn()) as conn, conn:
                shop._sync_state_set(conn, "last_order_watermark_ts", str(wm_ts), db._now())
            fake.orders_list.append({
                "trade_no": "LD_CROSS_MIDNIGHT",
                "goods_name": "TEST",
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.30,
                "status": 1,
                "create_time": t_recent_ok,
                "success_time": t_recent_ok + 5,
                "goods": {"id": 1054497, "goods_key": "h0gdzc", "name": "TEST"},
            })
            fake.order_details["LD_CROSS_MIDNIGHT"] = {
                "trade_no": "LD_CROSS_MIDNIGHT",
                "goods_name": "TEST",
                "goods": {"id": 1054497, "goods_key": "h0gdzc"},
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.30,
                "fee": 0.30,
                "fee_payer": 1,
                "status": 1,
                "create_time": t_recent_ok,
                "success_time": t_recent_ok + 5,
                "response": {"cards": ["reissue@example.com---PW7---TOTP7777---https://otp.example.test/v"]},
            }
            inc = shop.run_sync(trigger="scheduled", sync_stock=False, db_module=db, client=fake, now_ts=now_day2)
            self.assertTrue(inc["ok"])
            # Order from 23:50 previous day MUST be caught after midnight!
            self.assertEqual(inc["new_orders"], 1)
            ord_recent = next(o for o in shop.get_profit_stats(db_module=db)["orders"] if o["trade_no"] == "LD_CROSS_MIDNIGHT")
            self.assertFalse(ord_recent["finalized"])

    def test_cost_change_only_applies_to_new_listings_and_never_alters_past_profit(self):
        fake = _FakeWzypClient()
        shop.refresh_goods_catalog(db_module=db, client=fake)

        # 1) 初始无默认成本时同步一笔缺失成本的历史订单 LD_MISSING
        t_miss = int(datetime(2026, 12, 20, 9, 0, 0).timestamp())
        fake.orders_list = [
            {
                "trade_no": "LD_MISSING",
                "goods_name": "TEST",
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.0,
                "status": 1,
                "create_time": t_miss,
                "success_time": t_miss + 10,
                "goods": {"id": 1054497, "goods_key": "h0gdzc"},
            }
        ]
        fake.order_details["LD_MISSING"] = {
            "trade_no": "LD_MISSING",
            "goods_name": "TEST",
            "goods": {"id": 1054497, "goods_key": "h0gdzc"},
            "quantity": 1,
            "sendout": 1,
            "total_amount": 10.0,
            "fee": 0.0,
            "fee_payer": 1,
            "status": 1,
            "create_time": t_miss,
            "success_time": t_miss + 10,
            "response": {"cards": ["unmatched_missing@example.com---PW---TOTP---https://otp.example.test/m"]},
        }
        shop.run_sync(trigger="manual", sync_stock=False, db_module=db, client=fake, now_ts=t_miss + 60)
        st_miss = shop.get_profit_stats(db_module=db)
        self.assertEqual(st_miss["orders"][0]["cost_source"], "missing")
        self.assertEqual(st_miss["orders"][0]["total_cost"], 0.0)

        # 2) 设置初始默认成本 2.0（仅保存不回填）；此时：
        #    - 上架账号 #1（留空成本 -> 上架时固化为 2.0）
        #    - 将账号 #6 清空 sale_cost 模拟旧版本遗留在售且 sale_cost=NULL 的老库存
        #    - 同步一笔走 goods_default=2.0 的已售订单 LD_OLD_SOLD
        sale_ext.update_accounts_sale_cost_by_ids(db, account_ids=[6], sale_cost=None)
        shop.update_goods_config(1054497, default_cost=2.0, db_module=db)
        shop.execute_auto_list(
            account_ids=[1],
            goods_id=1054497,
            unit_cost=None,
            auto_generate_otp=False,
            db_module=db,
            client=fake,
        )
        self.assertEqual(db.get_account(1)["sale_cost"], 2.0)
        self.assertIsNone(db.get_account(6).get("sale_cost"))

        t_old_sold = int(datetime(2026, 12, 21, 10, 0, 0).timestamp())
        fake.orders_list.append({
            "trade_no": "LD_OLD_SOLD",
            "goods_name": "TEST",
            "quantity": 1,
            "sendout": 1,
            "total_amount": 10.0,
            "status": 1,
            "create_time": t_old_sold,
            "success_time": t_old_sold + 10,
            "goods": {"id": 1054497, "goods_key": "h0gdzc"},
        })
        fake.order_details["LD_OLD_SOLD"] = {
            "trade_no": "LD_OLD_SOLD",
            "goods_name": "TEST",
            "goods": {"id": 1054497, "goods_key": "h0gdzc"},
            "quantity": 1,
            "sendout": 1,
            "total_amount": 10.0,
            "fee": 0.0,
            "fee_payer": 1,
            "status": 1,
            "create_time": t_old_sold,
            "success_time": t_old_sold + 10,
            "response": {"cards": ["unmatched_old@example.com---PW---TOTP---https://otp.example.test/o"]},
        }
        shop.run_sync(trigger="manual", sync_stock=False, db_module=db, client=fake, now_ts=t_old_sold + 60)
        ord_map_1 = {o["trade_no"]: o for o in shop.get_profit_stats(db_module=db)["orders"]}
        self.assertEqual(ord_map_1["LD_OLD_SOLD"]["total_cost"], 2.0)
        self.assertEqual(ord_map_1["LD_OLD_SOLD"]["profit"], 8.0)
        self.assertEqual(ord_map_1["LD_MISSING"]["cost_source"], "missing")

        # 3) 修改商品默认成本 2.0 -> 5.0：
        #    - 历史订单 LD_OLD_SOLD 利润保持 8.0 不变
        #    - 遗留在售老库存 #6 自动冻结旧成本 2.0
        #    - 缺失成本订单 LD_MISSING 在未点「补缺失」时保持原状
        res_sync_only = shop.update_goods_config(1054497, sync_enabled=True, default_cost=2.0, db_module=db)
        self.assertFalse(res_sync_only["cost_changed"])
        res_chg = shop.update_goods_config(1054497, default_cost=5.0, db_module=db)
        self.assertTrue(res_chg["cost_changed"])
        self.assertEqual(res_chg["recalculated_orders"], 0)
        self.assertEqual(res_chg["frozen_listed_accounts"], 1)
        self.assertEqual(db.get_account(1)["sale_cost"], 2.0)
        self.assertEqual(db.get_account(6)["sale_cost"], 2.0)
        ord_map_2 = {o["trade_no"]: o for o in shop.get_profit_stats(db_module=db)["orders"]}
        self.assertEqual(ord_map_2["LD_OLD_SOLD"]["total_cost"], 2.0)
        self.assertEqual(ord_map_2["LD_OLD_SOLD"]["profit"], 8.0)
        self.assertEqual(ord_map_2["LD_MISSING"]["cost_source"], "missing")

        # 3b) 改价前手动上传到卡网的未纳管卡密（#5，create_time 早于改价）在改价后通过差异纳管（留空成本）仍按旧成本 2.0
        t_card_before = int(datetime(2026, 12, 21, 11, 0, 0).timestamp())
        fake.unsold_cards[1054497].append({
            "id": 777005,
            "secret": "manual@example.com---PW5---TOTP5555---https://otp.example.test/v5",
            "status": 0,
            "first": 0,
            "create_time": t_card_before,
        })
        shop.run_sync(trigger="manual", sync_stock=True, db_module=db, client=fake, now_ts=int(datetime.now().timestamp()) + 10)
        disc_5 = next(
            d for d in shop.list_discrepancies(status="pending", db_module=db)
            if d["kind"] == "untracked_on_shop" and d["account_id"] == 5
        )
        shop.resolve_discrepancy(disc_5["id"], action="adopt_listed", db_module=db)
        self.assertEqual(db.get_account(5)["sale_cost"], 2.0)

        # 4) 改价后新上架账号 #2（留空成本 -> 固化为新成本 5.0）
        shop.execute_auto_list(
            account_ids=[2],
            goods_id=1054497,
            unit_cost=None,
            auto_generate_otp=True,
            db_module=db,
            client=fake,
        )
        self.assertEqual(db.get_account(2)["sale_cost"], 5.0)

        # 5) 改价后：修改前上架的 #1 与老库存 #6 售出仍按旧成本 2.0；新上架的 #2 售出按新成本 5.0；
        #    回补一笔改价前成交且未匹配账号的老单 LD_BACKFILL_OLD 按历史成本 2.0
        t_after = int(datetime.now().timestamp()) + 120
        t_before_chg = int(datetime(2026, 12, 21, 12, 0, 0).timestamp())
        new_orders = [
            ("LD_SOLD_OLD_1", t_after, "ready@example.com---PW1---TOTP1111---https://otp.example.test/v1"),
            ("LD_SOLD_OLD_6", t_after + 5, "missing_on_shop@example.com---PW6---TOTP6666---https://otp.example.test/v6"),
            ("LD_SOLD_NEW_2", t_after + 10, "needotp@example.com---PW2---TOTP2222---https://otp.example.test/v2"),
            ("LD_BACKFILL_OLD", t_before_chg, "unmatched_bf@example.com---PW---TOTP---https://otp.example.test/bf"),
            ("LD_UNMATCHED_NEW", t_after + 15, "unmatched_new@example.com---PW---TOTP---https://otp.example.test/un"),
        ]
        for tn, ts, card in new_orders:
            fake.orders_list.append({
                "trade_no": tn,
                "goods_name": "TEST",
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.0,
                "status": 1,
                "create_time": ts,
                "success_time": ts + 1,
                "goods": {"id": 1054497, "goods_key": "h0gdzc"},
            })
            fake.order_details[tn] = {
                "trade_no": tn,
                "goods_name": "TEST",
                "goods": {"id": 1054497, "goods_key": "h0gdzc"},
                "quantity": 1,
                "sendout": 1,
                "total_amount": 10.0,
                "fee": 0.0,
                "fee_payer": 1,
                "status": 1,
                "create_time": ts,
                "success_time": ts + 1,
                "response": {"cards": [card]},
            }
        shop.run_sync(
            trigger="manual",
            start_date="2026-12-20",
            end_date=datetime.fromtimestamp(t_after + 60).strftime("%Y-%m-%d"),
            sync_stock=False,
            db_module=db,
            client=fake,
            now_ts=t_after + 60,
        )
        ord_map_3 = {o["trade_no"]: o for o in shop.get_profit_stats(db_module=db)["orders"]}
        self.assertEqual(ord_map_3["LD_SOLD_OLD_1"]["total_cost"], 2.0)
        self.assertEqual(ord_map_3["LD_SOLD_OLD_1"]["profit"], 8.0)
        self.assertEqual(ord_map_3["LD_SOLD_OLD_6"]["total_cost"], 2.0)
        self.assertEqual(ord_map_3["LD_SOLD_OLD_6"]["profit"], 8.0)
        self.assertEqual(ord_map_3["LD_SOLD_NEW_2"]["total_cost"], 5.0)
        self.assertEqual(ord_map_3["LD_SOLD_NEW_2"]["profit"], 5.0)
        self.assertEqual(ord_map_3["LD_BACKFILL_OLD"]["total_cost"], 2.0)
        self.assertEqual(ord_map_3["LD_BACKFILL_OLD"]["profit"], 8.0)
        self.assertEqual(ord_map_3["LD_UNMATCHED_NEW"]["total_cost"], 5.0)
        self.assertEqual(ord_map_3["LD_UNMATCHED_NEW"]["profit"], 5.0)

        # 6) 清空默认成本 5.0 -> None，以及再改 6.0 并勾选「仅补缺失成本订单」：
        #    仅补齐 LD_MISSING（成本=6.0），绝不改动 LD_OLD_SOLD / LD_BACKFILL_OLD / LD_SOLD_OLD_* / LD_SOLD_NEW_2
        res_clr = shop.update_goods_config(1054497, default_cost=None, db_module=db)
        self.assertEqual(res_clr["recalculated_orders"], 0)
        ord_map_clr = {o["trade_no"]: o for o in shop.get_profit_stats(db_module=db)["orders"]}
        self.assertEqual(ord_map_clr["LD_OLD_SOLD"]["profit"], 8.0)
        self.assertEqual(ord_map_clr["LD_BACKFILL_OLD"]["profit"], 8.0)

        res_fill = shop.update_goods_config(1054497, default_cost=6.0, apply_missing_orders=True, db_module=db)
        self.assertEqual(res_fill["recalculated_orders"], 1)
        ord_map_4 = {o["trade_no"]: o for o in shop.get_profit_stats(db_module=db)["orders"]}
        self.assertEqual(ord_map_4["LD_MISSING"]["total_cost"], 6.0)
        self.assertEqual(ord_map_4["LD_MISSING"]["profit"], 4.0)
        self.assertEqual(ord_map_4["LD_OLD_SOLD"]["total_cost"], 2.0)
        self.assertEqual(ord_map_4["LD_OLD_SOLD"]["profit"], 8.0)
        self.assertEqual(ord_map_4["LD_BACKFILL_OLD"]["total_cost"], 2.0)
        self.assertEqual(ord_map_4["LD_SOLD_OLD_1"]["total_cost"], 2.0)
        self.assertEqual(ord_map_4["LD_SOLD_OLD_6"]["total_cost"], 2.0)
        self.assertEqual(ord_map_4["LD_SOLD_NEW_2"]["total_cost"], 5.0)
        self.assertEqual(ord_map_4["LD_UNMATCHED_NEW"]["total_cost"], 5.0)


if __name__ == "__main__":
    unittest.main()
