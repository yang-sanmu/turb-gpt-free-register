# -*- coding: utf-8 -*-
"""一键提链 / 一条龙 联动链动小铺（wzyp.cn）验活自动上架扩展模块。

遵循 AGENTS.md：独立模块、独立数据表，仅通过 `core/db_perf_ext.py` 与极薄回调接入，
不修改上游 `core/db.py`、`core/live_check_service.py`、`core/plan_check_service.py` 与 `webui/app.py`。

核心流程：
1. 前置过滤：在刷新 AT 之前跳过已上架/已售/已废号/缺密码或 2FA/无法获取取码链接的账号，不浪费查活资源；
2. 先刷新 AT 再上架：复用 `live_check_service` 独立限并发执行刷新 AT + 同会话查套餐；
   - 若勾选「跳过已确认 Plus 且近期查活正常的账号」且满足条件，直接进入上架队列；
   - 若 AT 刷新成功但仅套餐查询失败，后续延时重试优先复用新 AT 直接走 `plan_check_service` 重查套餐，
     仅当套餐接口返回 401 / AT 失效时才重新走登录刷新，避免重复刷 AT 登录；
   - 若刷新 AT 成功但套餐检测为非 Plus（如 free），按配置间隔（默认 60s）用新 AT 自动复查 1 次套餐，
     仍非 Plus 则标记 `not_plus` 不上架；
   - 失败采用递增退避 + 队列调度，不原地高频重试；自动重试耗尽标为 `failed`，支持随时手动一键重试上架。
3. 串行限频上架小铺：独立单线程按商品/成本聚合推送 `wzyp_shop_ext.execute_auto_list`，
   小批量采用关键词精准反查卡密 ID；遇 Token 失效或风控限频立即自动暂停熔断。
4. 成本快照：设置本批成本时写入账号 `sale_cost` 与 `wzyp_listings.unit_cost`；
   留空（None）时在上架那一刻读取商品当前默认成本并固化写入（修改前上架按旧成本，新上架按新成本，不改历史利润）。
5. 一条龙流式自动上架：开启预设后，一条龙每确认到账一个账号即异步入队（可配初始缓冲延时如 10s），
   无需等待整批完成。
"""
from __future__ import annotations

import atexit
from concurrent.futures import Future
from contextlib import closing, nullcontext
from datetime import datetime
from functools import wraps
import json
import logging
from pathlib import Path
import random
import sys
import threading
import time
from typing import Any

from config import wzyp_shop as wzyp_cfg
from core import account_sale_status_ext as sale_ext
from core import paid_date_filter_ext as paid_ext
from core import plan_confirm_email_ext as plan_mail_ext
from core import wzyp_shop_ext as shop_ext
from core.wzyp_client import WzypAuthError, WzypConfigError, WzypError, WzypRateLimitError

logger = logging.getLogger(__name__)

db: Any = None

SOURCE_EXTRACT_LINK = "extract_link"
SOURCE_ONE_STOP = "one_stop"
VALID_SOURCES = frozenset({SOURCE_EXTRACT_LINK, SOURCE_ONE_STOP})

JOB_MODE_MANUAL = "manual"
JOB_MODE_AUTO_STREAM = "auto_stream"

VERIFY_MODE_REFRESH_AT = "refresh_at"
VERIFY_MODE_DIRECT_PLUS = "direct_plus"
VERIFY_MODE_EMAIL_CONFIRM = "email_confirm"
VALID_VERIFY_MODES = frozenset({
    VERIFY_MODE_REFRESH_AT,
    VERIFY_MODE_DIRECT_PLUS,
    VERIFY_MODE_EMAIL_CONFIRM,
})

PRESET_QUOTA_LABELS: dict[str, str] = {
    "": "",
    "5h_weekly": "5小时+周限",
    "weekly": "周限",
    "5w": "5周限",
}
VALID_PRESET_QUOTA_TYPES = frozenset(PRESET_QUOTA_LABELS.keys())

JOB_STATUS_ACTIVE = "active"
JOB_STATUS_PAUSED = "paused"
JOB_STATUS_COMPLETED = "completed"
JOB_STATUS_STOPPED = "stopped"

ITEM_STATUS_WAITING_DELAY = "waiting_delay"
ITEM_STATUS_QUEUED_REFRESH = "queued_refresh"
ITEM_STATUS_REFRESHING_AT = "refreshing_at"
ITEM_STATUS_QUEUED_EMAIL = "queued_email"
ITEM_STATUS_CHECKING_EMAIL = "checking_email"
ITEM_STATUS_QUEUED_LIST = "queued_list"
ITEM_STATUS_LISTING = "listing"
ITEM_STATUS_LISTED = "listed"
ITEM_STATUS_NOT_PLUS = "not_plus"
ITEM_STATUS_SKIPPED = "skipped"
ITEM_STATUS_FAILED = "failed"

INFLIGHT_ITEM_STATUSES = frozenset({
    ITEM_STATUS_WAITING_DELAY,
    ITEM_STATUS_QUEUED_REFRESH,
    ITEM_STATUS_REFRESHING_AT,
    ITEM_STATUS_QUEUED_EMAIL,
    ITEM_STATUS_CHECKING_EMAIL,
    ITEM_STATUS_QUEUED_LIST,
    ITEM_STATUS_LISTING,
})
_INFLIGHT_SQL = "('waiting_delay','queued_refresh','refreshing_at','queued_email','checking_email','queued_list','listing')"
TERMINAL_ITEM_STATUSES = frozenset({
    ITEM_STATUS_LISTED,
    ITEM_STATUS_NOT_PLUS,
    ITEM_STATUS_SKIPPED,
    ITEM_STATUS_FAILED,
})

ACTION_REFRESH_AT = "refresh_at"
ACTION_RECHECK_PLAN = "recheck_plan"
ACTION_RECHECK_FREE_PLAN = "recheck_free_plan"
ACTION_CONFIRM_EMAIL = "confirm_email"
ACTION_LIST_SHOP = "list_shop"

DEFAULT_REFRESH_WORKERS = 2
MAX_REFRESH_WORKERS = 8
DEFAULT_MAX_RETRIES = 3
MAX_RETRIES_LIMIT = 5
DEFAULT_RETRY_BASE_DELAY_SEC = 30
MAX_RETRY_BASE_DELAY_SEC = 600
DEFAULT_INITIAL_DELAY_SEC = 10
MAX_INITIAL_DELAY_SEC = 300
DEFAULT_FREE_RECHECK_DELAY_SEC = 60
MAX_FREE_RECHECK_DELAY_SEC = 600
DEFAULT_EMAIL_INITIAL_DELAY_SEC = 30
MAX_EMAIL_INITIAL_DELAY_SEC = 600
DEFAULT_EMAIL_RETRY_INTERVAL_SEC = 60
MIN_EMAIL_RETRY_INTERVAL_SEC = 10
MAX_EMAIL_RETRY_INTERVAL_SEC = 600
DEFAULT_EMAIL_MAX_RETRIES = 3
MAX_EMAIL_MAX_RETRIES = 10
RECENT_LIVE_MAX_AGE_HOURS = 24.0
_MAX_RETRY_BACKOFF_CAP_SEC = 600.0
_MAX_BATCH_PUSH_SIZE = 50
_SMALL_BATCH_KEYWORD_LOOKUP_LIMIT = 5

# 调度节流参数（单元测试中可覆写为 0 加速）
DISPATCH_MIN_GAP_SEC = 2.0
SHOP_PUSH_MIN_GAP_SEC = 1.5
RETRY_JITTER_RATIO = 0.15

_UNSET = sale_ext._UNSET

_INSTALL_LOCK = threading.RLock()
_INSTALLED_DB = False
_SCHEMA_PATH: Path | None = None

_WORKER_LOCK = threading.Lock()
_DISPATCH_THREAD: threading.Thread | None = None
_SHOP_THREAD: threading.Thread | None = None
_STOP_EVENT = threading.Event()
_DISPATCH_WAKE = threading.Event()
_SHOP_WAKE = threading.Event()
_ACTIVE_REFRESH_COUNTS: dict[int, int] = {}
_ACTIVE_REFRESH_TOTAL = 0
_LAST_DISPATCH_MONO = 0.0
_LAST_SHOP_PUSH_MONO = 0.0


class _DaemonExecutor:
    """与 ThreadPoolExecutor.submit 接口兼容的 daemon 线程执行器，避免 Ctrl+C 退出阻塞。"""

    def __init__(self, prefix: str = "wzyp-auto-exec") -> None:
        self._prefix = prefix

    def submit(self, fn, /, *args, **kwargs) -> Future:
        fut: Future = Future()

        def _target() -> None:
            if not fut.set_running_or_notify_cancel():
                return
            try:
                res = fn(*args, **kwargs)
            except BaseException as exc:
                fut.set_exception(exc)
            else:
                fut.set_result(res)

        t = threading.Thread(target=_target, name=self._prefix, daemon=True)
        t.start()
        return fut


_LIVE_EXECUTOR = _DaemonExecutor("wzyp-auto-live")
_PLAN_EXECUTOR = _DaemonExecutor("wzyp-auto-plan")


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


def _now_sec() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _now_ts() -> float:
    return time.time()


def _request_shutdown() -> None:
    _STOP_EVENT.set()
    _DISPATCH_WAKE.set()
    _SHOP_WAKE.set()


atexit.register(_request_shutdown)


def _reset_state_for_tests(*, stop_threads: bool = True) -> None:
    """仅供单元测试在切换临时数据库路径时重置本地状态。"""
    global _SCHEMA_PATH, _DISPATCH_THREAD, _SHOP_THREAD
    global _ACTIVE_REFRESH_TOTAL, _LAST_DISPATCH_MONO, _LAST_SHOP_PUSH_MONO
    if stop_threads:
        _STOP_EVENT.set()
        _DISPATCH_WAKE.set()
        _SHOP_WAKE.set()
        with _WORKER_LOCK:
            dt = _DISPATCH_THREAD
            st = _SHOP_THREAD
            _DISPATCH_THREAD = None
            _SHOP_THREAD = None
        for t in (dt, st):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)
        _STOP_EVENT.clear()
        _DISPATCH_WAKE.clear()
        _SHOP_WAKE.clear()
    with _WORKER_LOCK:
        _ACTIVE_REFRESH_COUNTS.clear()
        _ACTIVE_REFRESH_TOTAL = 0
        _LAST_DISPATCH_MONO = 0.0
        _LAST_SHOP_PUSH_MONO = 0.0
    _SCHEMA_PATH = None
    plan_mail_ext._reset_state_for_tests()


