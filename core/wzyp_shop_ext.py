# -*- coding: utf-8 -*-
"""链动小铺（wzyp.cn）自动上架、成本管理、增量订单/库存同步与利润统计扩展模块。

遵循 AGENTS.md：独立模块、独立数据表，仅通过 `core/db_perf_ext.py` 挂载钩子，
不修改上游 `accounts` 表结构与 `core/db.py` / `webui/app.py` 主逻辑。

核心设计要点：
1. 自动上架（卡密格式固定 `邮箱---密码---2FA---取码链接`）：
   - 缺密码或 2FA 密钥的账号强制跳过并明确原因；
   - 缺取码链接（或已过期）的账号支持勾选「自动一键生成取码链接后再上架」；
   - 上架时记录单号成本（支持按商品保存默认成本），上架成功后查库存反绑 `remote_card_id` 并将账号流转为 `listed`。
2. 增量同步（避免扫全量历史订单）：
   - 订单同步从 `last_order_watermark_ts - overlap_seconds`（默认回看 2 小时，防止下单与支付跨边界漏单）往后查，
     本地已缓存的已完成订单绝不重复调用 `Order/orderInfo`（仅新单或 `sendout` 发生补发变化时拉详情）；
   - 冻结期退款复核：每次同步仅发 1 个轻量请求查近 48 小时（可配置，覆盖 24h 冻结期及次日 0 时 D1H0 结算）的退款单；
     超过窗口的已完成订单打标 `finalized=1` 永久锁定不再复查；
   - 订单实收严格按单计算：`net_income = max(0, total_amount - fee - (parent_amount if parent_id > 0 else 0))`，
     包含补发卡密在内的全部发出账号成本均计入该单成本，不重复计收；
   - 在售库存对齐与差异队列：卡网在售消失无订单、卡网出现本地未上架库存、冻结期内退款单、未匹配本地账号的卡密均写入
     `wzyp_discrepancies` 供用户逐项或批量确认，绝不擅自误改本地状态。
3. 后台定时同步守护线程：
   - 可配置开关与轮询间隔（最小 3 分钟），遇 Token 失效或频率校验立即自动暂停并在状态接口告警。
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
from functools import wraps
import hashlib
import json
import logging
import math
from pathlib import Path
import sys
import threading
import time
from typing import Any

from config import wzyp_shop as wzyp_cfg
from core import account_sale_status_ext as sale_ext
from core.wzyp_client import (
    WzypAuthError,
    WzypClient,
    WzypConfigError,
    WzypError,
    WzypRateLimitError,
    validate_base_url,
    validate_proxy_url,
)

logger = logging.getLogger(__name__)

db: Any = None

_INSTALL_LOCK = threading.RLock()
_INSTALLED_DB = False
_SCHEMA_PATH: Path | None = None

_SYNC_LOCK = threading.Lock()
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_THREAD: threading.Thread | None = None
_SCHEDULER_STOP = threading.Event()
_SCHEDULER_WAKE = threading.Event()
_SCHEDULER_PAUSED_REASON: str = ""

_MAX_AUTO_LIST_ACCOUNTS = 5000
_MAX_CARD_NO_FALLBACK_LOOKUPS = 10


def _get_db():
    global db
    if db is not None:
        return db
    mod = sys.modules.get("core.db")
    if mod is None:
        import core.db as mod
    db = mod
    return db


def _read_ctx(db_module):
    lock = getattr(db_module, "_LOCK", None)
    bypass = getattr(lock, "bypass", None)
    return bypass() if callable(bypass) else nullcontext()


def _hash_card_secret(card_text: str) -> str:
    cleaned = str(card_text or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:24]


def _round_money(val: float | int | None) -> float:
    if val is None or isinstance(val, bool):
        return 0.0
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 0.0
    return round(num, 4) if math.isfinite(num) else 0.0


def _opt_money(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return round(num, 4) if math.isfinite(num) else None


def _ts_to_iso(ts: int | float | None) -> str:
    try:
        num = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    if num <= 0:
        return ""
    return datetime.fromtimestamp(num).strftime("%Y-%m-%dT%H:%M:%S")


def _ts_to_date(ts: int | float | None) -> str:
    try:
        num = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    if num <= 0:
        return ""
    return datetime.fromtimestamp(num).strftime("%Y-%m-%d")


def _date_to_day_start_ts(date_str: str) -> int:
    text = str(date_str or "").strip()
    if not text:
        return 0
    dt = datetime.strptime(text, "%Y-%m-%d")
    return int(dt.timestamp())


def _date_to_day_end_ts(date_str: str) -> int:
    text = str(date_str or "").strip()
    if not text:
        return 0
    dt = datetime.strptime(text, "%Y-%m-%d") + timedelta(days=1) - timedelta(seconds=1)
    return int(dt.timestamp())


def _today_start_ts(now_ts: int | None = None) -> int:
    now_dt = datetime.fromtimestamp(int(now_ts)) if now_ts is not None else datetime.now()
    midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp())


def _reset_state_for_tests() -> None:
    """仅供单元测试在切换临时数据库路径时重置本地缓存状态。"""
    global _SCHEMA_PATH, _SCHEDULER_PAUSED_REASON
    _SCHEMA_PATH = None
    _SCHEDULER_PAUSED_REASON = ""


def _ensure_wzyp_schema_locked(db_module) -> None:
    global _SCHEMA_PATH
    active_path = db_module._active_sqlite_path()
    if _SCHEMA_PATH == active_path:
        return
    with closing(db_module._sqlite_conn()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS wzyp_goods (
                goods_id INTEGER PRIMARY KEY,
                goods_key TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL DEFAULT '',
                category_id INTEGER NOT NULL DEFAULT 0,
                price REAL NOT NULL DEFAULT 0,
                cost_price REAL NOT NULL DEFAULT 0,
                remote_status INTEGER NOT NULL DEFAULT 0,
                stock_count INTEGER NOT NULL DEFAULT 0,
                sell_count INTEGER NOT NULL DEFAULT 0,
                sync_enabled INTEGER NOT NULL DEFAULT 1,
                default_cost REAL,
                synced_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS wzyp_goods_cost_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                goods_id INTEGER NOT NULL,
                default_cost REAL,
                effective_from_ts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_wzyp_goods_cost_history_lookup
                ON wzyp_goods_cost_history(goods_id, effective_from_ts DESC, id DESC);

            CREATE TABLE IF NOT EXISTS wzyp_listings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                email TEXT NOT NULL DEFAULT '',
                goods_id INTEGER NOT NULL,
                goods_name TEXT NOT NULL DEFAULT '',
                remote_card_id INTEGER,
                card_secret_hash TEXT NOT NULL DEFAULT '',
                unit_cost REAL,
                listed_price REAL,
                status TEXT NOT NULL DEFAULT 'listed',
                trade_no TEXT NOT NULL DEFAULT '',
                listed_at TEXT NOT NULL,
                sold_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_wzyp_listings_account
                ON wzyp_listings(account_id, status);
            CREATE INDEX IF NOT EXISTS idx_wzyp_listings_email
                ON wzyp_listings(email, goods_id, status);
            CREATE INDEX IF NOT EXISTS idx_wzyp_listings_goods_status
                ON wzyp_listings(goods_id, status);
            CREATE INDEX IF NOT EXISTS idx_wzyp_listings_card_id
                ON wzyp_listings(remote_card_id);
            CREATE INDEX IF NOT EXISTS idx_wzyp_listings_trade_no
                ON wzyp_listings(trade_no);

            CREATE TABLE IF NOT EXISTS wzyp_orders (
                trade_no TEXT PRIMARY KEY,
                goods_id INTEGER NOT NULL DEFAULT 0,
                goods_key TEXT NOT NULL DEFAULT '',
                goods_name TEXT NOT NULL DEFAULT '',
                quantity INTEGER NOT NULL DEFAULT 1,
                sendout INTEGER NOT NULL DEFAULT 0,
                reissue_sendout INTEGER NOT NULL DEFAULT 0,
                total_amount REAL NOT NULL DEFAULT 0,
                fee REAL NOT NULL DEFAULT 0,
                fee_payer INTEGER NOT NULL DEFAULT 1,
                coupon_price REAL NOT NULL DEFAULT 0,
                parent_id INTEGER NOT NULL DEFAULT 0,
                parent_amount REAL NOT NULL DEFAULT 0,
                net_income REAL NOT NULL DEFAULT 0,
                total_cost REAL NOT NULL DEFAULT 0,
                cost_source TEXT NOT NULL DEFAULT 'missing',
                profit REAL NOT NULL DEFAULT 0,
                missing_cost_count INTEGER NOT NULL DEFAULT 0,
                remote_status INTEGER NOT NULL DEFAULT 1,
                refund_resolution TEXT NOT NULL DEFAULT '',
                create_time INTEGER NOT NULL DEFAULT 0,
                success_time INTEGER NOT NULL DEFAULT 0,
                order_date TEXT NOT NULL DEFAULT '',
                finalized INTEGER NOT NULL DEFAULT 0,
                cards_count INTEGER NOT NULL DEFAULT 0,
                matched_account_count INTEGER NOT NULL DEFAULT 0,
                raw_meta_json TEXT NOT NULL DEFAULT '{}',
                synced_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_wzyp_orders_date
                ON wzyp_orders(order_date, remote_status);
            CREATE INDEX IF NOT EXISTS idx_wzyp_orders_goods_date
                ON wzyp_orders(goods_id, order_date);
            CREATE INDEX IF NOT EXISTS idx_wzyp_orders_finalized
                ON wzyp_orders(remote_status, finalized, create_time);

            CREATE TABLE IF NOT EXISTS wzyp_order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_no TEXT NOT NULL,
                item_index INTEGER NOT NULL DEFAULT 0,
                goods_id INTEGER NOT NULL DEFAULT 0,
                email TEXT NOT NULL DEFAULT '',
                account_id INTEGER,
                card_secret_hash TEXT NOT NULL DEFAULT '',
                unit_cost REAL,
                cost_source TEXT NOT NULL DEFAULT 'missing',
                allocated_income REAL NOT NULL DEFAULT 0,
                allocated_fee REAL NOT NULL DEFAULT 0,
                allocated_profit REAL,
                matched INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                UNIQUE(trade_no, item_index)
            );
            CREATE INDEX IF NOT EXISTS idx_wzyp_order_items_trade
                ON wzyp_order_items(trade_no);
            CREATE INDEX IF NOT EXISTS idx_wzyp_order_items_account
                ON wzyp_order_items(account_id);
            CREATE INDEX IF NOT EXISTS idx_wzyp_order_items_email
                ON wzyp_order_items(email);

            CREATE TABLE IF NOT EXISTS wzyp_discrepancies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                dedup_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending',
                resolution TEXT NOT NULL DEFAULT '',
                account_id INTEGER,
                email TEXT NOT NULL DEFAULT '',
                goods_id INTEGER NOT NULL DEFAULT 0,
                goods_name TEXT NOT NULL DEFAULT '',
                remote_card_id INTEGER,
                trade_no TEXT NOT NULL DEFAULT '',
                detail_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                resolved_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_wzyp_discrepancies_status
                ON wzyp_discrepancies(status, kind, id DESC);

            CREATE TABLE IF NOT EXISTS wzyp_sync_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS wzyp_sync_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'running',
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                orders_scanned INTEGER NOT NULL DEFAULT 0,
                new_orders INTEGER NOT NULL DEFAULT 0,
                refund_orders INTEGER NOT NULL DEFAULT 0,
                accounts_marked_sold INTEGER NOT NULL DEFAULT 0,
                stock_checked INTEGER NOT NULL DEFAULT 0,
                discrepancies_added INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                summary_json TEXT NOT NULL DEFAULT '{}'
            );
            """
        )
    _SCHEMA_PATH = active_path


def ensure_wzyp_schema(db_module=None) -> None:
    d = db_module or _get_db()
    active_path = d._active_sqlite_path()
    if (
        getattr(d, "_SQLITE_READY", False)
        and getattr(d, "_SQLITE_READY_PATH", None) == active_path
        and _SCHEMA_PATH == active_path
    ):
        return
    d._ensure_sqlite()
    with d._SQLITE_LOCK:
        _ensure_wzyp_schema_locked(d)


