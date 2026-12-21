# -*- coding: utf-8 -*-
"""链动小铺（wzyp.cn）商户后台 HTTP 客户端（独立模块，遵循 AGENTS.md）。

已验证接口规范：
- 统一前缀：`{base_url}/merchantApi/`，全部为标准 JSON POST 请求
- 鉴权请求头：`Merchant-Token: <token>`（可选附带 `Cookie`）
- 无请求签名、无时间戳/Nonce、无参数加密
- 登录失效返回 HTTP 401 或业务 JSON `code == 401`（`user/checkToken` 返回 `code == 0`）
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

import requests

try:
    from curl_cffi import requests as _curl_requests
    _CURL_REQUEST_EXC: tuple[type[BaseException], ...] = (
        requests.RequestException,
        _curl_requests.exceptions.RequestException,
    )
except Exception:
    _curl_requests = None
    _CURL_REQUEST_EXC = (requests.RequestException,)

logger = logging.getLogger(__name__)

_CHROME_IMPERSONATE = "chrome146"
_CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/146.0.0.0 Safari/537.36"
)
_CHROME_SEC_CH_UA = '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"'
_CHROME_SEC_CH_UA_MOBILE = "?0"
_CHROME_SEC_CH_UA_PLATFORM = '"Windows"'
_CHROME_ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8"

_ALLOWED_BASE_SCHEMES = frozenset({"http", "https"})
_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})
_ADD_CARDS_MSG_RE = re.compile(
    r"共\s*(\d+)\s*张卡密.*?去除重复\s*(\d+)\s*张.*?成功添加\s*(\d+)\s*张"
)


class WzypError(RuntimeError):
    """链动小铺调用异常基类。"""


class WzypConfigError(WzypError):
    """配置不完整或参数非法。"""


class WzypAuthError(WzypError):
    """登录态失效 / Token 过期 / 鉴权失败（自动同步需立即暂停）。"""


class WzypRateLimitError(WzypError):
    """站方返回频率校验 / 人机挑战 / 非 JSON 拦截页面（自动同步需立即暂停）。"""


def validate_base_url(raw: str | None) -> str:
    url = str(raw or "").strip().rstrip("/")
    if not url:
        raise WzypConfigError("链动小铺站点地址不能为空")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in _ALLOWED_BASE_SCHEMES or not parsed.netloc:
        raise WzypConfigError("链动小铺站点地址必须以 http:// 或 https:// 开头")
    return f"{parsed.scheme.lower()}://{parsed.netloc}{parsed.path}".rstrip("/")


def validate_proxy_url(raw: str | None) -> str:
    url = str(raw or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.netloc:
        raise WzypConfigError("代理地址格式无效，仅支持 http/https/socks5/socks5h")
    return url


def parse_add_cards_message(msg: str) -> dict[str, Any]:
    """解析 `GoodsCardStorage/add` 返回的 `msg` 文案中的数量统计。"""
    text = str(msg or "").strip()
    if "去重后没有可添加的卡密" in text:
        return {
            "total": None,
            "duplicate": None,
            "added": 0,
            "all_duplicate": True,
            "message": text,
        }
    m = _ADD_CARDS_MSG_RE.search(text)
    if m:
        return {
            "total": int(m.group(1)),
            "duplicate": int(m.group(2)),
            "added": int(m.group(3)),
            "all_duplicate": int(m.group(3)) == 0 and int(m.group(2)) > 0,
            "message": text,
        }
    return {
        "total": None,
        "duplicate": None,
        "added": None,
        "all_duplicate": False,
        "message": text,
    }


def _looks_like_challenge_or_html(status_code: int, content_type: str, text_preview: str) -> bool:
    ct = (content_type or "").lower()
    lower = (text_preview or "").lower()
    if status_code in (403, 429, 503):
        return True
    if "text/html" in ct:
        return True
    markers = ("<!doctype html", "<html", "captcha", "challenge", "waf", "人机验证", "安全验证")
    return any(m in lower for m in markers)


class WzypClient:
    """链动小铺商户后台 JSON API 客户端。"""

    def __init__(
        self,
        *,
        base_url: str = "https://wzyp.cn",
        merchant_token: str = "",
        cookie: str = "",
        proxy_url: str = "",
        timeout: int = 20,
        request_delay_ms: int = 350,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = validate_base_url(base_url)
        self.merchant_token = str(merchant_token or "").strip()
        self.cookie = str(cookie or "").strip()
        self.proxy_url = validate_proxy_url(proxy_url) if str(proxy_url or "").strip() else ""
        self.timeout = max(5, min(120, int(timeout or 20)))
        self.request_delay_ms = max(0, min(10000, int(request_delay_ms or 0)))
        if session is not None:
            self._session = session
            self._uses_curl_cffi = bool(
                _curl_requests is not None and isinstance(session, _curl_requests.Session)
            )
        elif _curl_requests is not None:
            # 优先使用 curl_cffi 模拟 Chrome HTTP/2 传输层（自动发送 :authority/:method/:path/:scheme、
            # 浏览器 TLS/H2 指纹及 br/zstd 解压），并禁用 trust_env 防止国内卡网误走系统海外代理
            self._session = _curl_requests.Session(
                impersonate=_CHROME_IMPERSONATE,
                default_headers=False,
                trust_env=False,
            )
            self._uses_curl_cffi = True
        else:
            sess = requests.Session()
            # 回退 requests.Session 时同样直连，避免误走 Windows/Clash 全局海外代理导致 403
            sess.trust_env = False
            self._session = sess
            self._uses_curl_cffi = False
        self._last_request_ts = 0.0

    def close(self) -> None:
        close_fn = getattr(self._session, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def __enter__(self) -> "WzypClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _resolve_referer(self, clean_path: str, payload: dict[str, Any] | None = None) -> str:
        """按接口路径匹配真实商户后台页面 Referer，与浏览器 F12 抓包一致。"""
        lower = clean_path.lower()
        body = payload if isinstance(payload, dict) else {}
        gid = body.get("goods_id")
        if "user/login" in lower or "user/checksafemode" in lower:
            return f"{self.base_url}/merchant/login"
        if "goodscardstorage/add" in lower:
            return (
                f"{self.base_url}/merchant/goods/goods_card_storage_add?goods_id={gid}"
                if gid
                else f"{self.base_url}/merchant/goods/goods_card_storage_add"
            )
        if "goodscardstorage/" in lower:
            return (
                f"{self.base_url}/merchant/goods/goods_card_storage_list?goods_id={gid}"
                if gid
                else f"{self.base_url}/merchant/goods/goods_card_storage_list"
            )
        if "goods/" in lower or "goodscategory/" in lower:
            return f"{self.base_url}/merchant/goods/list?is_proxy=0"
        if "order/" in lower:
            return f"{self.base_url}/merchant/order/list"
        if "wallet/" in lower:
            return f"{self.base_url}/merchant/user/money-log"
        if "shop/analysis" in lower:
            return f"{self.base_url}/merchant/shop/analysis"
        return f"{self.base_url}/merchant/dashboard/workplace"

    def _build_headers(
        self,
        *,
        require_auth: bool = True,
        clean_path: str = "",
        payload: dict[str, Any] | None = None,
        referer: str | None = None,
    ) -> dict[str, str]:
        eff_referer = referer or self._resolve_referer(clean_path, payload)
        headers: dict[str, str] = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "gzip, deflate, br, zstd" if self._uses_curl_cffi else "gzip, deflate",
            "Accept-Language": _CHROME_ACCEPT_LANGUAGE,
            "Content-Type": "application/json",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        if require_auth:
            if not self.merchant_token:
                raise WzypAuthError("尚未配置链动小铺 Merchant-Token")
            headers["Merchant-Token"] = self.merchant_token
        elif self.merchant_token:
            headers["Merchant-Token"] = self.merchant_token
        headers.update({
            "Origin": self.base_url,
            "Priority": "u=1, i",
            "Referer": eff_referer,
            "Sec-Ch-Ua": _CHROME_SEC_CH_UA,
            "Sec-Ch-Ua-Mobile": _CHROME_SEC_CH_UA_MOBILE,
            "Sec-Ch-Ua-Platform": _CHROME_SEC_CH_UA_PLATFORM,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "User-Agent": _CHROME_USER_AGENT,
        })
        return headers

    def _proxies(self) -> dict[str, str] | None:
        if not self.proxy_url:
            return None
        return {"http": self.proxy_url, "https": self.proxy_url}

    def _throttle(self) -> None:
        if self.request_delay_ms <= 0 or self._last_request_ts <= 0:
            return
        gap = (self.request_delay_ms / 1000.0) - (time.monotonic() - self._last_request_ts)
        if gap > 0:
            time.sleep(gap)

    def post_api(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        require_auth: bool = True,
        allow_code_zero: bool = False,
        throttle: bool = False,
    ) -> dict[str, Any]:
        """调用 `/merchantApi/<path>`，统一处理鉴权失效、风控拦截与业务错误。"""
        clean_path = str(path or "").lstrip("/")
        if not clean_path.startswith("merchantApi/"):
            clean_path = f"merchantApi/{clean_path}"
        url = f"{self.base_url}/{clean_path}"

        if throttle:
            self._throttle()

        headers = self._build_headers(
            require_auth=require_auth,
            clean_path=clean_path,
            payload=payload,
        )
        body_bytes = json.dumps(
            payload if payload is not None else {},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        post_kwargs: dict[str, Any] = {
            "data": body_bytes,
            "headers": headers,
            "proxies": self._proxies(),
            "timeout": self.timeout,
        }
        if self._uses_curl_cffi:
            # 显式启用 gzip/deflate/br/zstd 自动解压，与 Accept-Encoding 请求头保持一致
            post_kwargs["accept_encoding"] = "gzip, deflate, br, zstd"
        try:
            resp = self._session.post(url, **post_kwargs)
        except _CURL_REQUEST_EXC as exc:
            raise WzypError(f"请求链动小铺失败（{clean_path}）：{type(exc).__name__}: {exc}") from exc
        finally:
            self._last_request_ts = time.monotonic()

        status_code = int(getattr(resp, "status_code", 0) or 0)
        content_type = str((getattr(resp, "headers", {}) or {}).get("Content-Type") or "")
        text_preview = str(getattr(resp, "text", "") or "")[:400]

        if status_code == 401:
            raise WzypAuthError("链动小铺登录态已过期（HTTP 401），请更新 Merchant-Token 或重新登录")

        try:
            body = resp.json()
        except Exception as exc:
            if _looks_like_challenge_or_html(status_code, content_type, text_preview):
                raise WzypRateLimitError(
                    f"链动小铺触发频率校验或返回非 JSON 页面（HTTP {status_code}），已暂停请求"
                ) from exc
            raise WzypError(f"链动小铺返回无法解析的响应（HTTP {status_code}）") from exc

        if not isinstance(body, dict):
            raise WzypError(f"链动小铺响应格式异常（{clean_path}）")

        raw_code = body.get("code")
        try:
            code = int(raw_code)
        except (TypeError, ValueError):
            code = -1
        msg = str(body.get("msg") or "").strip()

        if code == 401 or (
            code != 1
            and ("未登录" in msg or "登录已失效" in msg or "token" in msg.lower())
        ):
            raise WzypAuthError(msg or "链动小铺登录态已失效，请更新 Merchant-Token 或重新登录")

        if status_code >= 400:
            if _looks_like_challenge_or_html(status_code, content_type, msg):
                raise WzypRateLimitError(msg or f"链动小铺请求受限（HTTP {status_code}）")
            raise WzypError(msg or f"链动小铺接口错误（HTTP {status_code}）")

        if code != 1 and not (allow_code_zero and code == 0):
            raise WzypError(msg or f"链动小铺接口返回异常（code={code}）")
        return body

    # ---------- 鉴权与登录 ----------
    def check_token(self) -> bool:
        """校验当前 Merchant-Token 是否有效。"""
        body = self.post_api("user/checkToken", {}, require_auth=True, allow_code_zero=True)
        return int(body.get("code") or 0) == 1

    def get_userinfo(self) -> dict[str, Any]:
        body = self.post_api("user/userinfo", {}, require_auth=True)
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    def check_safe_mode(self, username: str, password: str) -> dict[str, Any]:
        body = self.post_api(
            "user/checkSafeMode",
            {"username": str(username or "").strip(), "password": str(password or "")},
            require_auth=False,
            allow_code_zero=True,
        )
        if int(body.get("code") or 0) != 1:
            raise WzypAuthError(str(body.get("msg") or "链动小铺用户名或密码错误"))
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    def login(self, username: str, password: str, *, safecode: str = "") -> dict[str, Any]:
        """账号密码登录（支持 safe_mode=0 与 safe_mode=1 二级密码；safe_mode=2 需邮箱验证码则明确报错）。"""
        uname = str(username or "").strip()
        pwd = str(password or "")
        if not uname or not pwd:
            raise WzypConfigError("请填写链动小铺登录用户名和密码")

        safe_info = self.check_safe_mode(uname, pwd)
        safe_mode = int(safe_info.get("safe_mode") or 0)
        if safe_mode == 2:
            raise WzypAuthError("该商户账号开启了登录邮箱验证码保护，请在浏览器登录后复制 Merchant-Token 粘贴到配置页")
        if safe_mode == 1 and not str(safecode or "").strip():
            raise WzypAuthError("该商户账号开启了二级密码保护，请填写二级密码后再登录")

        login_payload: dict[str, Any] = {"username": uname, "password": pwd}
        if safe_mode == 1:
            login_payload["safecode"] = str(safecode or "").strip()

        body = self.post_api("user/login", login_payload, require_auth=False, allow_code_zero=True)
        if int(body.get("code") or 0) != 1:
            raise WzypAuthError(str(body.get("msg") or "链动小铺登录失败，请检查账号密码"))
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        token = str(data.get("merchant_token") or "").strip()
        if not token:
            raise WzypAuthError(str(body.get("msg") or "登录成功但未返回 merchant_token"))
        self.merchant_token = token

        # 顺便采集 Set-Cookie（若有）
        cookie_pairs = [f"{k}={v}" for k, v in self._session.cookies.items() if k and v]
        cookie_str = "; ".join(cookie_pairs)
        if cookie_str:
            self.cookie = cookie_str
        return {
            "merchant_token": token,
            "cookie": cookie_str,
            "safe_mode": safe_mode,
            "user": data.get("user") if isinstance(data.get("user"), dict) else {},
        }

    # ---------- 商品 ----------
    def list_goods(
        self,
        *,
        current: int = 1,
        page_size: int = 100,
        status: int = 999,
        goods_type: str = "card",
        is_proxy: int = 0,
        name: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "current": max(1, int(current)),
            "pageSize": max(1, min(500, int(page_size))),
            "goods_type": goods_type,
            "status": int(status),
            "name": str(name or ""),
            "is_proxy": int(is_proxy),
        }
        body = self.post_api("Goods/list", payload, require_auth=True, throttle=(current > 1))
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        return {
            "total": int(data.get("total") or 0),
            "list": data.get("list") if isinstance(data.get("list"), list) else [],
        }

    def list_all_goods(self, *, max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[int] = set()
        page_size = 100
        for page in range(1, max_pages + 1):
            res = self.list_goods(current=page, page_size=page_size, status=999, goods_type="card", is_proxy=0)
            batch = res["list"]
            for row in batch:
                if not isinstance(row, dict):
                    continue
                gid = int(row.get("id") or 0)
                if gid <= 0 or gid in seen:
                    continue
                seen.add(gid)
                items.append(row)
            if len(items) >= res["total"] or len(batch) < page_size:
                break
        return items

    def get_goods_info(self, goods_id: int) -> dict[str, Any]:
        body = self.post_api("Goods/info", {"id": int(goods_id)}, require_auth=True)
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    # ---------- 卡密库存 ----------
    def list_cards(
        self,
        goods_id: int,
        *,
        current: int = 1,
        page_size: int = 100,
        status: str = "0",
        keywords: str = "",
        first: str = "",
        throttle: bool = False,
    ) -> dict[str, Any]:
        payload = {
            "goods_id": int(goods_id),
            "current": max(1, int(current)),
            "pageSize": max(1, min(500, int(page_size))),
            "keywords": str(keywords or ""),
            "status": str(status),
            "first": str(first),
        }
        body = self.post_api("goodsCardStorage/list", payload, require_auth=True, throttle=throttle)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        return {
            "total": int(data.get("total") or 0),
            "list": data.get("list") if isinstance(data.get("list"), list) else [],
        }

    def list_all_cards_with_meta(
        self,
        goods_id: int,
        *,
        status: str = "0",
        page_size: int = 200,
        max_pages: int = 50,
    ) -> tuple[list[dict[str, Any]], bool]:
        """分页拉取全部卡密并返回 `(items, complete)`；若触及 max_pages 上限则 complete=False。"""
        items: list[dict[str, Any]] = []
        seen: set[int] = set()
        complete = True
        for page in range(1, max_pages + 1):
            res = self.list_cards(
                goods_id,
                current=page,
                page_size=page_size,
                status=status,
                throttle=(page > 1),
            )
            batch = res["list"]
            for row in batch:
                if not isinstance(row, dict):
                    continue
                cid = int(row.get("id") or 0)
                if cid > 0 and cid in seen:
                    continue
                if cid > 0:
                    seen.add(cid)
                items.append(row)
            if len(items) >= res["total"] or len(batch) < page_size:
                complete = True
                break
            if page == max_pages and len(items) < res["total"]:
                complete = False
        return items, complete

    def list_all_cards(
        self,
        goods_id: int,
        *,
        status: str = "0",
        page_size: int = 200,
        max_pages: int = 50,
    ) -> list[dict[str, Any]]:
        items, _ = self.list_all_cards_with_meta(
            goods_id,
            status=status,
            page_size=page_size,
            max_pages=max_pages,
        )
        return items

    def add_cards(
        self,
        goods_id: int,
        content: str,
        *,
        first: int = 0,
        remove_repeat: int = 1,
    ) -> dict[str, Any]:
        clean_content = str(content or "").strip()
        if not clean_content:
            raise WzypConfigError("待上架卡密内容不能为空")
        payload = {
            "goods_id": int(goods_id),
            "content": clean_content,
            "first": 1 if int(first) else 0,
            "remove_repeat": 1 if int(remove_repeat) else 0,
        }
        # 去重后无新增时，实测可能返回 code=0 或 code=1 + 提示文案，允许 allow_code_zero 后统一解析
        body = self.post_api("GoodsCardStorage/add", payload, require_auth=True, allow_code_zero=True)
        code = int(body.get("code") or 0)
        msg = str(body.get("msg") or "").strip()
        parsed = parse_add_cards_message(msg)
        if code != 1 and not parsed["all_duplicate"]:
            raise WzypError(msg or f"上架卡密失败（code={code}）")
        return {
            "code": code,
            "msg": msg,
            **parsed,
        }

    def delete_card(self, goods_id: int, card_id: int) -> dict[str, Any]:
        body = self.post_api(
            "goodsCardStorage/delete",
            {"goods_id": int(goods_id), "id": int(card_id)},
            require_auth=True,
        )
        return {"code": int(body.get("code") or 0), "msg": str(body.get("msg") or "")}

    def batch_delete_cards(self, goods_id: int, card_ids: list[int]) -> dict[str, Any]:
        clean_ids = [int(x) for x in card_ids if int(x) > 0]
        if not clean_ids:
            raise WzypConfigError("card_ids 不能为空")
        body = self.post_api(
            "goodsCardStorage/batchDelete",
            {"goods_id": int(goods_id), "ids": clean_ids},
            require_auth=True,
        )
        return {"code": int(body.get("code") or 0), "msg": str(body.get("msg") or "")}

    # ---------- 订单与财务 ----------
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
    ) -> dict[str, Any]:
        payload = {
            "current": max(1, int(current)),
            "pageSize": max(1, min(200, int(page_size))),
            "status": int(status),
            "trade_no": str(trade_no or ""),
            "contact": str(contact or ""),
            "card_no": str(card_no or ""),
            "start_time": max(0, int(start_time or 0)),
            "end_time": max(0, int(end_time or 0)),
            "agent_id": None,
            "parent_id": None,
        }
        body = self.post_api("order/list", payload, require_auth=True, throttle=throttle)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        return {
            "total": int(data.get("total") or 0),
            "list": data.get("list") if isinstance(data.get("list"), list) else [],
        }

    def get_order_info(self, trade_no: str, *, throttle: bool = True) -> dict[str, Any]:
        clean_no = str(trade_no or "").strip()
        if not clean_no:
            raise WzypConfigError("trade_no 不能为空")
        body = self.post_api("Order/orderInfo", {"trade_no": clean_no}, require_auth=True, throttle=throttle)
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    def get_workplace(self) -> dict[str, Any]:
        body = self.post_api("dashboard/workplace", {}, require_auth=True)
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    def get_wallet_info(self) -> dict[str, Any]:
        body = self.post_api("wallet/info", {}, require_auth=True)
        data = body.get("data")
        return data if isinstance(data, dict) else {}