def _ensure_schema_locked(db_module) -> None:
    global _SCHEMA_PATH
    active_path = db_module._active_sqlite_path()
    if _SCHEMA_PATH == active_path:
        plan_mail_ext._ensure_schema_locked(db_module)
        return
    with closing(db_module._sqlite_conn()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS wzyp_batch_list_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL,
                source_run_id INTEGER NOT NULL,
                mode TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'active',
                verify_mode TEXT NOT NULL DEFAULT 'refresh_at',
                preset_quota_type TEXT NOT NULL DEFAULT '',
                goods_id INTEGER NOT NULL,
                goods_name TEXT NOT NULL DEFAULT '',
                unit_cost REAL,
                auto_generate_otp INTEGER NOT NULL DEFAULT 1,
                remove_repeat INTEGER NOT NULL DEFAULT 1,
                first_priority INTEGER NOT NULL DEFAULT 0,
                skip_confirmed_plus INTEGER NOT NULL DEFAULT 0,
                refresh_workers INTEGER NOT NULL DEFAULT 2,
                max_retries INTEGER NOT NULL DEFAULT 3,
                retry_base_delay_sec INTEGER NOT NULL DEFAULT 30,
                initial_delay_sec INTEGER NOT NULL DEFAULT 10,
                free_recheck_delay_sec INTEGER NOT NULL DEFAULT 60,
                email_initial_delay_sec INTEGER NOT NULL DEFAULT 30,
                email_retry_interval_sec INTEGER NOT NULL DEFAULT 60,
                email_max_retries INTEGER NOT NULL DEFAULT 3,
                pause_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                UNIQUE(source_type, source_run_id)
            );
            CREATE INDEX IF NOT EXISTS idx_wzyp_batch_list_jobs_status
                ON wzyp_batch_list_jobs(status, id DESC);

            CREATE TABLE IF NOT EXISTS wzyp_batch_list_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                account_id INTEGER NOT NULL,
                email TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued_refresh',
                next_action TEXT NOT NULL DEFAULT 'refresh_at',
                verify_mode TEXT NOT NULL DEFAULT '',
                preset_quota_type TEXT NOT NULL DEFAULT '',
                at_refreshed INTEGER NOT NULL DEFAULT 0,
                free_rechecked INTEGER NOT NULL DEFAULT 0,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL DEFAULT 0,
                confirm_since_ts REAL NOT NULL DEFAULT 0,
                confirm_email_id INTEGER,
                confirm_sub_id TEXT NOT NULL DEFAULT '',
                plan_detected TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                skip_code TEXT NOT NULL DEFAULT '',
                goods_id INTEGER NOT NULL DEFAULT 0,
                goods_name TEXT NOT NULL DEFAULT '',
                unit_cost REAL,
                remote_card_id INTEGER,
                listed_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT NOT NULL DEFAULT '',
                UNIQUE(job_id, account_id)
            );
            CREATE INDEX IF NOT EXISTS idx_wzyp_batch_list_items_job_status
                ON wzyp_batch_list_items(job_id, status, next_attempt_at, id);
            CREATE INDEX IF NOT EXISTS idx_wzyp_batch_list_items_due
                ON wzyp_batch_list_items(status, next_attempt_at, id);
            """
        )
        # 兼容既有数据库增量补齐列
        job_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(wzyp_batch_list_jobs)").fetchall()}
        for col, ddl in (
            ("verify_mode", "TEXT NOT NULL DEFAULT 'refresh_at'"),
            ("preset_quota_type", "TEXT NOT NULL DEFAULT ''"),
            ("email_initial_delay_sec", "INTEGER NOT NULL DEFAULT 30"),
            ("email_retry_interval_sec", "INTEGER NOT NULL DEFAULT 60"),
            ("email_max_retries", "INTEGER NOT NULL DEFAULT 3"),
        ):
            if col not in job_cols:
                conn.execute(f"ALTER TABLE wzyp_batch_list_jobs ADD COLUMN {col} {ddl}")

        item_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(wzyp_batch_list_items)").fetchall()}
        for col, ddl in (
            ("verify_mode", "TEXT NOT NULL DEFAULT ''"),
            ("preset_quota_type", "TEXT NOT NULL DEFAULT ''"),
            ("confirm_since_ts", "REAL NOT NULL DEFAULT 0"),
            ("confirm_email_id", "INTEGER"),
            ("confirm_sub_id", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in item_cols:
                conn.execute(f"ALTER TABLE wzyp_batch_list_items ADD COLUMN {col} {ddl}")
    plan_mail_ext._ensure_schema_locked(db_module)
    _SCHEMA_PATH = active_path


def ensure_schema(db_module=None) -> None:
    d = db_module or _get_db()
    active_path = d._active_sqlite_path()
    if (
        getattr(d, "_SQLITE_READY", False)
        and getattr(d, "_SQLITE_READY_PATH", None) == active_path
        and _SCHEMA_PATH == active_path
    ):
        return
    d._ensure_sqlite()
    shop_ext.ensure_wzyp_schema(d)
    with d._SQLITE_LOCK:
        _ensure_schema_locked(d)


# ---------- 参数校验与工具 ----------
def _parse_bool(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on")
    return bool(raw)


def _parse_int_range(raw: Any, *, name: str, default: int, lower: int, upper: int) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{name} 必须是 {lower}–{upper} 之间的整数")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是 {lower}–{upper} 之间的整数") from exc
    if not lower <= val <= upper:
        raise ValueError(f"{name} 必须在 {lower}–{upper} 之间")
    return val


def _normalize_source_type(raw: Any) -> str:
    st = str(raw or "").strip().lower()
    if st not in VALID_SOURCES:
        raise ValueError("source_type 必须为 extract_link 或 one_stop")
    return st


def _normalize_verify_mode(raw: Any, *, default: str = VERIFY_MODE_REFRESH_AT) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if not isinstance(raw, str):
        raise ValueError("verify_mode 必须为 refresh_at、direct_plus 或 email_confirm")
    vm = raw.strip().lower()
    if vm not in VALID_VERIFY_MODES:
        raise ValueError("verify_mode 必须为 refresh_at、direct_plus 或 email_confirm")
    return vm


def _normalize_preset_quota_type(raw: Any, *, default: str = "") -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError("预选限额类型无效")
    qt = raw.strip().lower()
    if qt in ("", "none", "keep", "unset"):
        return ""
    if qt not in VALID_PRESET_QUOTA_TYPES:
        raise ValueError("预选限额类型仅支持留空、5h_weekly（5小时+周限）、weekly（周限）或 5w（5周限）")
    return qt


def _parse_iso_to_ts(raw: Any) -> float:
    text = str(raw or "").strip()
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return float(dt.timestamp())
    except (ValueError, OSError):
        return 0.0


def _require_wzyp_configured() -> None:
    token = str(getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or "").strip()
    base = str(getattr(wzyp_cfg, "WZYP_BASE_URL", "") or "").strip()
    if not (base and token):
        raise WzypConfigError("尚未配置链动小铺连接凭证，请先在「卡网统计 → 连接配置」完成配置")


def _lookup_local_goods(d, goods_id: int) -> dict[str, Any]:
    goods_list = shop_ext.list_local_goods(db_module=d)
    found = next((g for g in goods_list if int(g.get("goods_id") or 0) == int(goods_id)), None)
    if found is None:
        raise WzypConfigError(f"未找到目标商品 #{goods_id}，请先刷新商品列表")
    return found


def validate_auto_list_options(
    raw: dict[str, Any] | None,
    *,
    source_type: str = SOURCE_ONE_STOP,
    require_configured: bool = True,
    db_module=None,
) -> dict[str, Any]:
    """校验一键上架 / 一条龙自动上架参数；留空 unit_cost 表示上架时按商品当前默认成本固化记录。"""
    if not isinstance(raw, dict):
        raise ValueError("上架配置必须是 JSON 对象")
    st = _normalize_source_type(source_type)
    if require_configured:
        _require_wzyp_configured()

    raw_gid = raw.get("goods_id")
    if raw_gid in (None, "") or isinstance(raw_gid, bool):
        raise ValueError("请选择目标上架商品")
    try:
        gid = int(raw_gid)
    except (TypeError, ValueError) as exc:
        raise ValueError("目标商品 ID 无效") from exc
    if gid <= 0:
        raise ValueError("目标商品 ID 无效")

    d = db_module or _get_db()
    ensure_schema(d)
    goods = _lookup_local_goods(d, gid)

    _, clean_cost = sale_ext._validate_optional_cost(raw.get("unit_cost"), allow_unset=True)
    refresh_workers = _parse_int_range(
        raw.get("refresh_workers"),
        name="刷新 AT 并发数",
        default=DEFAULT_REFRESH_WORKERS,
        lower=1,
        upper=MAX_REFRESH_WORKERS,
    )
    max_retries = _parse_int_range(
        raw.get("max_retries"),
        name="失败自动重试次数",
        default=DEFAULT_MAX_RETRIES,
        lower=0,
        upper=MAX_RETRIES_LIMIT,
    )
    retry_base_delay = _parse_int_range(
        raw.get("retry_base_delay_sec"),
        name="重试基础延时（秒）",
        default=DEFAULT_RETRY_BASE_DELAY_SEC,
        lower=5,
        upper=MAX_RETRY_BASE_DELAY_SEC,
    )
    default_init_delay = DEFAULT_INITIAL_DELAY_SEC if st == SOURCE_ONE_STOP else 0
    initial_delay = _parse_int_range(
        raw.get("initial_delay_sec"),
        name="到账后初始缓冲（秒）",
        default=default_init_delay,
        lower=0,
        upper=MAX_INITIAL_DELAY_SEC,
    )
    free_recheck_delay = _parse_int_range(
        raw.get("free_recheck_delay_sec"),
        name="非 Plus 复查延时（秒）",
        default=DEFAULT_FREE_RECHECK_DELAY_SEC,
        lower=0,
        upper=MAX_FREE_RECHECK_DELAY_SEC,
    )
    verify_mode = _normalize_verify_mode(raw.get("verify_mode"), default=VERIFY_MODE_REFRESH_AT)
    preset_quota_type = _normalize_preset_quota_type(raw.get("preset_quota_type"), default="")
    email_initial_delay = _parse_int_range(
        raw.get("email_initial_delay_sec"),
        name="查邮箱首次延时（秒）",
        default=DEFAULT_EMAIL_INITIAL_DELAY_SEC,
        lower=0,
        upper=MAX_EMAIL_INITIAL_DELAY_SEC,
    )
    email_retry_interval = _parse_int_range(
        raw.get("email_retry_interval_sec"),
        name="查邮箱重试间隔（秒）",
        default=DEFAULT_EMAIL_RETRY_INTERVAL_SEC,
        lower=MIN_EMAIL_RETRY_INTERVAL_SEC,
        upper=MAX_EMAIL_RETRY_INTERVAL_SEC,
    )
    email_max_retries = _parse_int_range(
        raw.get("email_max_retries"),
        name="查邮箱重试次数",
        default=DEFAULT_EMAIL_MAX_RETRIES,
        lower=0,
        upper=MAX_EMAIL_MAX_RETRIES,
    )

    return {
        "goods_id": gid,
        "goods_name": str(goods.get("name") or f"商品#{gid}"),
        "goods_default_cost": goods.get("default_cost"),
        "unit_cost": clean_cost,
        "verify_mode": verify_mode,
        "preset_quota_type": preset_quota_type,
        "preset_quota_label": PRESET_QUOTA_LABELS.get(preset_quota_type, ""),
        "auto_generate_otp": _parse_bool(raw.get("auto_generate_otp"), default=True),
        "remove_repeat": _parse_bool(raw.get("remove_repeat"), default=True),
        "first_priority": _parse_bool(raw.get("first_priority", raw.get("first")), default=False),
        "skip_confirmed_plus": _parse_bool(raw.get("skip_confirmed_plus"), default=False),
        "refresh_workers": refresh_workers,
        "max_retries": max_retries,
        "retry_base_delay_sec": retry_base_delay,
        "initial_delay_sec": initial_delay,
        "free_recheck_delay_sec": free_recheck_delay,
        "email_initial_delay_sec": email_initial_delay,
        "email_retry_interval_sec": email_retry_interval,
        "email_max_retries": email_max_retries,
    }


def _plan_result_needs_relogin(res: dict[str, Any] | None) -> bool:
    """判断套餐查询失败是否明确由 401 / AT 过期或失效引起（仅此时才重新走登录刷新 AT）。"""
    if not isinstance(res, dict):
        return False
    if res.get("needs_live_check") or res.get("token_expired"):
        return True
    if res.get("http_status") == 401:
        return True
    err = str(res.get("error") or "").lower()
    return any(
        k in err
        for k in (
            "http 401",
            "401 unauthorized",
            "at已过期",
            "at 已失效",
            "token 为空",
            "缺少 access_token",
            "invalid_token",
            "token expired",
        )
    )


def _is_recently_live_confirmed_plus(row: dict[str, Any] | None) -> bool:
    """判断是否已确认为 Plus、近期查活正常、未发生套餐核验失败且当前 AT 未过期（供可选跳过重刷 AT 使用）。"""
    if not isinstance(row, dict):
        return False
    if not paid_ext.is_old_rule_paid_account(row):
        return False
    live_st = str(row.get("live_check_status") or "").strip().lower()
    if live_st == "deactivated":
        return False
    if not (bool(row.get("live_check_ok")) or live_st in ("live", "ok", "success")):
        return False
    # 若最近一次套餐核验失败或返回 401/令牌已过期，绝不允许凭历史 Plus 字段跳过重新核验
    plan_st = str(row.get("plan_check_status") or "").strip().lower()
    if plan_st == "failed" or row.get("plan_check_ok") is False:
        return False
    if row.get("plan_check_http_status") == 401 or row.get("token_expired") is True:
        return False
    checked_raw = str(row.get("live_checked_at") or row.get("live_check_completed_at") or "").strip()
    if not checked_raw:
        return False
    try:
        dt = datetime.fromisoformat(checked_raw.replace("Z", "+00:00"))
        now_dt = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
        age_sec = (now_dt - dt).total_seconds()
        if age_sec < -300 or age_sec > RECENT_LIVE_MAX_AGE_HOURS * 3600:
            return False
    except ValueError:
        return False
    token = str(row.get("access_token") or "").strip()
    if not token:
        return False
    from core import account_inspection_service
    return not account_inspection_service.token_needs_refresh(token)


def _extract_plan_label(plan_res: dict[str, Any] | None, acc_row: dict[str, Any] | None = None) -> str:
    for src in (plan_res, acc_row):
        if isinstance(src, dict):
            val = str(src.get("current_plan_type") or src.get("plan_type") or "").strip()
            if val:
                return val
    return ""


def _is_confirmed_plus(plan_res: dict[str, Any] | None, acc_row: dict[str, Any] | None = None) -> bool:
    if isinstance(plan_res, dict) and plan_res.get("ok"):
        has_explicit_plan = any(
            plan_res.get(k) not in (None, "")
            for k in ("current_plan_type", "plan_type", "subscription_plan", "has_active_subscription")
        )
        if has_explicit_plan:
            return bool(paid_ext.is_old_rule_paid_account(plan_res))
    elif isinstance(plan_res, dict) and paid_ext.is_old_rule_paid_account(plan_res):
        return True
    if isinstance(acc_row, dict) and paid_ext.is_old_rule_paid_account(acc_row):
        return True
    return False


def _preflight_account_for_list(
    d,
    row: dict[str, Any] | None,
    *,
    auto_generate_otp: bool,
    otp_gateway_ready: bool | None = None,
) -> tuple[bool, str, str, bool]:
    """刷新 AT 之前的前置校验，避免对已上架/已售/已废/缺凭据账号浪费查活资源。

    返回 `(eligible, skip_code, skip_reason, needs_otp_gen)`。
    """
    from core import otp_gateway_ext as gw

    if row is None:
        return False, "not_found", "账号不存在", False
    email = str(row.get("email") or "").strip()
    if not email:
        return False, "missing_email", "缺少邮箱", False

    cur_status = sale_ext.resolve_account_sale_status(row)
    if cur_status == sale_ext.SALE_STATUS_SOLD:
        return False, "already_sold", "账号已是「已售」，跳过上架", False
    if cur_status == sale_ext.SALE_STATUS_LISTED:
        return False, "already_listed", "账号已是「已上架」，跳过重复上架", False

    if str(row.get("live_check_status") or "").strip().lower() == "deactivated":
        return False, "deactivated", "账号已废，跳过刷新 AT 与上架", False

    password = shop_ext._extract_account_password(row, d)
    totp = str(row.get("totp_secret") or "").strip()
    missing: list[str] = []
    if not password:
        missing.append("密码")
    if not totp:
        missing.append("2FA 密钥")
    if missing:
        return False, "missing_credentials", f"缺少{'和'.join(missing)}（跳过刷新 AT 与上架）", False

    otp_info = gw.get_saved_otp_link_info(row)
    otp_url = str(otp_info.get("url") or "").strip()
    otp_expired = bool(otp_info.get("expired"))
    if otp_url and not otp_expired:
        return True, "", "", False

    if not auto_generate_otp:
        return False, "missing_otp_link", "缺少有效取码链接（未勾选自动生成）", False

    gw_ready = bool(gw.get_gateway_status().get("configured")) if otp_gateway_ready is None else bool(otp_gateway_ready)
    if not gw_ready:
        return False, "otp_generate_blocked", "缺少取码链接且未配置 OTP 接码网关", False
    can_gen, _, gen_reason = gw.validate_email_for_gateway(email)
    if not can_gen:
        return False, "otp_generate_blocked", f"无法自动生成取码链接：{gen_reason}", False
    return True, "", "", True


def _resolve_source_succeeded_ids(source_type: str, source_run_id: int) -> list[int]:
    st = _normalize_source_type(source_type)
    rid = int(source_run_id or 0)
    if rid <= 0:
        raise ValueError("来源任务 ID 无效")
    if st == SOURCE_EXTRACT_LINK:
        from core import batch_extract_link_service
        ids = batch_extract_link_service.list_run_account_ids(rid, tab="succeeded")
        if ids is None:
            raise LookupError("一键提链任务不存在")
        return ids
    from core import one_stop_service
    ids = one_stop_service.list_run_account_ids(rid, tab="succeeded")
    if ids is None:
        raise LookupError("一条龙任务不存在")
    return ids


def _source_run_is_active(source_type: str, source_run_id: int) -> bool:
    st = _normalize_source_type(source_type)
    rid = int(source_run_id or 0)
    if rid <= 0:
        return False
    d = _get_db()
    table = "one_stop_runs" if st == SOURCE_ONE_STOP else "batch_extract_link_runs"
    try:
        with _read_ctx(d), closing(d._sqlite_conn()) as conn:
            row = conn.execute(f"SELECT status FROM {table} WHERE id = ?", (rid,)).fetchone()
        return bool(row is not None and str(row["status"] or "").strip().lower() in ("queued", "running"))
    except Exception:
        return False


def _get_extract_link_run_info(d, run_id: int) -> dict[str, Any] | None:
    rid = int(run_id or 0)
    if rid <= 0:
        return None
    try:
        with _read_ctx(d), closing(d._sqlite_conn()) as conn:
            row = conn.execute(
                "SELECT id, status, provider, link_type, created_at FROM batch_extract_link_runs WHERE id = ?",
                (rid,),
            ).fetchone()
        return dict(row) if row is not None else None
    except Exception:
        return None


def _is_extract_link_pix_run(d, run_id: int) -> bool:
    info = _get_extract_link_run_info(d, run_id)
    if info is None:
        return False
    return str(info.get("link_type") or "").strip().lower() == "pix"


def _load_extract_link_item_meta_in_conn(
    conn,
    run_id: int,
    account_ids: list[int],
) -> dict[int, dict[str, Any]]:
    unique_ids = list(dict.fromkeys(int(x) for x in account_ids if int(x or 0) > 0))
    if not unique_ids or int(run_id or 0) <= 0:
        return {}
    found: dict[int, dict[str, Any]] = {}
    for i in range(0, len(unique_ids), 400):
        chunk = unique_ids[i:i + 400]
        marks = ",".join("?" for _ in chunk)
        for rec in conn.execute(
            f"""
            SELECT account_id, link_type, long_url, payment_status,
                   payment_status_checked_at, completed_at
            FROM batch_extract_link_items
            WHERE run_id = ? AND status = 'succeeded' AND account_id IN ({marks})
            ORDER BY id DESC
            """,
            [int(run_id), *chunk],
        ).fetchall():
            aid = int(rec["account_id"])
            if aid not in found:
                found[aid] = dict(rec)
    return found


def _load_extract_link_item_meta(d, run_id: int, account_ids: list[int]) -> dict[int, dict[str, Any]]:
    if not account_ids or int(run_id or 0) <= 0:
        return {}
    try:
        with _read_ctx(d), closing(d._sqlite_conn()) as conn:
            return _load_extract_link_item_meta_in_conn(conn, run_id, account_ids)
    except Exception:
        return {}


def _is_extract_link_pix_paid(meta: dict[str, Any] | None) -> tuple[bool, str, str]:
    if not isinstance(meta, dict):
        return False, "payment_not_succeeded", "尚未查到 PIX 支付成功（请先点击「检查支付状态」）"
    lt = str(meta.get("link_type") or "").strip().lower()
    if lt != "pix":
        return False, "not_pix_link", "非 PIX 提链不支持该模式（仅支持 PIX 查支付成功）"
    pay_st = str(meta.get("payment_status") or "").strip().lower()
    if pay_st not in ("succeeded", "paid"):
        return False, "payment_not_succeeded", "尚未查到 PIX 支付成功（请先点击「检查支付状态」）"
    return True, "", ""


def _resolve_confirm_since_ts(
    source_type: str,
    acc_row: dict[str, Any] | None,
    extract_meta: dict[str, Any] | None,
    now_ts: float,
) -> float:
    """计算查邮箱确认的时间起点（UTC epoch）：允许提链/提交后至查支付期间已到达的确认邮件正常命中。"""
    if source_type == SOURCE_EXTRACT_LINK and isinstance(extract_meta, dict):
        # PIX 付款发生在提链生成链接之后、查支付之前，起点取提链完成时间最稳妥
        comp_ts = _parse_iso_to_ts(extract_meta.get("completed_at"))
        if comp_ts > 0:
            return comp_ts
        chk_ts = _parse_iso_to_ts(extract_meta.get("payment_status_checked_at"))
        if chk_ts > 0:
            return chk_ts
        return now_ts

    if isinstance(acc_row, dict):
        paid_ts = _parse_iso_to_ts(acc_row.get("one_stop_paid_at"))
        started_ts = _parse_iso_to_ts(acc_row.get("one_stop_started_at"))
        if started_ts > 0 and paid_ts > 0 and 0 <= (paid_ts - started_ts) <= 24 * 3600:
            return started_ts
        if paid_ts > 0:
            return max(0.0, paid_ts - 300.0)
        if started_ts > 0 and 0 <= (now_ts - started_ts) <= 24 * 3600:
            return started_ts
    return now_ts


def _apply_confirmed_plus_to_account_in_conn(
    conn,
    d,
    account_id: int,
    *,
    source: str,
    preset_quota_type: str = "",
    force_preset_quota: bool = False,
    confirm_meta: dict[str, Any] | None = None,
    now: str = "",
) -> tuple[bool, str]:
    """在写事务内把账号更新为 Plus 并写入可选预选限额类型（绝不伪造 AT 或 plan_check_status）。"""
    aid = int(account_id or 0)
    if aid <= 0:
        return False, "not_found"
    rec = conn.execute("SELECT payload FROM accounts WHERE id = ?", (aid,)).fetchone()
    if rec is None:
        return False, "not_found"
    try:
        payload = json.loads(rec["payload"] or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if str(payload.get("live_check_status") or "").strip().lower() == "deactivated":
        return False, "deactivated"

    ts = now or _now_sec()
    payload["current_plan_type"] = "plus"
    payload["plan_type"] = "plus"
    payload["subscription_plan"] = "chatgptplusplan"
    payload["has_active_subscription"] = True
    payload["plan_confirm_source"] = str(source or "auto_list_direct")
    payload["plan_confirmed_at"] = ts

    if isinstance(confirm_meta, dict):
        if confirm_meta.get("cloudmail_email_id"):
            payload["plan_confirm_email_id"] = int(confirm_meta["cloudmail_email_id"])
        if confirm_meta.get("sub_id"):
            payload["plan_confirm_sub_id"] = str(confirm_meta["sub_id"])
        if confirm_meta.get("received_at_local"):
            payload["plan_confirm_email_at"] = str(confirm_meta["received_at_local"])
        if confirm_meta.get("subject"):
            payload["plan_confirm_email_subject"] = str(confirm_meta["subject"])[:200]

    clean_qt = _normalize_preset_quota_type(preset_quota_type, default="")
    if clean_qt:
        has_real_plus_quota = (
            str(payload.get("quota_check_status") or "").strip().lower() == "success"
            and str(payload.get("quota_plan_type") or "").strip().lower() == "plus"
            and bool(str(payload.get("quota_type") or "").strip())
            and not str(payload.get("quota_preset_source") or "").strip()
        )
        if force_preset_quota or not has_real_plus_quota:
            payload["quota_type"] = clean_qt
            payload["quota_type_label"] = PRESET_QUOTA_LABELS[clean_qt]
            payload["quota_plan_type"] = "plus"
            payload["quota_preset_source"] = str(source or "auto_list_direct")
            payload["quota_preset_at"] = ts

    payload["updated_at"] = ts
    conn.execute(
        "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
        (ts, json.dumps(payload, ensure_ascii=False), aid),
    )
    return True, ""


def _load_accounts_map(d, account_ids: list[int]) -> dict[int, dict[str, Any]]:
    unique_ids = list(dict.fromkeys(int(x) for x in account_ids if int(x or 0) > 0))
    if not unique_ids:
        return {}
    from core import db_perf_ext
    return db_perf_ext.get_accounts_by_ids(d, unique_ids)


# ---------- 预览与创建/更新任务 ----------
def preview_batch_auto_list(
    *,
    source_type: str,
    source_run_id: int,
    account_ids: list[int] | None = None,
    goods_id: int | None = None,
    verify_mode: str = VERIFY_MODE_REFRESH_AT,
    preset_quota_type: str = "",
    auto_generate_otp: bool = True,
    skip_confirmed_plus: bool = False,
    db_module=None,
) -> dict[str, Any]:
    """预览指定提链/一条龙批次可进入上架流水线的账号明细（绝不回显密码/2FA/取码链接）。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    st = _normalize_source_type(source_type)
    rid = int(source_run_id or 0)
    eff_vmode = _normalize_verify_mode(verify_mode, default=VERIFY_MODE_REFRESH_AT)
    eff_quota = _normalize_preset_quota_type(preset_quota_type, default="")
    all_succeeded_ids = _resolve_source_succeeded_ids(st, rid)
    source_is_pix = _is_extract_link_pix_run(d, rid) if st == SOURCE_EXTRACT_LINK else False

    if account_ids is not None:
        clean_req = sale_ext._validate_account_ids(account_ids)
        allowed_set = set(all_succeeded_ids)
        target_ids = [aid for aid in clean_req if aid in allowed_set]
    else:
        target_ids = list(all_succeeded_ids)

    goods_info = None
    if goods_id is not None and int(goods_id or 0) > 0:
        goods_info = next((g for g in shop_ext.list_local_goods(db_module=d) if g["goods_id"] == int(goods_id)), None)

    acc_map = _load_accounts_map(d, target_ids)
    ext_meta_map = _load_extract_link_item_meta(d, rid, target_ids) if st == SOURCE_EXTRACT_LINK else {}
    gw_ready = bool(gw.get_gateway_status().get("configured"))
    cm_ready = plan_mail_ext.cloudmail_configured()

    will_refresh: list[dict[str, Any]] = []
    will_email_confirm: list[dict[str, Any]] = []
    will_fast_list: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    need_otp_count = 0

    for aid in target_ids:
        row = acc_map.get(aid)
        email = str((row or {}).get("email") or "").strip()
        if st == SOURCE_EXTRACT_LINK and eff_vmode in (VERIFY_MODE_DIRECT_PLUS, VERIFY_MODE_EMAIL_CONFIRM):
            paid_ok, paid_code, paid_reason = _is_extract_link_pix_paid(ext_meta_map.get(aid))
            if not paid_ok:
                skipped.append({"id": aid, "email": email, "code": paid_code, "reason": paid_reason})
                continue

        ok, skip_code, skip_reason, needs_otp = _preflight_account_for_list(
            d, row, auto_generate_otp=auto_generate_otp, otp_gateway_ready=gw_ready,
        )
        if not ok:
            skipped.append({"id": aid, "email": email, "code": skip_code, "reason": skip_reason})
            continue
        if needs_otp:
            need_otp_count += 1

        if eff_vmode == VERIFY_MODE_DIRECT_PLUS:
            will_fast_list.append({
                "id": aid,
                "email": email,
                "plan": "plus",
                "needs_otp": needs_otp,
                "reason": "直接标Plus上架",
            })
        elif eff_vmode == VERIFY_MODE_EMAIL_CONFIRM:
            if skip_confirmed_plus and paid_ext.is_old_rule_paid_account(row):
                will_fast_list.append({
                    "id": aid,
                    "email": email,
                    "plan": str((row or {}).get("current_plan_type") or (row or {}).get("plan_type") or "plus"),
                    "needs_otp": needs_otp,
                    "reason": "已Plus直接上架",
                })
            else:
                will_email_confirm.append({
                    "id": aid,
                    "email": email,
                    "plan": str((row or {}).get("current_plan_type") or (row or {}).get("plan_type") or ""),
                    "needs_otp": needs_otp,
                })
        elif skip_confirmed_plus and _is_recently_live_confirmed_plus(row):
            will_fast_list.append({
                "id": aid,
                "email": email,
                "plan": str((row or {}).get("current_plan_type") or (row or {}).get("plan_type") or "plus"),
                "needs_otp": needs_otp,
            })
        else:
            will_refresh.append({
                "id": aid,
                "email": email,
                "plan": str((row or {}).get("current_plan_type") or (row or {}).get("plan_type") or ""),
                "needs_otp": needs_otp,
            })

    existing_job = get_job_by_source(st, rid, include_items=False, db_module=d)
    return {
        "source_type": st,
        "source_run_id": rid,
        "source_is_pix": source_is_pix,
        "verify_mode": eff_vmode,
        "preset_quota_type": eff_quota,
        "preset_quota_label": PRESET_QUOTA_LABELS.get(eff_quota, ""),
        "succeeded_total": len(all_succeeded_ids),
        "requested_count": len(target_ids),
        "eligible_count": len(will_refresh) + len(will_email_confirm) + len(will_fast_list),
        "will_refresh_count": len(will_refresh),
        "will_email_confirm_count": len(will_email_confirm),
        "will_fast_list_count": len(will_fast_list),
        "need_otp_count": need_otp_count,
        "skipped_count": len(skipped),
        "otp_gateway_ready": gw_ready,
        "cloudmail_configured": cm_ready,
        "wzyp_configured": bool(shop_ext.get_shop_status(db_module=d).get("configured")),
        "goods": goods_info,
        "existing_job": existing_job,
        "will_refresh_sample": will_refresh[:200],
        "will_email_confirm_sample": will_email_confirm[:200],
        "will_fast_list_sample": will_fast_list[:200],
        "skipped_sample": skipped[:200],
    }