# ---------- 配置读写与脱敏状态 ----------
def _sync_state_get(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM wzyp_sync_state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def _sync_state_set(conn, key: str, value: str, now: str) -> None:
    conn.execute(
        """
        INSERT INTO wzyp_sync_state(key, value, updated_at)
        VALUES(?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, str(value), now),
    )


def build_client(
    *,
    base_url: str | None = None,
    merchant_token: str | None = None,
    cookie: str | None = None,
    proxy_url: str | None = None,
) -> WzypClient:
    eff_base = base_url if base_url is not None else getattr(wzyp_cfg, "WZYP_BASE_URL", "https://wzyp.cn")
    eff_token = merchant_token if merchant_token is not None else getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "")
    eff_cookie = cookie if cookie is not None else getattr(wzyp_cfg, "WZYP_COOKIE", "")
    eff_proxy = proxy_url if proxy_url is not None else getattr(wzyp_cfg, "WZYP_PROXY", "")
    timeout = int(getattr(wzyp_cfg, "WZYP_REQUEST_TIMEOUT", 20) or 20)
    delay_ms = int(getattr(wzyp_cfg, "WZYP_REQUEST_DELAY_MS", 800) or 800)
    return WzypClient(
        base_url=eff_base or "https://wzyp.cn",
        merchant_token=eff_token or "",
        cookie=eff_cookie or "",
        proxy_url=eff_proxy or "",
        timeout=timeout,
        request_delay_ms=delay_ms,
    )


@contextmanager
def _use_client(
    client: WzypClient | None = None,
    *,
    base_url: str | None = None,
    merchant_token: str | None = None,
    cookie: str | None = None,
    proxy_url: str | None = None,
):
    if client is not None:
        yield client
        return
    cli = build_client(
        base_url=base_url,
        merchant_token=merchant_token,
        cookie=cookie,
        proxy_url=proxy_url,
    )
    try:
        yield cli
    finally:
        cli.close()


def get_shop_status(db_module=None) -> dict[str, Any]:
    """返回脱敏后的链动小铺配置、同步状态与待确认差异数（绝不回显 Token/Cookie/密码）。"""
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    token = str(getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or "").strip()
    cookie = str(getattr(wzyp_cfg, "WZYP_COOKIE", "") or "").strip()
    password = str(getattr(wzyp_cfg, "WZYP_PASSWORD", "") or "").strip()
    safecode = str(getattr(wzyp_cfg, "WZYP_SAFECODE", "") or "").strip()
    base_url = str(getattr(wzyp_cfg, "WZYP_BASE_URL", "https://wzyp.cn") or "https://wzyp.cn").strip()
    username = str(getattr(wzyp_cfg, "WZYP_USERNAME", "") or "").strip()
    proxy_url = str(getattr(wzyp_cfg, "WZYP_PROXY", "") or "").strip()
    sync_enabled = bool(getattr(wzyp_cfg, "WZYP_SYNC_ENABLED", False))
    interval_min = max(3, min(1440, int(getattr(wzyp_cfg, "WZYP_SYNC_INTERVAL_MINUTES", 10) or 10)))
    sync_start_date = str(getattr(wzyp_cfg, "WZYP_SYNC_START_DATE", "") or "").strip()
    overlap_sec = max(0, min(86400, int(getattr(wzyp_cfg, "WZYP_ORDER_OVERLAP_SECONDS", 7200) or 7200)))
    refund_hours = max(1, min(720, int(getattr(wzyp_cfg, "WZYP_REFUND_WINDOW_HOURS", 48) or 48)))
    delay_ms = max(0, min(10000, int(getattr(wzyp_cfg, "WZYP_REQUEST_DELAY_MS", 800) or 800)))

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        watermark_str = _sync_state_get(conn, "last_order_watermark_ts", "")
        last_sync_at = _sync_state_get(conn, "last_sync_at", "")
        last_sync_status = _sync_state_get(conn, "last_sync_status", "")
        last_sync_error = _sync_state_get(conn, "last_sync_error", "")
        pending_disc = int(
            conn.execute("SELECT COUNT(*) FROM wzyp_discrepancies WHERE status = 'pending'").fetchone()[0]
        )
        goods_total = int(conn.execute("SELECT COUNT(*) FROM wzyp_goods").fetchone()[0])
        goods_enabled = int(conn.execute("SELECT COUNT(*) FROM wzyp_goods WHERE sync_enabled = 1").fetchone()[0])
        orders_total = int(conn.execute("SELECT COUNT(*) FROM wzyp_orders").fetchone()[0])

    return {
        "configured": bool(base_url and token),
        "base_url": base_url,
        "has_token": bool(token),
        "has_cookie": bool(cookie),
        "username": username,
        "has_password": bool(password),
        "has_safecode": bool(safecode),
        "proxy_url": proxy_url,
        "sync_enabled": sync_enabled,
        "sync_interval_minutes": interval_min,
        "sync_start_date": sync_start_date,
        "order_overlap_seconds": overlap_sec,
        "refund_window_hours": refund_hours,
        "request_delay_ms": delay_ms,
        "syncing": _SYNC_LOCK.locked(),
        "scheduler_paused_reason": _SCHEDULER_PAUSED_REASON,
        "last_order_watermark_ts": int(watermark_str) if watermark_str.isdigit() else 0,
        "last_order_watermark_iso": _ts_to_iso(int(watermark_str)) if watermark_str.isdigit() else "",
        "last_sync_at": last_sync_at,
        "last_sync_status": last_sync_status,
        "last_sync_error": last_sync_error,
        "pending_discrepancies": pending_disc,
        "goods_total": goods_total,
        "goods_enabled": goods_enabled,
        "orders_total": orders_total,
    }


def save_shop_config(data: dict[str, Any], *, db_module=None) -> dict[str, Any]:
    """校验并保存链动小铺配置到 `.env`（敏感项留空保持不变，支持显式清空）。"""
    global _SCHEDULER_PAUSED_REASON
    if not isinstance(data, dict):
        raise WzypConfigError("请求体必须是 JSON 对象")

    env_updates: dict[str, str] = {}

    if "base_url" in data or "WZYP_BASE_URL" in data:
        raw_base = str(data.get("base_url", data.get("WZYP_BASE_URL", "")) or "").strip()
        env_updates["WZYP_BASE_URL"] = validate_base_url(raw_base or "https://wzyp.cn")

    raw_token = str(data.get("merchant_token", data.get("WZYP_MERCHANT_TOKEN", "")) or "").strip()
    if raw_token:
        if any(ch in raw_token for ch in ("\r", "\n")):
            raise WzypConfigError("Merchant-Token 不能包含换行符")
        env_updates["WZYP_MERCHANT_TOKEN"] = raw_token
        _SCHEDULER_PAUSED_REASON = ""
    elif bool(data.get("clear_token")):
        env_updates["WZYP_MERCHANT_TOKEN"] = ""

    raw_cookie = str(data.get("cookie", data.get("WZYP_COOKIE", "")) or "").strip()
    if raw_cookie:
        if any(ch in raw_cookie for ch in ("\r", "\n")):
            raise WzypConfigError("Cookie 不能包含换行符")
        env_updates["WZYP_COOKIE"] = raw_cookie
    elif bool(data.get("clear_cookie")):
        env_updates["WZYP_COOKIE"] = ""

    if "username" in data or "WZYP_USERNAME" in data:
        env_updates["WZYP_USERNAME"] = str(data.get("username", data.get("WZYP_USERNAME", "")) or "").strip()

    raw_pw = str(data.get("password", data.get("WZYP_PASSWORD", "")) or "")
    if raw_pw.strip():
        env_updates["WZYP_PASSWORD"] = raw_pw.strip()
    elif bool(data.get("clear_password")):
        env_updates["WZYP_PASSWORD"] = ""

    raw_safe = str(data.get("safecode", data.get("WZYP_SAFECODE", "")) or "")
    if raw_safe.strip():
        env_updates["WZYP_SAFECODE"] = raw_safe.strip()
    elif bool(data.get("clear_safecode")):
        env_updates["WZYP_SAFECODE"] = ""

    if "proxy_url" in data or "WZYP_PROXY" in data:
        raw_proxy = str(data.get("proxy_url", data.get("WZYP_PROXY", "")) or "").strip()
        env_updates["WZYP_PROXY"] = validate_proxy_url(raw_proxy) if raw_proxy else ""

    if "sync_enabled" in data or "WZYP_SYNC_ENABLED" in data:
        raw_en = data.get("sync_enabled", data.get("WZYP_SYNC_ENABLED"))
        flag = raw_en.strip().lower() in ("true", "1", "yes", "on") if isinstance(raw_en, str) else bool(raw_en)
        env_updates["WZYP_SYNC_ENABLED"] = "True" if flag else "False"
        if flag:
            _SCHEDULER_PAUSED_REASON = ""

    if "sync_interval_minutes" in data or "WZYP_SYNC_INTERVAL_MINUTES" in data:
        raw_iv = data.get("sync_interval_minutes", data.get("WZYP_SYNC_INTERVAL_MINUTES"))
        if isinstance(raw_iv, bool):
            raise WzypConfigError("同步间隔必须是整数（分钟）")
        try:
            iv = int(raw_iv)
        except (TypeError, ValueError) as exc:
            raise WzypConfigError("同步间隔必须是整数（分钟）") from exc
        if iv < 3 or iv > 1440:
            raise WzypConfigError("同步间隔必须在 3 到 1440 分钟之间（避免触发站方频率限制）")
        env_updates["WZYP_SYNC_INTERVAL_MINUTES"] = str(iv)

    if "sync_start_date" in data or "WZYP_SYNC_START_DATE" in data:
        raw_sd = str(data.get("sync_start_date", data.get("WZYP_SYNC_START_DATE", "")) or "").strip()
        if raw_sd:
            try:
                _date_to_day_start_ts(raw_sd)
            except ValueError as exc:
                raise WzypConfigError("首次同步起始日期格式必须是 YYYY-MM-DD") from exc
        env_updates["WZYP_SYNC_START_DATE"] = raw_sd

    if "refund_window_hours" in data or "WZYP_REFUND_WINDOW_HOURS" in data:
        raw_rw = data.get("refund_window_hours", data.get("WZYP_REFUND_WINDOW_HOURS"))
        if isinstance(raw_rw, bool):
            raise WzypConfigError("退款复核窗口必须是整数（小时）")
        try:
            rw = int(raw_rw)
        except (TypeError, ValueError) as exc:
            raise WzypConfigError("退款复核窗口必须是整数（小时）") from exc
        if rw < 1 or rw > 720:
            raise WzypConfigError("退款复核窗口必须在 1 到 720 小时之间")
        env_updates["WZYP_REFUND_WINDOW_HOURS"] = str(rw)

    if "request_delay_ms" in data or "WZYP_REQUEST_DELAY_MS" in data:
        raw_dl = data.get("request_delay_ms", data.get("WZYP_REQUEST_DELAY_MS"))
        if isinstance(raw_dl, bool):
            raise WzypConfigError("请求节流间隔必须是整数（毫秒）")
        try:
            dl = int(raw_dl)
        except (TypeError, ValueError) as exc:
            raise WzypConfigError("请求节流间隔必须是整数（毫秒）") from exc
        if dl < 0 or dl > 10000:
            raise WzypConfigError("请求节流间隔必须在 0 到 10000 毫秒之间")
        env_updates["WZYP_REQUEST_DELAY_MS"] = str(dl)

    if not env_updates:
        raise WzypConfigError("没有需要保存的配置项")

    from config.env_loader import write_env_values

    updated_keys = write_env_values(env_updates)
    wzyp_cfg.reload()
    _SCHEDULER_WAKE.set()
    if bool(getattr(wzyp_cfg, "WZYP_SYNC_ENABLED", False)) and "unittest" not in sys.modules:
        ensure_scheduler_started()
    return {
        "updated": updated_keys,
        "status": get_shop_status(db_module=db_module),
    }


def login_and_save_token(
    *,
    username: str | None = None,
    password: str | None = None,
    safecode: str | None = None,
    base_url: str | None = None,
    proxy_url: str | None = None,
    save_credentials: bool = False,
    client: WzypClient | None = None,
    db_module=None,
) -> dict[str, Any]:
    """用链动小铺账号密码一键登录获取 Merchant-Token 并写入 `.env`（绝不向前端回显 Token）。"""
    global _SCHEDULER_PAUSED_REASON
    eff_user = (
        str(username).strip()
        if (username is not None and str(username).strip())
        else str(getattr(wzyp_cfg, "WZYP_USERNAME", "") or "").strip()
    )
    eff_pw = (
        str(password).strip()
        if (password is not None and str(password).strip())
        else str(getattr(wzyp_cfg, "WZYP_PASSWORD", "") or "").strip()
    )
    eff_safe = (
        str(safecode).strip()
        if (safecode is not None and str(safecode).strip())
        else str(getattr(wzyp_cfg, "WZYP_SAFECODE", "") or "").strip()
    )
    if not eff_user or not eff_pw:
        raise WzypConfigError("请提供链动小铺登录用户名和密码")

    with _use_client(client, base_url=base_url, proxy_url=proxy_url) as cli:
        res = cli.login(eff_user, eff_pw, safecode=eff_safe)
        cli_base_url = cli.base_url

    env_updates: dict[str, str] = {
        "WZYP_BASE_URL": cli_base_url,
        "WZYP_MERCHANT_TOKEN": res["merchant_token"],
    }
    if res.get("cookie"):
        env_updates["WZYP_COOKIE"] = res["cookie"]
    if save_credentials:
        env_updates["WZYP_USERNAME"] = eff_user
        env_updates["WZYP_PASSWORD"] = eff_pw
        if eff_safe:
            env_updates["WZYP_SAFECODE"] = eff_safe
    from config.env_loader import write_env_values

    write_env_values(env_updates)
    wzyp_cfg.reload()
    _SCHEDULER_PAUSED_REASON = ""
    _SCHEDULER_WAKE.set()
    user = res.get("user") if isinstance(res.get("user"), dict) else {}
    return {
        "ok": True,
        "nickname": str(user.get("nickname") or user.get("username") or eff_user),
        "safe_mode": res.get("safe_mode", 0),
        "status": get_shop_status(db_module=db_module),
    }


def test_connection(
    *,
    base_url: str | None = None,
    merchant_token: str | None = None,
    cookie: str | None = None,
    proxy_url: str | None = None,
    client: WzypClient | None = None,
) -> dict[str, Any]:
    """校验当前或临时传入的凭证是否可用（同时检查 `checkToken` 与 `Goods/list` 第一页）。"""
    with _use_client(
        client,
        base_url=base_url,
        merchant_token=merchant_token,
        cookie=cookie,
        proxy_url=proxy_url,
    ) as cli:
        valid = cli.check_token()
        if not valid:
            raise WzypAuthError("Merchant-Token 已失效，请重新复制或登录获取")
        goods_page = cli.list_goods(current=1, page_size=5, status=999)
        return {
            "ok": True,
            "valid": True,
            "goods_total": int(goods_page.get("total") or 0),
            "base_url": cli.base_url,
        }


# ---------- 商品管理与默认成本 ----------
def _upsert_goods_rows_in_conn(conn, remote_goods: list[dict[str, Any]], now: str) -> list[int]:
    synced_ids: list[int] = []
    for row in remote_goods:
        if not isinstance(row, dict):
            continue
        gid = int(row.get("id") or 0)
        if gid <= 0:
            continue
        extend = row.get("extend") if isinstance(row.get("extend"), dict) else {}
        ext_stock = extend.get("stock_count")
        stock_count = int(ext_stock if ext_stock is not None else (row.get("stock_count") or 0))
        goods_key = str(row.get("goods_key") or "").strip()
        name = str(row.get("name") or f"商品#{gid}").strip()
        category_id = int(row.get("category_id") or 0)
        price = _round_money(row.get("price"))
        cost_price = _round_money(row.get("cost_price"))
        remote_status = int(row.get("status") or 0)
        sell_count = int(row.get("sell_count") or 0)
        conn.execute(
            """
            INSERT INTO wzyp_goods(
                goods_id, goods_key, name, category_id, price, cost_price,
                remote_status, stock_count, sell_count, sync_enabled, default_cost, synced_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
            ON CONFLICT(goods_id) DO UPDATE SET
                goods_key = excluded.goods_key,
                name = excluded.name,
                category_id = excluded.category_id,
                price = excluded.price,
                cost_price = CASE WHEN excluded.cost_price > 0 THEN excluded.cost_price ELSE wzyp_goods.cost_price END,
                remote_status = excluded.remote_status,
                stock_count = excluded.stock_count,
                sell_count = excluded.sell_count,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (gid, goods_key, name, category_id, price, cost_price, remote_status, stock_count, sell_count, now, now),
        )
        synced_ids.append(gid)
    return synced_ids


def refresh_goods_catalog(*, db_module=None, client: WzypClient | None = None) -> dict[str, Any]:
    """从链动小铺拉取全部卡密商品列表并更新本地商品配置表（保留已设默认成本与同步开关）。"""
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    with _use_client(client) as cli:
        remote_goods = cli.list_all_goods()
    now = d._now()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        ids = _upsert_goods_rows_in_conn(conn, remote_goods, now)
    return {
        "count": len(ids),
        "goods": list_local_goods(db_module=d),
    }


def list_local_goods(*, db_module=None) -> list[dict[str, Any]]:
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        rows = conn.execute(
            """
            SELECT g.*,
                (SELECT COUNT(*) FROM wzyp_listings l WHERE l.goods_id = g.goods_id AND l.status = 'listed') AS local_listed_count,
                (SELECT COUNT(*) FROM wzyp_orders o WHERE o.goods_id = g.goods_id AND o.remote_status = 1) AS local_order_count,
                (SELECT COALESCE(SUM(o.missing_cost_count), 0) FROM wzyp_orders o WHERE o.goods_id = g.goods_id AND o.remote_status = 1) AS missing_cost_items
            FROM wzyp_goods g
            ORDER BY g.sync_enabled DESC, g.remote_status DESC, g.goods_id DESC
            """
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["sync_enabled"] = bool(int(item.get("sync_enabled") or 0))
        item["default_cost"] = _opt_money(item.get("default_cost"))
        item["price"] = _round_money(item.get("price"))
        out.append(item)
    return out


def resolve_goods_default_cost_for_ts_in_conn(
    conn,
    goods_id: int,
    event_ts: int = 0,
) -> float | None:
    """按事件时间戳查询当时生效的商品默认成本（优先查成本变更历史，无历史时回退当前默认成本）。"""
    gid = int(goods_id or 0)
    if gid <= 0:
        return None
    ts = int(event_ts or 0)
    if ts > 0:
        h_row = conn.execute(
            """
            SELECT default_cost FROM wzyp_goods_cost_history
            WHERE goods_id = ? AND effective_from_ts <= ?
            ORDER BY effective_from_ts DESC, id DESC
            LIMIT 1
            """,
            (gid, ts),
        ).fetchone()
        if h_row is not None:
            return _opt_money(h_row["default_cost"])
    g_row = conn.execute("SELECT default_cost FROM wzyp_goods WHERE goods_id = ?", (gid,)).fetchone()
    return _opt_money(g_row["default_cost"]) if g_row else None


def _freeze_goods_legacy_cost_in_conn(
    conn,
    goods_id: int,
    old_cost: float,
    *,
    now: str,
) -> dict[str, int]:
    """修改商品默认成本前，将修改前已上架在售账号与历史未售封号记录按旧成本固化，避免影响历史利润与老库存成本。"""
    gid = int(goods_id)
    frozen_listed_accounts = 0
    frozen_ban_accounts = 0
    frozen_ban_events = 0

    # 1) 冻结该商品当前在售（listed）且尚未写死单号成本的账号（同时兜底覆盖 wzyp_listings 在售关联账号）
    listed_rows = conn.execute(
        f"""
        SELECT id, payload FROM accounts
        WHERE {sale_ext.SALE_STATUS_SQL_EXPR} = 'listed'
          AND (
              CAST(COALESCE(json_extract(payload, '$.sale_goods_id'), 0) AS INTEGER) = ?
              OR id IN (
                  SELECT account_id FROM wzyp_listings
                  WHERE goods_id = ? AND status = 'listed' AND account_id IS NOT NULL
              )
          )
        """,
        (gid, gid),
    ).fetchall()
    for rec in listed_rows:
        try:
            payload = json.loads(rec["payload"] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict) or _opt_money(payload.get("sale_cost")) is not None:
            continue
        payload["sale_cost"] = old_cost
        payload["updated_at"] = now
        conn.execute(
            "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
            (now, json.dumps(payload, ensure_ascii=False), int(rec["id"])),
        )
        frozen_listed_accounts += 1

    # 2) 冻结该商品在售上架记录（wzyp_listings）
    cur_lst = conn.execute(
        """
        UPDATE wzyp_listings
        SET unit_cost = ?, updated_at = ?
        WHERE goods_id = ? AND status = 'listed' AND unit_cost IS NULL
        """,
        (old_cost, now, gid),
    )
    frozen_listings = int(cur_lst.rowcount or 0)

    # 3) 冻结该商品历史未售封号账号（避免修改默认成本后改动历史封号亏损与历史净利润）
    deact_rows = conn.execute(
        f"""
        SELECT id, payload FROM accounts
        WHERE {sale_ext.SALE_STATUS_SQL_EXPR} != 'sold'
          AND (
              lower(COALESCE(CAST(json_extract(payload, '$.live_check_status') AS TEXT), '')) = 'deactivated'
              OR lower(COALESCE(CAST(json_extract(payload, '$.codex_status') AS TEXT), '')) = 'deactivated'
          )
          AND CAST(COALESCE(json_extract(payload, '$.sale_goods_id'), 0) AS INTEGER) = ?
        """,
        (gid,),
    ).fetchall()
    for rec in deact_rows:
        try:
            payload = json.loads(rec["payload"] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict) or _opt_money(payload.get("sale_cost")) is not None:
            continue
        payload["sale_cost"] = old_cost
        payload["updated_at"] = now
        conn.execute(
            "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
            (now, json.dumps(payload, ensure_ascii=False), int(rec["id"])),
        )
        frozen_ban_accounts += 1

    # 4) 冻结该商品历史封号删库事件（ban_email_events.snapshot_loss_cost）
    has_ban_table = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ban_email_events' LIMIT 1"
        ).fetchone()
        is not None
    )
    if has_ban_table:
        ban_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(ban_email_events)").fetchall()}
        if "snapshot_loss_cost" not in ban_cols:
            conn.execute("ALTER TABLE ban_email_events ADD COLUMN snapshot_loss_cost REAL")
        cur_ban = conn.execute(
            """
            UPDATE ban_email_events
            SET snapshot_loss_cost = ?, updated_at = ?
            WHERE deleted_goods_id = ?
              AND manual_loss_cost IS NULL
              AND snapshot_loss_cost IS NULL
            """,
            (old_cost, now, gid),
        )
        frozen_ban_events = int(cur_ban.rowcount or 0)

    return {
        "frozen_listed_accounts": frozen_listed_accounts,
        "frozen_listings": frozen_listings,
        "frozen_ban_accounts": frozen_ban_accounts,
        "frozen_ban_events": frozen_ban_events,
    }


def _record_goods_cost_change_in_conn(
    conn,
    goods_id: int,
    old_cost: float | None,
    next_cost: float | None,
    *,
    now: str,
    now_ts: int | None = None,
) -> dict[str, int]:
    """在更新商品默认成本前冻结旧成本对象并追加成本变更历史。"""
    gid = int(goods_id)
    if old_cost == next_cost:
        return {
            "frozen_listed_accounts": 0,
            "frozen_listings": 0,
            "frozen_ban_accounts": 0,
            "frozen_ban_events": 0,
        }
    frozen = (
        _freeze_goods_legacy_cost_in_conn(conn, gid, old_cost, now=now)
        if old_cost is not None
        else {
            "frozen_listed_accounts": 0,
            "frozen_listings": 0,
            "frozen_ban_accounts": 0,
            "frozen_ban_events": 0,
        }
    )
    eff_ts = int(now_ts if now_ts is not None else time.time())
    has_hist = (
        conn.execute("SELECT 1 FROM wzyp_goods_cost_history WHERE goods_id = ? LIMIT 1", (gid,)).fetchone()
        is not None
    )
    if not has_hist:
        if old_cost is not None:
            conn.execute(
                "INSERT INTO wzyp_goods_cost_history(goods_id, default_cost, effective_from_ts, created_at) VALUES(?, ?, 0, ?)",
                (gid, old_cost, now),
            )
            conn.execute(
                "INSERT INTO wzyp_goods_cost_history(goods_id, default_cost, effective_from_ts, created_at) VALUES(?, ?, ?, ?)",
                (gid, next_cost, eff_ts, now),
            )
    else:
        conn.execute(
            "INSERT INTO wzyp_goods_cost_history(goods_id, default_cost, effective_from_ts, created_at) VALUES(?, ?, ?, ?)",
            (gid, next_cost, eff_ts, now),
        )
    return frozen


def update_goods_config(
    goods_id: int,
    *,
    sync_enabled: bool | None = None,
    default_cost: Any = sale_ext._UNSET,
    apply_missing_orders: bool = False,
    db_module=None,
) -> dict[str, Any]:
    """更新单个商品的同步开关和默认单号成本。

    成本语义：
    - 修改商品默认成本仅对之后新上架生效；修改前已上架在售账号与历史未售封号记录自动按旧成本固化，
      历史已售订单利润绝不被新默认成本覆盖；
    - 仅当显式传入 `apply_missing_orders=True` 时，才将默认成本补填到该商品**确实缺失成本**（missing）的订单。
    """
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    gid = int(goods_id)
    if gid <= 0:
        raise WzypConfigError("goods_id 无效")

    should_cost, clean_cost = sale_ext._validate_optional_cost(default_cost)
    now = d._now()
    recalculated = 0
    frozen = {
        "frozen_listed_accounts": 0,
        "frozen_listings": 0,
        "frozen_ban_accounts": 0,
        "frozen_ban_events": 0,
    }
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM wzyp_goods WHERE goods_id = ?", (gid,)).fetchone()
        if row is None:
            raise WzypConfigError("商品不存在，请先刷新商品列表")
        old_cost = _opt_money(row["default_cost"])
        next_enabled = int(bool(sync_enabled)) if sync_enabled is not None else int(row["sync_enabled"])
        next_cost = clean_cost if should_cost else old_cost
        if should_cost and next_cost != old_cost:
            frozen = _record_goods_cost_change_in_conn(conn, gid, old_cost, next_cost, now=now)
        conn.execute(
            "UPDATE wzyp_goods SET sync_enabled = ?, default_cost = ?, updated_at = ? WHERE goods_id = ?",
            (next_enabled, next_cost, now, gid),
        )
        if apply_missing_orders and next_cost is not None:
            # 仅补全该商品下确实缺失成本（missing / unit_cost IS NULL）的订单，绝不覆盖已有成本的历史订单
            affected_trades = {
                str(r["trade_no"])
                for r in conn.execute(
                    "SELECT DISTINCT trade_no FROM wzyp_order_items WHERE goods_id = ? AND (unit_cost IS NULL OR cost_source = 'missing')",
                    (gid,),
                ).fetchall()
            } | {
                str(r["trade_no"])
                for r in conn.execute(
                    "SELECT trade_no FROM wzyp_orders WHERE goods_id = ? AND (cost_source = 'missing' OR missing_cost_count > 0)",
                    (gid,),
                ).fetchall()
            }
            for tn in affected_trades:
                recalculate_order_profit_in_conn(conn, tn, now=now, fill_missing_cost=next_cost)
                recalculated += 1

    return {
        "goods_id": gid,
        "cost_changed": bool(should_cost and next_cost != old_cost),
        "recalculated_orders": recalculated,
        "frozen_listed_accounts": frozen["frozen_listed_accounts"],
        "goods": next((g for g in list_local_goods(db_module=d) if g["goods_id"] == gid), None),
    }


# ---------- 自动上架（邮箱---密码---2FA---取码链接 + 成本记录） ----------
def _extract_account_password(row: dict[str, Any], db_module) -> str:
    fn = getattr(db_module, "_extract_registration_password", None)
    if callable(fn):
        pw = str(fn(row) or "").strip()
        if pw:
            return pw
    return str(row.get("password") or "").strip()


def _resolve_auto_list_accounts(
    db_module,
    *,
    account_ids: list[int],
    allow_relist: bool = False,
) -> dict[str, Any]:
    from core import otp_gateway_ext as gw

    ordered_ids = sale_ext._validate_account_ids(account_ids)
    if len(ordered_ids) > _MAX_AUTO_LIST_ACCOUNTS:
        raise WzypConfigError(f"单次最多自动上架 {_MAX_AUTO_LIST_ACCOUNTS} 个账号")

    db_module._ensure_sqlite()
    rows_by_id: dict[int, dict[str, Any]] = {}
    with _read_ctx(db_module), closing(db_module._sqlite_conn()) as conn:
        for start in range(0, len(ordered_ids), 400):
            chunk = ordered_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for rec in conn.execute(f"SELECT id, payload FROM accounts WHERE id IN ({marks})", chunk).fetchall():
                try:
                    payload = json.loads(rec["payload"] or "{}")
                except Exception:
                    payload = {}
                if isinstance(payload, dict):
                    payload["id"] = int(rec["id"])
                    rows_by_id[int(rec["id"])] = payload

    gw_status = gw.get_gateway_status()
    otp_gateway_ready = bool(gw_status.get("configured"))

    ready: list[dict[str, Any]] = []
    need_otp: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for aid in ordered_ids:
        row = rows_by_id.get(aid)
        if row is None:
            skipped.append({"id": aid, "email": "", "reason": "账号不存在", "code": "not_found"})
            continue
        email = str(row.get("email") or "").strip()
        cur_status = sale_ext.resolve_account_sale_status(row)
        if not email:
            skipped.append({"id": aid, "email": "", "reason": "缺少邮箱", "code": "missing_email"})
            continue
        if cur_status == sale_ext.SALE_STATUS_SOLD:
            skipped.append({"id": aid, "email": email, "reason": "账号已是「已售」，跳过上架", "code": "already_sold"})
            continue
        if cur_status == sale_ext.SALE_STATUS_LISTED and not allow_relist:
            skipped.append({"id": aid, "email": email, "reason": "账号已是「已上架」，跳过重复上架", "code": "already_listed"})
            continue

        password = _extract_account_password(row, db_module)
        totp = str(row.get("totp_secret") or "").strip()
        missing_parts: list[str] = []
        if not password:
            missing_parts.append("密码")
        if not totp:
            missing_parts.append("2FA 密钥")
        if missing_parts:
            skipped.append({
                "id": aid,
                "email": email,
                "reason": f"缺少{'和'.join(missing_parts)}（强制跳过）",
                "code": "missing_credentials",
            })
            continue

        otp_info = gw.get_saved_otp_link_info(row)
        otp_url = str(otp_info.get("url") or "").strip()
        otp_expired = bool(otp_info.get("expired"))
        if otp_url and not otp_expired:
            ready.append({
                "id": aid,
                "email": email,
                "password": password,
                "totp": totp,
                "row": row,
                "card_line": "---".join((email, password, totp, otp_url)),
                "otp_status": "ready",
            })
        else:
            can_gen, _, gen_reason = gw.validate_email_for_gateway(email)
            need_otp.append({
                "id": aid,
                "email": email,
                "password": password,
                "totp": totp,
                "row": row,
                "otp_expired": otp_expired,
                "can_auto_generate_otp": bool(otp_gateway_ready and can_gen),
                "auto_generate_block_reason": (
                    "未配置 OTP 接码网关" if not otp_gateway_ready else ("" if can_gen else gen_reason)
                ),
            })

    return {
        "requested_count": len(ordered_ids),
        "otp_gateway_ready": otp_gateway_ready,
        "ready": ready,
        "need_otp": need_otp,
        "skipped": skipped,
    }


def preview_auto_list(
    *,
    account_ids: list[int],
    goods_id: int | None = None,
    auto_generate_otp: bool = True,
    db_module=None,
) -> dict[str, Any]:
    """预览自动上架结果：不回显密码/2FA/取码链接，仅展示就绪、缺取码链接及强制跳过明细。"""
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    resolved = _resolve_auto_list_accounts(d, account_ids=account_ids)

    goods_info = None
    if goods_id is not None and int(goods_id) > 0:
        goods_info = next((g for g in list_local_goods(db_module=d) if g["goods_id"] == int(goods_id)), None)

    ready_sample = [{"id": it["id"], "email": it["email"], "otp_status": "已有有效取码链接"} for it in resolved["ready"][:200]]
    need_otp_sample = [
        {
            "id": it["id"],
            "email": it["email"],
            "otp_expired": it["otp_expired"],
            "can_auto_generate_otp": it["can_auto_generate_otp"],
            "reason": (
                "取码链接已过期" if it["otp_expired"] else "未生成取码链接"
            ) + ("" if it["can_auto_generate_otp"] else f"（无法自动生成：{it['auto_generate_block_reason']}）"),
        }
        for it in resolved["need_otp"][:200]
    ]
    can_gen_count = sum(1 for it in resolved["need_otp"] if it["can_auto_generate_otp"])
    cannot_gen_count = len(resolved["need_otp"]) - can_gen_count
    will_list_count = len(resolved["ready"]) + (can_gen_count if auto_generate_otp else 0)

    return {
        "requested_count": resolved["requested_count"],
        "otp_gateway_ready": resolved["otp_gateway_ready"],
        "goods": goods_info,
        "ready_count": len(resolved["ready"]),
        "need_otp_count": len(resolved["need_otp"]),
        "need_otp_generatable_count": can_gen_count,
        "need_otp_blocked_count": cannot_gen_count,
        "skipped_count": len(resolved["skipped"]),
        "will_list_count": will_list_count,
        "ready_sample": ready_sample,
        "need_otp_sample": need_otp_sample,
        "skipped_sample": resolved["skipped"][:200],
    }


def execute_auto_list(
    *,
    account_ids: list[int],
    goods_id: int,
    unit_cost: Any,
    save_as_default_cost: bool = False,
    auto_generate_otp: bool = True,
    first: bool = False,
    remove_repeat: bool = True,
    lookup_by_keyword: bool = False,
    clear_account_cost_when_none: bool = False,
    db_module=None,
    client: WzypClient | None = None,
) -> dict[str, Any]:
    """执行批量自动上架到链动小铺、记录成本并更新统一销售状态为 `listed`。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    gid = int(goods_id or 0)
    if gid <= 0:
        raise WzypConfigError("请先选择目标上架商品")
    _, clean_cost = sale_ext._validate_optional_cost(unit_cost, allow_unset=True)

    owned_client = client is None
    cli = client or build_client()
    try:
        # 确保商品在本地存在并拿到最新商品名称与售价
        goods_list = list_local_goods(db_module=d)
        goods_row = next((g for g in goods_list if g["goods_id"] == gid), None)
        if goods_row is None:
            g_info = cli.get_goods_info(gid)
            if not g_info or int(g_info.get("id") or 0) <= 0:
                raise WzypConfigError(f"未找到商品 #{gid}，请先刷新商品列表")
            now_tmp = d._now()
            with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                _upsert_goods_rows_in_conn(conn, [g_info], now_tmp)
            goods_row = next((g for g in list_local_goods(db_module=d) if g["goods_id"] == gid), None)
        goods_name = str((goods_row or {}).get("name") or f"商品#{gid}")
        listed_price = _round_money((goods_row or {}).get("price"))

        resolved = _resolve_auto_list_accounts(d, account_ids=account_ids)
        skipped = list(resolved["skipped"])
        to_push: list[dict[str, Any]] = list(resolved["ready"])
        otp_generated_count = 0

        for item in resolved["need_otp"]:
            if not auto_generate_otp:
                skipped.append({
                    "id": item["id"],
                    "email": item["email"],
                    "reason": "缺少有效取码链接（未勾选自动生成）",
                    "code": "missing_otp_link",
                })
                continue
            if not item["can_auto_generate_otp"]:
                skipped.append({
                    "id": item["id"],
                    "email": item["email"],
                    "reason": f"无法自动生成取码链接：{item['auto_generate_block_reason']}",
                    "code": "otp_generate_blocked",
                })
                continue
            try:
                gen_res = gw.generate_single_account_link(item["id"], endpoint="view", persist=True)
                otp_url = str(gen_res.get("url") or gen_res.get("view_url") or "").strip()
                if not otp_url:
                    raise WzypError("生成的取码链接为空")
                card_line = "---".join((item["email"], item["password"], item["totp"], otp_url))
                otp_generated_count += 1
                to_push.append({
                    "id": item["id"],
                    "email": item["email"],
                    "row": item["row"],
                    "card_line": card_line,
                    "otp_status": "auto_generated",
                })
            except Exception as exc:
                skipped.append({
                    "id": item["id"],
                    "email": item["email"],
                    "reason": f"自动生成取码链接失败：{exc}",
                    "code": "otp_generate_failed",
                })

        if not to_push:
            return {
                "goods_id": gid,
                "goods_name": goods_name,
                "listed_count": 0,
                "otp_generated_count": otp_generated_count,
                "skipped_count": len(skipped),
                "skipped": skipped[:200],
                "remote_msg": "",
                "listed_ids": [],
                "unit_cost": clean_cost,
            }

        content = "\n".join(it["card_line"] for it in to_push)
        add_res = cli.add_cards(
            gid,
            content,
            first=1 if first else 0,
            remove_repeat=1 if remove_repeat else 0,
        )

        # 上架后拉取该商品在售库存，反绑 remote_card_id，并在发生去重时按账号分别校验库存核验完整性
        email_to_card_id: dict[str, int] = {}
        verified_complete_emails: set[str] = set()
        circuit_break_exc: Exception | None = None
        try:
            if lookup_by_keyword and len(to_push) <= 5 and hasattr(cli, "list_cards"):
                for idx, it in enumerate(to_push):
                    em_target = it["email"].lower()
                    page_res = cli.list_cards(
                        gid,
                        status="0",
                        keywords=it["email"],
                        current=1,
                        page_size=20,
                        throttle=(idx > 0),
                    )
                    cards_list = page_res.get("list") if isinstance(page_res, dict) else []
                    if isinstance(page_res, dict) and int(page_res.get("total") or 0) <= len(cards_list or []):
                        verified_complete_emails.add(em_target)
                    for card in cards_list or []:
                        em = sale_ext.extract_email_from_line(str(card.get("secret") or ""))
                        cid = int(card.get("id") or 0)
                        if em == em_target and cid > 0 and em not in email_to_card_id:
                            email_to_card_id[em] = cid
            elif hasattr(cli, "list_all_cards_with_meta"):
                unsold_cards, stock_verify_complete = cli.list_all_cards_with_meta(gid, status="0", page_size=200, max_pages=30)
                if stock_verify_complete:
                    verified_complete_emails.update(it["email"].lower() for it in to_push)
                for card in unsold_cards:
                    em = sale_ext.extract_email_from_line(str(card.get("secret") or ""))
                    cid = int(card.get("id") or 0)
                    if em and cid > 0 and em not in email_to_card_id:
                        email_to_card_id[em] = cid
            else:
                unsold_cards = cli.list_all_cards(gid, status="0", page_size=200, max_pages=30)
                verified_complete_emails.update(it["email"].lower() for it in to_push)
                for card in unsold_cards:
                    em = sale_ext.extract_email_from_line(str(card.get("secret") or ""))
                    cid = int(card.get("id") or 0)
                    if em and cid > 0 and em not in email_to_card_id:
                        email_to_card_id[em] = cid
        except (WzypAuthError, WzypRateLimitError) as exc:
            # 鉴权失效或风控限频：记录熔断信号回传调用方，同时先安全落盘已成功添加的卡密防重复推送
            circuit_break_exc = exc
            logger.warning("上架后反查卡密 ID 触发鉴权/限流熔断：%s", exc)
        except Exception as exc:
            logger.warning("上架后反查卡密 ID 失败（不影响已上架结果）：%s", exc)
    finally:
        if owned_client:
            cli.close()

    has_remote_dups = bool(add_res.get("all_duplicate")) or int(add_res.get("duplicate") or 0) > 0
    now = d._now()
    listed_ids: list[int] = []
    eff_unit_cost: float | None = clean_cost
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        g_cur_row = conn.execute("SELECT default_cost FROM wzyp_goods WHERE goods_id = ?", (gid,)).fetchone()
        old_goods_default = _opt_money(g_cur_row["default_cost"]) if g_cur_row else None
        if save_as_default_cost and clean_cost is not None:
            if clean_cost != old_goods_default:
                _record_goods_cost_change_in_conn(conn, gid, old_goods_default, clean_cost, now=now)
            conn.execute(
                "UPDATE wzyp_goods SET default_cost = ?, updated_at = ? WHERE goods_id = ?",
                (clean_cost, now, gid),
            )
            cur_goods_default = clean_cost
        else:
            cur_goods_default = old_goods_default

        # 上架时快照固化成本：显式填了本批成本用本批成本，留空则取上架这一刻的商品默认成本并固化写入账号与上架记录
        eff_unit_cost = clean_cost if clean_cost is not None else cur_goods_default

        for it in to_push:
            aid = int(it["id"])
            em_low = it["email"].lower()
            remote_cid = email_to_card_id.get(em_low)
            email_verified_complete = em_low in verified_complete_emails
            # 若远程提示存在去重（无论全部重复或部分重复）且未在在售库存中找到该邮箱：
            # - 核验完整 -> 确认不在在售库存，标 remote_duplicate_not_in_stock；
            # - 核验未完成/反查中断 -> 无法确定是否成功上架，绝不误标为「已上架」或清除原 sale_cost，标 remote_duplicate_unverified。
            if has_remote_dups and remote_cid is None:
                if email_verified_complete:
                    skipped.append({
                        "id": aid,
                        "email": it["email"],
                        "reason": "卡网去重跳过且未在在售库存中找到（可能历史已售出或已存在其他记录）",
                        "code": "remote_duplicate_not_in_stock",
                    })
                else:
                    skipped.append({
                        "id": aid,
                        "email": it["email"],
                        "reason": "卡网提示存在去重且库存反查未完成，暂未标记为已上架（已保留原状态与成本，请核对库存）",
                        "code": "remote_duplicate_unverified",
                    })
                continue
            secret_hash = _hash_card_secret(it["card_line"])
            extra: dict[str, Any] = {
                "sale_goods_id": gid,
                "sale_goods_name": goods_name,
                "sale_card_id": remote_cid,
                "sale_price": listed_price if listed_price > 0 else None,
            }
            should_write_cost = eff_unit_cost is not None or bool(clear_account_cost_when_none)
            listing_cost = eff_unit_cost if should_write_cost else _opt_money((it.get("row") or {}).get("sale_cost"))
            sale_ext.apply_unified_sale_status_in_conn(
                conn,
                target_status=sale_ext.SALE_STATUS_LISTED,
                target_ids=[aid],
                now=now,
                update_cost=should_write_cost,
                sale_cost=eff_unit_cost,
                extra_fields=extra,
            )
            # 先将同账号旧的活跃上架记录置为 replaced，再写入本次上架记录
            conn.execute(
                "UPDATE wzyp_listings SET status = 'removed', updated_at = ? WHERE account_id = ? AND status = 'listed'",
                (now, aid),
            )
            conn.execute(
                """
                INSERT INTO wzyp_listings(
                    account_id, email, goods_id, goods_name, remote_card_id, card_secret_hash,
                    unit_cost, listed_price, status, trade_no, listed_at, sold_at, updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'listed', '', ?, '', ?)
                """,
                (aid, em_low, gid, goods_name, remote_cid, secret_hash, listing_cost, listed_price, now, now),
            )
            # 若存在历史 missing_from_shop / untracked_on_shop 待确认差异，自动清理
            conn.execute(
                "UPDATE wzyp_discrepancies SET status = 'resolved', resolution = 'auto_listed', resolved_at = ? "
                "WHERE status = 'pending' AND account_id = ? AND kind IN ('missing_from_shop', 'untracked_on_shop')",
                (now, aid),
            )
            listed_ids.append(aid)

    listed_set = set(listed_ids)
    out = {
        "goods_id": gid,
        "goods_name": goods_name,
        "listed_count": len(listed_ids),
        "listed_ids": listed_ids,
        "remote_added": add_res.get("added"),
        "remote_duplicate": add_res.get("duplicate"),
        "all_duplicate": bool(add_res.get("all_duplicate")),
        "remote_msg": add_res.get("msg") or "",
        "otp_generated_count": otp_generated_count,
        "skipped_count": len(skipped),
        "skipped": skipped[:200],
        "unit_cost": eff_unit_cost,
        "bound_card_ids": sum(1 for it in to_push if int(it["id"]) in listed_set and it["email"].lower() in email_to_card_id),
    }
    if circuit_break_exc is not None:
        out["circuit_break_error"] = str(circuit_break_exc)
        out["circuit_break_kind"] = "auth" if isinstance(circuit_break_exc, WzypAuthError) else "rate_limit"
    return out


# ---------- 利润计算与成本联动 ----------
def _sync_account_order_snapshot_in_conn(
    conn,
    *,
    account_id: int,
    goods_id: int,
    goods_name: str,
    trade_no: str,
    sold_at_iso: str,
    allocated_income: float,
    allocated_fee: float,
    unit_cost: float | None,
    allocated_profit: float | None,
    refunded: bool,
    now: str,
    update_status_to_sold: bool,
) -> None:
    rec = conn.execute("SELECT payload FROM accounts WHERE id = ?", (int(account_id),)).fetchone()
    if rec is None:
        return
    try:
        payload = json.loads(rec["payload"] or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if update_status_to_sold:
        payload["sale_status"] = sale_ext.SALE_STATUS_SOLD
        payload["sold"] = True
        payload["listed"] = False
        if sold_at_iso:
            payload["sold_at"] = sold_at_iso
        elif not payload.get("sold_at"):
            payload["sold_at"] = now

    payload["sale_goods_id"] = int(goods_id) if int(goods_id or 0) > 0 else payload.get("sale_goods_id")
    if goods_name:
        payload["sale_goods_name"] = goods_name
    payload["sale_trade_no"] = trade_no
    payload["sale_fee"] = _round_money(allocated_fee)
    payload["sale_net_income"] = _round_money(allocated_income)
    payload["sale_price"] = _round_money(allocated_income + allocated_fee)
    # 订单明细的默认兜底成本由 wzyp_order_items 快照保留，不覆盖 accounts.payload.sale_cost
    payload["sale_profit"] = _opt_money(allocated_profit)
    payload["sale_refunded"] = bool(refunded)
    payload["updated_at"] = now
    conn.execute(
        "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
        (now, json.dumps(payload, ensure_ascii=False), int(account_id)),
    )


def recalculate_order_profit_in_conn(
    conn,
    trade_no: str,
    *,
    now: str,
    fill_missing_cost: float | None = None,
) -> dict[str, Any] | None:
    """根据当前账号成本/已快照默认成本/退款处置，精准重算单笔订单及关联账号的利润快照。

    历史成本不可变原则：
    - 已写入快照的 `goods_default` 明细成本不会被后续新的 `wzyp_goods.default_cost` 覆写；
    - 仅缺失成本的新单（按订单时间查询历史生效成本）或显式传入 `fill_missing_cost` 补录缺失项时才会填充默认成本。
    """
    order = conn.execute("SELECT * FROM wzyp_orders WHERE trade_no = ?", (trade_no,)).fetchone()
    if order is None:
        return None
    goods_id = int(order["goods_id"] or 0)
    goods_name = str(order["goods_name"] or "")
    remote_status = int(order["remote_status"] or 1)
    refund_res = str(order["refund_resolution"] or "")
    total_amount = _round_money(order["total_amount"])
    fee = _round_money(order["fee"])
    parent_id = int(order["parent_id"] or 0)
    parent_amount = _round_money(order["parent_amount"]) if parent_id > 0 else 0.0
    base_net_income = _round_money(max(0.0, total_amount - fee - parent_amount))

    order_ts = int(order["create_time"] or order["success_time"] or 0)
    hist_default_cost = resolve_goods_default_cost_for_ts_in_conn(conn, goods_id, order_ts)
    fallback_cost_for_missing = _opt_money(fill_missing_cost) if fill_missing_cost is not None else hist_default_cost

    items = conn.execute(
        "SELECT * FROM wzyp_order_items WHERE trade_no = ? ORDER BY item_index ASC",
        (trade_no,),
    ).fetchall()

    # 若退款：有效实收归 0；成本按用户确认结果处理（loss=计亏 -成本，restored=成本归库存为 0）
    effective_income = 0.0 if remote_status == 3 else base_net_income
    effective_fee = 0.0 if remote_status == 3 else fee
    denom = max(len(items), int(order["quantity"] or 1), 1)
    per_income = _round_money(effective_income / denom)
    per_fee = _round_money(effective_fee / denom)

    total_cost = 0.0
    missing_cost_count = 0
    exact_count = 0
    fallback_count = 0
    sold_at_iso = _ts_to_iso(order["success_time"] or order["create_time"])

    for it in items:
        item_id = int(it["id"])
        acc_id = int(it["account_id"]) if it["account_id"] is not None else None
        cur_source = str(it["cost_source"] or "missing")
        cur_cost = _opt_money(it["unit_cost"])

        # 优先级：账号固化成本 > 订单手工成本 > 已快照的商品默认成本 > 缺失项兜底（显式补录或按订单时间查历史默认成本）
        eff_cost = cur_cost
        eff_source = cur_source
        if acc_id is not None:
            acc_rec = conn.execute(
                "SELECT json_extract(payload, '$.sale_cost') AS sc FROM accounts WHERE id = ?",
                (acc_id,),
            ).fetchone()
            acc_cost = _opt_money(acc_rec["sc"]) if acc_rec else None
            if acc_cost is not None:
                eff_cost = acc_cost
                eff_source = "account"
            elif cur_source == "manual" and cur_cost is not None:
                eff_cost = cur_cost
                eff_source = "manual"
            elif cur_source == "goods_default" and cur_cost is not None:
                eff_cost = cur_cost
                eff_source = "goods_default"
            elif fallback_cost_for_missing is not None:
                eff_cost = fallback_cost_for_missing
                eff_source = "goods_default"
            else:
                eff_cost = None
                eff_source = "missing"
        else:
            if cur_source == "manual" and cur_cost is not None:
                eff_cost = cur_cost
                eff_source = "manual"
            elif cur_source == "goods_default" and cur_cost is not None:
                eff_cost = cur_cost
                eff_source = "goods_default"
            elif fallback_cost_for_missing is not None:
                eff_cost = fallback_cost_for_missing
                eff_source = "goods_default"
            else:
                eff_cost = None
                eff_source = "missing"

        if eff_cost is None:
            missing_cost_count += 1
        else:
            if eff_source == "goods_default":
                fallback_count += 1
            else:
                exact_count += 1

        if remote_status == 3:
            if refund_res == "loss":
                item_cost_for_profit = eff_cost or 0.0
                item_profit = _round_money(-item_cost_for_profit) if eff_cost is not None else None
            elif refund_res == "restored":
                item_cost_for_profit = 0.0
                item_profit = 0.0
            else:
                item_cost_for_profit = 0.0
                item_profit = 0.0
        else:
            item_cost_for_profit = eff_cost or 0.0
            item_profit = _round_money(per_income - eff_cost) if eff_cost is not None else None

        total_cost = _round_money(total_cost + item_cost_for_profit)
        conn.execute(
            """
            UPDATE wzyp_order_items
            SET unit_cost = ?, cost_source = ?, allocated_income = ?, allocated_fee = ?,
                allocated_profit = ?, updated_at = ?
            WHERE id = ?
            """,
            (eff_cost, eff_source, per_income, per_fee, item_profit, now, item_id),
        )
        if acc_id is not None and not (remote_status == 3 and refund_res == "restored"):
            _sync_account_order_snapshot_in_conn(
                conn,
                account_id=acc_id,
                goods_id=goods_id,
                goods_name=goods_name,
                trade_no=trade_no,
                sold_at_iso=sold_at_iso,
                allocated_income=per_income,
                allocated_fee=per_fee,
                unit_cost=eff_cost,
                allocated_profit=item_profit,
                refunded=(remote_status == 3),
                now=now,
                update_status_to_sold=(remote_status == 1),
            )

    # 若订单本身没有任何卡密明细（极端情况），保留已有快照成本，仅缺失时估算
    if not items and remote_status == 1:
        qty = max(1, int(order["quantity"] or 1))
        if str(order["cost_source"] or "") == "default_fallback" and int(order["missing_cost_count"] or 0) == 0:
            total_cost = _round_money(order["total_cost"])
            fallback_count = qty
        elif fallback_cost_for_missing is not None:
            total_cost = _round_money(fallback_cost_for_missing * qty)
            fallback_count = qty
        else:
            missing_cost_count = qty

    if remote_status == 3 and refund_res in ("", "restored", "ignored"):
        order_profit = 0.0
        if refund_res == "restored":
            total_cost = 0.0
    else:
        order_profit = _round_money(effective_income - total_cost)

    if missing_cost_count > 0 and (exact_count > 0 or fallback_count > 0):
        order_cost_source = "mixed"
    elif missing_cost_count > 0:
        order_cost_source = "missing"
    elif fallback_count > 0 and exact_count == 0:
        order_cost_source = "default_fallback"
    elif fallback_count > 0:
        order_cost_source = "mixed"
    else:
        order_cost_source = "exact"

    conn.execute(
        """
        UPDATE wzyp_orders
        SET net_income = ?, total_cost = ?, cost_source = ?, profit = ?,
            missing_cost_count = ?, updated_at = ?
        WHERE trade_no = ?
        """,
        (base_net_income, total_cost, order_cost_source, order_profit, missing_cost_count, now, trade_no),
    )
    return {
        "trade_no": trade_no,
        "net_income": base_net_income,
        "total_cost": total_cost,
        "profit": order_profit,
        "cost_source": order_cost_source,
        "missing_cost_count": missing_cost_count,
    }


def on_accounts_cost_updated(db_module, account_ids: list[int], sale_cost: float | None) -> int:
    """账号成本变动时的联动钩子：同步更新 wzyp_listings 并重算受影响的已同步订单利润。"""
    if not account_ids:
        return 0
    ensure_wzyp_schema(db_module)
    now = db_module._now()
    recalculated = 0
    with db_module._LOCK, closing(db_module._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        affected_trades: set[str] = set()
        for start in range(0, len(account_ids), 400):
            chunk = [int(x) for x in account_ids[start : start + 400] if int(x) > 0]
            if not chunk:
                continue
            marks = ",".join("?" for _ in chunk)
            conn.execute(
                f"UPDATE wzyp_listings SET unit_cost = ?, updated_at = ? WHERE account_id IN ({marks})",
                [sale_cost, now, *chunk],
            )
            for r in conn.execute(
                f"SELECT DISTINCT trade_no FROM wzyp_order_items WHERE account_id IN ({marks})",
                chunk,
            ).fetchall():
                affected_trades.add(str(r["trade_no"]))
        for tn in affected_trades:
            recalculate_order_profit_in_conn(conn, tn, now=now)
            recalculated += 1
    return recalculated


def on_accounts_sale_status_updated(db_module, account_ids: list[int], target_status: str) -> None:
    """手动变更账号销售状态时同步更新 wzyp_listings 活跃上架状态。"""
    if not account_ids:
        return
    ensure_wzyp_schema(db_module)
    now = db_module._now()
    with db_module._LOCK, closing(db_module._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for start in range(0, len(account_ids), 400):
            chunk = [int(x) for x in account_ids[start : start + 400] if int(x) > 0]
            if not chunk:
                continue
            marks = ",".join("?" for _ in chunk)
            if target_status == sale_ext.SALE_STATUS_UNLISTED:
                conn.execute(
                    f"UPDATE wzyp_listings SET status = 'removed', updated_at = ? WHERE account_id IN ({marks}) AND status = 'listed'",
                    [now, *chunk],
                )
            elif target_status == sale_ext.SALE_STATUS_SOLD:
                conn.execute(
                    f"UPDATE wzyp_listings SET status = 'sold', sold_at = COALESCE(NULLIF(sold_at, ''), ?), updated_at = ? "
                    f"WHERE account_id IN ({marks}) AND status = 'listed'",
                    [now, now, *chunk],
                )


def update_order_unit_cost(trade_no: str, unit_cost: Any, *, db_module=None) -> dict[str, Any]:
    """直接在统计页修改某笔订单的单号成本（同时回写关联账号成本并重算该笔订单利润）。"""
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    tn = str(trade_no or "").strip()
    if not tn:
        raise WzypConfigError("trade_no 不能为空")
    _, clean_cost = sale_ext._validate_optional_cost(unit_cost, allow_unset=True)
    now = d._now()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT trade_no FROM wzyp_orders WHERE trade_no = ?", (tn,)).fetchone()
        if order is None:
            raise WzypConfigError("订单不存在")
        items = conn.execute("SELECT id, account_id FROM wzyp_order_items WHERE trade_no = ?", (tn,)).fetchall()
        acc_ids = [int(r["account_id"]) for r in items if r["account_id"] is not None]
        for aid in acc_ids:
            rec = conn.execute("SELECT payload FROM accounts WHERE id = ?", (aid,)).fetchone()
            if rec:
                try:
                    payload = json.loads(rec["payload"] or "{}")
                except Exception:
                    payload = {}
                if isinstance(payload, dict):
                    payload["sale_cost"] = clean_cost
                    payload["updated_at"] = now
                    conn.execute(
                        "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
                        (now, json.dumps(payload, ensure_ascii=False), aid),
                    )
        conn.execute(
            "UPDATE wzyp_order_items SET unit_cost = ?, cost_source = ?, updated_at = ? WHERE trade_no = ?",
            (clean_cost, "manual" if clean_cost is not None else "missing", now, tn),
        )
        conn.execute(
            "UPDATE wzyp_listings SET unit_cost = ?, updated_at = ? WHERE trade_no = ?",
            (clean_cost, now, tn),
        )
        res = recalculate_order_profit_in_conn(conn, tn, now=now)
    return res or {"trade_no": tn}


# ---------- 增量同步与差异队列 ----------
def _upsert_discrepancy_in_conn(
    conn,
    *,
    kind: str,
    dedup_key: str,
    account_id: int | None = None,
    email: str = "",
    goods_id: int = 0,
    goods_name: str = "",
    remote_card_id: int | None = None,
    trade_no: str = "",
    detail: dict[str, Any] | None = None,
    now: str,
) -> bool:
    """幂等写入待确认差异；若已存在 ignored/resolved 则不重复打扰，返回是否新增 pending。"""
    existing = conn.execute(
        "SELECT id, status FROM wzyp_discrepancies WHERE dedup_key = ?",
        (dedup_key,),
    ).fetchone()
    detail_str = json.dumps(detail or {}, ensure_ascii=False)
    if existing is not None:
        if str(existing["status"]) == "pending":
            conn.execute(
                "UPDATE wzyp_discrepancies SET detail_json = ?, goods_name = COALESCE(NULLIF(?, ''), goods_name) WHERE id = ?",
                (detail_str, goods_name, int(existing["id"])),
            )
        return False
    conn.execute(
        """
        INSERT INTO wzyp_discrepancies(
            kind, dedup_key, status, resolution, account_id, email,
            goods_id, goods_name, remote_card_id, trade_no, detail_json, created_at, resolved_at
        )
        VALUES(?, ?, 'pending', '', ?, ?, ?, ?, ?, ?, ?, ?, '')
        """,
        (
            kind,
            dedup_key,
            account_id,
            email.lower(),
            int(goods_id or 0),
            goods_name,
            remote_card_id,
            trade_no,
            detail_str,
            now,
        ),
    )
    return True


def _match_account_by_email_in_conn(conn, email: str) -> dict[str, Any] | None:
    em = str(email or "").strip().lower()
    if not em:
        return None
    rec = conn.execute(
        "SELECT id, email, archived, "
        f"{sale_ext.SALE_STATUS_SQL_EXPR} AS sale_status, "
        "json_extract(payload, '$.sale_cost') AS sale_cost, "
        "lower(COALESCE(CAST(json_extract(payload, '$.live_check_status') AS TEXT), '')) AS live_status, "
        "lower(COALESCE(CAST(json_extract(payload, '$.codex_status') AS TEXT), '')) AS codex_status "
        "FROM accounts WHERE account_email_lower(email) = ? "
        "ORDER BY archived ASC, id DESC LIMIT 1",
        (em,),
    ).fetchone()
    if rec is None:
        return None
    return {
        "id": int(rec["id"]),
        "email": str(rec["email"] or "").lower(),
        "archived": bool(int(rec["archived"] or 0)),
        "sale_status": str(rec["sale_status"] or sale_ext.SALE_STATUS_UNLISTED),
        "sale_cost": _opt_money(rec["sale_cost"]),
        "is_deactivated": (str(rec["live_status"] or "") == "deactivated" or str(rec["codex_status"] or "") == "deactivated"),
    }


def _ingest_order_detail_in_conn(
    conn,
    *,
    list_row: dict[str, Any] | None,
    detail: dict[str, Any],
    now: str,
) -> dict[str, int]:
    """将单笔 Order/orderInfo 持久化到 wzyp_orders / wzyp_order_items，并自动更新匹配账号状态与利润。"""
    trade_no = str(detail.get("trade_no") or (list_row or {}).get("trade_no") or "").strip()
    if not trade_no:
        return {"marked_sold": 0, "discrepancies": 0}

    goods_obj = detail.get("goods") if isinstance(detail.get("goods"), dict) else {}
    list_goods = (list_row or {}).get("goods") if isinstance((list_row or {}).get("goods"), dict) else {}
    goods_id = int(goods_obj.get("id") or list_goods.get("id") or detail.get("goods_id") or 0)
    goods_key = str(goods_obj.get("goods_key") or list_goods.get("goods_key") or "").strip()
    if goods_id <= 0 and goods_key:
        g_by_key = conn.execute("SELECT goods_id FROM wzyp_goods WHERE goods_key = ?", (goods_key,)).fetchone()
        if g_by_key:
            goods_id = int(g_by_key["goods_id"])
    goods_name = str(detail.get("goods_name") or goods_obj.get("name") or (list_row or {}).get("goods_name") or "").strip()
    quantity = max(1, int(detail.get("quantity") or (list_row or {}).get("quantity") or 1))
    sendout = int(detail.get("sendout") or (list_row or {}).get("sendout") or 0)
    reissue_sendout = int(detail.get("reissue_sendout") or 0)
    total_amount = _round_money(detail.get("total_amount"))
    fee = _round_money(detail.get("fee"))
    fee_payer = int(detail.get("fee_payer") if detail.get("fee_payer") is not None else 1)
    coupon_price = _round_money(detail.get("coupon_price"))
    parent_id = int(detail.get("parent_id") or 0)
    parent_amount = _round_money(detail.get("parent_amount"))
    remote_status = int(detail.get("status") if detail.get("status") is not None else (list_row or {}).get("status") or 1)
    create_time = int(detail.get("create_time") or (list_row or {}).get("create_time") or 0)
    success_time = int(detail.get("success_time") or (list_row or {}).get("success_time") or 0)
    order_date = _ts_to_date(success_time or create_time) or datetime.now().strftime("%Y-%m-%d")

    resp_obj = detail.get("response") if isinstance(detail.get("response"), dict) else {}
    raw_cards = resp_obj.get("cards") if isinstance(resp_obj.get("cards"), list) else []
    cards = [str(c or "").strip() for c in raw_cards if str(c or "").strip()]

    prev_order = conn.execute(
        "SELECT remote_status, refund_resolution FROM wzyp_orders WHERE trade_no = ?",
        (trade_no,),
    ).fetchone()
    prev_refund_res = str(prev_order["refund_resolution"]) if prev_order else ""

    sanitized_meta = {
        "channel": ((detail.get("channel") or {}).get("name") if isinstance(detail.get("channel"), dict) else ""),
        "use_coupon": int(detail.get("use_coupon") or 0),
        "complaint": bool(detail.get("complaint")),
        "identity": str(detail.get("identity") or ""),
    }

    conn.execute(
        """
        INSERT INTO wzyp_orders(
            trade_no, goods_id, goods_key, goods_name, quantity, sendout, reissue_sendout,
            total_amount, fee, fee_payer, coupon_price, parent_id, parent_amount,
            net_income, total_cost, cost_source, profit, missing_cost_count,
            remote_status, refund_resolution, create_time, success_time, order_date,
            finalized, cards_count, matched_account_count, raw_meta_json, synced_at, updated_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'missing', 0, 0, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?, ?)
        ON CONFLICT(trade_no) DO UPDATE SET
            goods_id = CASE WHEN excluded.goods_id > 0 THEN excluded.goods_id ELSE wzyp_orders.goods_id END,
            goods_key = COALESCE(NULLIF(excluded.goods_key, ''), wzyp_orders.goods_key),
            goods_name = COALESCE(NULLIF(excluded.goods_name, ''), wzyp_orders.goods_name),
            quantity = excluded.quantity,
            sendout = excluded.sendout,
            reissue_sendout = excluded.reissue_sendout,
            total_amount = excluded.total_amount,
            fee = excluded.fee,
            fee_payer = excluded.fee_payer,
            coupon_price = excluded.coupon_price,
            parent_id = excluded.parent_id,
            parent_amount = excluded.parent_amount,
            remote_status = excluded.remote_status,
            create_time = CASE WHEN excluded.create_time > 0 THEN excluded.create_time ELSE wzyp_orders.create_time END,
            success_time = CASE WHEN excluded.success_time > 0 THEN excluded.success_time ELSE wzyp_orders.success_time END,
            order_date = COALESCE(NULLIF(excluded.order_date, ''), wzyp_orders.order_date),
            cards_count = excluded.cards_count,
            raw_meta_json = excluded.raw_meta_json,
            updated_at = excluded.updated_at
        """,
        (
            trade_no,
            goods_id,
            goods_key,
            goods_name,
            quantity,
            sendout,
            reissue_sendout,
            total_amount,
            fee,
            fee_payer,
            coupon_price,
            parent_id,
            parent_amount,
            remote_status,
            prev_refund_res,
            create_time,
            success_time,
            order_date,
            len(cards),
            json.dumps(sanitized_meta, ensure_ascii=False),
            now,
            now,
        ),
    )

    marked_sold = 0
    discrepancies_added = 0
    matched_count = 0
    sold_at_iso = _ts_to_iso(success_time or create_time) or now

    for idx, card_text in enumerate(cards):
        em = sale_ext.extract_email_from_line(card_text) or ""
        secret_hash = _hash_card_secret(card_text)
        acc = _match_account_by_email_in_conn(conn, em) if em else None
        acc_id = acc["id"] if acc else None
        if acc_id is not None:
            matched_count += 1
            if remote_status == 1 and acc["sale_status"] != sale_ext.SALE_STATUS_SOLD:
                marked_sold += 1

        # 查找是否已存在手动设置过成本的明细
        prev_item = conn.execute(
            "SELECT unit_cost, cost_source FROM wzyp_order_items WHERE trade_no = ? AND item_index = ?",
            (trade_no, idx),
        ).fetchone()
        unit_cost = acc["sale_cost"] if (acc and acc["sale_cost"] is not None) else None
        cost_source = "account" if unit_cost is not None else "missing"
        if unit_cost is None and prev_item and str(prev_item["cost_source"]) == "manual":
            unit_cost = _opt_money(prev_item["unit_cost"])
            cost_source = "manual" if unit_cost is not None else "missing"

        conn.execute(
            """
            INSERT INTO wzyp_order_items(
                trade_no, item_index, goods_id, email, account_id, card_secret_hash,
                unit_cost, cost_source, allocated_income, allocated_fee, allocated_profit,
                matched, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, 0, NULL, ?, ?)
            ON CONFLICT(trade_no, item_index) DO UPDATE SET
                goods_id = excluded.goods_id,
                email = excluded.email,
                account_id = excluded.account_id,
                card_secret_hash = excluded.card_secret_hash,
                unit_cost = COALESCE(excluded.unit_cost, wzyp_order_items.unit_cost),
                cost_source = CASE WHEN excluded.unit_cost IS NOT NULL THEN excluded.cost_source ELSE wzyp_order_items.cost_source END,
                matched = excluded.matched,
                updated_at = excluded.updated_at
            """,
            (trade_no, idx, goods_id, em, acc_id, secret_hash, unit_cost, cost_source, 1 if acc_id else 0, now),
        )

        if acc_id is not None:
            if remote_status == 1:
                conn.execute(
                    """
                    UPDATE wzyp_listings
                    SET status = 'sold', trade_no = ?, sold_at = ?, updated_at = ?
                    WHERE account_id = ? AND status = 'listed'
                    """,
                    (trade_no, sold_at_iso, now, acc_id),
                )
                # 若先前有该账号的「卡网消失」待确认差异，现在订单已到，自动消解！
                conn.execute(
                    "UPDATE wzyp_discrepancies SET status = 'resolved', resolution = 'matched_order', resolved_at = ? "
                    "WHERE status = 'pending' AND account_id = ? AND kind = 'missing_from_shop'",
                    (now, acc_id),
                )
        else:
            if _upsert_discrepancy_in_conn(
                conn,
                kind="unmatched_order_card",
                dedup_key=f"unmatched_order_card:{trade_no}:{idx}",
                email=em,
                goods_id=goods_id,
                goods_name=goods_name,
                trade_no=trade_no,
                detail={
                    "item_index": idx,
                    "email": em,
                    "order_date": order_date,
                    "total_amount": total_amount,
                    "reason": "已售订单发出的卡密在本地账号库中未找到对应邮箱",
                },
                now=now,
            ):
                discrepancies_added += 1

    conn.execute(
        "UPDATE wzyp_orders SET matched_account_count = ? WHERE trade_no = ?",
        (matched_count, trade_no),
    )

    if remote_status == 3 and not prev_refund_res:
        if _upsert_discrepancy_in_conn(
            conn,
            kind="order_refunded",
            dedup_key=f"order_refunded:{trade_no}",
            goods_id=goods_id,
            goods_name=goods_name,
            trade_no=trade_no,
            detail={
                "order_date": order_date,
                "quantity": quantity,
                "total_amount": total_amount,
                "fee": fee,
                "matched_account_count": matched_count,
                "emails": [sale_ext.extract_email_from_line(c) or "" for c in cards if sale_ext.extract_email_from_line(c)],
                "reason": "冻结期内检测到退款订单，请确认账号是否作废计亏（-成本）或回收为未上架",
            },
            now=now,
        ):
            discrepancies_added += 1

    recalculate_order_profit_in_conn(conn, trade_no, now=now)
    return {"marked_sold": marked_sold, "discrepancies": discrepancies_added}


def run_sync(
    *,
    trigger: str = "manual",
    start_date: str | None = None,
    end_date: str | None = None,
    sync_stock: bool = True,
    db_module=None,
    client: WzypClient | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """执行一次链动小铺增量同步（订单已售 + 48h 冻结期退款复核 + 在售库存对齐与差异发现）。"""
    global _SCHEDULER_PAUSED_REASON
    d = db_module or _get_db()
    ensure_wzyp_schema(d)

    clean_start_date = str(start_date or "").strip()
    clean_end_date = str(end_date or "").strip()
    if clean_start_date:
        try:
            s_check = _date_to_day_start_ts(clean_start_date)
        except ValueError as exc:
            raise WzypConfigError("开始日期格式必须是 YYYY-MM-DD") from exc
    else:
        s_check = 0
    if clean_end_date:
        try:
            e_check = _date_to_day_end_ts(clean_end_date)
        except ValueError as exc:
            raise WzypConfigError("结束日期格式必须是 YYYY-MM-DD") from exc
    else:
        e_check = 0
    if s_check and e_check and s_check > e_check:
        raise WzypConfigError("开始日期不能晚于结束日期")

    if not _SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "已有同步任务正在执行，请稍后再试"}

    started_at = d._now()
    eff_now_ts = int(now_ts if now_ts is not None else time.time())
    is_backfill = bool(clean_start_date or clean_end_date)
    log_id = 0

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO wzyp_sync_logs(trigger, status, started_at) VALUES(?, 'running', ?)",
            ("backfill" if is_backfill else trigger, started_at),
        )
        log_id = int(cur.lastrowid or 0)

    orders_scanned = 0
    new_orders = 0
    refund_orders = 0
    accounts_marked_sold = 0
    stock_checked = 0
    discrepancies_added = 0

    owned_client = client is None
    cli: WzypClient | None = None
    try:
        cli = client or build_client()
        # 1) 校验登录态；若失效且配置了账号密码，尝试自动重登一次
        try:
            valid = cli.check_token()
        except WzypAuthError:
            valid = False
        if not valid:
            uname = str(getattr(wzyp_cfg, "WZYP_USERNAME", "") or "").strip()
            pwd = str(getattr(wzyp_cfg, "WZYP_PASSWORD", "") or "").strip()
            if uname and pwd:
                login_and_save_token(client=cli, db_module=d)
            else:
                raise WzypAuthError("Merchant-Token 已失效，请在配置页更新 Token 或重新登录")

        # 2) 刷新商品目录并读取参与同步的商品范围
        remote_goods = cli.list_all_goods()
        now = d._now()
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _upsert_goods_rows_in_conn(conn, remote_goods, now)
            goods_rows = conn.execute("SELECT goods_id, goods_key, name, stock_count, sync_enabled FROM wzyp_goods").fetchall()
            watermark_str = _sync_state_get(conn, "last_order_watermark_ts", "")

        has_goods_catalog = len(goods_rows) > 0
        goods_key_to_id = {
            str(r["goods_key"]).strip(): int(r["goods_id"])
            for r in goods_rows
            if str(r["goods_key"] or "").strip()
        }
        managed_goods_map = {int(r["goods_id"]): dict(r) for r in goods_rows if int(r["sync_enabled"] or 0) == 1}
        managed_goods_ids = set(managed_goods_map.keys())

        def _extract_order_goods_id(order_row: dict[str, Any]) -> int:
            rg = order_row.get("goods") if isinstance(order_row.get("goods"), dict) else {}
            gid_val = int(rg.get("id") or order_row.get("goods_id") or 0)
            if gid_val > 0:
                return gid_val
            gk = str(rg.get("goods_key") or order_row.get("goods_key") or "").strip()
            return goods_key_to_id.get(gk, 0)

        # 3) 计算增量订单查询区间
        overlap_sec = max(0, min(86400, int(getattr(wzyp_cfg, "WZYP_ORDER_OVERLAP_SECONDS", 7200) or 7200)))
        refund_hours = max(1, min(720, int(getattr(wzyp_cfg, "WZYP_REFUND_WINDOW_HOURS", 48) or 48)))
        cfg_start_date = str(getattr(wzyp_cfg, "WZYP_SYNC_START_DATE", "") or "").strip()
        # 仅当显式配置 WZYP_SYNC_START_DATE 时才作为下限；留空时仅用于“从未同步过”的首次默认起点（当天 0 点），
        # 避免跨零点后把 2h 订单重叠窗口和 48h 冻结期退款窗口截断
        min_start_ts = _date_to_day_start_ts(cfg_start_date) if cfg_start_date else 0
        first_start_ts = min_start_ts or _today_start_ts(eff_now_ts)
        freeze_cutoff_ts = max(0, eff_now_ts - refund_hours * 3600)

        if is_backfill:
            q_start_ts = s_check if clean_start_date else first_start_ts
            q_end_ts = e_check if clean_end_date else eff_now_ts
        else:
            prev_wm = int(watermark_str) if watermark_str.isdigit() else 0
            if prev_wm > 0:
                q_start_ts = max(min_start_ts, prev_wm - overlap_sec)
            else:
                q_start_ts = first_start_ts
            q_end_ts = eff_now_ts

        # 4) 增量拉取已完成订单（status=1）：先收集目标订单列表，再按 trade_no 主键批量查缓存，
        #    本地已缓存且 sendout / reissue_sendout 未变的单绝不再调 Order/orderInfo
        max_seen_ts = q_start_ts
        candidate_rows: list[dict[str, Any]] = []
        seen_trade_nos: set[str] = set()
        orders_truncated = False
        page_size = 50
        max_order_pages = 100
        for page in range(1, max_order_pages + 1):
            page_res = cli.list_orders(
                current=page,
                page_size=page_size,
                status=1,
                start_time=q_start_ts,
                end_time=q_end_ts,
                throttle=(page > 1),
            )
            batch = page_res["list"]
            if not batch:
                break
            for row in batch:
                if not isinstance(row, dict):
                    continue
                tn = str(row.get("trade_no") or "").strip()
                if not tn or tn in seen_trade_nos:
                    continue
                seen_trade_nos.add(tn)
                orders_scanned += 1
                ct = int(row.get("create_time") or 0)
                st = int(row.get("success_time") or 0)
                max_seen_ts = max(max_seen_ts, ct, st)

                row_gid = _extract_order_goods_id(row)
                if has_goods_catalog and (not managed_goods_ids or (row_gid > 0 and row_gid not in managed_goods_ids)):
                    continue
                candidate_rows.append(row)
            if len(seen_trade_nos) >= page_res["total"] or len(batch) < page_size:
                break
            if page == max_order_pages and len(seen_trade_nos) < page_res["total"]:
                orders_truncated = True

        cached_orders: dict[str, dict[str, Any]] = {}
        cand_trade_nos = [str(r["trade_no"]).strip() for r in candidate_rows]
        if cand_trade_nos:
            with _read_ctx(d), closing(d._sqlite_conn()) as conn:
                for start in range(0, len(cand_trade_nos), 400):
                    chunk = cand_trade_nos[start : start + 400]
                    marks = ",".join("?" for _ in chunk)
                    for r in conn.execute(
                        f"SELECT trade_no, remote_status, sendout, reissue_sendout, cards_count FROM wzyp_orders WHERE trade_no IN ({marks})",
                        chunk,
                    ).fetchall():
                        cached_orders[str(r["trade_no"])] = dict(r)

        orders_to_fetch: list[dict[str, Any]] = []
        for row in candidate_rows:
            tn = str(row["trade_no"]).strip()
            cached = cached_orders.get(tn)
            row_sendout = int(row.get("sendout") or 0)
            row_reissue = row.get("reissue_sendout")
            reissue_unchanged = row_reissue is None or (cached is not None and int(cached["reissue_sendout"]) == int(row_reissue or 0))
            if (
                cached
                and int(cached["remote_status"]) == 1
                and int(cached["cards_count"]) > 0
                and int(cached["sendout"]) == row_sendout
                and reissue_unchanged
            ):
                continue
            orders_to_fetch.append(row)

        # 大批量历史回补时自动放慢详情请求节流（至少 850ms），避免触发链动小铺突发频率校验（HTTP 403）
        if is_backfill and len(orders_to_fetch) > 20 and cli.request_delay_ms > 0:
            cli.request_delay_ms = max(cli.request_delay_ms, 850)

        for row in orders_to_fetch:
            tn = str(row["trade_no"]).strip()
            detail = cli.get_order_info(tn, throttle=True)
            now_step = d._now()
            with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                ing = _ingest_order_detail_in_conn(conn, list_row=row, detail=detail, now=now_step)
            new_orders += 1
            accounts_marked_sold += ing["marked_sold"]
            discrepancies_added += ing["discrepancies"]

        # 5) 退款单核对：日常增量仅查近 refund_hours（默认 48h）冻结期；区间回补则同步回补同区间退款单
        if is_backfill:
            refund_start_ts = q_start_ts
            refund_end_ts = q_end_ts
        else:
            refund_start_ts = max(min_start_ts, freeze_cutoff_ts)
            refund_end_ts = eff_now_ts
        seen_refunds: set[str] = set()
        for page in range(1, 21):
            r_res = cli.list_orders(
                current=page,
                page_size=50,
                status=3,
                start_time=refund_start_ts,
                end_time=refund_end_ts,
                throttle=True,
            )
            r_batch = r_res["list"]
            if not r_batch:
                break
            for row in r_batch:
                if not isinstance(row, dict):
                    continue
                tn = str(row.get("trade_no") or "").strip()
                if not tn or tn in seen_refunds:
                    continue
                seen_refunds.add(tn)
                row_gid = _extract_order_goods_id(row)
                if has_goods_catalog and (not managed_goods_ids or (row_gid > 0 and row_gid not in managed_goods_ids)):
                    continue
                with _read_ctx(d), closing(d._sqlite_conn()) as conn:
                    existing_r = conn.execute(
                        "SELECT remote_status FROM wzyp_orders WHERE trade_no = ?",
                        (tn,),
                    ).fetchone()
                if existing_r and int(existing_r["remote_status"]) == 3:
                    continue
                detail = cli.get_order_info(tn, throttle=True)
                detail["status"] = 3
                now_step = d._now()
                with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    ing = _ingest_order_detail_in_conn(conn, list_row=row, detail=detail, now=now_step)
                refund_orders += 1
                discrepancies_added += ing["discrepancies"]
            if len(seen_refunds) >= r_res["total"] or len(r_batch) < 50:
                break

        # 超过冻结窗口的已完成订单打标 finalized=1
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute(
                "UPDATE wzyp_orders SET finalized = 1 WHERE remote_status = 1 AND finalized = 0 AND create_time > 0 AND create_time < ?",
                (freeze_cutoff_ts,),
            )

        # 6) 在售库存对齐（status="0"）与差异检测
        if sync_stock and managed_goods_ids:
            # 找出需要核对库存的商品：远程库存 > 0，或本地有挂在该商品下的 listed 账号（含已归档）
            with _read_ctx(d), closing(d._sqlite_conn()) as conn:
                local_listed_rows = conn.execute(
                    "SELECT id, email, "
                    "json_extract(payload, '$.sale_goods_id') AS goods_id, "
                    "json_extract(payload, '$.sale_card_id') AS card_id "
                    f"FROM accounts WHERE {sale_ext.SALE_STATUS_SQL_EXPR} = 'listed'"
                ).fetchall()
            local_listed_by_goods: dict[int, list[dict[str, Any]]] = {}
            for r in local_listed_rows:
                lgid = int(r["goods_id"] or 0)
                if lgid > 0:
                    local_listed_by_goods.setdefault(lgid, []).append({
                        "id": int(r["id"]),
                        "email": str(r["email"] or "").lower(),
                        "card_id": int(r["card_id"] or 0) or None,
                    })

            goods_to_check = [
                gid
                for gid, ginfo in managed_goods_map.items()
                if int(ginfo.get("stock_count") or 0) > 0 or gid in local_listed_by_goods
            ]

            fallback_lookups = 0
            for gid in goods_to_check:
                gname = str(managed_goods_map[gid].get("name") or f"商品#{gid}")
                if hasattr(cli, "list_all_cards_with_meta"):
                    unsold_cards, stock_complete = cli.list_all_cards_with_meta(gid, status="0", page_size=200, max_pages=50)
                else:
                    unsold_cards = cli.list_all_cards(gid, status="0", page_size=200, max_pages=50)
                    stock_complete = True
                stock_checked += len(unsold_cards)
                unsold_email_map: dict[str, int] = {}
                unsold_create_ts_map: dict[str, int] = {}
                for card in unsold_cards:
                    em = sale_ext.extract_email_from_line(str(card.get("secret") or ""))
                    if em:
                        unsold_email_map[em] = int(card.get("id") or 0)
                        try:
                            unsold_create_ts_map[em] = int(card.get("create_time") or 0)
                        except (TypeError, ValueError):
                            unsold_create_ts_map[em] = 0

                now_step = d._now()
                missing_candidates: list[dict[str, Any]] = []
                deactivated_on_shop: list[tuple[int, str, int, int | None]] = []
                with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    # 6a) 远程在售卡密对齐本地账号
                    for em, remote_cid in unsold_email_map.items():
                        acc = _match_account_by_email_in_conn(conn, em)
                        if not acc:
                            continue
                        if acc.get("is_deactivated") and acc["sale_status"] == sale_ext.SALE_STATUS_LISTED:
                            deactivated_on_shop.append((int(acc["id"]), em, gid, remote_cid or None))
                        card_create_ts = int(unsold_create_ts_map.get(em) or 0)
                        if acc["sale_status"] == sale_ext.SALE_STATUS_LISTED:
                            # 刷新绑定的 card_id / goods_id，若尚未固化成本则按卡密上架时间固化历史默认成本
                            rec_p = conn.execute("SELECT payload FROM accounts WHERE id = ?", (acc["id"],)).fetchone()
                            if rec_p:
                                payload = json.loads(rec_p["payload"] or "{}")
                                need_meta = payload.get("sale_card_id") != remote_cid or payload.get("sale_goods_id") != gid
                                snap_cost = (
                                    resolve_goods_default_cost_for_ts_in_conn(conn, gid, card_create_ts)
                                    if _opt_money(payload.get("sale_cost")) is None
                                    else None
                                )
                                if need_meta or snap_cost is not None:
                                    payload["sale_card_id"] = remote_cid or payload.get("sale_card_id")
                                    payload["sale_goods_id"] = gid
                                    payload["sale_goods_name"] = gname
                                    if snap_cost is not None:
                                        payload["sale_cost"] = snap_cost
                                    payload["updated_at"] = now_step
                                    conn.execute(
                                        "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
                                        (now_step, json.dumps(payload, ensure_ascii=False), acc["id"]),
                                    )
                            conn.execute(
                                "UPDATE wzyp_discrepancies SET status = 'resolved', resolution = 'reappeared_on_shop', resolved_at = ? "
                                "WHERE status = 'pending' AND account_id = ? AND kind = 'missing_from_shop'",
                                (now_step, acc["id"]),
                            )
                        elif acc["sale_status"] == sale_ext.SALE_STATUS_UNLISTED:
                            if _upsert_discrepancy_in_conn(
                                conn,
                                kind="untracked_on_shop",
                                dedup_key=f"untracked_on_shop:{gid}:{acc['id']}",
                                account_id=acc["id"],
                                email=em,
                                goods_id=gid,
                                goods_name=gname,
                                remote_card_id=remote_cid or None,
                                detail={
                                    "remote_card_id": remote_cid,
                                    "card_create_time": card_create_ts,
                                    "reason": (
                                        "卡网在售库存中发现该账号，但本地仍为「未上架」且已标废，请尽快删除小铺卡密"
                                        if acc.get("is_deactivated")
                                        else "卡网在售库存中发现该账号，但本地仍为「未上架」（可能为手动上架）"
                                    ),
                                },
                                now=now_step,
                            ):
                                discrepancies_added += 1

                    # 6b) 本地标记为「已上架」但在远程在售库存里找不到的账号（仅当在售列表未截断时才报缺失，防超大库存误报）
                    if stock_complete:
                        for loc in local_listed_by_goods.get(gid, []):
                            # 先复核是否刚被订单同步标记为已售
                            cur_acc = _match_account_by_email_in_conn(conn, loc["email"])
                            if not cur_acc or cur_acc["sale_status"] != sale_ext.SALE_STATUS_LISTED:
                                continue
                            if loc["email"] not in unsold_email_map:
                                missing_candidates.append({**loc, "is_deactivated": bool(cur_acc.get("is_deactivated"))})

                # 发现本地已废但仍在小铺在售的卡密：零阻塞入队由去抖删库线程处理
                if deactivated_on_shop:
                    try:
                        from core import ban_monitor_ext as _bm
                        for d_aid, d_em, d_gid, d_cid in deactivated_on_shop:
                            _bm.on_account_deactivated(
                                account_id=d_aid,
                                email=d_em,
                                source="shop_sync",
                                goods_id_hint=d_gid,
                                card_id_hint=d_cid,
                                db_module=d,
                            )
                    except Exception:
                        pass

                # 对消失的本地在售账号，先做有限次数的 card_no 反查兜底（防止是窗口外旧订单已售）
                for loc in missing_candidates:
                    matched_via_fallback = False
                    if fallback_lookups < _MAX_CARD_NO_FALLBACK_LOOKUPS and loc["email"]:
                        fallback_lookups += 1
                        try:
                            fb_res = cli.list_orders(
                                current=1,
                                page_size=5,
                                status=1,
                                card_no=loc["email"],
                                throttle=True,
                            )
                            for fb_row in fb_res.get("list") or []:
                                fb_tn = str(fb_row.get("trade_no") or "").strip()
                                if not fb_tn:
                                    continue
                                fb_detail = cli.get_order_info(fb_tn, throttle=True)
                                now_fb = d._now()
                                with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                                    conn.execute("BEGIN IMMEDIATE")
                                    ing = _ingest_order_detail_in_conn(conn, list_row=fb_row, detail=fb_detail, now=now_fb)
                                new_orders += 1
                                accounts_marked_sold += ing["marked_sold"]
                                discrepancies_added += ing["discrepancies"]
                                matched_via_fallback = True
                                break
                        except WzypError:
                            pass

                    if not matched_via_fallback:
                        now_d = d._now()
                        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                            conn.execute("BEGIN IMMEDIATE")
                            # 已废账号从在售库存消失且无匹配已完成订单（例如手工删卡密）时，直接同步回退为未上架（保留归属商品用于亏损统计），不产生误报差异
                            if loc.get("is_deactivated"):
                                sale_ext.apply_unified_sale_status_in_conn(
                                    conn,
                                    target_status=sale_ext.SALE_STATUS_UNLISTED,
                                    target_ids=[int(loc["id"])],
                                    now=now_d,
                                    extra_fields={
                                        "sale_card_id": None,
                                        "sale_goods_id": gid,
                                        "sale_goods_name": gname,
                                    },
                                )
                                conn.execute(
                                    "UPDATE wzyp_listings SET status = 'banned_deleted', updated_at = ? WHERE account_id = ? AND status = 'listed'",
                                    (now_d, int(loc["id"])),
                                )
                                conn.execute(
                                    "UPDATE wzyp_discrepancies SET status = 'resolved', resolution = 'ban_auto_reverted', resolved_at = ? "
                                    "WHERE status = 'pending' AND account_id = ? AND kind = 'missing_from_shop'",
                                    (now_d, int(loc["id"])),
                                )
                                continue
                            if _upsert_discrepancy_in_conn(
                                conn,
                                kind="missing_from_shop",
                                dedup_key=f"missing_from_shop:{gid}:{loc['id']}",
                                account_id=loc["id"],
                                email=loc["email"],
                                goods_id=gid,
                                goods_name=gname,
                                remote_card_id=loc["card_id"],
                                detail={
                                    "reason": "本地状态为「已上架」，但卡网在售库存中未找到且无匹配已完成订单（可能已在卡网后台删除/下架）",
                                },
                                now=now_d,
                            ):
                                discrepancies_added += 1

        # 7) 推进水位线并记录成功日志
        finished_at = d._now()
        summary = {
            "orders_scanned": orders_scanned,
            "new_orders": new_orders,
            "refund_orders": refund_orders,
            "accounts_marked_sold": accounts_marked_sold,
            "stock_checked": stock_checked,
            "discrepancies_added": discrepancies_added,
            "orders_truncated": orders_truncated,
            "query_start_iso": _ts_to_iso(q_start_ts),
            "query_end_iso": _ts_to_iso(q_end_ts),
        }
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not is_backfill and not orders_truncated:
                next_wm = max(int(watermark_str) if watermark_str.isdigit() else 0, eff_now_ts, max_seen_ts)
                _sync_state_set(conn, "last_order_watermark_ts", str(next_wm), finished_at)
            _sync_state_set(conn, "last_sync_at", finished_at, finished_at)
            _sync_state_set(conn, "last_sync_status", "success", finished_at)
            _sync_state_set(conn, "last_sync_error", "", finished_at)
            conn.execute(
                """
                UPDATE wzyp_sync_logs
                SET status = 'success', finished_at = ?, orders_scanned = ?, new_orders = ?,
                    refund_orders = ?, accounts_marked_sold = ?, stock_checked = ?,
                    discrepancies_added = ?, error = '', summary_json = ?
                WHERE id = ?
                """,
                (
                    finished_at,
                    orders_scanned,
                    new_orders,
                    refund_orders,
                    accounts_marked_sold,
                    stock_checked,
                    discrepancies_added,
                    json.dumps(summary, ensure_ascii=False),
                    log_id,
                ),
            )
        _SCHEDULER_PAUSED_REASON = ""
        _SCHEDULER_WAKE.set()
        return {"ok": True, "log_id": log_id, **summary, "status": get_shop_status(db_module=d)}

    except (WzypAuthError, WzypRateLimitError) as exc:
        err_msg = str(exc)
        err_kind = "auth" if isinstance(exc, WzypAuthError) else "rate_limit"
        _SCHEDULER_PAUSED_REASON = err_msg
        finished_at = d._now()
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _sync_state_set(conn, "last_sync_at", finished_at, finished_at)
            _sync_state_set(conn, "last_sync_status", "paused", finished_at)
            _sync_state_set(conn, "last_sync_error", err_msg, finished_at)
            conn.execute(
                """
                UPDATE wzyp_sync_logs
                SET status = 'paused', finished_at = ?, orders_scanned = ?, new_orders = ?,
                    refund_orders = ?, accounts_marked_sold = ?, stock_checked = ?,
                    discrepancies_added = ?, error = ?
                WHERE id = ?
                """,
                (
                    finished_at,
                    orders_scanned,
                    new_orders,
                    refund_orders,
                    accounts_marked_sold,
                    stock_checked,
                    discrepancies_added,
                    err_msg,
                    log_id,
                ),
            )
        return {
            "ok": False,
            "paused": True,
            "error_kind": err_kind,
            "error": err_msg,
            "log_id": log_id,
            "orders_scanned": orders_scanned,
            "new_orders": new_orders,
            "refund_orders": refund_orders,
            "accounts_marked_sold": accounts_marked_sold,
            "stock_checked": stock_checked,
            "discrepancies_added": discrepancies_added,
        }

    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}" if not isinstance(exc, WzypError) else str(exc)
        err_kind = "config" if isinstance(exc, (WzypConfigError, ValueError)) else "upstream"
        finished_at = d._now()
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _sync_state_set(conn, "last_sync_at", finished_at, finished_at)
            _sync_state_set(conn, "last_sync_status", "failed", finished_at)
            _sync_state_set(conn, "last_sync_error", err_msg, finished_at)
            conn.execute(
                """
                UPDATE wzyp_sync_logs
                SET status = 'failed', finished_at = ?, orders_scanned = ?, new_orders = ?,
                    refund_orders = ?, accounts_marked_sold = ?, stock_checked = ?,
                    discrepancies_added = ?, error = ?
                WHERE id = ?
                """,
                (
                    finished_at,
                    orders_scanned,
                    new_orders,
                    refund_orders,
                    accounts_marked_sold,
                    stock_checked,
                    discrepancies_added,
                    err_msg,
                    log_id,
                ),
            )
        return {
            "ok": False,
            "error_kind": err_kind,
            "error": err_msg,
            "log_id": log_id,
            "orders_scanned": orders_scanned,
            "new_orders": new_orders,
            "refund_orders": refund_orders,
            "accounts_marked_sold": accounts_marked_sold,
            "stock_checked": stock_checked,
            "discrepancies_added": discrepancies_added,
        }

    finally:
        if owned_client and cli is not None:
            cli.close()
        _SYNC_LOCK.release()


def list_discrepancies(*, status: str = "pending", limit: int = 200, db_module=None) -> list[dict[str, Any]]:
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    norm_status = str(status or "pending").strip().lower()
    cap = max(1, min(1000, int(limit or 200)))
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        if norm_status in ("pending", "resolved", "ignored"):
            rows = conn.execute(
                "SELECT * FROM wzyp_discrepancies WHERE status = ? ORDER BY id DESC LIMIT ?",
                (norm_status, cap),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM wzyp_discrepancies ORDER BY id DESC LIMIT ?",
                (cap,),
            ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        try:
            item["detail"] = json.loads(item.get("detail_json") or "{}")
        except Exception:
            item["detail"] = {}
        out.append(item)
    return out


def resolve_discrepancy(
    discrepancy_id: int,
    *,
    action: str,
    unit_cost: Any = sale_ext._UNSET,
    db_module=None,
) -> dict[str, Any]:
    """人工确认处理一条同步差异。"""
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    did = int(discrepancy_id or 0)
    act = str(action or "").strip().lower()
    if did <= 0:
        raise WzypConfigError("差异 ID 无效")

    should_cost, clean_cost = sale_ext._validate_optional_cost(unit_cost)
    now = d._now()

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rec = conn.execute("SELECT * FROM wzyp_discrepancies WHERE id = ?", (did,)).fetchone()
        if rec is None:
            raise WzypConfigError("差异记录不存在")
        kind = str(rec["kind"])
        acc_id = int(rec["account_id"]) if rec["account_id"] is not None else None
        gid = int(rec["goods_id"] or 0)
        gname = str(rec["goods_name"] or "")
        remote_cid = int(rec["remote_card_id"]) if rec["remote_card_id"] is not None else None
        trade_no = str(rec["trade_no"] or "")

        if act == "ignore":
            if kind == "order_refunded" and trade_no:
                conn.execute(
                    "UPDATE wzyp_orders SET refund_resolution = 'ignored', updated_at = ? WHERE trade_no = ?",
                    (now, trade_no),
                )
                recalculate_order_profit_in_conn(conn, trade_no, now=now)
            conn.execute(
                "UPDATE wzyp_discrepancies SET status = 'ignored', resolution = 'ignore', resolved_at = ? WHERE id = ?",
                (now, did),
            )
            return {"id": did, "status": "ignored", "resolution": "ignore"}

        if kind == "missing_from_shop":
            if act == "revert_unlisted":
                if acc_id:
                    sale_ext.apply_unified_sale_status_in_conn(
                        conn,
                        target_status=sale_ext.SALE_STATUS_UNLISTED,
                        target_ids=[acc_id],
                        now=now,
                        extra_fields={"sale_card_id": None},
                    )
                    conn.execute(
                        "UPDATE wzyp_listings SET status = 'removed', updated_at = ? WHERE account_id = ? AND status = 'listed'",
                        (now, acc_id),
                    )
            elif act == "mark_sold":
                if acc_id:
                    sale_ext.apply_unified_sale_status_in_conn(
                        conn,
                        target_status=sale_ext.SALE_STATUS_SOLD,
                        target_ids=[acc_id],
                        now=now,
                    )
                    conn.execute(
                        "UPDATE wzyp_listings SET status = 'sold', sold_at = ?, updated_at = ? WHERE account_id = ? AND status = 'listed'",
                        (now, now, acc_id),
                    )
            else:
                raise WzypConfigError("missing_from_shop 仅支持 revert_unlisted / mark_sold / ignore")

        elif kind == "untracked_on_shop":
            if act != "adopt_listed":
                raise WzypConfigError("untracked_on_shop 仅支持 adopt_listed / ignore")
            g_row = conn.execute("SELECT price, default_cost FROM wzyp_goods WHERE goods_id = ?", (gid,)).fetchone()
            try:
                disc_detail = json.loads(rec["detail_json"] or "{}")
            except Exception:
                disc_detail = {}
            card_create_ts = int(disc_detail.get("card_create_time") or 0) if isinstance(disc_detail, dict) else 0
            eff_cost = clean_cost if should_cost else resolve_goods_default_cost_for_ts_in_conn(conn, gid, card_create_ts)
            listed_price = _round_money(g_row["price"]) if g_row else 0.0
            if acc_id:
                sale_ext.apply_unified_sale_status_in_conn(
                    conn,
                    target_status=sale_ext.SALE_STATUS_LISTED,
                    target_ids=[acc_id],
                    now=now,
                    update_cost=(eff_cost is not None),
                    sale_cost=eff_cost,
                    extra_fields={
                        "sale_goods_id": gid,
                        "sale_goods_name": gname,
                        "sale_card_id": remote_cid,
                    },
                )
                conn.execute(
                    """
                    INSERT INTO wzyp_listings(
                        account_id, email, goods_id, goods_name, remote_card_id, card_secret_hash,
                        unit_cost, listed_price, status, trade_no, listed_at, sold_at, updated_at
                    )
                    VALUES(?, ?, ?, ?, ?, '', ?, ?, 'listed', '', ?, '', ?)
                    """,
                    (acc_id, str(rec["email"] or "").lower(), gid, gname, remote_cid, eff_cost, listed_price, now, now),
                )

        elif kind == "order_refunded":
            if act not in ("refund_loss", "refund_restore"):
                raise WzypConfigError("order_refunded 仅支持 refund_loss / refund_restore / ignore")
            res_val = "loss" if act == "refund_loss" else "restored"
            if trade_no:
                conn.execute(
                    "UPDATE wzyp_orders SET refund_resolution = ?, updated_at = ? WHERE trade_no = ?",
                    (res_val, now, trade_no),
                )
                acc_rows = conn.execute(
                    "SELECT DISTINCT account_id FROM wzyp_order_items WHERE trade_no = ? AND account_id IS NOT NULL",
                    (trade_no,),
                ).fetchall()
                acc_ids = [int(r["account_id"]) for r in acc_rows]
                if res_val == "restored" and acc_ids:
                    sale_ext.apply_unified_sale_status_in_conn(
                        conn,
                        target_status=sale_ext.SALE_STATUS_UNLISTED,
                        target_ids=acc_ids,
                        now=now,
                        extra_fields={
                            "sale_trade_no": None,
                            "sale_price": None,
                            "sale_fee": None,
                            "sale_net_income": None,
                            "sale_profit": None,
                            "sale_refunded": False,
                        },
                    )
                    conn.execute(
                        "UPDATE wzyp_listings SET status = 'refunded_restored', updated_at = ? WHERE trade_no = ?",
                        (now, trade_no),
                    )
                elif res_val == "loss":
                    conn.execute(
                        "UPDATE wzyp_listings SET status = 'refunded_loss', updated_at = ? WHERE trade_no = ?",
                        (now, trade_no),
                    )
                recalculate_order_profit_in_conn(conn, trade_no, now=now)
        else:
            raise WzypConfigError(f"差异类型 {kind} 仅支持 ignore")

        conn.execute(
            "UPDATE wzyp_discrepancies SET status = 'resolved', resolution = ?, resolved_at = ? WHERE id = ?",
            (act, now, did),
        )

    return {"id": did, "status": "resolved", "resolution": act}


def list_sync_logs(*, limit: int = 30, db_module=None) -> list[dict[str, Any]]:
    d = db_module or _get_db()
    ensure_wzyp_schema(d)
    cap = max(1, min(200, int(limit or 30)))
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        rows = conn.execute("SELECT * FROM wzyp_sync_logs ORDER BY id DESC LIMIT ?", (cap,)).fetchall()
    return [dict(r) for r in rows]


# ---------- 销售与利润统计聚合 ----------
def get_profit_stats(
    *,
    date_from: str = "",
    date_to: str = "",
    goods_id: int | None = None,
    limit_orders: int = 200,
    db_module=None,
) -> dict[str, Any]:
    """基于本地 SQLite 聚合销售与利润统计（KPI、每日趋势、按商品汇总、订单明细与缺失成本统计）。"""
    d = db_module or _get_db()
    ensure_wzyp_schema(d)

    where: list[str] = []
    params: list[Any] = []
    df = str(date_from or "").strip()
    dt = str(date_to or "").strip()
    if df:
        try:
            _date_to_day_start_ts(df)
        except ValueError as exc:
            raise WzypConfigError("date_from 格式必须是 YYYY-MM-DD") from exc
        where.append("order_date >= ?")
        params.append(df)
    if dt:
        try:
            _date_to_day_start_ts(dt)
        except ValueError as exc:
            raise WzypConfigError("date_to 格式必须是 YYYY-MM-DD") from exc
        where.append("order_date <= ?")
        params.append(dt)
    if goods_id is not None and int(goods_id) > 0:
        where.append("goods_id = ?")
        params.append(int(goods_id))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        orders = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM wzyp_orders {where_sql} ORDER BY COALESCE(NULLIF(success_time, 0), create_time) DESC, trade_no DESC",
                params,
            ).fetchall()
        ]
        # 账号销售状态分布统计：未上架默认展示活跃（未归档）库存，同时统计全部已上架/已售（含已归档账号）
        status_counts = {
            "unlisted": 0,
            "unlisted_archived": 0,
            "listed": 0,
            "sold": 0,
            "listed_cost_total": 0.0,
        }
        for r in conn.execute(
            f"SELECT archived, {sale_ext.SALE_STATUS_SQL_EXPR} AS st, COUNT(*) AS cnt, "
            "COALESCE(SUM(CAST(json_extract(payload, '$.sale_cost') AS REAL)), 0) AS cost_sum "
            "FROM accounts GROUP BY archived, st"
        ).fetchall():
            st = str(r["st"] or "unlisted")
            is_arch = bool(int(r["archived"] or 0))
            cnt = int(r["cnt"] or 0)
            if st == "unlisted":
                if is_arch:
                    status_counts["unlisted_archived"] += cnt
                else:
                    status_counts["unlisted"] += cnt
            elif st == "listed":
                status_counts["listed"] += cnt
                status_counts["listed_cost_total"] = _round_money(status_counts["listed_cost_total"] + float(r["cost_sum"] or 0))
            elif st == "sold":
                status_counts["sold"] += cnt

        goods_map = {
            int(r["goods_id"]): dict(r)
            for r in conn.execute("SELECT goods_id, name, price, stock_count, default_cost FROM wzyp_goods").fetchall()
        }
        pending_discrepancies = int(
            conn.execute("SELECT COUNT(*) FROM wzyp_discrepancies WHERE status = 'pending'").fetchone()[0]
        )

    completed_orders = 0
    refunded_orders = 0
    refund_pending_orders = 0
    sold_quantity = 0
    gross_sales = 0.0
    total_fee = 0.0
    total_parent_amount = 0.0
    net_income = 0.0
    total_cost = 0.0
    refund_loss = 0.0
    net_profit = 0.0
    missing_cost_orders = 0
    missing_cost_items = 0

    daily_map: dict[str, dict[str, Any]] = {}
    by_goods_map: dict[int, dict[str, Any]] = {}

    for o in orders:
        r_status = int(o.get("remote_status") or 1)
        r_res = str(o.get("refund_resolution") or "")
        odate = str(o.get("order_date") or "") or "未知日期"
        gid = int(o.get("goods_id") or 0)
        gname = str(o.get("goods_name") or (goods_map.get(gid) or {}).get("name") or f"商品#{gid}")

        d_bucket = daily_map.setdefault(odate, {
            "date": odate,
            "orders": 0,
            "quantity": 0,
            "gross_sales": 0.0,
            "fee": 0.0,
            "net_income": 0.0,
            "cost": 0.0,
            "profit": 0.0,
            "refunded": 0,
        })
        g_bucket = by_goods_map.setdefault(gid, {
            "goods_id": gid,
            "goods_name": gname,
            "orders": 0,
            "quantity": 0,
            "gross_sales": 0.0,
            "fee": 0.0,
            "net_income": 0.0,
            "cost": 0.0,
            "profit": 0.0,
            "missing_cost_orders": 0,
            "refunded": 0,
            "stock_count": int((goods_map.get(gid) or {}).get("stock_count") or 0),
            "default_cost": _opt_money((goods_map.get(gid) or {}).get("default_cost")),
        })

        if r_status == 3:
            refunded_orders += 1
            d_bucket["refunded"] += 1
            g_bucket["refunded"] += 1
            if not r_res:
                refund_pending_orders += 1
            elif r_res == "loss":
                loss_c = _round_money(o.get("total_cost"))
                o_miss = int(o.get("missing_cost_count") or 0)
                if o_miss > 0:
                    missing_cost_orders += 1
                    missing_cost_items += o_miss
                    g_bucket["missing_cost_orders"] += 1
                refund_loss = _round_money(refund_loss + loss_c)
                total_cost = _round_money(total_cost + loss_c)
                net_profit = _round_money(net_profit - loss_c)
                d_bucket["cost"] = _round_money(d_bucket["cost"] + loss_c)
                d_bucket["profit"] = _round_money(d_bucket["profit"] - loss_c)
                g_bucket["cost"] = _round_money(g_bucket["cost"] + loss_c)
                g_bucket["profit"] = _round_money(g_bucket["profit"] - loss_c)
            continue

        completed_orders += 1
        qty = int(o.get("quantity") or 0)
        o_gross = _round_money(o.get("total_amount"))
        o_fee = _round_money(o.get("fee"))
        o_parent = _round_money(o.get("parent_amount")) if int(o.get("parent_id") or 0) > 0 else 0.0
        o_net = _round_money(o.get("net_income"))
        o_cost = _round_money(o.get("total_cost"))
        o_profit = _round_money(o.get("profit"))
        o_miss = int(o.get("missing_cost_count") or 0)

        sold_quantity += qty
        gross_sales = _round_money(gross_sales + o_gross)
        total_fee = _round_money(total_fee + o_fee)
        total_parent_amount = _round_money(total_parent_amount + o_parent)
        net_income = _round_money(net_income + o_net)
        total_cost = _round_money(total_cost + o_cost)
        net_profit = _round_money(net_profit + o_profit)
        if o_miss > 0:
            missing_cost_orders += 1
            missing_cost_items += o_miss
            g_bucket["missing_cost_orders"] += 1

        d_bucket["orders"] += 1
        d_bucket["quantity"] += qty
        d_bucket["gross_sales"] = _round_money(d_bucket["gross_sales"] + o_gross)
        d_bucket["fee"] = _round_money(d_bucket["fee"] + o_fee)
        d_bucket["net_income"] = _round_money(d_bucket["net_income"] + o_net)
        d_bucket["cost"] = _round_money(d_bucket["cost"] + o_cost)
        d_bucket["profit"] = _round_money(d_bucket["profit"] + o_profit)

        g_bucket["orders"] += 1
        g_bucket["quantity"] += qty
        g_bucket["gross_sales"] = _round_money(g_bucket["gross_sales"] + o_gross)
        g_bucket["fee"] = _round_money(g_bucket["fee"] + o_fee)
        g_bucket["net_income"] = _round_money(g_bucket["net_income"] + o_net)
        g_bucket["cost"] = _round_money(g_bucket["cost"] + o_cost)
        g_bucket["profit"] = _round_money(g_bucket["profit"] + o_profit)

    profit_margin_pct = round((net_profit / net_income) * 100.0, 2) if net_income > 0 else 0.0
    daily = sorted(daily_map.values(), key=lambda x: x["date"])
    by_goods = sorted(by_goods_map.values(), key=lambda x: (-x["net_income"], -x["orders"]))
    for g in by_goods:
        g["margin_pct"] = round((g["profit"] / g["net_income"]) * 100.0, 2) if g["net_income"] > 0 else 0.0

    cap = max(1, min(500, int(limit_orders or 200)))
    recent_orders = []
    for o in orders[:cap]:
        recent_orders.append({
            "trade_no": o["trade_no"],
            "goods_id": o["goods_id"],
            "goods_name": o["goods_name"],
            "quantity": o["quantity"],
            "reissue_sendout": o["reissue_sendout"],
            "total_amount": _round_money(o["total_amount"]),
            "fee": _round_money(o["fee"]),
            "fee_payer": o["fee_payer"],
            "net_income": _round_money(o["net_income"]),
            "total_cost": _round_money(o["total_cost"]),
            "cost_source": o["cost_source"],
            "profit": _round_money(o["profit"]),
            "missing_cost_count": o["missing_cost_count"],
            "remote_status": o["remote_status"],
            "refund_resolution": o["refund_resolution"],
            "order_date": o["order_date"],
            "success_at": _ts_to_iso(o["success_time"] or o["create_time"]),
            "cards_count": o["cards_count"],
            "matched_account_count": o["matched_account_count"],
            "finalized": bool(int(o.get("finalized") or 0)),
        })

    return {
        "range": {"date_from": df, "date_to": dt, "goods_id": goods_id},
        "kpi": {
            "completed_orders": completed_orders,
            "refunded_orders": refunded_orders,
            "refund_pending_orders": refund_pending_orders,
            "sold_quantity": sold_quantity,
            "gross_sales": gross_sales,
            "total_fee": total_fee,
            "total_parent_amount": total_parent_amount,
            "net_income": net_income,
            "total_cost": total_cost,
            "refund_loss": refund_loss,
            "net_profit": net_profit,
            "profit_margin_pct": profit_margin_pct,
            "missing_cost_orders": missing_cost_orders,
            "missing_cost_items": missing_cost_items,
            "pending_discrepancies": pending_discrepancies,
        },
        "inventory": status_counts,
        "daily": daily,
        "by_goods": by_goods,
        "orders": recent_orders,
        "orders_total": len(orders),
    }


# ---------- 后台定时同步守护线程 ----------
def _scheduler_loop() -> None:
    logger.info("[WZYP] 链动小铺定时同步守护线程已启动")
    while not _SCHEDULER_STOP.is_set():
        _SCHEDULER_WAKE.clear()
        enabled = bool(getattr(wzyp_cfg, "WZYP_SYNC_ENABLED", False))
        token = str(getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or "").strip()
        interval_min = max(3, min(1440, int(getattr(wzyp_cfg, "WZYP_SYNC_INTERVAL_MINUTES", 10) or 10)))

        if not enabled or not token or _SCHEDULER_PAUSED_REASON:
            _SCHEDULER_WAKE.wait(timeout=30.0)
            continue

        # 判断距离上次同步是否已达到间隔
        should_run = True
        try:
            st = get_shop_status()
            last_iso = st.get("last_sync_at") or ""
            if last_iso:
                last_dt = datetime.fromisoformat(last_iso)
                now_dt = datetime.now(last_dt.tzinfo) if last_dt.tzinfo else datetime.now()
                elapsed = (now_dt - last_dt).total_seconds()
                remain = (interval_min * 60) - elapsed
                if remain > 1:
                    should_run = False
                    _SCHEDULER_WAKE.wait(timeout=min(remain, 60.0))
        except Exception:
            should_run = True

        if should_run and not _SCHEDULER_STOP.is_set():
            try:
                res = run_sync(trigger="scheduled")
                if not res.get("ok"):
                    logger.warning("[WZYP] 定时同步未成功：%s", res.get("error"))
            except Exception as exc:
                logger.exception("[WZYP] 定时同步异常：%s", exc)
            _SCHEDULER_WAKE.wait(timeout=min(interval_min * 60, 60.0))


def ensure_scheduler_started() -> None:
    global _SCHEDULER_THREAD
    with _SCHEDULER_LOCK:
        if _SCHEDULER_THREAD is not None and _SCHEDULER_THREAD.is_alive():
            return
        _SCHEDULER_STOP.clear()
        t = threading.Thread(target=_scheduler_loop, name="wzyp-shop-sync", daemon=True)
        t.start()
        _SCHEDULER_THREAD = t


# ---------- 扩展挂载入口 ----------
def install_db(db_module) -> None:
    global _INSTALLED_DB, db
    with _INSTALL_LOCK:
        if _INSTALLED_DB:
            return
        d = db_module
        db = d
        orig_ensure_sqlite = d._ensure_sqlite

        @wraps(orig_ensure_sqlite)
        def _ensure_sqlite_with_wzyp() -> None:
            global _SCHEMA_PATH
            active_path = d._active_sqlite_path()
            if d._SQLITE_READY and d._SQLITE_READY_PATH == active_path and _SCHEMA_PATH == active_path:
                return
            with d._SQLITE_LOCK:
                active_path = d._active_sqlite_path()
                was_ready = bool(d._SQLITE_READY and d._SQLITE_READY_PATH == active_path)
                if was_ready and _SCHEMA_PATH == active_path:
                    return
                orig_ensure_sqlite()
                if not was_ready:
                    _SCHEMA_PATH = None
                _ensure_wzyp_schema_locked(d)

        d._ensure_sqlite = _ensure_sqlite_with_wzyp
        _INSTALLED_DB = True


def install_webui(app) -> None:
    install_db(_get_db())
    from webui.wzyp_shop_routes import register_routes

    register_routes(app)
    if (
        not app.config.get("TESTING")
        and "unittest" not in sys.modules
        and bool(getattr(wzyp_cfg, "WZYP_SYNC_ENABLED", False))
    ):
        ensure_scheduler_started()