def _load_accounts_map_in_conn(conn, d, account_ids: list[int]) -> dict[int, dict[str, Any]]:
    unique_ids = list(dict.fromkeys(int(x) for x in account_ids if int(x or 0) > 0))
    if not unique_ids:
        return {}
    found: dict[int, dict[str, Any]] = {}
    for i in range(0, len(unique_ids), 400):
        chunk = unique_ids[i:i + 400]
        marks = ",".join("?" for _ in chunk)
        for rec in conn.execute(
            f"SELECT id, payload FROM accounts WHERE id IN ({marks})",
            chunk,
        ):
            found[int(rec["id"])] = d._decorate_account(json.loads(rec["payload"]))
    return found


def _reconcile_one_stop_succeeded_in_conn(
    conn,
    d,
    *,
    job_id: int,
    run_id: int,
    opts: dict[str, Any],
    otp_gateway_ready: bool,
    now: str,
    now_ts: float,
) -> dict[str, int]:
    """在写事务内补齐一条龙已到账但尚未写入上架明细的账号，消除开启/暂停窗口的遗漏。"""
    succ_rows = conn.execute(
        "SELECT account_id FROM one_stop_items WHERE run_id = ? AND status = 'succeeded' ORDER BY id ASC",
        (int(run_id),),
    ).fetchall()
    succ_ids = list(dict.fromkeys(int(r["account_id"]) for r in succ_rows if int(r["account_id"] or 0) > 0))
    if not succ_ids:
        return {"enqueued": 0, "fast_list": 0, "skipped": 0, "already_active": 0, "already_listed": 0}
    existing_ids = {
        int(r[0])
        for r in conn.execute(
            "SELECT account_id FROM wzyp_batch_list_items WHERE job_id = ?",
            (int(job_id),),
        ).fetchall()
    }
    missing_ids = [aid for aid in succ_ids if aid not in existing_ids]
    if not missing_ids:
        return {"enqueued": 0, "fast_list": 0, "skipped": 0, "already_active": 0, "already_listed": 0}
    acc_map = _load_accounts_map_in_conn(conn, d, missing_ids)
    return _enqueue_items_in_conn(
        conn,
        d,
        job_id=job_id,
        source_type=SOURCE_ONE_STOP,
        source_run_id=run_id,
        opts=opts,
        account_ids=missing_ids,
        acc_map=acc_map,
        otp_gateway_ready=otp_gateway_ready,
        apply_initial_delay=False,
        retry_terminal_failures=False,
        now=now,
        now_ts=now_ts,
    )


def _reconcile_extract_link_paid_in_conn(
    conn,
    d,
    *,
    job_id: int,
    run_id: int,
    opts: dict[str, Any],
    otp_gateway_ready: bool,
    now: str,
    now_ts: float,
) -> dict[str, int]:
    """在写事务内补齐 PIX 一键提链已查支付成功但尚未进入上架明细（或此前因未支付被跳过）的账号。"""
    paid_rows = conn.execute(
        """
        SELECT account_id FROM batch_extract_link_items
        WHERE run_id = ? AND status = 'succeeded'
          AND lower(COALESCE(link_type, '')) = 'pix'
          AND lower(COALESCE(payment_status, '')) IN ('succeeded', 'paid')
        ORDER BY id ASC
        """,
        (int(run_id),),
    ).fetchall()
    paid_ids = list(dict.fromkeys(int(r["account_id"]) for r in paid_rows if int(r["account_id"] or 0) > 0))
    if not paid_ids:
        return {"enqueued": 0, "fast_list": 0, "skipped": 0, "already_active": 0, "already_listed": 0}
    existing_map = {
        int(r["account_id"]): (str(r["status"] or ""), str(r["skip_code"] or ""))
        for r in conn.execute(
            "SELECT account_id, status, skip_code FROM wzyp_batch_list_items WHERE job_id = ?",
            (int(job_id),),
        ).fetchall()
    }
    target_ids = [
        aid for aid in paid_ids
        if aid not in existing_map
        or (existing_map[aid][0] == ITEM_STATUS_SKIPPED and existing_map[aid][1] == "payment_not_succeeded")
    ]
    if not target_ids:
        return {"enqueued": 0, "fast_list": 0, "skipped": 0, "already_active": 0, "already_listed": 0}
    acc_map = _load_accounts_map_in_conn(conn, d, target_ids)
    ext_meta_map = _load_extract_link_item_meta_in_conn(conn, run_id, target_ids)
    return _enqueue_items_in_conn(
        conn,
        d,
        job_id=job_id,
        source_type=SOURCE_EXTRACT_LINK,
        source_run_id=run_id,
        opts=opts,
        account_ids=target_ids,
        acc_map=acc_map,
        extract_meta_map=ext_meta_map,
        otp_gateway_ready=otp_gateway_ready,
        apply_initial_delay=False,
        retry_terminal_failures=False,
        promote_payment_pending_skipped=True,
        now=now,
        now_ts=now_ts,
    )


def _upsert_job_in_conn(
    conn,
    *,
    source_type: str,
    source_run_id: int,
    mode: str,
    opts: dict[str, Any],
    now: str,
    update_job_defaults: bool = True,
    activate: bool = True,
) -> int:
    existing = conn.execute(
        "SELECT id, mode, status FROM wzyp_batch_list_jobs WHERE source_type = ? AND source_run_id = ?",
        (source_type, int(source_run_id)),
    ).fetchone()
    eff_vmode = _normalize_verify_mode(opts.get("verify_mode"), default=VERIFY_MODE_REFRESH_AT)
    eff_quota = _normalize_preset_quota_type(opts.get("preset_quota_type"), default="")
    eff_email_init = int(opts.get("email_initial_delay_sec") if opts.get("email_initial_delay_sec") is not None else DEFAULT_EMAIL_INITIAL_DELAY_SEC)
    eff_email_interval = int(opts.get("email_retry_interval_sec") if opts.get("email_retry_interval_sec") is not None else DEFAULT_EMAIL_RETRY_INTERVAL_SEC)
    eff_email_retries = int(opts.get("email_max_retries") if opts.get("email_max_retries") is not None else DEFAULT_EMAIL_MAX_RETRIES)

    if existing is not None:
        job_id = int(existing["id"])
        existing_mode = str(existing["mode"] or JOB_MODE_MANUAL)
        existing_status = str(existing["status"] or "")
        # 已停止的任务不再保留旧的流式订阅，除非本次明确开启 auto_stream
        if mode == JOB_MODE_AUTO_STREAM:
            eff_mode = JOB_MODE_AUTO_STREAM
        elif existing_status == JOB_STATUS_STOPPED:
            eff_mode = JOB_MODE_MANUAL
        else:
            eff_mode = existing_mode

        if update_job_defaults:
            conn.execute(
                """
                UPDATE wzyp_batch_list_jobs
                SET mode = ?, status = ?, verify_mode = ?, preset_quota_type = ?,
                    goods_id = ?, goods_name = ?, unit_cost = ?,
                    auto_generate_otp = ?, remove_repeat = ?, first_priority = ?,
                    skip_confirmed_plus = ?, refresh_workers = ?, max_retries = ?,
                    retry_base_delay_sec = ?, initial_delay_sec = ?, free_recheck_delay_sec = ?,
                    email_initial_delay_sec = ?, email_retry_interval_sec = ?, email_max_retries = ?,
                    pause_reason = '', updated_at = ?, finished_at = ''
                WHERE id = ?
                """,
                (
                    eff_mode,
                    JOB_STATUS_ACTIVE if activate else existing_status,
                    eff_vmode,
                    eff_quota,
                    int(opts["goods_id"]),
                    str(opts["goods_name"]),
                    opts["unit_cost"],
                    int(bool(opts["auto_generate_otp"])),
                    int(bool(opts["remove_repeat"])),
                    int(bool(opts["first_priority"])),
                    int(bool(opts["skip_confirmed_plus"])),
                    int(opts["refresh_workers"]),
                    int(opts["max_retries"]),
                    int(opts["retry_base_delay_sec"]),
                    int(opts["initial_delay_sec"]),
                    int(opts["free_recheck_delay_sec"]),
                    eff_email_init,
                    eff_email_interval,
                    eff_email_retries,
                    now,
                    job_id,
                ),
            )
        elif activate:
            conn.execute(
                """
                UPDATE wzyp_batch_list_jobs
                SET mode = ?, status = ?, pause_reason = '', updated_at = ?, finished_at = ''
                WHERE id = ?
                """,
                (eff_mode, JOB_STATUS_ACTIVE, now, job_id),
            )
        return job_id

    cur = conn.execute(
        """
        INSERT INTO wzyp_batch_list_jobs(
            source_type, source_run_id, mode, status, verify_mode, preset_quota_type,
            goods_id, goods_name, unit_cost,
            auto_generate_otp, remove_repeat, first_priority, skip_confirmed_plus,
            refresh_workers, max_retries, retry_base_delay_sec, initial_delay_sec,
            free_recheck_delay_sec, email_initial_delay_sec, email_retry_interval_sec,
            email_max_retries, pause_reason, created_at, updated_at, finished_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, '')
        """,
        (
            source_type,
            int(source_run_id),
            mode,
            JOB_STATUS_ACTIVE,
            eff_vmode,
            eff_quota,
            int(opts["goods_id"]),
            str(opts["goods_name"]),
            opts["unit_cost"],
            int(bool(opts["auto_generate_otp"])),
            int(bool(opts["remove_repeat"])),
            int(bool(opts["first_priority"])),
            int(bool(opts["skip_confirmed_plus"])),
            int(opts["refresh_workers"]),
            int(opts["max_retries"]),
            int(opts["retry_base_delay_sec"]),
            int(opts["initial_delay_sec"]),
            int(opts["free_recheck_delay_sec"]),
            eff_email_init,
            eff_email_interval,
            eff_email_retries,
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


def _enqueue_items_in_conn(
    conn,
    d,
    *,
    job_id: int,
    source_type: str = SOURCE_ONE_STOP,
    source_run_id: int = 0,
    opts: dict[str, Any],
    account_ids: list[int],
    acc_map: dict[int, dict[str, Any]],
    extract_meta_map: dict[int, dict[str, Any]] | None = None,
    otp_gateway_ready: bool,
    apply_initial_delay: bool,
    retry_terminal_failures: bool,
    preserve_item_goods: bool = False,
    preserve_item_cost: bool = False,
    override_verify_mode: str | None = None,
    force_preset_quota: bool = False,
    promote_payment_pending_skipped: bool = False,
    enforce_extract_pix_paid: bool = True,
    plus_confirm_source: str = "auto_list_direct",
    now: str,
    now_ts: float,
) -> dict[str, int]:
    """将目标账号幂等写入 wzyp_batch_list_items；已 listed 或进行中的不重复重置。"""
    stats = {"enqueued": 0, "fast_list": 0, "skipped": 0, "already_active": 0, "already_listed": 0}
    if not account_ids:
        return stats

    existing_rows = {
        int(r["account_id"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM wzyp_batch_list_items WHERE job_id = ? AND account_id IN (SELECT value FROM json_each(?))",
            (int(job_id), json.dumps(account_ids)),
        ).fetchall()
    }

    init_delay = int(opts.get("initial_delay_sec") or 0) if apply_initial_delay else 0
    email_init_delay = int(opts.get("email_initial_delay_sec") if opts.get("email_initial_delay_sec") is not None else DEFAULT_EMAIL_INITIAL_DELAY_SEC)
    skip_plus = bool(opts.get("skip_confirmed_plus"))
    auto_gen_otp = bool(opts.get("auto_generate_otp"))
    job_vmode = _normalize_verify_mode(opts.get("verify_mode"), default=VERIFY_MODE_REFRESH_AT)
    eff_override_vmode = _normalize_verify_mode(override_verify_mode) if override_verify_mode else ""
    eff_preset_quota = _normalize_preset_quota_type(opts.get("preset_quota_type"), default="")
    ext_meta = extract_meta_map if extract_meta_map is not None else (
        _load_extract_link_item_meta_in_conn(conn, source_run_id, account_ids)
        if source_type == SOURCE_EXTRACT_LINK and source_run_id > 0
        else {}
    )

    for aid in account_ids:
        prev = existing_rows.get(aid)
        if prev is not None:
            pst = str(prev.get("status") or "")
            psc = str(prev.get("skip_code") or "")
            if pst == ITEM_STATUS_LISTED:
                stats["already_listed"] += 1
                continue
            if pst in INFLIGHT_ITEM_STATUSES:
                stats["already_active"] += 1
                continue
            is_promotable_pay_skip = promote_payment_pending_skipped and pst == ITEM_STATUS_SKIPPED and psc == "payment_not_succeeded"
            if not retry_terminal_failures and not is_promotable_pay_skip and pst in (ITEM_STATUS_FAILED, ITEM_STATUS_NOT_PLUS, ITEM_STATUS_SKIPPED):
                stats["already_active"] += 1
                continue

        has_prev_goods = prev is not None and int(prev.get("goods_id") or 0) > 0
        item_gid = int(prev["goods_id"]) if (preserve_item_goods and has_prev_goods) else int(opts["goods_id"])
        item_gname = str(prev.get("goods_name") or f"商品#{item_gid}") if (preserve_item_goods and has_prev_goods) else str(opts["goods_name"])
        item_cost = prev.get("unit_cost") if (preserve_item_cost and has_prev_goods) else opts["unit_cost"]
        item_vmode = eff_override_vmode or job_vmode
        item_quota = (
            eff_preset_quota
            if force_preset_quota
            else (eff_preset_quota or (str(prev.get("preset_quota_type") or "") if prev is not None else ""))
        )

        row = acc_map.get(aid)
        email = str((row or {}).get("email") or (prev or {}).get("email") or "").strip()
        item_ext_meta = ext_meta.get(aid)

        # 提链来源在直标 Plus / 查邮箱模式下，严格只放行已查到 PIX 支付成功的账号
        if (
            enforce_extract_pix_paid
            and source_type == SOURCE_EXTRACT_LINK
            and item_vmode in (VERIFY_MODE_DIRECT_PLUS, VERIFY_MODE_EMAIL_CONFIRM)
        ):
            paid_ok, paid_code, paid_reason = _is_extract_link_pix_paid(item_ext_meta)
            if not paid_ok:
                stats["skipped"] += 1
                _write_skipped_item_in_conn(
                    conn, prev=prev, job_id=job_id, aid=aid, email=email,
                    item_vmode=item_vmode, item_quota=item_quota,
                    skip_reason=paid_reason, skip_code=paid_code,
                    item_gid=item_gid, item_gname=item_gname, item_cost=item_cost, now=now,
                )
                continue

        ok, skip_code, skip_reason, _ = _preflight_account_for_list(
            d, row, auto_generate_otp=auto_gen_otp, otp_gateway_ready=otp_gateway_ready,
        )
        if not ok:
            stats["skipped"] += 1
            _write_skipped_item_in_conn(
                conn, prev=prev, job_id=job_id, aid=aid, email=email,
                item_vmode=item_vmode, item_quota=item_quota,
                skip_reason=skip_reason, skip_code=skip_code,
                item_gid=item_gid, item_gname=item_gname, item_cost=item_cost, now=now,
            )
            continue

        # 按模式决定初始状态与动作
        next_status = ITEM_STATUS_WAITING_DELAY if init_delay > 0 else ITEM_STATUS_QUEUED_REFRESH
        next_action = ACTION_REFRESH_AT
        next_at = (now_ts + init_delay) if init_delay > 0 else 0.0
        at_refreshed = 0
        free_rechecked = 0
        confirm_since_ts = _resolve_confirm_since_ts(source_type, row, item_ext_meta, now_ts)
        plan_detected = str((row or {}).get("current_plan_type") or (row or {}).get("plan_type") or "").strip()
        prev_is_failed = prev is not None and str(prev.get("status") or "") == ITEM_STATUS_FAILED

        if item_vmode == VERIFY_MODE_DIRECT_PLUS:
            applied_ok, apply_err = _apply_confirmed_plus_to_account_in_conn(
                conn,
                d,
                aid,
                source=plus_confirm_source,
                preset_quota_type=item_quota,
                force_preset_quota=force_preset_quota,
                now=now,
            )
            if not applied_ok:
                stats["skipped"] += 1
                _write_skipped_item_in_conn(
                    conn, prev=prev, job_id=job_id, aid=aid, email=email,
                    item_vmode=item_vmode, item_quota=item_quota,
                    skip_reason="账号已废，不予标记 Plus 或上架" if apply_err == "deactivated" else "账号不存在",
                    skip_code=apply_err or "not_found",
                    item_gid=item_gid, item_gname=item_gname, item_cost=item_cost, now=now,
                )
                continue
            next_status = ITEM_STATUS_QUEUED_LIST
            next_action = ACTION_LIST_SHOP
            next_at = 0.0
            at_refreshed = 1
            plan_detected = "plus"
            stats["fast_list"] += 1
        elif item_vmode == VERIFY_MODE_EMAIL_CONFIRM:
            prev_action = str((prev or {}).get("next_action") or "")
            if not eff_override_vmode and prev_is_failed and prev_action == ACTION_LIST_SHOP and paid_ext.is_old_rule_paid_account(row):
                # 此前已通过邮件确认变 Plus，仅小铺推送失败 -> 直接重试推送小铺
                next_status = ITEM_STATUS_QUEUED_LIST
                next_action = ACTION_LIST_SHOP
                next_at = 0.0
                at_refreshed = 1
                plan_detected = "plus"
                stats["fast_list"] += 1
            elif not eff_override_vmode and not prev_is_failed and skip_plus and paid_ext.is_old_rule_paid_account(row):
                if item_quota:
                    _apply_confirmed_plus_to_account_in_conn(
                        conn, d, aid, source="auto_list_email", preset_quota_type=item_quota, now=now,
                    )
                next_status = ITEM_STATUS_QUEUED_LIST
                next_action = ACTION_LIST_SHOP
                next_at = 0.0
                at_refreshed = 1
                plan_detected = plan_detected or "plus"
                stats["fast_list"] += 1
            else:
                # 查邮箱确认模式：流式新到账按 email_initial_delay_sec（默认30s）延迟首查；手动触发/重查则立即可查
                eff_delay = email_init_delay if apply_initial_delay else 0
                if eff_delay > 0:
                    next_status = ITEM_STATUS_WAITING_DELAY
                    next_at = now_ts + eff_delay
                else:
                    next_status = ITEM_STATUS_QUEUED_EMAIL
                    next_at = 0.0
                next_action = ACTION_CONFIRM_EMAIL
                at_refreshed = 0
                free_rechecked = 0
        else:
            # 原有模式 0：刷新 AT 验活确认 Plus
            if not eff_override_vmode and prev_is_failed and int(prev.get("at_refreshed") or 0) == 1:
                from core import account_inspection_service
                tok = str((row or {}).get("access_token") or "").strip()
                tok_valid = bool(tok) and not account_inspection_service.token_needs_refresh(tok)
                prev_action = str(prev.get("next_action") or "")
                plan_failed_on_acc = (
                    str((row or {}).get("plan_check_status") or "").strip().lower() == "failed"
                    or (row or {}).get("plan_check_ok") is False
                )
                if prev_action == ACTION_LIST_SHOP and paid_ext.is_old_rule_paid_account(row) and not plan_failed_on_acc:
                    next_status = ITEM_STATUS_QUEUED_LIST
                    next_action = ACTION_LIST_SHOP
                    next_at = 0.0
                    at_refreshed = 1
                    free_rechecked = int(prev.get("free_rechecked") or 0)
                    stats["fast_list"] += 1
                elif prev_action in (ACTION_RECHECK_PLAN, ACTION_RECHECK_FREE_PLAN) and tok_valid:
                    next_status = ITEM_STATUS_QUEUED_REFRESH
                    next_action = prev_action
                    next_at = 0.0
                    at_refreshed = 1
                    free_rechecked = 1 if (prev_action == ACTION_RECHECK_FREE_PLAN or int(prev.get("free_rechecked") or 0) == 1) else 0
            elif not eff_override_vmode and not prev_is_failed and skip_plus and _is_recently_live_confirmed_plus(row):
                next_status = ITEM_STATUS_QUEUED_LIST
                next_action = ACTION_LIST_SHOP
                next_at = 0.0
                at_refreshed = 1
                stats["fast_list"] += 1

        stats["enqueued"] += 1
        if prev is None:
            conn.execute(
                """
                INSERT INTO wzyp_batch_list_items(
                    job_id, account_id, email, status, next_action, verify_mode, preset_quota_type,
                    at_refreshed, free_rechecked, attempt_count, next_attempt_at, confirm_since_ts,
                    plan_detected, last_error, skip_code,
                    goods_id, goods_name, unit_cost, created_at, updated_at, completed_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, '', '', ?, ?, ?, ?, ?, '')
                """,
                (
                    job_id, aid, email, next_status, next_action, item_vmode, item_quota,
                    at_refreshed, free_rechecked, next_at, confirm_since_ts, plan_detected,
                    item_gid, item_gname, item_cost, now, now,
                ),
            )
        else:
            clear_confirm_meta = next_action != ACTION_LIST_SHOP
            conn.execute(
                """
                UPDATE wzyp_batch_list_items
                SET email = ?, status = ?, next_action = ?, verify_mode = ?, preset_quota_type = ?,
                    at_refreshed = ?, free_rechecked = ?, attempt_count = 0, next_attempt_at = ?,
                    confirm_since_ts = ?,
                    confirm_email_id = CASE WHEN ? THEN NULL ELSE confirm_email_id END,
                    confirm_sub_id = CASE WHEN ? THEN '' ELSE confirm_sub_id END,
                    plan_detected = ?, last_error = '',
                    skip_code = '', goods_id = ?, goods_name = ?, unit_cost = ?,
                    updated_at = ?, completed_at = ''
                WHERE id = ?
                """,
                (
                    email, next_status, next_action, item_vmode, item_quota,
                    at_refreshed, free_rechecked, next_at,
                    confirm_since_ts, int(clear_confirm_meta), int(clear_confirm_meta), plan_detected,
                    item_gid, item_gname, item_cost, now,
                    int(prev["id"]),
                ),
            )

    return stats


def _write_skipped_item_in_conn(
    conn,
    *,
    prev: dict[str, Any] | None,
    job_id: int,
    aid: int,
    email: str,
    item_vmode: str,
    item_quota: str,
    skip_reason: str,
    skip_code: str,
    item_gid: int,
    item_gname: str,
    item_cost: Any,
    now: str,
) -> None:
    if prev is None:
        conn.execute(
            """
            INSERT INTO wzyp_batch_list_items(
                job_id, account_id, email, status, next_action, verify_mode, preset_quota_type,
                at_refreshed, free_rechecked, attempt_count, next_attempt_at, plan_detected,
                last_error, skip_code, goods_id, goods_name, unit_cost, created_at, updated_at, completed_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, '', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id, aid, email, ITEM_STATUS_SKIPPED, ACTION_REFRESH_AT, item_vmode, item_quota,
                skip_reason, skip_code, item_gid, item_gname,
                item_cost, now, now, now,
            ),
        )
    else:
        conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET email = ?, status = ?, verify_mode = ?, preset_quota_type = ?,
                last_error = ?, skip_code = ?,
                goods_id = ?, goods_name = ?, unit_cost = ?, updated_at = ?, completed_at = ?
            WHERE id = ?
            """,
            (
                email, ITEM_STATUS_SKIPPED, item_vmode, item_quota,
                skip_reason, skip_code,
                item_gid, item_gname, item_cost, now, now,
                int(prev["id"]),
            ),
        )


def _job_opts_from_row(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "goods_id": int(job["goods_id"]),
        "goods_name": str(job.get("goods_name") or ""),
        "unit_cost": job.get("unit_cost"),
        "verify_mode": _normalize_verify_mode(job.get("verify_mode"), default=VERIFY_MODE_REFRESH_AT),
        "preset_quota_type": _normalize_preset_quota_type(job.get("preset_quota_type"), default=""),
        "auto_generate_otp": bool(job.get("auto_generate_otp")),
        "remove_repeat": bool(job.get("remove_repeat")),
        "first_priority": bool(job.get("first_priority")),
        "skip_confirmed_plus": bool(job.get("skip_confirmed_plus")),
        "initial_delay_sec": int(job.get("initial_delay_sec") or 0),
        "email_initial_delay_sec": int(
            job["email_initial_delay_sec"] if job.get("email_initial_delay_sec") is not None else DEFAULT_EMAIL_INITIAL_DELAY_SEC
        ),
        "email_retry_interval_sec": int(
            job["email_retry_interval_sec"] if job.get("email_retry_interval_sec") is not None else DEFAULT_EMAIL_RETRY_INTERVAL_SEC
        ),
        "email_max_retries": int(
            job["email_max_retries"] if job.get("email_max_retries") is not None else DEFAULT_EMAIL_MAX_RETRIES
        ),
    }


def ensure_extract_link_stream_job(
    run_id: int,
    auto_list_options: dict[str, Any],
    *,
    db_module=None,
    start_workers: bool = True,
) -> dict[str, Any]:
    """为 PIX 一键提链任务创建（或更新）自动上架联动任务：查到 PIX 支付成功即自动入队。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    rid = int(run_id)
    run_info = _get_extract_link_run_info(d, rid)
    if run_info is None:
        raise LookupError("一键提链任务不存在")
    if str(run_info.get("link_type") or "").strip().lower() != "pix":
        raise ValueError("一键提链自动上架联动仅支持 PIX 支付方式")

    opts = validate_auto_list_options(
        auto_list_options, source_type=SOURCE_EXTRACT_LINK, require_configured=True, db_module=d,
    )
    now = _now_sec()
    now_ts = _now_ts()
    gw_ready = bool(gw.get_gateway_status().get("configured"))

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        job_id = _upsert_job_in_conn(
            conn,
            source_type=SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            mode=JOB_MODE_AUTO_STREAM,
            opts=opts,
            now=now,
        )
        enq_stats = _reconcile_extract_link_paid_in_conn(
            conn,
            d,
            job_id=job_id,
            run_id=rid,
            opts=opts,
            otp_gateway_ready=gw_ready,
            now=now,
            now_ts=now_ts,
        )
        # 若来源提链已结束且当前尚无待处理的已支付项，先标记 completed（保留 auto_stream 监听，查到支付后自动重新激活）
        if str(run_info.get("status") or "").strip().lower() not in ("queued", "running"):
            inflight = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM wzyp_batch_list_items WHERE job_id = ? AND status IN {_INFLIGHT_SQL}",
                    (job_id,),
                ).fetchone()[0]
            )
            if inflight == 0:
                conn.execute(
                    "UPDATE wzyp_batch_list_jobs SET status = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                    (JOB_STATUS_COMPLETED, now, now, job_id),
                )

    if start_workers and (enq_stats["enqueued"] > 0 or enq_stats["fast_list"] > 0):
        ensure_workers_started()
        _DISPATCH_WAKE.set()
        _SHOP_WAKE.set()
    job = get_job(job_id, include_items=False, db_module=d) or {}
    job["enqueue_stats"] = enq_stats
    return job


def on_extract_link_payment_succeeded(
    run_id: int,
    account_ids: list[int],
    *,
    db_module=None,
) -> int:
    """PIX 查支付确认 payment_status='succeeded' 时的轻量钩子：联动提链自动上架任务立即入队。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    rid = int(run_id or 0)
    clean_ids = list(dict.fromkeys(int(x) for x in (account_ids or []) if int(x or 0) > 0))
    if rid <= 0 or not clean_ids:
        return 0

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        peek = conn.execute(
            "SELECT id, mode, status FROM wzyp_batch_list_jobs WHERE source_type = ? AND source_run_id = ?",
            (SOURCE_EXTRACT_LINK, rid),
        ).fetchone()
    if peek is None:
        return 0
    if str(peek["mode"] or "") != JOB_MODE_AUTO_STREAM or str(peek["status"] or "") == JOB_STATUS_STOPPED:
        return 0

    acc_map = _load_accounts_map(d, clean_ids)
    gw_ready = bool(gw.get_gateway_status().get("configured"))
    now = _now_sec()
    now_ts = _now_ts()

    should_wake = False
    stats: dict[str, int] = {"enqueued": 0, "fast_list": 0}
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        job_row = conn.execute(
            "SELECT * FROM wzyp_batch_list_jobs WHERE source_type = ? AND source_run_id = ?",
            (SOURCE_EXTRACT_LINK, rid),
        ).fetchone()
        if job_row is None:
            return 0
        job = dict(job_row)
        cur_status = str(job.get("status") or "")
        if str(job.get("mode") or "") != JOB_MODE_AUTO_STREAM or cur_status == JOB_STATUS_STOPPED:
            return 0

        opts = _job_opts_from_row(job)
        ext_meta_map = _load_extract_link_item_meta_in_conn(conn, rid, clean_ids)
        stats = _enqueue_items_in_conn(
            conn,
            d,
            job_id=int(job["id"]),
            source_type=SOURCE_EXTRACT_LINK,
            source_run_id=rid,
            opts=opts,
            account_ids=clean_ids,
            acc_map=acc_map,
            extract_meta_map=ext_meta_map,
            otp_gateway_ready=gw_ready,
            apply_initial_delay=True,
            retry_terminal_failures=False,
            promote_payment_pending_skipped=True,
            now=now,
            now_ts=now_ts,
        )
        if (stats["enqueued"] > 0 or stats["fast_list"] > 0) and cur_status == JOB_STATUS_COMPLETED:
            conn.execute(
                "UPDATE wzyp_batch_list_jobs SET status = ?, finished_at = '', updated_at = ? WHERE id = ?",
                (JOB_STATUS_ACTIVE, now, int(job["id"])),
            )
            cur_status = JOB_STATUS_ACTIVE
        should_wake = (cur_status == JOB_STATUS_ACTIVE) and (stats["enqueued"] > 0 or stats["fast_list"] > 0)

    if should_wake:
        ensure_workers_started()
        _DISPATCH_WAKE.set()
        if stats["fast_list"] > 0:
            _SHOP_WAKE.set()
    return int(stats["enqueued"] or 0)


def ensure_one_stop_stream_job(
    run_id: int,
    auto_list_options: dict[str, Any],
    *,
    db_module=None,
    start_workers: bool = True,
) -> dict[str, Any]:
    """为一条龙任务创建（或更新）流式自动上架任务：成功一个即触发一个，无需等待全部完成。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    opts = validate_auto_list_options(
        auto_list_options, source_type=SOURCE_ONE_STOP, require_configured=True, db_module=d,
    )
    rid = int(run_id)
    # 校验来源任务存在
    _resolve_source_succeeded_ids(SOURCE_ONE_STOP, rid)
    now = _now_sec()
    now_ts = _now_ts()
    gw_ready = bool(gw.get_gateway_status().get("configured"))

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        job_id = _upsert_job_in_conn(
            conn,
            source_type=SOURCE_ONE_STOP,
            source_run_id=rid,
            mode=JOB_MODE_AUTO_STREAM,
            opts=opts,
            now=now,
        )
        # 在同一写事务内读取并补齐已到账账号，杜绝快照读取与 job 创建之间的并发漏单窗口
        enq_stats = _reconcile_one_stop_succeeded_in_conn(
            conn,
            d,
            job_id=job_id,
            run_id=rid,
            opts=opts,
            otp_gateway_ready=gw_ready,
            now=now,
            now_ts=now_ts,
        )

    if start_workers:
        ensure_workers_started()
        _DISPATCH_WAKE.set()
        _SHOP_WAKE.set()
    job = get_job(job_id, include_items=False, db_module=d) or {}
    job["enqueue_stats"] = enq_stats
    return job


def on_one_stop_item_succeeded(run_id: int, account_id: int, *, db_module=None) -> bool:
    """一条龙单账号确认到账时的轻量钩子：流式任务在 active/completed/paused 下均幂等记录到账明细。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    rid = int(run_id or 0)
    aid = int(account_id or 0)
    if rid <= 0 or aid <= 0:
        return False

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        peek = conn.execute(
            "SELECT id, mode, status FROM wzyp_batch_list_jobs WHERE source_type = ? AND source_run_id = ?",
            (SOURCE_ONE_STOP, rid),
        ).fetchone()
    if peek is None:
        return False
    if str(peek["mode"] or "") != JOB_MODE_AUTO_STREAM or str(peek["status"] or "") == JOB_STATUS_STOPPED:
        return False

    acc_map = _load_accounts_map(d, [aid])
    gw_ready = bool(gw.get_gateway_status().get("configured"))
    now = _now_sec()
    now_ts = _now_ts()

    should_wake = False
    stats: dict[str, int] = {"enqueued": 0, "fast_list": 0}
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        # 事务内重新校验最新父任务状态，防止跨越 stop_job 或配置变更
        job_row = conn.execute(
            "SELECT * FROM wzyp_batch_list_jobs WHERE source_type = ? AND source_run_id = ?",
            (SOURCE_ONE_STOP, rid),
        ).fetchone()
        if job_row is None:
            return False
        job = dict(job_row)
        cur_status = str(job.get("status") or "")
        if str(job.get("mode") or "") != JOB_MODE_AUTO_STREAM or cur_status == JOB_STATUS_STOPPED:
            return False

        opts = _job_opts_from_row(job)
        # 若此前因一条龙暂时结束而标为 completed，随后同步/续跑又找回新到账，自动重新激活；
        # 若当前为 paused，则仅幂等入队等待，不擅自解除暂停。
        if cur_status == JOB_STATUS_COMPLETED:
            conn.execute(
                "UPDATE wzyp_batch_list_jobs SET status = ?, finished_at = '', updated_at = ? WHERE id = ?",
                (JOB_STATUS_ACTIVE, now, int(job["id"])),
            )
            cur_status = JOB_STATUS_ACTIVE
        stats = _enqueue_items_in_conn(
            conn,
            d,
            job_id=int(job["id"]),
            source_type=SOURCE_ONE_STOP,
            source_run_id=rid,
            opts=opts,
            account_ids=[aid],
            acc_map=acc_map,
            otp_gateway_ready=gw_ready,
            apply_initial_delay=True,
            retry_terminal_failures=False,
            now=now,
            now_ts=now_ts,
        )
        should_wake = (cur_status == JOB_STATUS_ACTIVE) and (stats["enqueued"] > 0 or stats["fast_list"] > 0)

    if should_wake:
        ensure_workers_started()
        _DISPATCH_WAKE.set()
        if stats["fast_list"] > 0:
            _SHOP_WAKE.set()
    return bool(stats["enqueued"] > 0 or stats["fast_list"] > 0)


def start_batch_auto_list(
    *,
    source_type: str,
    source_run_id: int,
    options: dict[str, Any],
    account_ids: list[int] | None = None,
    mode: str | None = None,
    retry_failed: bool = True,
    db_module=None,
    start_workers: bool = True,
) -> dict[str, Any]:
    """手动触发（或开启联动监听）一键上架小铺：支持刷新AT / 默认Plus直接上架 / 查邮箱确认Plus上架。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    st = _normalize_source_type(source_type)
    rid = int(source_run_id or 0)
    opts = validate_auto_list_options(options, source_type=st, require_configured=True, db_module=d)
    vmode = opts["verify_mode"]

    all_succeeded_ids = _resolve_source_succeeded_ids(st, rid)
    source_is_pix = _is_extract_link_pix_run(d, rid) if st == SOURCE_EXTRACT_LINK else False
    if st == SOURCE_EXTRACT_LINK and vmode in (VERIFY_MODE_DIRECT_PLUS, VERIFY_MODE_EMAIL_CONFIRM) and not source_is_pix:
        raise ValueError("一键提链的「成功默认Plus」与「查邮箱确认Plus」模式仅支持 PIX 提链")

    is_subset = account_ids is not None
    if is_subset:
        clean_req = sale_ext._validate_account_ids(account_ids)
        allowed_set = set(all_succeeded_ids)
        target_ids = [aid for aid in clean_req if aid in allowed_set]
    else:
        target_ids = list(all_succeeded_ids)

    eff_mode = str(mode or "").strip().lower()
    if is_subset:
        # 限定子集/单账号操作绝不允许静默开启整批流式订阅
        eff_mode = JOB_MODE_MANUAL
    else:
        if eff_mode not in (JOB_MODE_MANUAL, JOB_MODE_AUTO_STREAM):
            if st == SOURCE_ONE_STOP and _source_run_is_active(st, rid):
                eff_mode = JOB_MODE_AUTO_STREAM
            elif st == SOURCE_EXTRACT_LINK and source_is_pix and vmode in (VERIFY_MODE_DIRECT_PLUS, VERIFY_MODE_EMAIL_CONFIRM):
                eff_mode = JOB_MODE_AUTO_STREAM
            else:
                eff_mode = JOB_MODE_MANUAL
        if st == SOURCE_EXTRACT_LINK and eff_mode == JOB_MODE_AUTO_STREAM and not source_is_pix:
            eff_mode = JOB_MODE_MANUAL

    if not target_ids and eff_mode != JOB_MODE_AUTO_STREAM:
        raise ValueError("当前范围内暂无可上架的成功账号")

    # PIX 提链在 auto_stream 监听模式下（含刷新AT/直标Plus/查邮箱）均不把未支付链接提前入队，仅补齐已查支付成功项并监听后续查支付
    is_extract_pix_stream_listen = (
        st == SOURCE_EXTRACT_LINK
        and eff_mode == JOB_MODE_AUTO_STREAM
        and not is_subset
    )
    direct_enqueue_ids = [] if is_extract_pix_stream_listen else target_ids
    acc_map = _load_accounts_map(d, direct_enqueue_ids) if direct_enqueue_ids else {}
    gw_ready = bool(gw.get_gateway_status().get("configured"))
    now = _now_sec()
    now_ts = _now_ts()

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        existing_job = conn.execute(
            "SELECT id, mode, status, pause_reason FROM wzyp_batch_list_jobs WHERE source_type = ? AND source_run_id = ?",
            (st, rid),
        ).fetchone()
        if existing_job is not None and is_subset and str(existing_job["status"] or "") == JOB_STATUS_PAUSED:
            reason = str(existing_job["pause_reason"] or "已暂停")
            raise ValueError(f"当前批次上架任务已暂停（{reason}），请先解除原因并点击「继续上架」后再操作")

        # 若已有任务且本次为子集/单账号操作，仅写入该子集明细的商品与成本，不覆盖父任务默认配置
        job_id = _upsert_job_in_conn(
            conn,
            source_type=st,
            source_run_id=rid,
            mode=eff_mode,
            opts=opts,
            now=now,
            update_job_defaults=(not is_subset or existing_job is None),
            activate=True,
        )
        enq_stats = _enqueue_items_in_conn(
            conn,
            d,
            job_id=job_id,
            source_type=st,
            source_run_id=rid,
            opts=opts,
            account_ids=direct_enqueue_ids,
            acc_map=acc_map,
            otp_gateway_ready=gw_ready,
            apply_initial_delay=False,
            retry_terminal_failures=retry_failed,
            promote_payment_pending_skipped=True,
            now=now,
            now_ts=now_ts,
        )
        # 一条龙流式开启时，在写事务内顺手补齐快照后到账的账号，避免并发漏单
        if st == SOURCE_ONE_STOP and eff_mode == JOB_MODE_AUTO_STREAM:
            rec_stats = _reconcile_one_stop_succeeded_in_conn(
                conn,
                d,
                job_id=job_id,
                run_id=rid,
                opts=opts,
                otp_gateway_ready=gw_ready,
                now=now,
                now_ts=now_ts,
            )
            for k in enq_stats:
                enq_stats[k] += rec_stats.get(k, 0)
        elif st == SOURCE_EXTRACT_LINK and eff_mode == JOB_MODE_AUTO_STREAM:
            rec_stats = _reconcile_extract_link_paid_in_conn(
                conn,
                d,
                job_id=job_id,
                run_id=rid,
                opts=opts,
                otp_gateway_ready=gw_ready,
                now=now,
                now_ts=now_ts,
            )
            for k in enq_stats:
                enq_stats[k] += rec_stats.get(k, 0)

        # 若当前无任何在途项且来源任务非活跃（手动任务，或已结束的提链监听等待查支付），安全收口 completed（保留 auto_stream 监听）
        cur_job_mode = str(
            (conn.execute("SELECT mode FROM wzyp_batch_list_jobs WHERE id = ?", (job_id,)).fetchone() or {"mode": eff_mode})["mode"]
        )
        extract_run_active = False
        if st == SOURCE_EXTRACT_LINK and cur_job_mode == JOB_MODE_AUTO_STREAM:
            r_st = conn.execute("SELECT status FROM batch_extract_link_runs WHERE id = ?", (rid,)).fetchone()
            extract_run_active = bool(r_st is not None and str(r_st["status"] or "").strip().lower() in ("queued", "running"))
        should_close_idle = (
            (cur_job_mode == JOB_MODE_MANUAL)
            or (st == SOURCE_EXTRACT_LINK and cur_job_mode == JOB_MODE_AUTO_STREAM and not extract_run_active)
        )
        if should_close_idle and enq_stats["enqueued"] == 0 and enq_stats["fast_list"] == 0:
            inflight = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM wzyp_batch_list_items WHERE job_id = ? AND status IN {_INFLIGHT_SQL}",
                    (job_id,),
                ).fetchone()[0]
            )
            if inflight == 0:
                conn.execute(
                    "UPDATE wzyp_batch_list_jobs SET status = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                    (JOB_STATUS_COMPLETED, now, now, job_id),
                )

    if start_workers and (enq_stats["enqueued"] > 0 or enq_stats["fast_list"] > 0 or (eff_mode == JOB_MODE_AUTO_STREAM and st == SOURCE_ONE_STOP)):
        ensure_workers_started()
        _DISPATCH_WAKE.set()
        _SHOP_WAKE.set()

    return {
        "job": get_job(job_id, include_items=False, db_module=d),
        "enqueue_stats": enq_stats,
    }


def retry_failed_items(
    job_id: int,
    *,
    account_ids: list[int] | None = None,
    include_not_plus: bool = False,
    only_email_failed: bool = False,
    goods_id: int | None = None,
    unit_cost: Any = _UNSET,
    override_verify_mode: str | None = None,
    preset_quota_type: Any = _UNSET,
    db_module=None,
    start_workers: bool = True,
) -> dict[str, Any]:
    """手动一键重试失败项（支持全部失败、单个账号重试、按指定模式切换如转刷AT或重查邮件）。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    _require_wzyp_configured()
    jid = int(job_id or 0)
    if jid <= 0:
        raise ValueError("任务 ID 无效")

    eff_override_vmode = _normalize_verify_mode(override_verify_mode) if override_verify_mode else None
    has_explicit_quota = preset_quota_type is not _UNSET
    clean_explicit_quota = _normalize_preset_quota_type(preset_quota_type, default="") if has_explicit_quota else ""

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        jrow = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
    if jrow is None:
        raise LookupError("批量上架任务不存在")
    job = dict(jrow)
    if str(job.get("status") or "") == JOB_STATUS_PAUSED:
        reason = str(job.get("pause_reason") or "已暂停")
        raise ValueError(f"当前上架任务已暂停（{reason}），请先解除原因并点击「继续上架」后再重试")

    explicit_goods = goods_id is not None and int(goods_id or 0) > 0
    eff_goods_id = int(job["goods_id"])
    eff_goods_name = str(job["goods_name"] or "")
    if explicit_goods:
        g = _lookup_local_goods(d, int(goods_id))
        eff_goods_id = int(g["goods_id"])
        eff_goods_name = str(g.get("name") or f"商品#{eff_goods_id}")

    should_cost, clean_cost = sale_ext._validate_optional_cost(unit_cost, allow_unset=True)
    eff_cost = clean_cost if should_cost else job["unit_cost"]

    is_subset = account_ids is not None
    if is_subset:
        req_ids = sale_ext._validate_account_ids(account_ids)
        source_ids = set(_resolve_source_succeeded_ids(str(job["source_type"]), int(job["source_run_id"])))
        target_ids = [aid for aid in req_ids if aid in source_ids]
        if not target_ids:
            raise ValueError("所选账号不属于该批次的成功账号")
    else:
        statuses = [ITEM_STATUS_FAILED]
        if include_not_plus and not only_email_failed:
            statuses.append(ITEM_STATUS_NOT_PLUS)
        marks = ",".join("?" for _ in statuses)
        extra_sql = " AND (next_action = ? OR skip_code = 'email_confirm_timeout')" if only_email_failed else ""
        params: list[Any] = [jid, *statuses]
        if only_email_failed:
            params.append(ACTION_CONFIRM_EMAIL)
        with _read_ctx(d), closing(d._sqlite_conn()) as conn:
            rows = conn.execute(
                f"SELECT account_id FROM wzyp_batch_list_items WHERE job_id = ? AND status IN ({marks}){extra_sql} ORDER BY id ASC",
                params,
            ).fetchall()
        target_ids = [int(r["account_id"]) for r in rows]

    if not target_ids:
        raise ValueError("当前没有可重试的失败账号")

    acc_map = _load_accounts_map(d, target_ids)
    gw_ready = bool(gw.get_gateway_status().get("configured"))
    now = _now_sec()
    now_ts = _now_ts()

    opts = _job_opts_from_row(job)
    opts["goods_id"] = eff_goods_id
    opts["goods_name"] = eff_goods_name
    opts["unit_cost"] = eff_cost
    opts["initial_delay_sec"] = 0
    if has_explicit_quota:
        opts["preset_quota_type"] = clean_explicit_quota

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        fresh_job = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
        if fresh_job is None:
            raise LookupError("批量上架任务不存在")
        cur_status = str(fresh_job["status"] or "")
        if cur_status == JOB_STATUS_PAUSED:
            reason = str(fresh_job["pause_reason"] or "已暂停")
            raise ValueError(f"当前上架任务已暂停（{reason}），请先解除原因并点击「继续上架」后再重试")

        enq_stats = _enqueue_items_in_conn(
            conn,
            d,
            job_id=jid,
            source_type=str(fresh_job["source_type"]),
            source_run_id=int(fresh_job["source_run_id"]),
            opts=opts,
            account_ids=target_ids,
            acc_map=acc_map,
            otp_gateway_ready=gw_ready,
            apply_initial_delay=False,
            retry_terminal_failures=True,
            preserve_item_goods=(not explicit_goods),
            preserve_item_cost=(not should_cost),
            override_verify_mode=eff_override_vmode,
            force_preset_quota=has_explicit_quota,
            promote_payment_pending_skipped=True,
            now=now,
            now_ts=now_ts,
        )
        if enq_stats["enqueued"] > 0 or enq_stats["fast_list"] > 0:
            next_mode = JOB_MODE_MANUAL if cur_status == JOB_STATUS_STOPPED else str(fresh_job["mode"] or JOB_MODE_MANUAL)
            if not is_subset and (explicit_goods or should_cost):
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_jobs
                    SET mode = ?, status = ?, goods_id = ?, goods_name = ?, unit_cost = ?,
                        pause_reason = '', finished_at = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (next_mode, JOB_STATUS_ACTIVE, eff_goods_id, eff_goods_name, eff_cost, now, jid),
                )
            else:
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_jobs
                    SET mode = ?, status = ?, pause_reason = '', finished_at = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (next_mode, JOB_STATUS_ACTIVE, now, jid),
                )

    if start_workers and (enq_stats["enqueued"] > 0 or enq_stats["fast_list"] > 0):
        ensure_workers_started()
        _DISPATCH_WAKE.set()
        _SHOP_WAKE.set()

    return {
        "job": get_job(jid, include_items=False, db_module=d),
        "enqueue_stats": enq_stats,
        "retried_count": enq_stats["enqueued"],
    }


def confirm_plus_and_list_items(
    job_id: int,
    *,
    account_ids: list[int] | None = None,
    include_not_plus: bool = True,
    preset_quota_type: Any = _UNSET,
    goods_id: int | None = None,
    unit_cost: Any = _UNSET,
    db_module=None,
    start_workers: bool = True,
) -> dict[str, Any]:
    """全模式标配：手动确认 Plus（写入可选预选限额）并跳过刷AT/查邮箱直接推入链动小铺上架队列。"""
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    _require_wzyp_configured()
    jid = int(job_id or 0)
    if jid <= 0:
        raise ValueError("任务 ID 无效")

    has_explicit_quota = preset_quota_type is not _UNSET
    clean_explicit_quota = _normalize_preset_quota_type(preset_quota_type, default="") if has_explicit_quota else ""

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        jrow = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
    if jrow is None:
        raise LookupError("批量上架任务不存在")
    job = dict(jrow)
    if str(job.get("status") or "") == JOB_STATUS_PAUSED:
        reason = str(job.get("pause_reason") or "已暂停")
        raise ValueError(f"当前上架任务已暂停（{reason}），请先解除原因并点击「继续上架」后再操作")

    explicit_goods = goods_id is not None and int(goods_id or 0) > 0
    eff_goods_id = int(job["goods_id"])
    eff_goods_name = str(job["goods_name"] or "")
    if explicit_goods:
        g = _lookup_local_goods(d, int(goods_id))
        eff_goods_id = int(g["goods_id"])
        eff_goods_name = str(g.get("name") or f"商品#{eff_goods_id}")

    should_cost, clean_cost = sale_ext._validate_optional_cost(unit_cost, allow_unset=True)
    eff_cost = clean_cost if should_cost else job["unit_cost"]

    is_subset = account_ids is not None
    if is_subset:
        req_ids = sale_ext._validate_account_ids(account_ids)
        source_ids = set(_resolve_source_succeeded_ids(str(job["source_type"]), int(job["source_run_id"])))
        target_ids = [aid for aid in req_ids if aid in source_ids]
        if not target_ids:
            raise ValueError("所选账号不属于该批次的成功账号")
    else:
        statuses = [ITEM_STATUS_FAILED]
        if include_not_plus:
            statuses.append(ITEM_STATUS_NOT_PLUS)
        marks = ",".join("?" for _ in statuses)
        with _read_ctx(d), closing(d._sqlite_conn()) as conn:
            rows = conn.execute(
                f"SELECT account_id FROM wzyp_batch_list_items WHERE job_id = ? AND status IN ({marks}) ORDER BY id ASC",
                [jid, *statuses],
            ).fetchall()
        target_ids = [int(r["account_id"]) for r in rows]

    if not target_ids:
        raise ValueError("当前没有可手动确认 Plus 上架的失败/非Plus账号")

    acc_map = _load_accounts_map(d, target_ids)
    gw_ready = bool(gw.get_gateway_status().get("configured"))
    now = _now_sec()
    now_ts = _now_ts()

    opts = _job_opts_from_row(job)
    opts["goods_id"] = eff_goods_id
    opts["goods_name"] = eff_goods_name
    opts["unit_cost"] = eff_cost
    opts["initial_delay_sec"] = 0
    if has_explicit_quota:
        opts["preset_quota_type"] = clean_explicit_quota

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        fresh_job = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
        if fresh_job is None:
            raise LookupError("批量上架任务不存在")
        cur_status = str(fresh_job["status"] or "")
        if cur_status == JOB_STATUS_PAUSED:
            reason = str(fresh_job["pause_reason"] or "已暂停")
            raise ValueError(f"当前上架任务已暂停（{reason}），请先解除原因并点击「继续上架」后再操作")

        enq_stats = _enqueue_items_in_conn(
            conn,
            d,
            job_id=jid,
            source_type=str(fresh_job["source_type"]),
            source_run_id=int(fresh_job["source_run_id"]),
            opts=opts,
            account_ids=target_ids,
            acc_map=acc_map,
            otp_gateway_ready=gw_ready,
            apply_initial_delay=False,
            retry_terminal_failures=True,
            preserve_item_goods=(not explicit_goods),
            preserve_item_cost=(not should_cost),
            override_verify_mode=VERIFY_MODE_DIRECT_PLUS,
            force_preset_quota=has_explicit_quota,
            promote_payment_pending_skipped=True,
            enforce_extract_pix_paid=False,
            plus_confirm_source="auto_list_manual_plus",
            now=now,
            now_ts=now_ts,
        )
        if enq_stats["enqueued"] > 0 or enq_stats["fast_list"] > 0:
            next_mode = JOB_MODE_MANUAL if cur_status == JOB_STATUS_STOPPED else str(fresh_job["mode"] or JOB_MODE_MANUAL)
            conn.execute(
                """
                UPDATE wzyp_batch_list_jobs
                SET mode = ?, status = ?, pause_reason = '', finished_at = '', updated_at = ?
                WHERE id = ?
                """,
                (next_mode, JOB_STATUS_ACTIVE, now, jid),
            )

    if start_workers and (enq_stats["enqueued"] > 0 or enq_stats["fast_list"] > 0):
        ensure_workers_started()
        _SHOP_WAKE.set()
        _DISPATCH_WAKE.set()

    return {
        "job": get_job(jid, include_items=False, db_module=d),
        "enqueue_stats": enq_stats,
        "confirmed_count": enq_stats["enqueued"],
    }


def pause_job(job_id: int, *, reason: str = "用户手动暂停", db_module=None) -> dict[str, Any]:
    d = db_module or _get_db()
    ensure_schema(d)
    jid = int(job_id or 0)
    now = _now_sec()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, status FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
        if row is None:
            raise LookupError("批量上架任务不存在")
        conn.execute(
            "UPDATE wzyp_batch_list_jobs SET status = ?, pause_reason = ?, updated_at = ? WHERE id = ?",
            (JOB_STATUS_PAUSED, str(reason or "已暂停")[:300], now, jid),
        )
    return get_job(jid, include_items=False, db_module=d) or {}


def resume_job(job_id: int, *, db_module=None, start_workers: bool = True) -> dict[str, Any]:
    from core import otp_gateway_ext as gw

    d = db_module or _get_db()
    ensure_schema(d)
    _require_wzyp_configured()
    jid = int(job_id or 0)
    now = _now_sec()
    now_ts = _now_ts()
    gw_ready = bool(gw.get_gateway_status().get("configured"))
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
        if row is None:
            raise LookupError("批量上架任务不存在")
        job = dict(row)
        conn.execute(
            "UPDATE wzyp_batch_list_jobs SET status = ?, pause_reason = '', finished_at = '', updated_at = ? WHERE id = ?",
            (JOB_STATUS_ACTIVE, now, jid),
        )
        # 恢复流式任务时，幂等补齐暂停期间可能新到账 / 新查支付成功但尚未入队的账号
        if str(job.get("mode") or "") == JOB_MODE_AUTO_STREAM:
            opts = _job_opts_from_row(job)
            if str(job.get("source_type") or "") == SOURCE_ONE_STOP:
                _reconcile_one_stop_succeeded_in_conn(
                    conn,
                    d,
                    job_id=jid,
                    run_id=int(job["source_run_id"]),
                    opts=opts,
                    otp_gateway_ready=gw_ready,
                    now=now,
                    now_ts=now_ts,
                )
            elif str(job.get("source_type") or "") == SOURCE_EXTRACT_LINK:
                _reconcile_extract_link_paid_in_conn(
                    conn,
                    d,
                    job_id=jid,
                    run_id=int(job["source_run_id"]),
                    opts=opts,
                    otp_gateway_ready=gw_ready,
                    now=now,
                    now_ts=now_ts,
                )
    if start_workers:
        ensure_workers_started()
        _DISPATCH_WAKE.set()
        _SHOP_WAKE.set()
    return get_job(jid, include_items=False, db_module=d) or {}


def stop_job(job_id: int, *, db_module=None) -> dict[str, Any]:
    """停止任务：已上架的不受影响，未开始项标 failed，在途项打停止标记，并取消流式自动订阅。"""
    d = db_module or _get_db()
    ensure_schema(d)
    jid = int(job_id or 0)
    now = _now_sec()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
        if row is None:
            raise LookupError("批量上架任务不存在")
        conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET status = ?, skip_code = '', last_error = '已手动停止自动上架（可随时手动点击重试上架）',
                next_attempt_at = 0, updated_at = ?, completed_at = ?
            WHERE job_id = ? AND status IN ('waiting_delay', 'queued_refresh', 'queued_email', 'queued_list')
            """,
            (ITEM_STATUS_FAILED, now, now, jid),
        )
        # 为当前正在执行的在途项打上独立停止意图，即使随后对其他行点单行重试也不会让旧在途项流入推送队列
        conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET skip_code = 'stop_requested', updated_at = ?
            WHERE job_id = ? AND status IN ('refreshing_at', 'checking_email', 'listing')
            """,
            (now, jid),
        )
        conn.execute(
            "UPDATE wzyp_batch_list_jobs SET mode = ?, status = ?, pause_reason = '', finished_at = ?, updated_at = ? WHERE id = ?",
            (JOB_MODE_MANUAL, JOB_STATUS_STOPPED, now, now, jid),
        )
    return get_job(jid, include_items=False, db_module=d) or {}


# ---------- 查询与 UI 状态透出 ----------
def _format_job_row(conn, row: Any) -> dict[str, Any]:
    job = dict(row)
    jid = int(job["id"])
    counts = {
        "total_count": 0,
        "waiting_delay_count": 0,
        "queued_refresh_count": 0,
        "refreshing_at_count": 0,
        "queued_email_count": 0,
        "checking_email_count": 0,
        "queued_list_count": 0,
        "listing_count": 0,
        "listed_count": 0,
        "not_plus_count": 0,
        "skipped_count": 0,
        "failed_count": 0,
    }
    for cr in conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM wzyp_batch_list_items WHERE job_id = ? GROUP BY status",
        (jid,),
    ).fetchall():
        st = str(cr["status"] or "")
        cnt = int(cr["cnt"] or 0)
        counts["total_count"] += cnt
        key = f"{st}_count"
        if key in counts:
            counts[key] += cnt

    counts["inflight_count"] = (
        counts["waiting_delay_count"]
        + counts["queued_refresh_count"]
        + counts["refreshing_at_count"]
        + counts["queued_email_count"]
        + counts["checking_email_count"]
        + counts["queued_list_count"]
        + counts["listing_count"]
    )
    email_failed_count = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM wzyp_batch_list_items
            WHERE job_id = ? AND status = 'failed'
              AND (next_action = ? OR skip_code = 'email_confirm_timeout')
            """,
            (jid, ACTION_CONFIRM_EMAIL),
        ).fetchone()[0]
    )
    counts["email_failed_count"] = email_failed_count
    counts["confirmable_plus_count"] = counts["failed_count"] + counts["not_plus_count"]

    g_row = conn.execute(
        "SELECT default_cost, price, name FROM wzyp_goods WHERE goods_id = ?",
        (int(job["goods_id"]),),
    ).fetchone()
    goods_default_cost = shop_ext._opt_money(g_row["default_cost"]) if g_row else None
    goods_price = shop_ext._round_money(g_row["price"]) if g_row else 0.0
    goods_name = str(g_row["name"] or job.get("goods_name") or f"商品#{job['goods_id']}") if g_row else str(job.get("goods_name") or "")

    unit_cost = shop_ext._opt_money(job.get("unit_cost"))
    vmode = _normalize_verify_mode(job.get("verify_mode"), default=VERIFY_MODE_REFRESH_AT)
    pquota = _normalize_preset_quota_type(job.get("preset_quota_type"), default="")
    return {
        "id": jid,
        "source_type": str(job["source_type"]),
        "source_run_id": int(job["source_run_id"]),
        "mode": str(job["mode"]),
        "status": str(job["status"]),
        "verify_mode": vmode,
        "preset_quota_type": pquota,
        "preset_quota_label": PRESET_QUOTA_LABELS.get(pquota, ""),
        "goods_id": int(job["goods_id"]),
        "goods_name": goods_name,
        "goods_price": goods_price,
        "goods_default_cost": goods_default_cost,
        "unit_cost": unit_cost,
        "inherit_goods_cost": unit_cost is None,
        "effective_unit_cost": unit_cost if unit_cost is not None else goods_default_cost,
        "auto_generate_otp": bool(job["auto_generate_otp"]),
        "remove_repeat": bool(job["remove_repeat"]),
        "first_priority": bool(job["first_priority"]),
        "skip_confirmed_plus": bool(job["skip_confirmed_plus"]),
        "refresh_workers": int(job["refresh_workers"]),
        "max_retries": int(job["max_retries"]),
        "retry_base_delay_sec": int(job["retry_base_delay_sec"]),
        "initial_delay_sec": int(job["initial_delay_sec"]),
        "free_recheck_delay_sec": int(job["free_recheck_delay_sec"]),
        "email_initial_delay_sec": int(
            job["email_initial_delay_sec"] if job.get("email_initial_delay_sec") is not None else DEFAULT_EMAIL_INITIAL_DELAY_SEC
        ),
        "email_retry_interval_sec": int(
            job["email_retry_interval_sec"] if job.get("email_retry_interval_sec") is not None else DEFAULT_EMAIL_RETRY_INTERVAL_SEC
        ),
        "email_max_retries": int(
            job["email_max_retries"] if job.get("email_max_retries") is not None else DEFAULT_EMAIL_MAX_RETRIES
        ),
        "pause_reason": str(job.get("pause_reason") or ""),
        "created_at": str(job.get("created_at") or ""),
        "updated_at": str(job.get("updated_at") or ""),
        "finished_at": str(job.get("finished_at") or ""),
        **counts,
    }


def _format_item_row(row: Any, *, now_ts: float | None = None) -> dict[str, Any]:
    it = dict(row)
    cur_ts = _now_ts() if now_ts is None else now_ts
    nxt = float(it.get("next_attempt_at") or 0.0)
    wait_sec = max(0, int(round(nxt - cur_ts))) if (it.get("status") == ITEM_STATUS_WAITING_DELAY and nxt > cur_ts) else 0
    return {
        "id": int(it["id"]),
        "job_id": int(it["job_id"]),
        "account_id": int(it["account_id"]),
        "email": str(it.get("email") or ""),
        "status": str(it.get("status") or ""),
        "next_action": str(it.get("next_action") or ""),
        "verify_mode": str(it.get("verify_mode") or ""),
        "preset_quota_type": str(it.get("preset_quota_type") or ""),
        "at_refreshed": bool(it.get("at_refreshed")),
        "free_rechecked": bool(it.get("free_rechecked")),
        "attempt_count": int(it.get("attempt_count") or 0),
        "wait_seconds": wait_sec,
        "confirm_email_id": it.get("confirm_email_id"),
        "confirm_sub_id": str(it.get("confirm_sub_id") or ""),
        "plan_detected": str(it.get("plan_detected") or ""),
        "last_error": str(it.get("last_error") or ""),
        "skip_code": str(it.get("skip_code") or ""),
        "goods_id": int(it.get("goods_id") or 0),
        "goods_name": str(it.get("goods_name") or ""),
        "unit_cost": shop_ext._opt_money(it.get("unit_cost")),
        "remote_card_id": it.get("remote_card_id"),
        "listed_at": str(it.get("listed_at") or ""),
        "updated_at": str(it.get("updated_at") or ""),
        "completed_at": str(it.get("completed_at") or ""),
    }


def get_job(
    job_id: int,
    *,
    include_items: bool = True,
    account_ids: list[int] | None = None,
    db_module=None,
) -> dict[str, Any] | None:
    d = db_module or _get_db()
    ensure_schema(d)
    jid = int(job_id or 0)
    if jid <= 0:
        return None
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        row = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
        if row is None:
            return None
        out = _format_job_row(conn, row)
        if include_items:
            now_ts = _now_ts()
            if account_ids is not None:
                clean_ids = [int(x) for x in account_ids if int(x or 0) > 0]
                if clean_ids:
                    item_rows = conn.execute(
                        "SELECT * FROM wzyp_batch_list_items WHERE job_id = ? AND account_id IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
                        (jid, json.dumps(clean_ids)),
                    ).fetchall()
                else:
                    item_rows = []
            else:
                item_rows = conn.execute(
                    "SELECT * FROM wzyp_batch_list_items WHERE job_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1000",
                    (jid,),
                ).fetchall()
            items = [_format_item_row(r, now_ts=now_ts) for r in item_rows]
            out["items"] = items
            out["items_by_account"] = {str(it["account_id"]): it for it in items}
    return out


def get_job_by_source(
    source_type: str,
    source_run_id: int,
    *,
    include_items: bool = True,
    account_ids: list[int] | None = None,
    db_module=None,
) -> dict[str, Any] | None:
    d = db_module or _get_db()
    ensure_schema(d)
    st = _normalize_source_type(source_type)
    rid = int(source_run_id or 0)
    if rid <= 0:
        return None
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        row = conn.execute(
            "SELECT id FROM wzyp_batch_list_jobs WHERE source_type = ? AND source_run_id = ?",
            (st, rid),
        ).fetchone()
    if row is None:
        return None
    return get_job(int(row["id"]), include_items=include_items, account_ids=account_ids, db_module=d)


def attach_run_detail_fields(
    source_type: str,
    source_run_id: int,
    detail: dict[str, Any],
    *,
    db_module=None,
) -> dict[str, Any]:
    """将批次上架任务摘要与各成功账号的实时上架/销售状态挂到提链或一条龙详情返回体。"""
    if not isinstance(detail, dict):
        return detail
    d = db_module or _get_db()
    ensure_schema(d)
    succeeded = detail.get("succeeded") or []
    acc_ids = [int(it.get("account_id") or 0) for it in succeeded if int(it.get("account_id") or 0) > 0]

    job = get_job_by_source(source_type, source_run_id, include_items=True, account_ids=acc_ids, db_module=d)
    items_by_acc = (job.pop("items_by_account", {}) if isinstance(job, dict) else {}) or {}
    if isinstance(job, dict):
        job.pop("items", None)
    detail["wzyp_list_job"] = job

    # 即使未建批次上架任务，也透出账号当前统一销售状态（listed/sold/unlisted），便于界面展示「已上架/已售」
    if acc_ids:
        sale_map = sale_ext._fetch_compact_sale_status_map(d, acc_ids)
        for it in succeeded:
            aid = int(it.get("account_id") or 0)
            s_info = sale_map.get(aid)
            if s_info:
                it["sale_status"] = s_info.get("sale_status")
                if s_info.get("sale_goods_name"):
                    it["sale_goods_name"] = s_info["sale_goods_name"]
                if s_info.get("sale_goods_id"):
                    it["sale_goods_id"] = s_info["sale_goods_id"]
                if s_info.get("sale_cost") is not None:
                    it["sale_cost"] = s_info["sale_cost"]
            l_item = items_by_acc.get(str(aid))
            if l_item:
                it["wzyp_list_item"] = l_item
    return detail


# ---------- 后台流水线调度：刷新 AT / 查套餐 / 重试 ----------
def _compute_backoff_delay(base_delay_sec: int, attempt_number: int) -> float:
    base = max(1.0, float(base_delay_sec or DEFAULT_RETRY_BASE_DELAY_SEC))
    delay = min(_MAX_RETRY_BACKOFF_CAP_SEC, base * (2 ** max(0, int(attempt_number) - 1)))
    if RETRY_JITTER_RATIO > 0:
        jitter = delay * RETRY_JITTER_RATIO
        delay = max(1.0, delay + random.uniform(-jitter, jitter))
    return round(delay, 2)


def _item_job_is_stopped(conn, item_id: int) -> bool:
    row = conn.execute(
        """
        SELECT j.status, i.skip_code
        FROM wzyp_batch_list_items i
        JOIN wzyp_batch_list_jobs j ON j.id = i.job_id
        WHERE i.id = ?
        """,
        (int(item_id),),
    ).fetchone()
    if row is None:
        return False
    return str(row["status"] or "") == JOB_STATUS_STOPPED or str(row["skip_code"] or "") == "stop_requested"


def _schedule_retry_or_fail_in_db(
    d,
    *,
    item_id: int,
    max_retries: int,
    retry_base_delay_sec: int,
    attempt_count: int,
    next_action: str,
    at_refreshed: int,
    free_rechecked: int,
    plan_detected: str,
    error: str,
) -> str:
    now = _now_sec()
    err_text = str(error or "操作失败")[:500]
    if attempt_count < max_retries:
        next_attempt = attempt_count + 1
        delay = _compute_backoff_delay(retry_base_delay_sec, next_attempt)
        due_ts = _now_ts() + delay
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if _item_job_is_stopped(conn, item_id):
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_items
                    SET status = ?, next_action = ?, at_refreshed = ?, free_rechecked = ?,
                        skip_code = '', next_attempt_at = 0, plan_detected = ?, last_error = ?,
                        updated_at = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (
                        ITEM_STATUS_FAILED, next_action, int(at_refreshed), int(free_rechecked),
                        plan_detected, f"已手动停止自动上架（上次错误：{err_text}）"[:500], now, now, int(item_id),
                    ),
                )
                return ITEM_STATUS_FAILED
            conn.execute(
                """
                UPDATE wzyp_batch_list_items
                SET status = ?, next_action = ?, at_refreshed = ?, free_rechecked = ?,
                    attempt_count = ?, next_attempt_at = ?, plan_detected = ?, last_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    ITEM_STATUS_WAITING_DELAY, next_action, int(at_refreshed), int(free_rechecked),
                    next_attempt, due_ts, plan_detected, err_text, now, int(item_id),
                ),
            )
        _DISPATCH_WAKE.set()
        return ITEM_STATUS_WAITING_DELAY

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET status = ?, next_action = ?, at_refreshed = ?, free_rechecked = ?,
                skip_code = '', next_attempt_at = 0, plan_detected = ?, last_error = ?,
                updated_at = ?, completed_at = ?
            WHERE id = ?
            """,
            (
                ITEM_STATUS_FAILED, next_action, int(at_refreshed), int(free_rechecked),
                plan_detected, err_text, now, now, int(item_id),
            ),
        )
    _DISPATCH_WAKE.set()
    return ITEM_STATUS_FAILED


def _mark_item_terminal_in_db(
    d,
    *,
    item_id: int,
    status: str,
    plan_detected: str = "",
    last_error: str = "",
    skip_code: str = "",
    at_refreshed: int | None = None,
    free_rechecked: int | None = None,
) -> None:
    now = _now_sec()
    sets = [
        "status = ?",
        "next_attempt_at = 0",
        "plan_detected = ?",
        "last_error = ?",
        "skip_code = ?",
        "updated_at = ?",
        "completed_at = ?",
    ]
    params: list[Any] = [status, plan_detected, str(last_error or "")[:500], skip_code, now, now]
    if at_refreshed is not None:
        sets.append("at_refreshed = ?")
        params.append(int(at_refreshed))
    if free_rechecked is not None:
        sets.append("free_rechecked = ?")
        params.append(int(free_rechecked))
    params.append(int(item_id))
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"UPDATE wzyp_batch_list_items SET {', '.join(sets)} WHERE id = ?", params)
    _DISPATCH_WAKE.set()


def _mark_item_queued_list_in_db(
    d,
    *,
    item_id: int,
    plan_detected: str,
    at_refreshed: int = 1,
) -> str:
    now = _now_sec()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if _item_job_is_stopped(conn, item_id):
            conn.execute(
                """
                UPDATE wzyp_batch_list_items
                SET status = ?, next_action = ?, at_refreshed = ?, next_attempt_at = 0,
                    plan_detected = ?, last_error = '已手动停止自动上架（已验 Plus，可直接手动点击一键上架）',
                    skip_code = '', updated_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (ITEM_STATUS_FAILED, ACTION_LIST_SHOP, int(at_refreshed), plan_detected, now, now, int(item_id)),
            )
            return ITEM_STATUS_FAILED
        conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET status = ?, next_action = ?, at_refreshed = ?, next_attempt_at = 0,
                plan_detected = ?, last_error = '', skip_code = '', updated_at = ?
            WHERE id = ?
            """,
            (ITEM_STATUS_QUEUED_LIST, ACTION_LIST_SHOP, int(at_refreshed), plan_detected, now, int(item_id)),
        )
    _SHOP_WAKE.set()
    return ITEM_STATUS_QUEUED_LIST


def _schedule_free_plan_recheck_in_db(
    d,
    *,
    item_id: int,
    delay_sec: int,
    plan_detected: str,
) -> str:
    now = _now_sec()
    due_ts = _now_ts() + max(1, int(delay_sec))
    msg = f"首次检测到套餐为 {plan_detected or 'free'}，将在 {int(delay_sec)} 秒后用新 AT 自动复查 1 次"
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if _item_job_is_stopped(conn, item_id):
            conn.execute(
                """
                UPDATE wzyp_batch_list_items
                SET status = ?, next_action = ?, at_refreshed = 1, free_rechecked = 1,
                    skip_code = '', next_attempt_at = 0, plan_detected = ?,
                    last_error = '已手动停止自动上架（可随时手动点击重试上架）',
                    updated_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (ITEM_STATUS_FAILED, ACTION_RECHECK_FREE_PLAN, plan_detected, now, now, int(item_id)),
            )
            return ITEM_STATUS_FAILED
        conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET status = ?, next_action = ?, at_refreshed = 1, free_rechecked = 1,
                next_attempt_at = ?, plan_detected = ?, last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (ITEM_STATUS_WAITING_DELAY, ACTION_RECHECK_FREE_PLAN, due_ts, plan_detected, msg, now, int(item_id)),
        )
    _DISPATCH_WAKE.set()
    return ITEM_STATUS_WAITING_DELAY


def _run_refresh_step_for_item(job: dict[str, Any], item: dict[str, Any], *, db_module=None) -> str:
    """执行单条账号的刷新 AT 或仅重查套餐步骤（不阻塞主调度循环）。"""
    from core import account_inspection_service, live_check_service, plan_check_service

    d = db_module or _get_db()
    item_id = int(item["id"])
    aid = int(item["account_id"])
    action = str(item.get("next_action") or ACTION_REFRESH_AT)
    attempt_count = int(item.get("attempt_count") or 0)
    at_refreshed = int(item.get("at_refreshed") or 0)
    free_rechecked = int(item.get("free_rechecked") or 0)
    max_retries = int(job.get("max_retries") or 0)
    retry_base = int(job.get("retry_base_delay_sec") or DEFAULT_RETRY_BASE_DELAY_SEC)
    free_delay = int(job.get("free_recheck_delay_sec") or 0)

    acc = d.get_account(aid)
    ok, skip_code, skip_reason, _ = _preflight_account_for_list(
        d, acc, auto_generate_otp=bool(job.get("auto_generate_otp")),
    )
    if not ok:
        _mark_item_terminal_in_db(
            d, item_id=item_id, status=ITEM_STATUS_SKIPPED, last_error=skip_reason, skip_code=skip_code,
        )
        return ITEM_STATUS_SKIPPED

    assert acc is not None
    email = str(acc.get("email") or item.get("email") or "").strip()

    # 仅首次进入完整刷新流程（未进入待重查套餐且尚未发生失败重试）时，才允许按勾选跳过已确认 Plus
    if (
        action == ACTION_REFRESH_AT
        and attempt_count == 0
        and at_refreshed == 0
        and bool(job.get("skip_confirmed_plus"))
        and _is_recently_live_confirmed_plus(acc)
    ):
        plan_lbl = _extract_plan_label(None, acc) or "plus"
        return _mark_item_queued_list_in_db(d, item_id=item_id, plan_detected=plan_lbl, at_refreshed=1)

    # 分支 1：已刷出新 AT，仅重查套餐（失败重试或 60s free 复查）— 绝不重复刷 AT 登录
    if action in (ACTION_RECHECK_PLAN, ACTION_RECHECK_FREE_PLAN):
        token = str(acc.get("access_token") or "").strip()
        if not token or account_inspection_service.token_needs_refresh(token):
            # 本地已过期/缺 AT，回退走重新登录刷新
            action = ACTION_REFRESH_AT
            at_refreshed = 0
        else:
            queued = plan_check_service.enqueue_account_plan_check(
                account_id=aid,
                email=email,
                access_token=token,
                trigger="wzyp_auto_list_plan",
                return_future=True,
                executor=_PLAN_EXECUTOR,
            )
            if not queued.get("accepted"):
                return _schedule_retry_or_fail_in_db(
                    d,
                    item_id=item_id,
                    max_retries=max_retries,
                    retry_base_delay_sec=retry_base,
                    attempt_count=attempt_count,
                    next_action=action,
                    at_refreshed=1,
                    free_rechecked=free_rechecked,
                    plan_detected=str(item.get("plan_detected") or ""),
                    error=str(queued.get("error") or "套餐查询排队繁忙"),
                )
            plan_res = queued["future"].result()
            if isinstance(plan_res, dict) and plan_res.get("ok"):
                latest_acc = d.get_account(aid) or acc
                plan_lbl = _extract_plan_label(plan_res, latest_acc)
                if _is_confirmed_plus(plan_res, latest_acc):
                    return _mark_item_queued_list_in_db(d, item_id=item_id, plan_detected=plan_lbl or "plus", at_refreshed=1)
                # 首次从 plan_retry 查到 free 且尚未做过 60s 复查，再复查 1 次
                if action == ACTION_RECHECK_PLAN and free_rechecked == 0 and free_delay > 0:
                    return _schedule_free_plan_recheck_in_db(d, item_id=item_id, delay_sec=free_delay, plan_detected=plan_lbl)
                _mark_item_terminal_in_db(
                    d,
                    item_id=item_id,
                    status=ITEM_STATUS_NOT_PLUS,
                    plan_detected=plan_lbl,
                    last_error=f"检测套餐为 {plan_lbl or 'free'}（非 Plus，未上架）",
                    at_refreshed=1,
                    free_rechecked=1 if action == ACTION_RECHECK_FREE_PLAN else free_rechecked,
                )
                return ITEM_STATUS_NOT_PLUS

            # 套餐查询失败：仅 401/AT 失效才切回 refresh_at，否则继续用新 AT 延时重查套餐
            err_msg = str((plan_res or {}).get("error") or "套餐查询失败")
            if _plan_result_needs_relogin(plan_res):
                return _schedule_retry_or_fail_in_db(
                    d,
                    item_id=item_id,
                    max_retries=max_retries,
                    retry_base_delay_sec=retry_base,
                    attempt_count=attempt_count,
                    next_action=ACTION_REFRESH_AT,
                    at_refreshed=0,
                    free_rechecked=free_rechecked,
                    plan_detected=str(item.get("plan_detected") or ""),
                    error=f"套餐接口提示 AT 失效，将延时重新刷新 AT：{err_msg}",
                )
            return _schedule_retry_or_fail_in_db(
                d,
                item_id=item_id,
                max_retries=max_retries,
                retry_base_delay_sec=retry_base,
                attempt_count=attempt_count,
                next_action=action,
                at_refreshed=1,
                free_rechecked=free_rechecked,
                plan_detected=str(item.get("plan_detected") or ""),
                error=f"套餐查询失败（保留新 AT，稍后直接重查套餐）：{err_msg}",
            )

    # 分支 2：执行完整刷新 AT + 同会话自动查套餐
    queued = live_check_service.enqueue_account_live_check(
        account_id=aid,
        email=email,
        trigger="wzyp_auto_list",
        return_future=True,
        executor=_LIVE_EXECUTOR,
    )
    if not queued.get("accepted"):
        return _schedule_retry_or_fail_in_db(
            d,
            item_id=item_id,
            max_retries=max_retries,
            retry_base_delay_sec=retry_base,
            attempt_count=attempt_count,
            next_action=ACTION_REFRESH_AT,
            at_refreshed=0,
            free_rechecked=free_rechecked,
            plan_detected=str(item.get("plan_detected") or ""),
            error=str(queued.get("error") or "查活刷新 AT 排队繁忙"),
        )

    live_res = queued["future"].result()
    if not isinstance(live_res, dict):
        live_res = {"ok": False, "status": "failed", "error": "查活未返回有效结果"}

    if str(live_res.get("status") or "").strip().lower() == "deactivated":
        _mark_item_terminal_in_db(
            d,
            item_id=item_id,
            status=ITEM_STATUS_SKIPPED,
            last_error=f"账号已废（{live_res.get('error') or 'deactivated'}），不予上架",
            skip_code="deactivated",
            at_refreshed=0,
        )
        return ITEM_STATUS_SKIPPED

    if not live_res.get("ok"):
        return _schedule_retry_or_fail_in_db(
            d,
            item_id=item_id,
            max_retries=max_retries,
            retry_base_delay_sec=retry_base,
            attempt_count=attempt_count,
            next_action=ACTION_REFRESH_AT,
            at_refreshed=0,
            free_rechecked=free_rechecked,
            plan_detected=str(item.get("plan_detected") or ""),
            error=f"刷新 AT 失败：{live_res.get('error') or '未知错误'}",
        )

    # AT 刷新成功！检查同会话自动查套餐结果
    plan_res = live_res.get("plan_result")
    if isinstance(plan_res, dict) and plan_res.get("ok"):
        latest_acc = d.get_account(aid) or acc
        plan_lbl = _extract_plan_label(plan_res, latest_acc)
        if _is_confirmed_plus(plan_res, latest_acc):
            return _mark_item_queued_list_in_db(d, item_id=item_id, plan_detected=plan_lbl or "plus", at_refreshed=1)
        if free_rechecked == 0 and free_delay > 0:
            return _schedule_free_plan_recheck_in_db(d, item_id=item_id, delay_sec=free_delay, plan_detected=plan_lbl)
        _mark_item_terminal_in_db(
            d,
            item_id=item_id,
            status=ITEM_STATUS_NOT_PLUS,
            plan_detected=plan_lbl,
            last_error=f"检测套餐为 {plan_lbl or 'free'}（非 Plus，未上架）",
            at_refreshed=1,
            free_rechecked=free_rechecked,
        )
        return ITEM_STATUS_NOT_PLUS

    # AT 刷新成功，但仅套餐查询失败 -> 下次延时重试优先直接用新 AT 重查套餐（不重复登录）
    plan_err = str((plan_res or {}).get("error") or "自动查套餐失败") if isinstance(plan_res, dict) else "未返回套餐结果"
    next_act = ACTION_REFRESH_AT if _plan_result_needs_relogin(plan_res) else ACTION_RECHECK_PLAN
    return _schedule_retry_or_fail_in_db(
        d,
        item_id=item_id,
        max_retries=max_retries,
        retry_base_delay_sec=retry_base,
        attempt_count=attempt_count,
        next_action=next_act,
        at_refreshed=0 if next_act == ACTION_REFRESH_AT else 1,
        free_rechecked=free_rechecked,
        plan_detected=str(item.get("plan_detected") or ""),
        error=f"AT 刷新成功，但查套餐失败（稍后优先用新 AT 直接重查）：{plan_err}",
    )


def _promote_due_shop_retries(d) -> int:
    """将已到期的推送小铺延时重试项转入 queued_list 并唤醒串行小铺线程，不占刷新 AT 并发槽。"""
    now_ts = _now_ts()
    now_iso = _now_sec()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET status = ?, next_attempt_at = 0, updated_at = ?
            WHERE status = 'waiting_delay'
              AND next_action = ?
              AND next_attempt_at <= ?
              AND job_id IN (SELECT id FROM wzyp_batch_list_jobs WHERE status = 'active')
            """,
            (ITEM_STATUS_QUEUED_LIST, now_iso, ACTION_LIST_SHOP, now_ts),
        )
        promoted = int(cur.rowcount or 0)
    if promoted > 0:
        _SHOP_WAKE.set()
    return promoted


def _process_due_email_confirm_items(d, *, fetch_emails_fn=None) -> int:
    """批量处理已到期的「查邮箱确认 Plus」明细：所有到期项共享单次 Cloud Mail 增量同步，极省 D1 额度。"""
    from core import otp_gateway_ext as gw

    now_ts = _now_ts()
    now_iso = _now_sec()
    claimed: list[dict[str, Any]] = []
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT i.*,
                   j.auto_generate_otp AS _j_auto_gen_otp,
                   j.preset_quota_type AS _j_preset_quota,
                   j.email_retry_interval_sec AS _j_email_interval,
                   j.email_max_retries AS _j_email_retries
            FROM wzyp_batch_list_items i
            JOIN wzyp_batch_list_jobs j ON j.id = i.job_id
            WHERE j.status = 'active'
              AND i.next_action = ?
              AND (
                  i.status = 'queued_email'
                  OR (i.status = 'waiting_delay' AND i.next_attempt_at <= ?)
              )
            ORDER BY i.next_attempt_at ASC, i.id ASC
            LIMIT 100
            """,
            (ACTION_CONFIRM_EMAIL, now_ts),
        ).fetchall()
        if not rows:
            return 0
        claimed = [dict(r) for r in rows]
        c_ids = [int(r["id"]) for r in claimed]
        conn.execute(
            "UPDATE wzyp_batch_list_items SET status = ?, updated_at = ? WHERE id IN (SELECT value FROM json_each(?))",
            (ITEM_STATUS_CHECKING_EMAIL, now_iso, json.dumps(c_ids)),
        )

    c_ids = [int(r["id"]) for r in claimed]
    try:
        acc_ids = [int(it["account_id"]) for it in claimed]
        acc_map = _load_accounts_map(d, acc_ids)
        gw_ready = bool(gw.get_gateway_status().get("configured"))

        to_skip: list[tuple[dict[str, Any], str, str]] = []
        active_items: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for it in claimed:
            acc = acc_map.get(int(it["account_id"]))
            ok, skip_code, skip_reason, _ = _preflight_account_for_list(
                d, acc, auto_generate_otp=bool(it.get("_j_auto_gen_otp")), otp_gateway_ready=gw_ready,
            )
            if not ok or acc is None:
                to_skip.append((it, skip_code or "not_found", skip_reason or "账号不存在"))
                continue
            active_items.append((it, acc))

        matched_map: dict[int, dict[str, Any]] = {}
        unmatched: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for it, acc in active_items:
            since_ts = float(it.get("confirm_since_ts") or 0.0)
            hit = plan_mail_ext.find_matching_plan_confirm_email(acc, confirm_since_ts=since_ts, db_module=d)
            if hit is not None:
                matched_map[int(it["id"])] = hit
            else:
                unmatched.append((it, acc))

        sync_error = ""
        skipped_cooldown = False
        if unmatched:
            valid_since = [float(it.get("confirm_since_ts") or 0.0) for it, _ in unmatched if float(it.get("confirm_since_ts") or 0.0) > 0]
            min_needed = min(valid_since) if valid_since else now_ts
            try:
                sync_res = plan_mail_ext.sync_plan_confirm_emails(
                    min_needed_ts=min_needed,
                    db_module=d,
                    fetch_emails_fn=fetch_emails_fn,
                )
                skipped_cooldown = bool((sync_res or {}).get("skipped_cooldown"))
            except Exception as exc:
                sync_error = str(exc)[:300]
                logger.warning("[WZYP自动上架] 查邮箱确认同步 Cloud Mail 异常：%s", sync_error)
            else:
                still_unmatched: list[tuple[dict[str, Any], dict[str, Any]]] = []
                for it, acc in unmatched:
                    since_ts = float(it.get("confirm_since_ts") or 0.0)
                    hit = plan_mail_ext.find_matching_plan_confirm_email(acc, confirm_since_ts=since_ts, db_module=d)
                    if hit is not None:
                        matched_map[int(it["id"])] = hit
                    else:
                        still_unmatched.append((it, acc))
                unmatched = still_unmatched

        done_now = _now_sec()
        done_ts = _now_ts()
        promoted_to_shop = 0

        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for it, sc, sr in to_skip:
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_items
                    SET status = ?, skip_code = ?, last_error = ?, next_attempt_at = 0,
                        updated_at = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (ITEM_STATUS_SKIPPED, sc, sr[:500], done_now, done_now, int(it["id"])),
                )

            for it, acc in active_items:
                iid = int(it["id"])
                aid = int(it["account_id"])
                hit = matched_map.get(iid)
                if hit is not None:
                    eff_quota = _normalize_preset_quota_type(
                        it.get("preset_quota_type") or it.get("_j_preset_quota") or "",
                        default="",
                    )
                    applied_ok, apply_err = _apply_confirmed_plus_to_account_in_conn(
                        conn,
                        d,
                        aid,
                        source="auto_list_email",
                        preset_quota_type=eff_quota,
                        confirm_meta=hit,
                        now=done_now,
                    )
                    if not applied_ok:
                        conn.execute(
                            """
                            UPDATE wzyp_batch_list_items
                            SET status = ?, skip_code = ?, last_error = ?, next_attempt_at = 0,
                                updated_at = ?, completed_at = ?
                            WHERE id = ?
                            """,
                            (
                                ITEM_STATUS_SKIPPED,
                                apply_err or "deactivated",
                                "账号已废，不予上架" if apply_err == "deactivated" else "账号不存在",
                                done_now,
                                done_now,
                                iid,
                            ),
                        )
                        continue
                    if _item_job_is_stopped(conn, iid):
                        conn.execute(
                            """
                            UPDATE wzyp_batch_list_items
                            SET status = ?, next_action = ?, at_refreshed = 1,
                                confirm_email_id = ?, confirm_sub_id = ?, plan_detected = 'plus',
                                skip_code = '', next_attempt_at = 0,
                                last_error = '已手动停止自动上架（已收到Plus确认邮件，可直接手动上架）',
                                updated_at = ?, completed_at = ?
                            WHERE id = ?
                            """,
                            (
                                ITEM_STATUS_FAILED,
                                ACTION_LIST_SHOP,
                                int(hit.get("cloudmail_email_id") or 0) or None,
                                str(hit.get("sub_id") or ""),
                                done_now,
                                done_now,
                                iid,
                            ),
                        )
                        continue
                    conn.execute(
                        """
                        UPDATE wzyp_batch_list_items
                        SET status = ?, next_action = ?, at_refreshed = 1,
                            confirm_email_id = ?, confirm_sub_id = ?, plan_detected = 'plus',
                            skip_code = '', last_error = '', next_attempt_at = 0,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            ITEM_STATUS_QUEUED_LIST,
                            ACTION_LIST_SHOP,
                            int(hit.get("cloudmail_email_id") or 0) or None,
                            str(hit.get("sub_id") or ""),
                            done_now,
                            iid,
                        ),
                    )
                    promoted_to_shop += 1
                    continue

                if _item_job_is_stopped(conn, iid):
                    conn.execute(
                        """
                        UPDATE wzyp_batch_list_items
                        SET status = ?, next_action = ?, skip_code = '', next_attempt_at = 0,
                            last_error = '已手动停止自动上架（可随时手动确认Plus或重试）',
                            updated_at = ?, completed_at = ?
                        WHERE id = ?
                        """,
                        (ITEM_STATUS_FAILED, ACTION_CONFIRM_EMAIL, done_now, done_now, iid),
                    )
                    continue

                # 命中同步短冷却（刚同步过 <3s 未实际发远端请求）时不消耗重试次数，短延后立刻真正查询
                if skipped_cooldown and not sync_error:
                    cool_wait = max(1.0, float(getattr(plan_mail_ext, "SYNC_MIN_COOLDOWN_SEC", 3.0) or 3.0))
                    conn.execute(
                        """
                        UPDATE wzyp_batch_list_items
                        SET status = ?, next_action = ?, next_attempt_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (ITEM_STATUS_WAITING_DELAY, ACTION_CONFIRM_EMAIL, done_ts + cool_wait, done_now, iid),
                    )
                    continue

                # 未命中邮件：按 email_retry_interval_sec 与 email_max_retries 调度下一次或收口失败
                attempt_count = int(it.get("attempt_count") or 0)
                max_retries = max(0, int(it["_j_email_retries"] if it.get("_j_email_retries") is not None else DEFAULT_EMAIL_MAX_RETRIES))
                retry_interval = max(
                    MIN_EMAIL_RETRY_INTERVAL_SEC,
                    int(it["_j_email_interval"] if it.get("_j_email_interval") is not None else DEFAULT_EMAIL_RETRY_INTERVAL_SEC),
                )
                total_checks = max_retries + 1
                checked_num = attempt_count + 1

                if attempt_count < max_retries:
                    next_attempt = attempt_count + 1
                    due_ts = done_ts + retry_interval
                    msg = (
                        f"第 {checked_num}/{total_checks} 次查邮箱失败（{sync_error}），{retry_interval} 秒后重试"
                        if sync_error
                        else f"第 {checked_num}/{total_checks} 次查邮箱暂未收到 Plus 确认邮件，{retry_interval} 秒后重试"
                    )
                    conn.execute(
                        """
                        UPDATE wzyp_batch_list_items
                        SET status = ?, next_action = ?, attempt_count = ?, next_attempt_at = ?,
                            last_error = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (ITEM_STATUS_WAITING_DELAY, ACTION_CONFIRM_EMAIL, next_attempt, due_ts, msg[:500], done_now, iid),
                    )
                else:
                    msg = (
                        f"查邮箱确认失败（已查 {checked_num}/{total_checks} 次：{sync_error}），可手动点击「确认Plus上架」或「刷AT上架」"
                        if sync_error
                        else f"未查到 Plus 确认邮件（已查 {checked_num}/{total_checks} 次），可手动点击「确认Plus上架」或「刷AT上架」"
                    )
                    conn.execute(
                        """
                        UPDATE wzyp_batch_list_items
                        SET status = ?, next_action = ?, skip_code = 'email_confirm_timeout',
                            next_attempt_at = 0, last_error = ?, updated_at = ?, completed_at = ?
                        WHERE id = ?
                        """,
                        (ITEM_STATUS_FAILED, ACTION_CONFIRM_EMAIL, msg[:500], done_now, done_now, iid),
                    )
    except Exception:
        # 异常兜底：绝不把已领取的明细卡死在 checking_email 状态
        rollback_now = _now_sec()
        try:
            with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_items
                    SET status = ?, updated_at = ?
                    WHERE status = ? AND id IN (SELECT value FROM json_each(?))
                    """,
                    (ITEM_STATUS_QUEUED_EMAIL, rollback_now, ITEM_STATUS_CHECKING_EMAIL, json.dumps(c_ids)),
                )
        except Exception:
            logger.exception("[WZYP自动上架] 回滚 checking_email 失败")
        raise

    if promoted_to_shop > 0:
        _SHOP_WAKE.set()
    _DISPATCH_WAKE.set()
    return len(claimed)


def _claim_next_due_refresh_item(d) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """按并发上限与到期时间，原子领取一条待刷新 AT / 待复查套餐的账号明细。"""
    global _ACTIVE_REFRESH_TOTAL
    now_ts = _now_ts()
    now_iso = _now_sec()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT i.*, j.refresh_workers AS _j_workers
            FROM wzyp_batch_list_items i
            JOIN wzyp_batch_list_jobs j ON j.id = i.job_id
            WHERE j.status = 'active'
              AND i.next_action NOT IN (?, ?)
              AND (
                  i.status = 'queued_refresh'
                  OR (i.status = 'waiting_delay' AND i.next_attempt_at <= ?)
              )
            ORDER BY
                CASE WHEN i.next_action IN ('recheck_plan', 'recheck_free_plan') THEN 0 ELSE 1 END,
                i.attempt_count ASC,
                i.next_attempt_at ASC,
                i.id ASC
            LIMIT 32
            """,
            (ACTION_LIST_SHOP, ACTION_CONFIRM_EMAIL, now_ts),
        ).fetchall()
        chosen = None
        with _WORKER_LOCK:
            if _ACTIVE_REFRESH_TOTAL >= MAX_REFRESH_WORKERS:
                return None
            for r in rows:
                jid = int(r["job_id"])
                cap = max(1, min(MAX_REFRESH_WORKERS, int(r["_j_workers"] or DEFAULT_REFRESH_WORKERS)))
                if _ACTIVE_REFRESH_COUNTS.get(jid, 0) < cap:
                    chosen = dict(r)
                    _ACTIVE_REFRESH_COUNTS[jid] = _ACTIVE_REFRESH_COUNTS.get(jid, 0) + 1
                    break
            if chosen is None:
                return None
            _ACTIVE_REFRESH_TOTAL += 1

        cur = conn.execute(
            "UPDATE wzyp_batch_list_items SET status = ?, updated_at = ? WHERE id = ? AND status IN ('queued_refresh', 'waiting_delay')",
            (ITEM_STATUS_REFRESHING_AT, now_iso, int(chosen["id"])),
        )
        if int(cur.rowcount or 0) <= 0:
            with _WORKER_LOCK:
                jid = int(chosen["job_id"])
                _ACTIVE_REFRESH_COUNTS[jid] = max(0, _ACTIVE_REFRESH_COUNTS.get(jid, 1) - 1)
                _ACTIVE_REFRESH_TOTAL = max(0, _ACTIVE_REFRESH_TOTAL - 1)
            return None
        job_row = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (int(chosen["job_id"]),)).fetchone()
        if job_row is None:
            with _WORKER_LOCK:
                jid = int(chosen["job_id"])
                _ACTIVE_REFRESH_COUNTS[jid] = max(0, _ACTIVE_REFRESH_COUNTS.get(jid, 1) - 1)
                _ACTIVE_REFRESH_TOTAL = max(0, _ACTIVE_REFRESH_TOTAL - 1)
            return None
        chosen["status"] = ITEM_STATUS_REFRESHING_AT
        return dict(job_row), chosen


def _finalize_completed_jobs(d) -> None:
    """将所有明细已达终态且来源任务已结束的 active 任务收口为 completed。"""
    now = _now_sec()
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        active_jobs = conn.execute(
            "SELECT id, source_type, source_run_id, mode FROM wzyp_batch_list_jobs WHERE status = 'active'"
        ).fetchall()
    if not active_jobs:
        return
    for jrow in active_jobs:
        jid = int(jrow["id"])
        if str(jrow["mode"]) == JOB_MODE_AUTO_STREAM and _source_run_is_active(str(jrow["source_type"]), int(jrow["source_run_id"])):
            continue
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            inflight = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) FROM wzyp_batch_list_items
                    WHERE job_id = ? AND status IN {_INFLIGHT_SQL}
                    """,
                    (jid,),
                ).fetchone()[0]
            )
            if inflight == 0:
                conn.execute(
                    "UPDATE wzyp_batch_list_jobs SET status = ?, finished_at = ?, updated_at = ? WHERE id = ? AND status = 'active'",
                    (JOB_STATUS_COMPLETED, now, now, jid),
                )


def _next_wakeup_timeout(d) -> float:
    """计算距离下一条 waiting_delay 到期项的等待秒数（上限 5s）。"""
    now_ts = _now_ts()
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        row = conn.execute(
            """
            SELECT MIN(i.next_attempt_at) AS min_ts
            FROM wzyp_batch_list_items i
            JOIN wzyp_batch_list_jobs j ON j.id = i.job_id
            WHERE j.status = 'active' AND i.status = 'waiting_delay' AND i.next_attempt_at > 0
            """
        ).fetchone()
    if row is None or row["min_ts"] is None:
        return 5.0
    remain = float(row["min_ts"]) - now_ts
    return max(0.05, min(5.0, remain))


def _dispatch_refresh_worker(d, job: dict[str, Any], item: dict[str, Any]) -> None:
    global _ACTIVE_REFRESH_TOTAL
    jid = int(job["id"])
    item_id = int(item["id"])
    try:
        _run_refresh_step_for_item(job, item, db_module=d)
    except Exception as exc:
        logger.exception("[WZYP自动上架] 刷新AT/查套餐异常 job_id=%s item_id=%s", jid, item_id)
        try:
            _schedule_retry_or_fail_in_db(
                d,
                item_id=item_id,
                max_retries=int(job.get("max_retries") or 0),
                retry_base_delay_sec=int(job.get("retry_base_delay_sec") or DEFAULT_RETRY_BASE_DELAY_SEC),
                attempt_count=int(item.get("attempt_count") or 0),
                next_action=str(item.get("next_action") or ACTION_REFRESH_AT),
                at_refreshed=int(item.get("at_refreshed") or 0),
                free_rechecked=int(item.get("free_rechecked") or 0),
                plan_detected=str(item.get("plan_detected") or ""),
                error=f"{type(exc).__name__}: {str(exc)[:300]}",
            )
        except Exception:
            logger.exception("[WZYP自动上架] 回写异常重试失败 item_id=%s", item_id)
    finally:
        with _WORKER_LOCK:
            _ACTIVE_REFRESH_COUNTS[jid] = max(0, _ACTIVE_REFRESH_COUNTS.get(jid, 1) - 1)
            _ACTIVE_REFRESH_TOTAL = max(0, _ACTIVE_REFRESH_TOTAL - 1)
        _DISPATCH_WAKE.set()


def _dispatcher_loop() -> None:
    global _LAST_DISPATCH_MONO, _ACTIVE_REFRESH_TOTAL
    logger.info("[WZYP自动上架] 刷新 AT / 验 Plus 调度线程已启动")
    while not _STOP_EVENT.is_set():
        _DISPATCH_WAKE.clear()
        try:
            d = _get_db()
            ensure_schema(d)
            _promote_due_shop_retries(d)
            email_processed = _process_due_email_confirm_items(d)
            dispatched_any = email_processed > 0
            while not _STOP_EVENT.is_set():
                # 起步节流：避免一批到账账号同毫秒并发打爆代理与邮箱服务
                gap = float(DISPATCH_MIN_GAP_SEC or 0.0)
                if gap > 0 and _LAST_DISPATCH_MONO > 0:
                    wait_gap = gap - (time.monotonic() - _LAST_DISPATCH_MONO)
                    if wait_gap > 0:
                        if _STOP_EVENT.wait(timeout=min(wait_gap, 0.5)):
                            break
                        if (time.monotonic() - _LAST_DISPATCH_MONO) < gap:
                            continue
                claimed = _claim_next_due_refresh_item(d)
                if claimed is None:
                    break
                job, item = claimed
                t = threading.Thread(
                    target=_dispatch_refresh_worker,
                    args=(d, job, item),
                    name=f"wzyp-refresh-{item['account_id']}",
                    daemon=True,
                )
                try:
                    t.start()
                except Exception:
                    jid = int(job["id"])
                    with _WORKER_LOCK:
                        _ACTIVE_REFRESH_COUNTS[jid] = max(0, _ACTIVE_REFRESH_COUNTS.get(jid, 1) - 1)
                        _ACTIVE_REFRESH_TOTAL = max(0, _ACTIVE_REFRESH_TOTAL - 1)
                    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                        conn.execute(
                            "UPDATE wzyp_batch_list_items SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                            (ITEM_STATUS_QUEUED_REFRESH, _now_sec(), int(item["id"]), ITEM_STATUS_REFRESHING_AT),
                        )
                    raise
                _LAST_DISPATCH_MONO = time.monotonic()
                dispatched_any = True
            _finalize_completed_jobs(d)
            timeout = 0.2 if dispatched_any else _next_wakeup_timeout(d)
        except Exception:
            logger.exception("[WZYP自动上架] 调度循环异常")
            timeout = 3.0
        _DISPATCH_WAKE.wait(timeout=timeout)


# ---------- 后台串行上架链动小铺消费器 ----------
def _claim_next_shop_batch(d) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """按任务及明细自身保存的商品/成本领取同组已确认 Plus 待上架账号（单线程串行推送防限频）。"""
    now = _now_sec()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        first_row = conn.execute(
            """
            SELECT i.job_id,
                   CASE WHEN i.goods_id > 0 THEN i.goods_id ELSE j.goods_id END AS eff_goods_id,
                   i.unit_cost AS eff_unit_cost
            FROM wzyp_batch_list_items i
            JOIN wzyp_batch_list_jobs j ON j.id = i.job_id
            WHERE j.status = 'active' AND i.status = 'queued_list'
            ORDER BY i.updated_at ASC, i.id ASC
            LIMIT 1
            """
        ).fetchone()
        if first_row is None:
            return None
        jid = int(first_row["job_id"])
        eff_gid = int(first_row["eff_goods_id"])
        eff_cost = first_row["eff_unit_cost"]
        job_row = conn.execute("SELECT * FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
        if job_row is None:
            return None
        job_gid = int(job_row["goods_id"])
        item_rows = conn.execute(
            """
            SELECT * FROM wzyp_batch_list_items
            WHERE job_id = ?
              AND status = 'queued_list'
              AND (CASE WHEN goods_id > 0 THEN goods_id ELSE ? END) = ?
              AND unit_cost IS ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (jid, job_gid, eff_gid, eff_cost, _MAX_BATCH_PUSH_SIZE),
        ).fetchall()
        if not item_rows:
            return None
        ids = [int(r["id"]) for r in item_rows]
        conn.execute(
            "UPDATE wzyp_batch_list_items SET status = ?, updated_at = ? WHERE id IN (SELECT value FROM json_each(?))",
            (ITEM_STATUS_LISTING, now, json.dumps(ids)),
        )
        return dict(job_row), [dict(r) for r in item_rows]


def _process_shop_batch_group(
    job: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    gid: int,
    unit_cost: float | None,
    db_module,
    client=None,
) -> dict[str, Any]:
    """推送同一商品与成本的一组账号，并在推送前复核本地最新套餐与停用状态。"""
    d = db_module
    jid = int(job["id"])
    max_retries = int(job.get("max_retries") or 0)
    retry_base = int(job.get("retry_base_delay_sec") or DEFAULT_RETRY_BASE_DELAY_SEC)
    now = _now_sec()

    # 推送前本地复核最新状态：暂停/等待期间变为 deactivated 或 free 的账号禁止上架
    raw_acc_ids = [int(it["account_id"]) for it in items]
    latest_acc_map = _load_accounts_map(d, raw_acc_ids)
    push_items: list[dict[str, Any]] = []
    precheck_updates: list[tuple[int, str, str, str, str]] = []
    for it in items:
        aid = int(it["account_id"])
        iid = int(it["id"])
        acc = latest_acc_map.get(aid)
        if acc is None:
            precheck_updates.append((iid, ITEM_STATUS_SKIPPED, "not_found", "", "账号不存在"))
            continue
        if str(acc.get("live_check_status") or "").strip().lower() == "deactivated":
            precheck_updates.append((iid, ITEM_STATUS_SKIPPED, "deactivated", "", "推送前复核发现账号已废，不予上架"))
            continue
        if not paid_ext.is_old_rule_paid_account(acc):
            plan_lbl = _extract_plan_label(None, acc)
            precheck_updates.append((
                iid,
                ITEM_STATUS_NOT_PLUS,
                "",
                plan_lbl,
                f"推送前复核发现最新套餐为 {plan_lbl or 'free'}（非 Plus，未上架）",
            ))
            continue
        push_items.append(it)

    if precheck_updates:
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for iid, st_val, sk_code, pl_lbl, err_txt in precheck_updates:
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_items
                    SET status = ?, skip_code = ?, plan_detected = ?, last_error = ?,
                        next_attempt_at = 0, updated_at = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (st_val, sk_code, pl_lbl, err_txt[:500], now, now, iid),
                )

    if not push_items:
        _DISPATCH_WAKE.set()
        return {"listed_ids": [], "listed_count": 0, "skipped_count": len(precheck_updates)}

    item_by_acc = {int(it["account_id"]): it for it in push_items}
    acc_ids = list(item_by_acc.keys())

    try:
        res = shop_ext.execute_auto_list(
            account_ids=acc_ids,
            goods_id=gid,
            unit_cost=unit_cost,
            save_as_default_cost=False,
            auto_generate_otp=bool(job.get("auto_generate_otp")),
            first=bool(job.get("first_priority")),
            remove_repeat=bool(job.get("remove_repeat")),
            lookup_by_keyword=(len(acc_ids) <= _SMALL_BATCH_KEYWORD_LOOKUP_LIMIT),
            clear_account_cost_when_none=(unit_cost is None),
            db_module=d,
            client=client,
        )
    except (WzypAuthError, WzypRateLimitError) as exc:
        # 鉴权失效或风控限频：立即暂停任务并放回 queued_list，绝不继续高频撞接口
        err_msg = str(exc)[:400]
        now = _now_sec()
        item_ids = [int(it["id"]) for it in push_items]
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur_job = conn.execute("SELECT status FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
            is_stopped = bool(cur_job is not None and str(cur_job["status"] or "") == JOB_STATUS_STOPPED)
            if is_stopped:
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_items
                    SET status = ?, skip_code = '', last_error = ?, updated_at = ?, completed_at = ?
                    WHERE id IN (SELECT value FROM json_each(?))
                    """,
                    (ITEM_STATUS_FAILED, f"已停止且小铺异常：{err_msg}"[:500], now, now, json.dumps(item_ids)),
                )
            else:
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_items
                    SET status = ?, last_error = ?, updated_at = ?
                    WHERE id IN (SELECT value FROM json_each(?))
                    """,
                    (ITEM_STATUS_QUEUED_LIST, f"小铺已熔断暂停：{err_msg}"[:500], now, json.dumps(item_ids)),
                )
                conn.execute(
                    "UPDATE wzyp_batch_list_jobs SET status = ?, pause_reason = ?, updated_at = ? WHERE id = ? AND status != ?",
                    (JOB_STATUS_PAUSED, err_msg, now, jid, JOB_STATUS_STOPPED),
                )
        logger.warning("[WZYP自动上架] 触发熔断暂停 job_id=%s reason=%s", jid, err_msg)
        return {"paused": True, "error": err_msg}
    except Exception as exc:
        err_msg = f"推送链动小铺失败：{exc}"
        logger.warning("[WZYP自动上架] 推送小铺异常 job_id=%s err=%s", jid, exc)
        for it in push_items:
            _schedule_retry_or_fail_in_db(
                d,
                item_id=int(it["id"]),
                max_retries=max_retries,
                retry_base_delay_sec=retry_base,
                attempt_count=int(it.get("attempt_count") or 0),
                next_action=ACTION_LIST_SHOP,
                at_refreshed=1,
                free_rechecked=int(it.get("free_rechecked") or 0),
                plan_detected=str(it.get("plan_detected") or "plus"),
                error=err_msg,
            )
        return {"error": err_msg}

    listed_set = {int(x) for x in (res.get("listed_ids") or [])}
    skipped_by_acc = {int(s["id"]): s for s in (res.get("skipped") or []) if int(s.get("id") or 0) > 0}
    circuit_err = str(res.get("circuit_break_error") or "").strip()[:400]
    fallback_gname = str(push_items[0].get("goods_name") or job.get("goods_name") or f"商品#{gid}")
    goods_name = str(res.get("goods_name") or fallback_gname)
    now = _now_sec()

    # 读取刚绑定的 remote_card_id
    card_id_map: dict[int, int | None] = {}
    if listed_set:
        with _read_ctx(d), closing(d._sqlite_conn()) as conn:
            for r in conn.execute(
                """
                SELECT account_id, remote_card_id FROM wzyp_listings
                WHERE status = 'listed' AND goods_id = ? AND account_id IN (SELECT value FROM json_each(?))
                ORDER BY id DESC
                """,
                (gid, json.dumps(list(listed_set))),
            ).fetchall():
                aid = int(r["account_id"])
                if aid not in card_id_map:
                    card_id_map[aid] = r["remote_card_id"]

    retry_otp_items: list[tuple[dict[str, Any], str]] = []
    listed_unit_cost = shop_ext._opt_money(res.get("unit_cost")) if res.get("unit_cost") is not None else unit_cost
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur_job = conn.execute("SELECT status FROM wzyp_batch_list_jobs WHERE id = ?", (jid,)).fetchone()
        is_stopped = bool(cur_job is not None and str(cur_job["status"] or "") == JOB_STATUS_STOPPED)
        for aid, it in item_by_acc.items():
            iid = int(it["id"])
            if aid in listed_set:
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_items
                    SET status = ?, next_action = ?, goods_id = ?, goods_name = ?, unit_cost = ?,
                        remote_card_id = ?, listed_at = ?, last_error = '', skip_code = '',
                        next_attempt_at = 0, updated_at = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (
                        ITEM_STATUS_LISTED, ACTION_LIST_SHOP, gid, goods_name, listed_unit_cost,
                        card_id_map.get(aid), now, now, now, iid,
                    ),
                )
            elif aid in skipped_by_acc:
                sk = skipped_by_acc[aid]
                code = str(sk.get("code") or "skipped")
                reason = str(sk.get("reason") or "已跳过")
                if code == "otp_generate_failed":
                    retry_otp_items.append((it, reason))
                elif code == "remote_duplicate_unverified":
                    # 存在远端去重且库存反查未完成：安全收口为 failed 待人工核对库存后再决定是否重试，
                    # 避免恢复暂停后对未核实项无条件重复提交（保留 next_action=list_shop 与 at_refreshed=1）。
                    err_msg = (
                        f"小铺反查熔断暂停，请核对库存后再决定是否手动重试（{circuit_err}）"
                        if (circuit_err and not is_stopped)
                        else reason
                    )
                    conn.execute(
                        """
                        UPDATE wzyp_batch_list_items
                        SET status = ?, next_action = ?, skip_code = '', last_error = ?,
                            next_attempt_at = 0, updated_at = ?, completed_at = ?
                        WHERE id = ?
                        """,
                        (ITEM_STATUS_FAILED, ACTION_LIST_SHOP, err_msg[:500], now, now, iid),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE wzyp_batch_list_items
                        SET status = ?, skip_code = ?, last_error = ?,
                            next_attempt_at = 0, updated_at = ?, completed_at = ?
                        WHERE id = ?
                        """,
                        (ITEM_STATUS_SKIPPED, code, reason[:500], now, now, iid),
                    )
            else:
                conn.execute(
                    """
                    UPDATE wzyp_batch_list_items
                    SET status = ?, skip_code = '', last_error = '未在本次上架结果中返回，请手动核对后重试',
                        next_attempt_at = 0, updated_at = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (ITEM_STATUS_FAILED, now, now, iid),
                )
        if circuit_err and not is_stopped:
            conn.execute(
                "UPDATE wzyp_batch_list_jobs SET status = ?, pause_reason = ?, updated_at = ? WHERE id = ? AND status != ?",
                (JOB_STATUS_PAUSED, circuit_err, now, jid, JOB_STATUS_STOPPED),
            )
            logger.warning("[WZYP自动上架] 反查触发熔断暂停 job_id=%s reason=%s", jid, circuit_err)

    for it, reason in retry_otp_items:
        _schedule_retry_or_fail_in_db(
            d,
            item_id=int(it["id"]),
            max_retries=max_retries,
            retry_base_delay_sec=retry_base,
            attempt_count=int(it.get("attempt_count") or 0),
            next_action=ACTION_LIST_SHOP,
            at_refreshed=1,
            free_rechecked=int(it.get("free_rechecked") or 0),
            plan_detected=str(it.get("plan_detected") or "plus"),
            error=reason,
        )

    _DISPATCH_WAKE.set()
    if circuit_err:
        res["paused"] = True
    return res


def _process_shop_batch(
    job: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    db_module=None,
    client=None,
) -> dict[str, Any]:
    """按明细各自保存的商品与成本分组推送已确认 Plus 的账号到链动小铺，绝不串用父任务新配置。"""
    d = db_module or _get_db()
    if not items:
        return {"listed_ids": [], "listed_count": 0}
    grouped: dict[tuple[int, float | None], list[dict[str, Any]]] = {}
    for it in items:
        gid = int(it.get("goods_id") or 0) or int(job["goods_id"])
        uc = shop_ext._opt_money(it.get("unit_cost"))
        grouped.setdefault((gid, uc), []).append(it)

    if len(grouped) == 1:
        (gid, uc), grp_items = next(iter(grouped.items()))
        return _process_shop_batch_group(job, grp_items, gid=gid, unit_cost=uc, db_module=d, client=client)

    all_listed: list[int] = []
    last_res: dict[str, Any] = {}
    for (gid, uc), grp_items in grouped.items():
        res = _process_shop_batch_group(job, grp_items, gid=gid, unit_cost=uc, db_module=d, client=client)
        all_listed.extend(res.get("listed_ids") or [])
        last_res = res
        if res.get("paused"):
            break
    last_res["listed_ids"] = all_listed
    last_res["listed_count"] = len(all_listed)
    return last_res


def _shop_lister_loop() -> None:
    global _LAST_SHOP_PUSH_MONO
    logger.info("[WZYP自动上架] 串行链动小铺上架线程已启动")
    while not _STOP_EVENT.is_set():
        _SHOP_WAKE.clear()
        try:
            d = _get_db()
            ensure_schema(d)
            while not _STOP_EVENT.is_set():
                cfg_gap = max(0.0, int(getattr(wzyp_cfg, "WZYP_REQUEST_DELAY_MS", 800) or 0) / 1000.0)
                min_gap = max(float(SHOP_PUSH_MIN_GAP_SEC or 0.0), cfg_gap) if SHOP_PUSH_MIN_GAP_SEC > 0 else 0.0
                if min_gap > 0 and _LAST_SHOP_PUSH_MONO > 0:
                    wait_gap = min_gap - (time.monotonic() - _LAST_SHOP_PUSH_MONO)
                    if wait_gap > 0:
                        if _STOP_EVENT.wait(timeout=min(wait_gap, 0.5)):
                            break
                        if (time.monotonic() - _LAST_SHOP_PUSH_MONO) < min_gap:
                            continue
                claimed = _claim_next_shop_batch(d)
                if claimed is None:
                    break
                job, batch_items = claimed
                _process_shop_batch(job, batch_items, db_module=d)
                _LAST_SHOP_PUSH_MONO = time.monotonic()
            _finalize_completed_jobs(d)
        except Exception:
            logger.exception("[WZYP自动上架] 串行上架循环异常")
        _SHOP_WAKE.wait(timeout=5.0)


def ensure_workers_started() -> None:
    global _DISPATCH_THREAD, _SHOP_THREAD
    with _WORKER_LOCK:
        _STOP_EVENT.clear()
        if _DISPATCH_THREAD is None or not _DISPATCH_THREAD.is_alive():
            t1 = threading.Thread(target=_dispatcher_loop, name="wzyp-auto-list-dispatch", daemon=True)
            t1.start()
            _DISPATCH_THREAD = t1
        if _SHOP_THREAD is None or not _SHOP_THREAD.is_alive():
            t2 = threading.Thread(target=_shop_lister_loop, name="wzyp-auto-list-shop", daemon=True)
            t2.start()
            _SHOP_THREAD = t2


def recover_interrupted_jobs(*, db_module=None, start_workers: bool = False) -> int:
    """进程重启恢复：stopped/待停项的 refreshing_at/checking_email 收口为可重试 failed；active/paused 退回队列；listing 安全标 failed。"""
    d = db_module or _get_db()
    ensure_schema(d)
    now = _now_sec()
    recovered = 0
    has_active = False
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        c1_stopped = conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET status = ?, skip_code = '', last_error = '任务已停止且进程重启中断，可点击手动重试上架',
                next_attempt_at = 0, updated_at = ?, completed_at = ?
            WHERE status IN (?, ?)
              AND (skip_code = 'stop_requested' OR job_id IN (SELECT id FROM wzyp_batch_list_jobs WHERE status = ?))
            """,
            (ITEM_STATUS_FAILED, now, now, ITEM_STATUS_REFRESHING_AT, ITEM_STATUS_CHECKING_EMAIL, JOB_STATUS_STOPPED),
        )
        c1_active = conn.execute(
            "UPDATE wzyp_batch_list_items SET status = ?, updated_at = ? WHERE status = ?",
            (ITEM_STATUS_QUEUED_REFRESH, now, ITEM_STATUS_REFRESHING_AT),
        )
        c1_email = conn.execute(
            "UPDATE wzyp_batch_list_items SET status = ?, updated_at = ? WHERE status = ?",
            (ITEM_STATUS_QUEUED_EMAIL, now, ITEM_STATUS_CHECKING_EMAIL),
        )
        c2 = conn.execute(
            """
            UPDATE wzyp_batch_list_items
            SET status = ?, next_action = ?, skip_code = '', last_error = 'WebUI 重启导致上架推送中断，请核对库存后点击重试上架',
                next_attempt_at = 0, updated_at = ?, completed_at = ?
            WHERE status = ?
            """,
            (ITEM_STATUS_FAILED, ACTION_LIST_SHOP, now, now, ITEM_STATUS_LISTING),
        )
        recovered = int(c1_stopped.rowcount or 0) + int(c1_active.rowcount or 0) + int(c1_email.rowcount or 0) + int(c2.rowcount or 0)
        has_active = bool(
            conn.execute("SELECT 1 FROM wzyp_batch_list_jobs WHERE status = 'active' LIMIT 1").fetchone()
        )
    if start_workers and has_active:
        ensure_workers_started()
        _DISPATCH_WAKE.set()
        _SHOP_WAKE.set()
    return recovered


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
        def _ensure_sqlite_with_batch_list() -> None:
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
                _ensure_schema_locked(d)

        d._ensure_sqlite = _ensure_sqlite_with_batch_list
        _INSTALLED_DB = True


def install_webui(app) -> None:
    install_db(_get_db())
    from webui.batch_auto_list_routes import register_routes

    register_routes(app)
    if not app.config.get("TESTING") and "unittest" not in sys.modules:
        try:
            recover_interrupted_jobs(start_workers=True)
        except Exception:
            logger.exception("[WZYP自动上架] 启动恢复中断任务异常")
