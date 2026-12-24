# -*- coding: utf-8 -*-
"""Cloud Mail 封号邮件增量监控、自动标废、链动小铺未售删库、补发预警与分段条件封号率统计扩展模块。

遵循 AGENTS.md：独立模块、独立数据表，仅通过 `core/db_perf_ext.py` 与 `core/wzyp_shop_ext.py`
挂载最小钩子，不修改上游 `accounts` 表结构与 `core/db.py` / `webui/app.py` 主逻辑。

核心设计要点：
1. 极低 CF 免费额度消耗的增量拉取：
   - 优先使用 Cloud Mail 扩展后的 `/api/public/emailList` keyset 游标（`afterEmailId` + `includeBody=false`），
     直接走 `idx_email_type_id(type, email_id)` 范围扫描，0 OFFSET、0 正文流量、0 D1 写入；
   - 若远端 Cloud Mail Worker 尚未重新部署（响应仍含 `content`），自动无缝降级为 `startTime` 索引游标
     （走 `idx_email_type_create_time`）并按 `emailId` 本地去重，同样避免全表扫描与二次重读；
   - 水位线持久化在本地 `ban_monitor_state`，Cloud Mail 定期 `autoClean` 清旧邮件后历史记录仍永久保留。
2. 多语言封号邮件识别 + 精准还原收件邮箱：
   - 识别所有包含 `[C-xxx]` 工单号且主题 `OpenAI` 开头或发件人为 `trustandsafety`（含 Apple HME 改写地址）的邮件，
     同时兼容多语言 `OpenAI - / – ... [C-...]` 与 `Your ChatGPT account has been closed [C-...]`；
   - 直收域名邮箱取 `toEmail`，iCloud 转发邮件优先从 `recipientHeaders` 的 SendGrid/Mailgun VERP 还原
     完整 `+后缀` 子邮箱，再回退到 `recipient` / `X-ICLOUD-HME`；
   - 命中后自动将本地对应账号标记为 `live_check_status='deactivated'` 并记录封号邮件元数据。
3. 自动清理链动小铺全商品未售库存 + 亏损核算：
   - 仅当存在待清理的封号记录时才访问链动小铺（0 新封号 = 0 次小铺请求），遍历全部商品有库存的未售卡密
     一次性批量匹配并删除（优先 `batchDelete`，失败自动回退逐条 `delete`），同步更新本地在售状态与差异队列；
   - 封号亏损覆盖**全部未售封号的 Plus 账号**（含从小铺删掉的未售库存与未上架小铺的 Plus 号）及任何被删库的
     非 Plus 未售库存，自动排除已售订单与已计亏退款单，杜绝重复扣减，并在小铺净利润中扣减且单列展示。
4. 补发预警（封号后售出 / 售出后 30 分钟内封号）：
   - 封号同步时核对最近订单，同时挂载到链动小铺订单入库钩子实现双向实时核对；
   - 命中 `ban_ts <= sold_ts + window_seconds`（仅已完成非退款单）写入 `ban_reissue_alerts`，
     支持按订单查看列表并标记「已补发」，标记后立即不再计入待补发数量且后续同步不会反复弹出。
5. 已开通套餐账号分段封号率（1天 / 2天 / 3天 / 4天 / 4+天，条件分段不漏号）：
   - 仅统计已开通 Plus 套餐账号（含已归档），起点复用 `paid_date_filter_ext.compute_account_paid_time`；
   - 分段区间互不重叠：`1天(0-1]`、`2天(1-2]`、`3天(2-3]`、`4天(3-4]`、`4+天(>4)`；
   - 每档分母严格只取「已满该档天数且前序阶段未封」的存活样本（剔除更早阶段已封账号），
     并提供按开通日期分组明细表。
"""
from __future__ import annotations

from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from functools import wraps
import json
import logging
import math
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable

from config import ban_monitor as ban_cfg
from config import email as email_cfg
from config import icloud as icloud_cfg
from config import wzyp_shop as wzyp_cfg
from core import account_sale_status_ext as sale_ext
from core import cloudmail_client
from core import paid_date_filter_ext as paid_ext
from core import wzyp_shop_ext as shop_ext
from core.wzyp_client import (
    WzypAuthError,
    WzypClient,
    WzypConfigError,
    WzypError,
    WzypRateLimitError,
)

logger = logging.getLogger(__name__)

db: Any = None

_INSTALL_LOCK = threading.RLock()
_INSTALLED_DB = False
_SCHEMA_PATH: Path | None = None

_BAN_SYNC_LOCK = threading.Lock()
_CLEANUP_LOCK = threading.Lock()
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_THREAD: threading.Thread | None = None
_SCHEDULER_STOP = threading.Event()
_SCHEDULER_WAKE = threading.Event()

_DEACT_THREAD_LOCK = threading.Lock()
_DEACT_THREAD: threading.Thread | None = None
_DEACT_STOP = threading.Event()
_DEACT_WAKE = threading.Event()
_DEACT_LAST_ENQUEUE_MONO: float = 0.0
_DEACT_DEBOUNCE_SECONDS: float = 2.0
_DEACT_MAX_WAIT_SECONDS: float = 6.0
_MAX_DEACT_KEYWORD_PER_GOODS = 5
_MAX_DEACT_ORDER_FALLBACK_LOOKUPS = 10

_CASE_ID_RE = re.compile(r"\[(C-[A-Za-z0-9_-]{4,})\]", re.IGNORECASE)
_TRUST_SAFETY_DIRECT_RE = re.compile(r"^trustandsafety@(?:[a-z0-9-]+\.)*openai\.com$", re.IGNORECASE)
_TRUST_SAFETY_HME_RE = re.compile(r"^trustandsafety_at_[a-z0-9_]*openai_com_[^@]+@icloud\.com$", re.IGNORECASE)
_TRUST_SAFETY_HDR_RE = re.compile(r"\bs=trustandsafety@(?:[a-z0-9-]+\.)*openai\.com\b", re.IGNORECASE)
_BAN_FALLBACK_KEYWORDS = (
    "deactivat",
    "disattiv",
    "désactiv",
    "desactiv",
    "desativ",
    "deaktiv",
    "dinyahaktif",
    "account has been closed",
    "account closed",
    "account suspended",
    "access terminated",
    "账号已停用",
    "访问已停用",
    "账户已停用",
    "账号已关闭",
    "アクセスが無効",
    "アカウントが停止",
    "액세스가 비활성화",
)

# SendGrid: bounces+20216706-4619-local+tag=icloud.com@em7877.tm.openai.com
# Mailgun:  bounce+6e40ad.b462b7-local+tag=icloud.com@v5101...send.mailgun.net
_VERP_RECIPIENT_RE = re.compile(
    r"(?:bounces\+\d+-[0-9a-f]+-|bounce\+[0-9a-f]+\.[0-9a-f]+-)"
    r"([a-z0-9._%+-]+)=([a-z0-9.-]+\.[a-z]{2,})@",
    re.IGNORECASE,
)
_ICLOUD_HME_P_RE = re.compile(r"x-icloud-hme\s*:[^\n]*\bp=([^\s;<>]+@[^\s;<>]+)", re.IGNORECASE)
_ICLOUD_DOMAINS = frozenset({"icloud.com", "me.com", "mac.com"})
_VALID_EMAIL_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$", re.IGNORECASE)

_DEFAULT_PAGE_SIZE = 200
_LEGACY_PAGE_SIZE = 100
_MAX_PAGES_PER_SYNC = 50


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
    if not math.isfinite(num) or num < 0:
        return None
    return round(num, 4)


def _configured_default_plus_cost() -> float | None:
    raw = getattr(ban_cfg, "BAN_MONITOR_DEFAULT_PLUS_COST", "")
    return _opt_money(raw)


def _configured_reissue_window_minutes() -> int:
    try:
        val = int(getattr(ban_cfg, "BAN_MONITOR_REISSUE_WINDOW_MINUTES", 30))
    except (TypeError, ValueError):
        val = 30
    return max(0, min(1440, val))


def _configured_interval_minutes() -> int:
    try:
        val = int(getattr(ban_cfg, "BAN_MONITOR_INTERVAL_MINUTES", 10) or 10)
    except (TypeError, ValueError):
        val = 10
    return max(3, min(1440, val))


def _cloudmail_configured() -> bool:
    base = str(getattr(email_cfg, "CLOUDMAIL_API_BASE", "") or "").strip()
    token = str(getattr(email_cfg, "CLOUDMAIL_AUTH_TOKEN", "") or "").strip()
    return bool(base and token)


def _reset_state_for_tests() -> None:
    global _SCHEMA_PATH, _DEACT_LAST_ENQUEUE_MONO
    _SCHEMA_PATH = None
    _DEACT_LAST_ENQUEUE_MONO = 0.0
    _DEACT_WAKE.clear()


def _ensure_ban_schema_locked(db_module, *, force: bool = False) -> None:
    global _SCHEMA_PATH
    active_path = db_module._active_sqlite_path()
    if not force and _SCHEMA_PATH == active_path:
        return
    with closing(db_module._sqlite_conn()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ban_email_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cloudmail_email_id INTEGER NOT NULL UNIQUE,
                case_id TEXT NOT NULL DEFAULT '',
                send_email TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                to_email TEXT NOT NULL DEFAULT '',
                target_email TEXT NOT NULL DEFAULT '',
                recipient_source TEXT NOT NULL DEFAULT '',
                ban_ts INTEGER NOT NULL DEFAULT 0,
                ban_at_utc TEXT NOT NULL DEFAULT '',
                ban_at_local TEXT NOT NULL DEFAULT '',
                ban_date TEXT NOT NULL DEFAULT '',
                account_id INTEGER,
                account_plan TEXT NOT NULL DEFAULT '',
                account_paid_at TEXT NOT NULL DEFAULT '',
                sale_status_at_ban TEXT NOT NULL DEFAULT '',
                marked_deactivated INTEGER NOT NULL DEFAULT 0,
                stock_cleanup_status TEXT NOT NULL DEFAULT 'pending',
                stock_deleted_count INTEGER NOT NULL DEFAULT 0,
                deleted_goods_id INTEGER NOT NULL DEFAULT 0,
                deleted_goods_name TEXT NOT NULL DEFAULT '',
                deleted_card_ids_json TEXT NOT NULL DEFAULT '[]',
                stock_cleanup_error TEXT NOT NULL DEFAULT '',
                stock_cleaned_at TEXT NOT NULL DEFAULT '',
                manual_loss_cost REAL,
                snapshot_loss_cost REAL,
                raw_meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ban_events_target_email
                ON ban_email_events(target_email, ban_ts);
            CREATE INDEX IF NOT EXISTS idx_ban_events_account_id
                ON ban_email_events(account_id, ban_ts);
            CREATE INDEX IF NOT EXISTS idx_ban_events_ban_date
                ON ban_email_events(ban_date, ban_ts);
            CREATE INDEX IF NOT EXISTS idx_ban_events_cleanup
                ON ban_email_events(stock_cleanup_status, id);

            CREATE TABLE IF NOT EXISTS ban_reissue_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_no TEXT NOT NULL,
                email TEXT NOT NULL,
                account_id INTEGER,
                ban_event_id INTEGER,
                goods_id INTEGER NOT NULL DEFAULT 0,
                goods_name TEXT NOT NULL DEFAULT '',
                sold_ts INTEGER NOT NULL DEFAULT 0,
                sold_at TEXT NOT NULL DEFAULT '',
                ban_ts INTEGER NOT NULL DEFAULT 0,
                ban_at TEXT NOT NULL DEFAULT '',
                delta_seconds INTEGER NOT NULL DEFAULT 0,
                trigger_reason TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT NOT NULL DEFAULT '',
                resolved_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(trade_no, email)
            );
            CREATE INDEX IF NOT EXISTS idx_ban_reissue_status
                ON ban_reissue_alerts(status, ban_ts DESC);
            CREATE INDEX IF NOT EXISTS idx_ban_reissue_trade
                ON ban_reissue_alerts(trade_no);

            CREATE TABLE IF NOT EXISTS ban_monitor_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ban_monitor_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'running',
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                emails_scanned INTEGER NOT NULL DEFAULT 0,
                ban_emails_found INTEGER NOT NULL DEFAULT 0,
                accounts_deactivated INTEGER NOT NULL DEFAULT 0,
                stock_deleted INTEGER NOT NULL DEFAULT 0,
                reissue_alerts_added INTEGER NOT NULL DEFAULT 0,
                last_email_id INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                summary_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS ban_deactivated_cleanups (
                account_id INTEGER PRIMARY KEY,
                email TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'live_check',
                reason TEXT NOT NULL DEFAULT '',
                goods_id INTEGER NOT NULL DEFAULT 0,
                card_id INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                deleted_count INTEGER NOT NULL DEFAULT 0,
                deleted_goods_id INTEGER NOT NULL DEFAULT 0,
                deleted_goods_name TEXT NOT NULL DEFAULT '',
                deleted_card_ids_json TEXT NOT NULL DEFAULT '[]',
                error TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                deactivated_at TEXT NOT NULL DEFAULT '',
                cleaned_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ban_deact_cleanups_status
                ON ban_deactivated_cleanups(status, updated_at);
            """
        )
        # 兼容已有数据库增量补齐 snapshot_loss_cost 列
        ev_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(ban_email_events)").fetchall()}
        if "snapshot_loss_cost" not in ev_cols:
            conn.execute("ALTER TABLE ban_email_events ADD COLUMN snapshot_loss_cost REAL")
    _SCHEMA_PATH = active_path


def ensure_ban_schema(db_module=None) -> None:
    d = db_module or _get_db()
    shop_ext.ensure_wzyp_schema(d)
    active_path = d._active_sqlite_path()
    if (
        getattr(d, "_SQLITE_READY", False)
        and getattr(d, "_SQLITE_READY_PATH", None) == active_path
        and _SCHEMA_PATH == active_path
    ):
        return
    d._ensure_sqlite()
    with d._SQLITE_LOCK:
        _ensure_ban_schema_locked(d, force=True)


def _state_get(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM ban_monitor_state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def _state_set(conn, key: str, value: str, now: str) -> None:
    conn.execute(
        """
        INSERT INTO ban_monitor_state(key, value, updated_at)
        VALUES(?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, str(value), now),
    )


# ---------- 时间解析与邮件识别 ----------
def parse_cloudmail_utc_time(raw: Any) -> tuple[int, str, str, str]:
    """解析 Cloud Mail 的 UTC createTime，返回 (utc_epoch_int, utc_str, local_iso, local_date)。"""
    if raw is None or raw == "":
        return 0, "", "", ""
    dt_utc: datetime | None = None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            dt_utc = datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            dt_utc = None
    else:
        text = str(raw).strip()
        if not text:
            return 0, "", "", ""
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            try:
                num = float(text)
                if num > 1e12:
                    num /= 1000.0
                dt_utc = datetime.fromtimestamp(num, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                dt_utc = None
        else:
            clean = text.replace("T", " ").rstrip("Zz").strip()
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
                try:
                    dt_utc = datetime.strptime(clean, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
            if dt_utc is None:
                try:
                    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    dt_utc = parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
                except ValueError:
                    dt_utc = None
    if dt_utc is None:
        return 0, "", "", ""
    ts = int(dt_utc.timestamp())
    utc_str = dt_utc.strftime("%Y-%m-%d %H:%M:%S")
    local_dt = dt_utc.astimezone().replace(tzinfo=None)
    return ts, utc_str, local_dt.isoformat(timespec="seconds"), local_dt.strftime("%Y-%m-%d")


def _parse_local_datetime(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if raw <= 0:
            return None
        try:
            return datetime.fromtimestamp(float(raw))
        except (OSError, OverflowError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            return datetime.fromisoformat(text + "T00:00:00")
        dt = datetime.fromisoformat(text)
        return dt.astimezone().replace(tzinfo=None) if dt.tzinfo is not None else dt
    except ValueError:
        return None


def classify_ban_email(mail: dict[str, Any] | None) -> dict[str, str] | None:
    """判断一封 Cloud Mail 邮件是否为 OpenAI 封号通知邮件；命中返回元数据，否则返回 None。"""
    if not isinstance(mail, dict):
        return None
    subject = str(mail.get("subject") or "").strip()
    send_email = str(mail.get("sendEmail") or mail.get("send_email") or "").strip().lower()
    headers = str(mail.get("recipientHeaders") or mail.get("recipient_headers") or "")

    case_match = _CASE_ID_RE.search(subject)
    case_id = case_match.group(1) if case_match else ""

    is_trust_safety = bool(
        _TRUST_SAFETY_DIRECT_RE.match(send_email)
        or _TRUST_SAFETY_HME_RE.match(send_email)
        or _TRUST_SAFETY_HDR_RE.search(headers)
    )
    subj_lower = subject.lower()

    if case_match and (subj_lower.startswith("openai") or is_trust_safety):
        return {
            "case_id": case_id,
            "match_rule": "case_id_trust_safety" if is_trust_safety else "case_id_openai_subject",
        }

    if is_trust_safety and any(kw in subj_lower for kw in _BAN_FALLBACK_KEYWORDS):
        return {
            "case_id": case_id,
            "match_rule": "trust_safety_keyword",
        }

    return None


def _like_pattern_to_regex(pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    for ch in pattern.strip().lower():
        if ch == "%":
            parts.append(".*")
        elif ch == "_":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    parts.append("$")
    return re.compile("".join(parts), re.IGNORECASE)


def _extract_recipient_addresses(raw_recipient: Any) -> list[str]:
    if raw_recipient is None or raw_recipient == "":
        return []
    parsed: Any = raw_recipient
    if isinstance(raw_recipient, str):
        text = raw_recipient.strip()
        if not text:
            return []
        if text.startswith("[") or text.startswith("{"):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = [text]
        else:
            parsed = [text]
    items = parsed if isinstance(parsed, list) else [parsed]
    out: list[str] = []
    for item in items:
        cand = ""
        if isinstance(item, dict):
            cand = str(item.get("address") or item.get("email") or "").strip().lower()
        elif isinstance(item, str):
            m = re.search(r"([a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+)", item, re.I)
            cand = m.group(1).lower() if m else ""
        if cand and _VALID_EMAIL_RE.match(cand) and cand not in out:
            out.append(cand)
    return out


def extract_target_email(
    mail: dict[str, Any],
    *,
    icloud_patterns: list[str] | None = None,
) -> tuple[str, str]:
    """提取封号邮件对应的真实账号邮箱（兼容直收域名与 iCloud 转发 VERP/+后缀）。"""
    to_email = str(mail.get("toEmail") or mail.get("to_email") or "").strip().lower()
    headers = re.sub(r"\r?\n[ \t]+", " ", str(mail.get("recipientHeaders") or mail.get("recipient_headers") or ""))
    rec_addrs = _extract_recipient_addresses(mail.get("recipient"))

    if icloud_patterns is None:
        raw_pat = getattr(icloud_cfg, "ICLOUD_CLOUDMAIL_TO_PATTERN", "")
        if isinstance(raw_pat, str):
            icloud_patterns = [p.strip() for p in raw_pat.replace(";", "\n").replace(",", "\n").splitlines() if p.strip()]
        else:
            icloud_patterns = [str(p).strip() for p in (raw_pat or []) if str(p).strip()]

    is_icloud_forward = False
    if to_email.startswith("icloud-"):
        is_icloud_forward = True
    elif to_email and icloud_patterns:
        for pat in icloud_patterns:
            if _like_pattern_to_regex(pat).match(to_email):
                is_icloud_forward = True
                break
    if not is_icloud_forward:
        if any(addr.rsplit("@", 1)[-1] in _ICLOUD_DOMAINS for addr in rec_addrs if addr != to_email):
            is_icloud_forward = True
        elif "x-icloud-hme:" in headers.lower():
            is_icloud_forward = True

    if is_icloud_forward:
        # 1) 优先从 SendGrid / Mailgun VERP 提取完整 +后缀 iCloud 邮箱
        for m in _VERP_RECIPIENT_RE.finditer(headers):
            local_part = m.group(1).strip().lower()
            dom_part = m.group(2).strip().lower()
            cand = f"{local_part}@{dom_part}"
            if dom_part in _ICLOUD_DOMAINS and _VALID_EMAIL_RE.match(cand):
                return cand, "icloud_verp"
        # 2) 回退到 To/recipient 中的裸 iCloud 邮箱
        for addr in rec_addrs:
            if addr.rsplit("@", 1)[-1] in _ICLOUD_DOMAINS:
                return addr, "icloud_recipient"
        # 3) 回退到 X-ICLOUD-HME 头
        hme = _ICLOUD_HME_P_RE.search(headers)
        if hme:
            cand = hme.group(1).strip().lower()
            if _VALID_EMAIL_RE.match(cand):
                return cand, "icloud_hme"
        if rec_addrs:
            return rec_addrs[0], "recipient_fallback"
        return to_email, "to_email_fallback"

    if to_email and _VALID_EMAIL_RE.match(to_email):
        return to_email, "direct_to_email"
    if rec_addrs:
        return rec_addrs[0], "recipient_fallback"
    return to_email, "to_email_fallback"


# ---------- Cloud Mail 增量拉取（兼容新旧两版 Worker） ----------
def _default_cloudmail_fetch(body: dict[str, Any]) -> list[dict[str, Any]]:
    data = cloudmail_client._request("/api/public/emailList", body)
    if not isinstance(data, list):
        raise cloudmail_client.CloudMailError("CloudMail 邮件查询响应 data 不是数组")
    return [m for m in data if isinstance(m, dict)]


def _fetch_incremental_cloudmail_emails(
    *,
    last_email_id: int,
    last_utc_time: str,
    meta_supported_hint: str,
    fetch_emails_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
    max_pages: int = _MAX_PAGES_PER_SYNC,
) -> dict[str, Any]:
    """按游标增量拉取 Cloud Mail 新收件。

    - 若远端已部署新版（支持 `afterEmailId` 与 `includeBody=false`）：纯主键范围扫描，0 OFFSET、0 正文流量；
    - 若远端尚未部署新版（返回含 `content`）：自动以 `startTime` 索引游标推进，仍避免全表扫描与大 OFFSET。
    """
    fetcher = fetch_emails_fn or _default_cloudmail_fetch
    cursor_id = max(0, int(last_email_id or 0))
    cursor_utc = str(last_utc_time or "").strip()
    meta_mode: str = meta_supported_hint if meta_supported_hint in ("1", "0") else ""

    collected: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    highest_id = cursor_id
    highest_utc = cursor_utc
    pages_fetched = 0
    truncated = False
    legacy_num = 1
    legacy_same_ts_anchor = ""

    for _ in range(max(1, int(max_pages))):
        use_keyset_only = meta_mode == "1"
        page_size = _DEFAULT_PAGE_SIZE if use_keyset_only else _LEGACY_PAGE_SIZE
        body: dict[str, Any] = {
            "type": 0,
            "isDel": 0,
            "timeSort": "asc",
            "num": 1 if use_keyset_only else legacy_num,
            "size": page_size,
            "includeBody": False,
        }
        if highest_id > 0:
            body["afterEmailId"] = highest_id
        # 未确认远端已升级时附带 startTime 防止旧版忽略 afterEmailId 导致从头扫
        if not use_keyset_only and highest_utc:
            body["startTime"] = highest_utc

        rows = fetcher(body)
        pages_fetched += 1
        if not rows:
            break

        # 根据响应是否省略 content 自动探测远端 Worker 版本
        if "content" not in rows[0] and "text" not in rows[0]:
            meta_mode = "1"
            use_keyset_only = True
        else:
            meta_mode = "0"
            use_keyset_only = False

        page_new_count = 0
        page_max_id = highest_id
        page_last_utc = ""
        page_first_utc = ""
        for mail in rows:
            raw_mid = mail.get("emailId") or mail.get("id")
            try:
                mid = int(raw_mid or 0)
            except (TypeError, ValueError):
                continue
            _, utc_str, _, _ = parse_cloudmail_utc_time(mail.get("createTime"))
            if not page_first_utc and utc_str:
                page_first_utc = utc_str
            if utc_str:
                page_last_utc = utc_str
            if mid > page_max_id:
                page_max_id = mid
            if mid <= cursor_id or mid in seen_ids:
                continue
            seen_ids.add(mid)
            collected.append(mail)
            page_new_count += 1

        if page_max_id > highest_id:
            highest_id = page_max_id
        if page_last_utc and page_last_utc >= highest_utc:
            highest_utc = page_last_utc

        if len(rows) < page_size:
            break

        if use_keyset_only:
            if page_new_count == 0:
                break
            legacy_num = 1
        else:
            # 旧版按 startTime 游标推进；仅当整页都在同一秒内才增加 num
            if page_last_utc and page_last_utc != page_first_utc:
                highest_utc = page_last_utc
                legacy_num = 1
                legacy_same_ts_anchor = page_last_utc
            elif page_last_utc and page_last_utc == legacy_same_ts_anchor:
                legacy_num += 1
            elif page_last_utc:
                highest_utc = page_last_utc
                legacy_same_ts_anchor = page_last_utc
                legacy_num = 2
            else:
                legacy_num += 1
    else:
        truncated = True

    return {
        "emails": collected,
        "pages_fetched": pages_fetched,
        "highest_email_id": highest_id,
        "highest_utc_time": highest_utc,
        "meta_mode": meta_mode or meta_supported_hint or "",
        "truncated": truncated,
    }


# ---------- 本地账号标废与事件入库 ----------
def _mark_accounts_deactivated_in_conn(
    conn,
    *,
    target_email: str,
    cloudmail_email_id: int,
    case_id: str,
    subject: str,
    ban_ts: int,
    ban_at_local: str,
    now: str,
) -> dict[str, Any]:
    """将本地所有匹配该邮箱的账号标为 deactivated，并记录封号邮件字段；返回主账号摘要。"""
    em = str(target_email or "").strip().lower()
    if not em:
        return {"account_id": None, "account_plan": "", "account_paid_at": "", "sale_status": "", "newly_deactivated": 0}

    rows = conn.execute(
        "SELECT id, archived, payload FROM accounts WHERE account_email_lower(email) = ? ORDER BY archived ASC, id DESC",
        (em,),
    ).fetchall()
    if not rows:
        return {"account_id": None, "account_plan": "", "account_paid_at": "", "sale_status": "", "newly_deactivated": 0}

    primary_info: dict[str, Any] | None = None
    newly_deactivated = 0
    err_text = f"封号邮件: {subject[:180]}" if subject else "封号邮件: OpenAI Access Deactivated"

    for rec in rows:
        aid = int(rec["id"])
        try:
            payload = json.loads(rec["payload"] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        plan_str = str(payload.get("current_plan_type") or payload.get("plan_type") or "").strip().lower()
        paid_at, _ = paid_ext.compute_account_paid_time(payload)
        sale_status = sale_ext.resolve_account_sale_status(payload)
        if primary_info is None:
            primary_info = {
                "account_id": aid,
                "account_plan": plan_str,
                "account_paid_at": paid_at or "",
                "sale_status": sale_status,
            }

        prev_status = str(payload.get("live_check_status") or "").strip().lower()
        changed = False
        if prev_status != "deactivated":
            payload["live_check_status"] = "deactivated"
            payload["live_check_ok"] = False
            payload["live_check_error"] = err_text
            payload["live_checked_at"] = ban_at_local or now
            newly_deactivated += 1
            changed = True
        elif not payload.get("live_check_error"):
            payload["live_check_error"] = err_text
            changed = True

        # 记录最早一次封号邮件精确时间，用于封号率与补发核对
        prev_ban_ts = int(payload.get("ban_email_ts") or 0)
        if ban_ts > 0 and (prev_ban_ts <= 0 or ban_ts < prev_ban_ts):
            payload["ban_email_ts"] = ban_ts
            payload["ban_email_at"] = ban_at_local
            payload["ban_email_id"] = int(cloudmail_email_id)
            payload["ban_email_subject"] = subject
            if case_id:
                payload["ban_email_case_id"] = case_id
            changed = True
        elif not payload.get("ban_email_subject") and subject:
            payload["ban_email_subject"] = subject
            if case_id:
                payload["ban_email_case_id"] = case_id
            changed = True

        if changed:
            payload["updated_at"] = now
            conn.execute(
                "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
                (now, json.dumps(payload, ensure_ascii=False), aid),
            )

    assert primary_info is not None
    primary_info["newly_deactivated"] = newly_deactivated
    return primary_info


# ---------- 补发预警核对（双向：封号同步 + 订单入库） ----------
def _format_reissue_reason(delta_seconds: int) -> tuple[str, str]:
    if delta_seconds <= 0:
        mins = abs(delta_seconds) / 60.0
        return "banned_before_sale", f"封号后售出（售出晚于封号 {mins:.1f} 分钟）"
    mins = delta_seconds / 60.0
    return "banned_within_window", f"售出后 {mins:.1f} 分钟内封号"


def _upsert_reissue_alert_in_conn(
    conn,
    *,
    trade_no: str,
    email: str,
    account_id: int | None,
    ban_event_id: int | None,
    goods_id: int,
    goods_name: str,
    sold_ts: int,
    ban_ts: int,
    ban_at_local: str,
    now: str,
) -> bool:
    """幂等写入待补发预警；若该 (trade_no, email) 已标记 reissued/ignored 则保持原状不重复提醒。"""
    tn = str(trade_no or "").strip()
    em = str(email or "").strip().lower()
    if not tn or not em or sold_ts <= 0 or ban_ts <= 0:
        return False

    delta = int(ban_ts - sold_ts)
    trigger_reason, _ = _format_reissue_reason(delta)
    sold_at = shop_ext._ts_to_iso(sold_ts)
    eff_ban_at = ban_at_local or shop_ext._ts_to_iso(ban_ts)

    existing = conn.execute(
        "SELECT id, status, ban_ts FROM ban_reissue_alerts WHERE trade_no = ? AND email = ?",
        (tn, em),
    ).fetchone()
    if existing is not None:
        if str(existing["status"]) == "pending":
            # 若发现更早的封号邮件时间则更新
            old_ban_ts = int(existing["ban_ts"] or 0)
            if old_ban_ts <= 0 or ban_ts < old_ban_ts:
                conn.execute(
                    """
                    UPDATE ban_reissue_alerts
                    SET account_id = COALESCE(?, account_id),
                        ban_event_id = COALESCE(?, ban_event_id),
                        goods_id = CASE WHEN ? > 0 THEN ? ELSE goods_id END,
                        goods_name = COALESCE(NULLIF(?, ''), goods_name),
                        sold_ts = ?, sold_at = ?, ban_ts = ?, ban_at = ?,
                        delta_seconds = ?, trigger_reason = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        account_id,
                        ban_event_id,
                        goods_id,
                        goods_id,
                        goods_name,
                        sold_ts,
                        sold_at,
                        ban_ts,
                        eff_ban_at,
                        delta,
                        trigger_reason,
                        now,
                        int(existing["id"]),
                    ),
                )
        return False

    conn.execute(
        """
        INSERT INTO ban_reissue_alerts(
            trade_no, email, account_id, ban_event_id, goods_id, goods_name,
            sold_ts, sold_at, ban_ts, ban_at, delta_seconds, trigger_reason,
            status, note, resolved_at, created_at, updated_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', '', ?, ?)
        """,
        (
            tn,
            em,
            account_id,
            ban_event_id,
            int(goods_id or 0),
            str(goods_name or ""),
            int(sold_ts),
            sold_at,
            int(ban_ts),
            eff_ban_at,
            delta,
            trigger_reason,
            now,
            now,
        ),
    )
    return True


def check_order_items_for_reissue_in_conn(conn, trade_no: str, *, now: str) -> int:
    """订单入库后即时反向核对：若订单中的卡密已封号（封号后售出或售出后窗口内封号），立即生成补发预警。"""
    tn = str(trade_no or "").strip()
    if not tn:
        return 0
    order = conn.execute(
        "SELECT trade_no, goods_id, goods_name, remote_status, create_time, success_time FROM wzyp_orders WHERE trade_no = ?",
        (tn,),
    ).fetchone()
    if order is None:
        return 0
    if int(order["remote_status"] or 1) == 3:
        # 订单已退款则自动消解尚未人工处理的待补发提醒
        conn.execute(
            """
            UPDATE ban_reissue_alerts
            SET status = 'ignored', note = COALESCE(NULLIF(note, ''), '订单已退款，自动取消补发提醒'),
                resolved_at = ?, updated_at = ?
            WHERE trade_no = ? AND status = 'pending'
            """,
            (now, now, tn),
        )
        return 0

    sold_ts = int(order["success_time"] or order["create_time"] or 0)
    if sold_ts <= 0:
        return 0
    window_sec = _configured_reissue_window_minutes() * 60
    goods_id = int(order["goods_id"] or 0)
    goods_name = str(order["goods_name"] or "")

    items = conn.execute(
        "SELECT email, account_id FROM wzyp_order_items WHERE trade_no = ?",
        (tn,),
    ).fetchall()
    added = 0
    for it in items:
        em = str(it["email"] or "").strip().lower()
        if not em:
            continue
        acc_id = int(it["account_id"]) if it["account_id"] is not None else None
        ev = conn.execute(
            """
            SELECT id, ban_ts, ban_at_local, account_id
            FROM ban_email_events
            WHERE target_email = ? AND ban_ts > 0
            ORDER BY ban_ts ASC LIMIT 1
            """,
            (em,),
        ).fetchone()
        ban_ts = int(ev["ban_ts"]) if ev else 0
        ban_at_local = str(ev["ban_at_local"] or "") if ev else ""
        ban_event_id = int(ev["id"]) if ev else None
        if ban_ts <= 0 and acc_id is not None:
            rec = conn.execute(
                "SELECT json_extract(payload, '$.ban_email_ts') AS bts, json_extract(payload, '$.ban_email_at') AS bat FROM accounts WHERE id = ?",
                (acc_id,),
            ).fetchone()
            if rec and rec["bts"]:
                try:
                    ban_ts = int(rec["bts"])
                    ban_at_local = str(rec["bat"] or "")
                except (TypeError, ValueError):
                    ban_ts = 0
        if ban_ts > 0 and ban_ts <= sold_ts + window_sec:
            if _upsert_reissue_alert_in_conn(
                conn,
                trade_no=tn,
                email=em,
                account_id=acc_id or (int(ev["account_id"]) if ev and ev["account_id"] is not None else None),
                ban_event_id=ban_event_id,
                goods_id=goods_id,
                goods_name=goods_name,
                sold_ts=sold_ts,
                ban_ts=ban_ts,
                ban_at_local=ban_at_local,
                now=now,
            ):
                added += 1
    return added


def evaluate_reissue_alerts_for_emails_in_conn(
    conn,
    target_emails: list[str] | set[str],
    *,
    now: str,
) -> int:
    """将给定封号邮箱集合与本地已完成订单核对，命中封号后售出或售出后窗口内封号则写入补发提醒。"""
    clean_emails = sorted({str(e or "").strip().lower() for e in target_emails if str(e or "").strip()})
    if not clean_emails:
        return 0
    window_sec = _configured_reissue_window_minutes() * 60
    added = 0

    for start in range(0, len(clean_emails), 200):
        chunk = clean_emails[start : start + 200]
        marks = ",".join("?" for _ in chunk)
        # 取每个邮箱最早的封号事件
        ev_map: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
            f"""
            SELECT id, target_email, account_id, ban_ts, ban_at_local
            FROM ban_email_events
            WHERE target_email IN ({marks}) AND ban_ts > 0
            ORDER BY ban_ts ASC, id ASC
            """,
            chunk,
        ).fetchall():
            em = str(r["target_email"]).lower()
            if em not in ev_map:
                ev_map[em] = dict(r)
        if not ev_map:
            continue

        order_rows = conn.execute(
            f"""
            SELECT i.trade_no, lower(i.email) AS email, i.account_id,
                   o.goods_id, o.goods_name, o.create_time, o.success_time, o.remote_status
            FROM wzyp_order_items i
            JOIN wzyp_orders o ON o.trade_no = i.trade_no
            WHERE lower(i.email) IN ({marks}) AND o.remote_status = 1
            """,
            chunk,
        ).fetchall()

        for orow in order_rows:
            em = str(orow["email"] or "").lower()
            ev = ev_map.get(em)
            if not ev:
                continue
            sold_ts = int(orow["success_time"] or orow["create_time"] or 0)
            ban_ts = int(ev["ban_ts"] or 0)
            if sold_ts <= 0 or ban_ts <= 0:
                continue
            if ban_ts <= sold_ts + window_sec:
                if _upsert_reissue_alert_in_conn(
                    conn,
                    trade_no=str(orow["trade_no"]),
                    email=em,
                    account_id=int(orow["account_id"]) if orow["account_id"] is not None else (
                        int(ev["account_id"]) if ev["account_id"] is not None else None
                    ),
                    ban_event_id=int(ev["id"]),
                    goods_id=int(orow["goods_id"] or 0),
                    goods_name=str(orow["goods_name"] or ""),
                    sold_ts=sold_ts,
                    ban_ts=ban_ts,
                    ban_at_local=str(ev["ban_at_local"] or ""),
                    now=now,
                ):
                    added += 1
    return added


# ---------- 链动小铺全商品未售库存清理 ----------
def _sync_recent_orders_for_bans(
    db_module,
    cli: WzypClient,
    *,
    min_ban_ts: int,
    now_ts: int,
) -> int:
    """针对新封号时间附近拉取 1 页最近已完成订单（极轻开销），避免 10 分钟定时未跑前漏检刚售出的订单。"""
    if min_ban_ts <= 0:
        return 0
    window_sec = _configured_reissue_window_minutes() * 60
    q_start = max(0, min_ban_ts - window_sec - 1800)
    page_res = cli.list_orders(
        current=1,
        page_size=50,
        status=1,
        start_time=q_start,
        end_time=max(now_ts, min_ban_ts + 60),
        throttle=True,
    )
    rows = page_res.get("list") or []
    if not rows:
        return 0

    trade_nos = [str(r.get("trade_no") or "").strip() for r in rows if isinstance(r, dict) and str(r.get("trade_no") or "").strip()]
    if not trade_nos:
        return 0

    cached: set[str] = set()
    with _read_ctx(db_module), closing(db_module._sqlite_conn()) as conn:
        marks = ",".join("?" for _ in trade_nos)
        for rec in conn.execute(
            f"SELECT trade_no FROM wzyp_orders WHERE trade_no IN ({marks}) AND cards_count > 0",
            trade_nos,
        ).fetchall():
            cached.add(str(rec["trade_no"]))

    ingested = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        tn = str(row.get("trade_no") or "").strip()
        if not tn or tn in cached:
            continue
        detail = cli.get_order_info(tn, throttle=True)
        now_step = db_module._now()
        with db_module._LOCK, closing(db_module._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            shop_ext._ingest_order_detail_in_conn(conn, list_row=row, detail=detail, now=now_step)
        ingested += 1
    return ingested


def _validate_yyyy_mm_dd(value: str, field_name: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"{field_name} 格式必须是 YYYY-MM-DD") from exc
    return text


def _supports_keyword_card_lookup(cli: Any) -> bool:
    """判断客户端是否支持按 keywords 精准查询单商品在售卡密（兼容仅覆写 list_all_cards_with_meta 的测试桩）。"""
    if not callable(getattr(cli, "list_cards", None)):
        return False
    if isinstance(cli, WzypClient) and type(cli) is not WzypClient:
        if type(cli).list_cards is WzypClient.list_cards and (
            type(cli).list_all_cards_with_meta is not WzypClient.list_all_cards_with_meta
            or type(cli).list_all_cards is not WzypClient.list_all_cards
        ):
            return False
    return True


def _normalize_deactivated_source(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("live_check", "codex", "password_setup", "shop_sync", "manual_scan"):
        return val
    return "live_check"


def _loss_source_from_deact_source(raw: Any) -> str:
    val = _normalize_deactivated_source(raw)
    if val == "codex":
        return "codex_deactivated"
    if val == "password_setup":
        return "password_setup_deactivated"
    return "live_check_deactivated"


def _trigger_deactivated_cleanup_worker(db_module=None) -> bool:
    """唤醒去抖后台删库线程（仅在开启自动删库、已配小铺 Token 且非单元测试环境时启动）。"""
    global _DEACT_LAST_ENQUEUE_MONO
    _DEACT_LAST_ENQUEUE_MONO = time.monotonic()
    _DEACT_WAKE.set()
    if not bool(getattr(ban_cfg, "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK", True)):
        return False
    if not str(getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or "").strip():
        return False
    if "unittest" in sys.modules:
        return False
    ensure_deactivated_cleanup_started(db_module=db_module)
    return True


def on_account_deactivated(
    *,
    account_id: int | None = None,
    email: str = "",
    source: str = "live_check",
    reason: str = "",
    deactivated_at: str = "",
    goods_id_hint: int | None = None,
    card_id_hint: int | None = None,
    db_module=None,
    auto_trigger: bool = True,
) -> dict[str, Any]:
    """账号经查活/Codex/设密/卡网对齐判定已废后的零阻塞联动入口（<1ms，绝不阻塞查活线程）。

    性能边界：
    - 未上架账号：仅 1 次无锁主键读，0 写入、0 小铺 HTTP 请求；
    - 已售账号：仅在命中最近补发窗口内时写入补发预警，否则 0 写入、0 小铺 HTTP 请求；
    - 已上架账号：仅写入 1 条 `ban_deactivated_cleanups` 待清理记录并唤醒去抖后台线程批量处理。
    """
    d = db_module or _get_db()
    ensure_ban_schema(d)
    aid_in = int(account_id) if account_id is not None and int(account_id or 0) > 0 else None
    em_in = str(email or "").strip().lower()
    if aid_in is None and not em_in:
        return {"enqueued": False, "account_id": None, "email": "", "sale_status": "", "reissue_added": 0}

    # 1) 无锁单行读取账号销售状态与在售映射（不占用全局 db._LOCK）
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        if aid_in is not None:
            rec = conn.execute(
                "SELECT id, email, updated_at, payload FROM accounts WHERE id = ?",
                (aid_in,),
            ).fetchone()
        else:
            rec = conn.execute(
                "SELECT id, email, updated_at, payload FROM accounts WHERE account_email_lower(email) = ? "
                "ORDER BY archived ASC, id DESC LIMIT 1",
                (em_in,),
            ).fetchone()
        if rec is None:
            return {"enqueued": False, "account_id": aid_in, "email": em_in, "sale_status": "", "reissue_added": 0}
        aid = int(rec["id"])
        em = str(rec["email"] or "").strip().lower()
        try:
            payload = json.loads(rec["payload"] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        sale_status = sale_ext.resolve_account_sale_status(payload)
        listing_row = conn.execute(
            "SELECT goods_id, remote_card_id FROM wzyp_listings WHERE account_id = ? AND status = 'listed' ORDER BY id DESC LIMIT 1",
            (aid,),
        ).fetchone()
        has_active_listing = listing_row is not None
        eff_goods_id = (
            int(goods_id_hint or 0)
            or int(payload.get("sale_goods_id") or 0)
            or (int(listing_row["goods_id"] or 0) if listing_row else 0)
        )
        raw_cid = (
            card_id_hint
            if card_id_hint is not None and int(card_id_hint or 0) > 0
            else (
                payload.get("sale_card_id")
                or (listing_row["remote_card_id"] if listing_row else None)
            )
        )
        try:
            eff_card_id = int(raw_cid) if raw_cid not in (None, "", 0) else None
        except (TypeError, ValueError):
            eff_card_id = None

        # 对已售账号，先无锁走索引判断是否命中补发窗口内已完成订单（绝大多数老已售号直接 0 写入返回）
        recent_sold_orders: list[dict[str, Any]] = []
        deact_str = str(deactivated_at or payload.get("live_checked_at") or rec["updated_at"] or "").strip()
        deact_dt = _parse_local_datetime(deact_str)
        deact_ts = int(deact_dt.timestamp()) if deact_dt else int(time.time())
        if sale_status == sale_ext.SALE_STATUS_SOLD and not has_active_listing and em:
            win_sec = _configured_reissue_window_minutes() * 60
            min_sold_ts = max(0, deact_ts - win_sec)
            for orow in conn.execute(
                """
                SELECT i.trade_no, o.goods_id, o.goods_name, o.create_time, o.success_time
                FROM wzyp_order_items i
                JOIN wzyp_orders o ON o.trade_no = i.trade_no
                WHERE i.account_id = ?
                  AND o.remote_status = 1
                  AND COALESCE(NULLIF(o.success_time, 0), o.create_time) >= ?
                UNION
                SELECT i.trade_no, o.goods_id, o.goods_name, o.create_time, o.success_time
                FROM wzyp_order_items i
                JOIN wzyp_orders o ON o.trade_no = i.trade_no
                WHERE i.email = ?
                  AND o.remote_status = 1
                  AND COALESCE(NULLIF(o.success_time, 0), o.create_time) >= ?
                """,
                (aid, min_sold_ts, em, min_sold_ts),
            ).fetchall():
                sold_ts = int(orow["success_time"] or orow["create_time"] or 0)
                if sold_ts > 0 and deact_ts <= sold_ts + win_sec:
                    recent_sold_orders.append({
                        "trade_no": str(orow["trade_no"]),
                        "goods_id": int(orow["goods_id"] or 0),
                        "goods_name": str(orow["goods_name"] or ""),
                        "sold_ts": sold_ts,
                    })

        existing_dc = conn.execute(
            "SELECT status, source, goods_id, card_id FROM ban_deactivated_cleanups WHERE account_id = ?",
            (aid,),
        ).fetchone()

    # 2) 未上架账号直接退出：0 写入、0 网络
    if sale_status != sale_ext.SALE_STATUS_LISTED and not has_active_listing:
        reissue_added = 0
        if recent_sold_orders:
            now_r = d._now()
            with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                for orow in recent_sold_orders:
                    if _upsert_reissue_alert_in_conn(
                        conn,
                        trade_no=orow["trade_no"],
                        email=em,
                        account_id=aid,
                        ban_event_id=None,
                        goods_id=orow["goods_id"],
                        goods_name=orow["goods_name"],
                        sold_ts=orow["sold_ts"],
                        ban_ts=deact_ts,
                        ban_at_local=deact_str or now_r,
                        now=now_r,
                    ):
                        reissue_added += 1
        return {
            "enqueued": False,
            "account_id": aid,
            "email": em,
            "sale_status": sale_status,
            "reissue_added": reissue_added,
        }

    # 3) 已上架账号：幂等写入待清理队列并唤醒去抖后台删库线程
    norm_source = _normalize_deactivated_source(source)
    if existing_dc is not None and norm_source == "shop_sync":
        prev_dc_st = str(existing_dc["status"] or "")
        prev_dc_gid = int(existing_dc["goods_id"] or 0)
        prev_dc_cid = existing_dc["card_id"]
        # 卡网定时同步若遇到已失败记录且同卡密未变，留待手动重试或封号定时同步恢复，避免反复打小铺
        if prev_dc_st == "failed" and prev_dc_gid == eff_goods_id and prev_dc_cid == eff_card_id:
            return {
                "enqueued": False,
                "account_id": aid,
                "email": em,
                "sale_status": sale_status,
                "goods_id": eff_goods_id,
                "card_id": eff_card_id,
                "reissue_added": 0,
            }
        if prev_dc_st == "pending" and prev_dc_gid == eff_goods_id and prev_dc_cid == eff_card_id:
            if auto_trigger:
                _trigger_deactivated_cleanup_worker(db_module=d)
            return {
                "enqueued": True,
                "account_id": aid,
                "email": em,
                "sale_status": sale_status,
                "goods_id": eff_goods_id,
                "card_id": eff_card_id,
                "reissue_added": 0,
            }

    now = d._now()
    clean_reason = str(reason or payload.get("live_check_error") or "account_deactivated").strip()[:300]
    eff_deact_at = deact_str or now
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO ban_deactivated_cleanups(
                account_id, email, source, reason, goods_id, card_id,
                status, deactivated_at, created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                email = excluded.email,
                source = CASE
                    WHEN excluded.source = 'shop_sync'
                     AND ban_deactivated_cleanups.source IN ('live_check', 'codex', 'password_setup')
                    THEN ban_deactivated_cleanups.source
                    ELSE excluded.source
                END,
                reason = CASE WHEN excluded.reason != '' THEN excluded.reason ELSE ban_deactivated_cleanups.reason END,
                goods_id = CASE WHEN excluded.goods_id > 0 THEN excluded.goods_id ELSE ban_deactivated_cleanups.goods_id END,
                card_id = COALESCE(excluded.card_id, ban_deactivated_cleanups.card_id),
                status = 'pending',
                error = '',
                deactivated_at = CASE WHEN excluded.deactivated_at != '' THEN excluded.deactivated_at ELSE ban_deactivated_cleanups.deactivated_at END,
                updated_at = excluded.updated_at
            """,
            (aid, em, norm_source, clean_reason, eff_goods_id, eff_card_id, eff_deact_at, now, now),
        )

    if auto_trigger:
        _trigger_deactivated_cleanup_worker(db_module=d)
    return {
        "enqueued": True,
        "account_id": aid,
        "email": em,
        "sale_status": sale_status,
        "goods_id": eff_goods_id,
        "card_id": eff_card_id,
        "reissue_added": 0,
    }


def enqueue_listed_deactivated_accounts(
    db_module=None,
    *,
    include_without_goods_id: bool = False,
) -> int:
    """用表达式索引快速扫描本地仍标为「已上架」的已废账号并补入待清理队列（默认仅扫已关联小铺商品的账号）。"""
    d = db_module or _get_db()
    ensure_ban_schema(d)
    candidates: list[dict[str, Any]] = []
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        existing_rows = {
            int(r["account_id"]): (str(r["status"]), r["card_id"])
            for r in conn.execute("SELECT account_id, status, card_id FROM ban_deactivated_cleanups").fetchall()
        }
        active_listings: dict[int, tuple[int, int | None]] = {}
        for lr in conn.execute(
            "SELECT account_id, goods_id, remote_card_id FROM wzyp_listings WHERE status = 'listed' AND account_id IS NOT NULL"
        ).fetchall():
            active_listings[int(lr["account_id"])] = (
                int(lr["goods_id"] or 0),
                int(lr["remote_card_id"]) if lr["remote_card_id"] is not None else None,
            )

        rows = conn.execute(
            """
            SELECT id, email, updated_at, payload
            FROM accounts
            WHERE archived IN (0, 1)
              AND lower(COALESCE(CAST(json_extract(payload, '$.live_check_status') AS TEXT), '')) = 'deactivated'
            UNION
            SELECT id, email, updated_at, payload
            FROM accounts
            WHERE archived IN (0, 1)
              AND lower(COALESCE(CAST(json_extract(payload, '$.codex_status') AS TEXT), '')) = 'deactivated'
            """
        ).fetchall()

        for ar in rows:
            aid = int(ar["id"])
            em = str(ar["email"] or "").strip().lower()
            if not em:
                continue
            try:
                pl = json.loads(ar["payload"] or "{}")
            except Exception:
                pl = {}
            if not isinstance(pl, dict):
                continue
            st = sale_ext.resolve_account_sale_status(pl)
            lst_info = active_listings.get(aid)
            if st != sale_ext.SALE_STATUS_LISTED and lst_info is None:
                continue
            gid = int(pl.get("sale_goods_id") or 0) or (lst_info[0] if lst_info else 0)
            if gid <= 0 and not include_without_goods_id:
                continue
            raw_cid = pl.get("sale_card_id") or (lst_info[1] if lst_info else None)
            try:
                cid = int(raw_cid) if raw_cid not in (None, "", 0) else None
            except (TypeError, ValueError):
                cid = None

            prev = existing_rows.get(aid)
            if prev is not None and prev[0] in ("pending", "failed"):
                continue
            # 已处理过且卡密 ID 未变化（未重新上架）则不再重复入队
            if prev is not None and prev[0] in ("deleted", "not_in_stock", "skipped_sold") and prev[1] == cid:
                continue
            candidates.append({
                "account_id": aid,
                "email": em,
                "goods_id": gid,
                "card_id": cid,
                "reason": str(pl.get("live_check_error") or pl.get("codex_error") or "account_deactivated")[:300],
                "deactivated_at": str(pl.get("live_checked_at") or ar["updated_at"] or ""),
            })

    if not candidates:
        return 0
    now = d._now()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for c in candidates:
            conn.execute(
                """
                INSERT INTO ban_deactivated_cleanups(
                    account_id, email, source, reason, goods_id, card_id,
                    status, deactivated_at, created_at, updated_at
                )
                VALUES(?, ?, 'live_check', ?, ?, ?, 'pending', ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    email = excluded.email,
                    goods_id = CASE WHEN excluded.goods_id > 0 THEN excluded.goods_id ELSE ban_deactivated_cleanups.goods_id END,
                    card_id = COALESCE(excluded.card_id, ban_deactivated_cleanups.card_id),
                    status = 'pending',
                    error = '',
                    deactivated_at = CASE WHEN excluded.deactivated_at != '' THEN excluded.deactivated_at ELSE ban_deactivated_cleanups.deactivated_at END,
                    updated_at = excluded.updated_at
                """,
                (c["account_id"], c["email"], c["reason"], c["goods_id"], c["card_id"], c["deactivated_at"], now, now),
            )
    return len(candidates)


def _persist_deactivated_deleted_cards(
    db_module,
    deact_by_email: dict[str, list[dict[str, Any]]],
    deleted_by_email: dict[str, list[dict[str, Any]]],
    persisted_deact_emails: set[str],
    *,
    already_accounted_emails: set[str] | None = None,
) -> None:
    """将查活标废队列中已成功删除的小铺卡密原子落库，并回退账号为未上架。

    若同一邮箱在本次运行中已由 `_persist_deleted_cards_for_emails` 写入 `ban_email_events` 并扣减过库存，
    则此处仅标记 `ban_deactivated_cleanups.status='deleted'`（`deleted_count=0`），绝不重复扣减库存或重复累计删库数。
    """
    to_persist = [
        em
        for em in deleted_by_email
        if em in deact_by_email and em not in persisted_deact_emails and deleted_by_email.get(em)
    ]
    if not to_persist:
        return
    accounted = already_accounted_emails or set()
    now_done = db_module._now()
    with db_module._LOCK, closing(db_module._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        goods_deleted_counts: dict[int, int] = {}
        for em in to_persist:
            dels = deleted_by_email[em]
            q_rows = deact_by_email.get(em) or []
            first_del = dels[0]
            fgid = int(first_del["goods_id"])
            fgname = str(first_del["goods_name"])
            already_counted = em in accounted
            if not already_counted:
                for it in dels:
                    goods_deleted_counts[int(it["goods_id"])] = goods_deleted_counts.get(int(it["goods_id"]), 0) + 1
            cards_json = json.dumps(
                [{"goods_id": x["goods_id"], "card_id": x["card_id"]} for x in dels],
                ensure_ascii=False,
            )
            for idx, qr in enumerate(q_rows):
                aid = int(qr["account_id"])
                if idx == 0:
                    conn.execute(
                        """
                        UPDATE ban_deactivated_cleanups
                        SET status = 'deleted',
                            deleted_count = ?,
                            deleted_goods_id = ?,
                            deleted_goods_name = ?,
                            deleted_card_ids_json = ?,
                            error = '',
                            attempts = attempts + 1,
                            cleaned_at = ?,
                            updated_at = ?
                        WHERE account_id = ?
                        """,
                        (0 if already_counted else len(dels), fgid, fgname, cards_json, now_done, now_done, aid),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE ban_deactivated_cleanups
                        SET status = 'not_in_stock',
                            error = '',
                            attempts = attempts + 1,
                            cleaned_at = ?,
                            updated_at = ?
                        WHERE account_id = ?
                        """,
                        (now_done, now_done, aid),
                    )
                if not already_counted:
                    rec = conn.execute("SELECT payload FROM accounts WHERE id = ?", (aid,)).fetchone()
                    if rec:
                        try:
                            pl = json.loads(rec["payload"] or "{}")
                        except Exception:
                            pl = {}
                        if isinstance(pl, dict):
                            cur_st = sale_ext.resolve_account_sale_status(pl)
                            if cur_st == sale_ext.SALE_STATUS_LISTED:
                                sale_ext.apply_unified_sale_status_in_conn(
                                    conn,
                                    target_status=sale_ext.SALE_STATUS_UNLISTED,
                                    target_ids=[aid],
                                    now=now_done,
                                    extra_fields={
                                        "sale_card_id": None,
                                        "sale_goods_id": fgid,
                                        "sale_goods_name": fgname,
                                        "ban_stock_deleted": True,
                                        "ban_stock_deleted_at": now_done,
                                    },
                                )
                            else:
                                pl["ban_stock_deleted"] = True
                                pl["ban_stock_deleted_at"] = now_done
                                if not pl.get("sale_goods_id"):
                                    pl["sale_goods_id"] = fgid
                                    pl["sale_goods_name"] = fgname
                                pl["updated_at"] = now_done
                                conn.execute(
                                    "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
                                    (now_done, json.dumps(pl, ensure_ascii=False), aid),
                                )
                    conn.execute(
                        "UPDATE wzyp_listings SET status = 'banned_deleted', updated_at = ? WHERE account_id = ? AND status = 'listed'",
                        (now_done, aid),
                    )
                    conn.execute(
                        """
                        UPDATE wzyp_discrepancies
                        SET status = 'resolved', resolution = 'ban_auto_deleted', resolved_at = ?
                        WHERE status = 'pending' AND account_id = ? AND kind IN ('missing_from_shop', 'untracked_on_shop')
                        """,
                        (now_done, aid),
                    )
            persisted_deact_emails.add(em)

        for gid, cnt in goods_deleted_counts.items():
            conn.execute(
                "UPDATE wzyp_goods SET stock_count = MAX(0, stock_count - ?), updated_at = ? WHERE goods_id = ?",
                (cnt, now_done, gid),
            )


def _reconcile_unfound_deactivated_items(
    db_module,
    cli: WzypClient,
    unfound_rows: list[dict[str, Any]],
) -> tuple[int, int]:
    """对未在远程在售库存中找到的已废上架账号：先查已完成订单防误判，仅确认未售的才回退本地状态为未上架。

    安全边界：
    - 因达到单批反查上限（`_MAX_DEACT_ORDER_FALLBACK_LOOKUPS`）而被延后的项，保留 `status='pending'`，绝不误回退；
    - 远程查单返回临时 `WzypError` 的项，标记 `status='failed'` 待重试，绝不误当未售回退。
    返回 (reverted_unlisted_count, orders_synced_count)。
    """
    if not unfound_rows:
        return 0, 0

    emails = sorted({str(r["email"] or "").strip().lower() for r in unfound_rows if str(r["email"] or "").strip()})
    sold_emails_local: set[str] = set()
    if emails:
        with _read_ctx(db_module), closing(db_module._sqlite_conn()) as conn:
            for start in range(0, len(emails), 400):
                chunk = emails[start : start + 400]
                marks = ",".join("?" for _ in chunk)
                for rec in conn.execute(
                    f"""
                    SELECT DISTINCT i.email AS email
                    FROM wzyp_order_items i
                    JOIN wzyp_orders o ON o.trade_no = i.trade_no
                    WHERE i.email IN ({marks}) AND o.remote_status = 1
                    """,
                    chunk,
                ).fetchall():
                    sold_emails_local.add(str(rec["email"]).lower())

    sold_emails_remote: set[str] = set()
    verified_not_sold_emails: set[str] = set()
    lookup_error_by_email: dict[str, str] = {}
    deferred_emails: set[str] = set()
    orders_synced = 0
    order_lookups = 0
    for row in unfound_rows:
        em = str(row["email"] or "").strip().lower()
        if not em or em in sold_emails_local or em in sold_emails_remote or em in verified_not_sold_emails or em in lookup_error_by_email or em in deferred_emails:
            continue
        if order_lookups >= _MAX_DEACT_ORDER_FALLBACK_LOOKUPS:
            deferred_emails.add(em)
            continue
        order_lookups += 1
        try:
            fb_res = cli.list_orders(current=1, page_size=5, status=1, card_no=em, throttle=True)
            matched_order = False
            for fb_row in fb_res.get("list") or []:
                fb_tn = str(fb_row.get("trade_no") or "").strip()
                if not fb_tn:
                    continue
                fb_detail = cli.get_order_info(fb_tn, throttle=True)
                now_fb = db_module._now()
                with db_module._LOCK, closing(db_module._sqlite_conn()) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    shop_ext._ingest_order_detail_in_conn(conn, list_row=fb_row, detail=fb_detail, now=now_fb)
                orders_synced += 1
                sold_emails_remote.add(em)
                matched_order = True
                break
            if not matched_order:
                verified_not_sold_emails.add(em)
        except (WzypAuthError, WzypRateLimitError):
            raise
        except WzypError as exc:
            lookup_error_by_email[em] = str(exc)[:300]

    reverted = 0
    now_done = db_module._now()
    with db_module._LOCK, closing(db_module._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in unfound_rows:
            aid = int(row["account_id"])
            em = str(row["email"] or "").strip().lower()
            is_sold = em in sold_emails_local or em in sold_emails_remote
            rec = conn.execute("SELECT payload FROM accounts WHERE id = ?", (aid,)).fetchone()
            pl: dict[str, Any] = {}
            if rec:
                try:
                    parsed = json.loads(rec["payload"] or "{}")
                    if isinstance(parsed, dict):
                        pl = parsed
                except Exception:
                    pl = {}
            cur_st = sale_ext.resolve_account_sale_status(pl) if pl else ""
            if cur_st == sale_ext.SALE_STATUS_SOLD:
                is_sold = True

            if is_sold:
                conn.execute(
                    """
                    UPDATE ban_deactivated_cleanups
                    SET status = 'skipped_sold', error = '', attempts = attempts + 1,
                        cleaned_at = ?, updated_at = ?
                    WHERE account_id = ?
                    """,
                    (now_done, now_done, aid),
                )
                continue

            if em in lookup_error_by_email:
                conn.execute(
                    """
                    UPDATE ban_deactivated_cleanups
                    SET status = 'failed', error = ?, attempts = attempts + 1, updated_at = ?
                    WHERE account_id = ?
                    """,
                    (lookup_error_by_email[em], now_done, aid),
                )
                continue

            if em not in verified_not_sold_emails:
                # 达到单批反查上限而延后：保留 pending，绝不误回退为未上架
                continue

            if cur_st == sale_ext.SALE_STATUS_LISTED:
                revert_extra: dict[str, Any] = {"sale_card_id": None}
                keep_gid = int(pl.get("sale_goods_id") or 0) or int(row.get("goods_id") or 0)
                keep_gname = str(pl.get("sale_goods_name") or "").strip()
                if keep_gid > 0:
                    revert_extra["sale_goods_id"] = keep_gid
                    if keep_gname:
                        revert_extra["sale_goods_name"] = keep_gname
                sale_ext.apply_unified_sale_status_in_conn(
                    conn,
                    target_status=sale_ext.SALE_STATUS_UNLISTED,
                    target_ids=[aid],
                    now=now_done,
                    extra_fields=revert_extra,
                )
                reverted += 1

            conn.execute(
                """
                UPDATE ban_deactivated_cleanups
                SET status = 'not_in_stock', error = '', attempts = attempts + 1,
                    cleaned_at = ?, updated_at = ?
                WHERE account_id = ?
                """,
                (now_done, now_done, aid),
            )
            conn.execute(
                "UPDATE wzyp_listings SET status = 'banned_deleted', updated_at = ? WHERE account_id = ? AND status = 'listed'",
                (now_done, aid),
            )
            conn.execute(
                """
                UPDATE wzyp_discrepancies
                SET status = 'resolved', resolution = 'ban_auto_reverted', resolved_at = ?
                WHERE status = 'pending' AND account_id = ? AND kind IN ('missing_from_shop', 'untracked_on_shop')
                """,
                (now_done, aid),
            )
    return reverted, orders_synced


def _delete_matched_cards_on_goods(
    cli: WzypClient,
    gid: int,
    gname: str,
    matched_cards: list[tuple[int, str]],
    deleted_records: list[dict[str, Any]],
    deleted_by_email: dict[str, list[dict[str, Any]]],
) -> None:
    if not matched_cards:
        return
    card_ids = [cid for cid, _ in matched_cards]
    email_by_cid = {cid: em for cid, em in matched_cards}
    if len(card_ids) > 1 and hasattr(cli, "batch_delete_cards"):
        try:
            cli.batch_delete_cards(gid, card_ids)
            for cid in card_ids:
                em = email_by_cid[cid]
                item_rec = {"goods_id": gid, "goods_name": gname, "card_id": cid, "email": em}
                deleted_records.append(item_rec)
                deleted_by_email.setdefault(em, []).append(item_rec)
            return
        except (WzypAuthError, WzypRateLimitError):
            raise
        except WzypError as batch_exc:
            logger.warning("[BanMonitor] 商品 #%s 批量删除失败，回退逐条删除：%s", gid, batch_exc)
    for cid in card_ids:
        cli.delete_card(gid, cid)
        em = email_by_cid[cid]
        item_rec = {"goods_id": gid, "goods_name": gname, "card_id": cid, "email": em}
        deleted_records.append(item_rec)
        deleted_by_email.setdefault(em, []).append(item_rec)


def _persist_deleted_cards_for_emails(
    db_module,
    pending_by_email: dict[str, list[dict[str, Any]]],
    deleted_by_email: dict[str, list[dict[str, Any]]],
    persisted_emails: set[str],
) -> None:
    """将已远程删除成功的卡密原子落库，确保中途遇到 403/网络异常也不会丢失已删记录。"""
    to_persist = [
        em
        for em in deleted_by_email
        if em in pending_by_email and em not in persisted_emails and deleted_by_email.get(em)
    ]
    if not to_persist:
        return
    now_done = db_module._now()
    with db_module._LOCK, closing(db_module._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        goods_deleted_counts: dict[int, int] = {}
        for em in to_persist:
            dels = deleted_by_email[em]
            ev_rows = pending_by_email.get(em) or []
            first_del = dels[0]
            fgid = int(first_del["goods_id"])
            fgname = str(first_del["goods_name"])
            for it in dels:
                goods_deleted_counts[int(it["goods_id"])] = goods_deleted_counts.get(int(it["goods_id"]), 0) + 1
            for idx, ev in enumerate(ev_rows):
                if idx == 0:
                    ev_ban_ts = int(ev.get("ban_ts") or 0)
                    snap_cost = shop_ext.resolve_goods_default_cost_for_ts_in_conn(conn, fgid, ev_ban_ts)
                    conn.execute(
                        """
                        UPDATE ban_email_events
                        SET stock_cleanup_status = 'deleted',
                            stock_deleted_count = ?,
                            deleted_goods_id = ?,
                            deleted_goods_name = ?,
                            deleted_card_ids_json = ?,
                            snapshot_loss_cost = COALESCE(snapshot_loss_cost, ?),
                            stock_cleanup_error = '',
                            stock_cleaned_at = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            len(dels),
                            fgid,
                            fgname,
                            json.dumps([{"goods_id": x["goods_id"], "card_id": x["card_id"]} for x in dels], ensure_ascii=False),
                            snap_cost,
                            now_done,
                            now_done,
                            int(ev["id"]),
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE ban_email_events
                        SET stock_cleanup_status = 'not_in_stock',
                            stock_cleanup_error = '',
                            stock_cleaned_at = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_done, now_done, int(ev["id"])),
                    )

            acc = shop_ext._match_account_by_email_in_conn(conn, em)
            if acc:
                aid = int(acc["id"])
                if acc["sale_status"] == sale_ext.SALE_STATUS_LISTED:
                    sale_ext.apply_unified_sale_status_in_conn(
                        conn,
                        target_status=sale_ext.SALE_STATUS_UNLISTED,
                        target_ids=[aid],
                        now=now_done,
                        extra_fields={
                            "sale_card_id": None,
                            "sale_goods_id": fgid,
                            "sale_goods_name": fgname,
                            "ban_stock_deleted": True,
                            "ban_stock_deleted_at": now_done,
                        },
                    )
                else:
                    rec_p = conn.execute("SELECT payload FROM accounts WHERE id = ?", (aid,)).fetchone()
                    if rec_p:
                        try:
                            pl = json.loads(rec_p["payload"] or "{}")
                        except Exception:
                            pl = {}
                        if isinstance(pl, dict):
                            pl["ban_stock_deleted"] = True
                            pl["ban_stock_deleted_at"] = now_done
                            if not pl.get("sale_goods_id"):
                                pl["sale_goods_id"] = fgid
                                pl["sale_goods_name"] = fgname
                            pl["updated_at"] = now_done
                            conn.execute(
                                "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
                                (now_done, json.dumps(pl, ensure_ascii=False), aid),
                            )
                conn.execute(
                    "UPDATE wzyp_listings SET status = 'banned_deleted', updated_at = ? WHERE account_id = ? AND status = 'listed'",
                    (now_done, aid),
                )
                conn.execute(
                    """
                    UPDATE wzyp_discrepancies
                    SET status = 'resolved', resolution = 'ban_auto_deleted', resolved_at = ?
                    WHERE status = 'pending' AND account_id = ? AND kind IN ('missing_from_shop', 'untracked_on_shop')
                    """,
                    (now_done, aid),
                )
            else:
                conn.execute(
                    "UPDATE wzyp_listings SET status = 'banned_deleted', updated_at = ? WHERE lower(email) = ? AND status = 'listed'",
                    (now_done, em),
                )
            persisted_emails.add(em)

        for gid, cnt in goods_deleted_counts.items():
            conn.execute(
                "UPDATE wzyp_goods SET stock_count = MAX(0, stock_count - ?), updated_at = ? WHERE goods_id = ?",
                (cnt, now_done, gid),
            )


def cleanup_banned_wzyp_stock(
    *,
    db_module=None,
    client: WzypClient | None = None,
    sync_recent_orders: bool = False,
    delete_stock: bool = True,
    min_ban_ts: int = 0,
    now_ts: int | None = None,
    respect_scheduler_pause: bool = False,
    include_deactivated_queue: bool = True,
    only_pending_deactivated: bool = False,
    sweep_listed_deactivated: bool = False,
) -> dict[str, Any]:
    """扫描待处理的封号邮件记录与查活标废上架队列，自动删除链动小铺在售卡密并同步本地销售状态。

    性能优化：
    - 仅存在已知 `goods_id` 的查活标废记录时，走定向快路径（<=5 条按 keywords 精准检索，>5 条仅扫目标商品），
      无需拉取全店商品目录与无关商品卡密；
    - 存在封号邮件待清理或未知商品记录时，全店有库存商品仅单趟扫描即可同时完成两类队列的匹配与批量删库。
    """
    d = db_module or _get_db()
    ensure_ban_schema(d)

    if not _CLEANUP_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "busy": True,
            "pending_checked": 0,
            "deactivated_checked": 0,
            "deactivated_reverted": 0,
            "goods_scanned": 0,
            "cards_deleted": 0,
            "deleted_items": [],
            "recent_orders_synced": 0,
            "skipped_reason": "",
            "error": "已有小铺删库任务正在执行，请稍后再试",
        }

    try:
        if delete_stock and include_deactivated_queue and sweep_listed_deactivated:
            enqueue_listed_deactivated_accounts(d, include_without_goods_id=False)

        pending_rows: list[dict[str, Any]] = []
        pending_deact_rows: list[dict[str, Any]] = []
        if delete_stock:
            with _read_ctx(d), closing(d._sqlite_conn()) as conn:
                if not only_pending_deactivated:
                    pending_rows = [
                        dict(r)
                        for r in conn.execute(
                            """
                            SELECT id, target_email, account_id, sale_status_at_ban, ban_ts
                            FROM ban_email_events
                            WHERE stock_cleanup_status IN ('pending', 'failed')
                              AND trim(target_email) != ''
                            ORDER BY id ASC
                            """
                        ).fetchall()
                    ]
                if include_deactivated_queue:
                    deact_statuses = "('pending')" if only_pending_deactivated else "('pending', 'failed')"
                    pending_deact_rows = [
                        dict(r)
                        for r in conn.execute(
                            f"""
                            SELECT account_id, email, source, reason, goods_id, card_id, deactivated_at
                            FROM ban_deactivated_cleanups
                            WHERE status IN {deact_statuses}
                              AND trim(email) != ''
                            ORDER BY updated_at ASC, account_id ASC
                            """
                        ).fetchall()
                    ]

        total_pending = len(pending_rows) + len(pending_deact_rows)
        if total_pending == 0 and not sync_recent_orders:
            return {
                "ok": True,
                "pending_checked": 0,
                "deactivated_checked": 0,
                "deactivated_reverted": 0,
                "goods_scanned": 0,
                "cards_deleted": 0,
                "deleted_items": [],
                "recent_orders_synced": 0,
                "skipped_reason": "",
                "error": "",
            }

        token = str(getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or "").strip()
        if client is None and not token:
            return {
                "ok": True,
                "pending_checked": len(pending_rows),
                "deactivated_checked": len(pending_deact_rows),
                "deactivated_reverted": 0,
                "goods_scanned": 0,
                "cards_deleted": 0,
                "deleted_items": [],
                "recent_orders_synced": 0,
                "skipped_reason": "未配置链动小铺 Merchant-Token，待配置后自动清理",
                "error": "",
            }

        if client is None and respect_scheduler_pause and getattr(shop_ext, "_SCHEDULER_PAUSED_REASON", ""):
            return {
                "ok": False,
                "pending_checked": len(pending_rows),
                "deactivated_checked": len(pending_deact_rows),
                "deactivated_reverted": 0,
                "goods_scanned": 0,
                "cards_deleted": 0,
                "deleted_items": [],
                "recent_orders_synced": 0,
                "skipped_reason": f"链动小铺同步已暂停（{shop_ext._SCHEDULER_PAUSED_REASON}），已保留待清理状态",
                "error": shop_ext._SCHEDULER_PAUSED_REASON,
            }

        pending_by_email: dict[str, list[dict[str, Any]]] = {}
        for row in pending_rows:
            em = str(row["target_email"] or "").strip().lower()
            if em:
                pending_by_email.setdefault(em, []).append(row)

        deact_by_email: dict[str, list[dict[str, Any]]] = {}
        for row in pending_deact_rows:
            em = str(row["email"] or "").strip().lower()
            if em:
                deact_by_email.setdefault(em, []).append(row)

        owned_client = client is None
        cli: WzypClient | None = None
        goods_scanned = 0
        recent_orders_synced = 0
        deactivated_reverted = 0
        deleted_records: list[dict[str, Any]] = []
        deleted_by_email: dict[str, list[dict[str, Any]]] = {}
        persisted_emails: set[str] = set()
        persisted_deact_emails: set[str] = set()
        all_goods_complete = True

        try:
            cli = client or shop_ext.build_client()
            try:
                valid = cli.check_token()
            except WzypAuthError:
                valid = False
            if not valid:
                uname = str(getattr(wzyp_cfg, "WZYP_USERNAME", "") or "").strip()
                pwd = str(getattr(wzyp_cfg, "WZYP_PASSWORD", "") or "").strip()
                if uname and pwd and client is None:
                    shop_ext.login_and_save_token(client=cli, db_module=d)
                else:
                    raise WzypAuthError("链动小铺 Merchant-Token 已失效，请更新 Token 后重试清理")

            # 1) 可选：先轻量拉取新封号时间附近的最近已完成订单，防止刚卖出的号漏掉补发预警
            if sync_recent_orders and min_ban_ts > 0:
                eff_now = int(now_ts if now_ts is not None else time.time())
                try:
                    recent_orders_synced = _sync_recent_orders_for_bans(d, cli, min_ban_ts=min_ban_ts, now_ts=eff_now)
                except (WzypAuthError, WzypRateLimitError):
                    raise
                except Exception as exc:
                    logger.warning("[BanMonitor] 轻量同步近期订单失败（继续执行删库）：%s", exc)

            # 2) 判断走「定向商品快路径」还是「全店单趟合并扫描」
            need_full_scan = bool(pending_by_email) or any(int(r.get("goods_id") or 0) <= 0 for r in pending_deact_rows)
            can_keyword = _supports_keyword_card_lookup(cli)

            if delete_stock and deact_by_email and not need_full_scan:
                # 定向快路径：仅处理已知 goods_id 的目标商品，0 全店扫描
                goods_name_map: dict[int, str] = {}
                with _read_ctx(d), closing(d._sqlite_conn()) as conn:
                    for gr in conn.execute("SELECT goods_id, name FROM wzyp_goods").fetchall():
                        goods_name_map[int(gr["goods_id"])] = str(gr["name"] or "")

                by_goods_id: dict[int, list[dict[str, Any]]] = {}
                for row in pending_deact_rows:
                    by_goods_id.setdefault(int(row["goods_id"]), []).append(row)

                complete_goods_ids: set[int] = set()
                for gid, g_items in by_goods_id.items():
                    gname = goods_name_map.get(gid) or f"商品#{gid}"
                    target_emails = {str(it["email"]).strip().lower() for it in g_items}
                    goods_scanned += 1
                    matched_cards: list[tuple[int, str]] = []
                    seen_cids: set[int] = set()
                    goods_complete = True

                    if can_keyword and len(target_emails) <= _MAX_DEACT_KEYWORD_PER_GOODS:
                        fallback_full_goods = False
                        for idx, em in enumerate(sorted(target_emails)):
                            page_res = cli.list_cards(
                                gid,
                                status="0",
                                keywords=em,
                                current=1,
                                page_size=20,
                                throttle=(idx > 0 or goods_scanned > 1),
                            )
                            cards_list = page_res.get("list") if isinstance(page_res, dict) else []
                            if isinstance(page_res, dict) and int(page_res.get("total") or 0) > len(cards_list or []):
                                fallback_full_goods = True
                                break
                            for card in cards_list or []:
                                if not isinstance(card, dict):
                                    continue
                                cid = int(card.get("id") or 0)
                                if cid <= 0 or cid in seen_cids:
                                    continue
                                cem = sale_ext.extract_email_from_line(str(card.get("secret") or ""))
                                if cem == em:
                                    seen_cids.add(cid)
                                    matched_cards.append((cid, cem))
                        if fallback_full_goods:
                            matched_cards.clear()
                            seen_cids.clear()
                            if hasattr(cli, "list_all_cards_with_meta"):
                                unsold_cards, goods_complete = cli.list_all_cards_with_meta(gid, status="0", page_size=200, max_pages=50)
                            else:
                                unsold_cards = cli.list_all_cards(gid, status="0", page_size=200, max_pages=50)
                                goods_complete = True
                            for card in unsold_cards:
                                if not isinstance(card, dict):
                                    continue
                                cid = int(card.get("id") or 0)
                                if cid <= 0 or cid in seen_cids:
                                    continue
                                cem = sale_ext.extract_email_from_line(str(card.get("secret") or ""))
                                if cem and cem in target_emails:
                                    seen_cids.add(cid)
                                    matched_cards.append((cid, cem))
                    else:
                        if hasattr(cli, "list_all_cards_with_meta"):
                            unsold_cards, goods_complete = cli.list_all_cards_with_meta(gid, status="0", page_size=200, max_pages=50)
                        else:
                            unsold_cards = cli.list_all_cards(gid, status="0", page_size=200, max_pages=50)
                            goods_complete = True
                        for card in unsold_cards:
                            if not isinstance(card, dict):
                                continue
                            cid = int(card.get("id") or 0)
                            if cid <= 0 or cid in seen_cids:
                                continue
                            cem = sale_ext.extract_email_from_line(str(card.get("secret") or ""))
                            if cem and cem in target_emails:
                                seen_cids.add(cid)
                                matched_cards.append((cid, cem))

                    if goods_complete:
                        complete_goods_ids.add(gid)

                    if matched_cards:
                        _delete_matched_cards_on_goods(cli, gid, gname, matched_cards, deleted_records, deleted_by_email)
                        _persist_deactivated_deleted_cards(d, deact_by_email, deleted_by_email, persisted_deact_emails)

                unfound_deact = [
                    r
                    for r in pending_deact_rows
                    if int(r["goods_id"]) in complete_goods_ids
                    and str(r["email"]).strip().lower() not in persisted_deact_emails
                    and str(r["email"]).strip().lower() not in deleted_by_email
                ]
                if unfound_deact:
                    rev_cnt, fb_ord_cnt = _reconcile_unfound_deactivated_items(d, cli, unfound_deact)
                    deactivated_reverted += rev_cnt
                    recent_orders_synced += fb_ord_cnt

            elif delete_stock and (pending_by_email or deact_by_email):
                # 全店单趟合并扫描：一次拉取同时匹配封号邮件队列与查活标废队列
                all_target_emails = set(pending_by_email.keys()) | set(deact_by_email.keys())
                remote_goods = cli.list_all_goods()
                now_g = d._now()
                with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    shop_ext._upsert_goods_rows_in_conn(conn, remote_goods, now_g)

                for g in remote_goods:
                    if not isinstance(g, dict):
                        continue
                    gid = int(g.get("id") or 0)
                    if gid <= 0:
                        continue
                    gname = str(g.get("name") or f"商品#{gid}").strip()
                    extend = g.get("extend") if isinstance(g.get("extend"), dict) else {}
                    ext_stock = extend.get("stock_count")
                    stock_count = int(ext_stock if ext_stock is not None else (g.get("stock_count") or 0))
                    if stock_count <= 0:
                        continue

                    goods_scanned += 1
                    if hasattr(cli, "list_all_cards_with_meta"):
                        unsold_cards, complete = cli.list_all_cards_with_meta(gid, status="0", page_size=200, max_pages=50)
                    else:
                        unsold_cards = cli.list_all_cards(gid, status="0", page_size=200, max_pages=50)
                        complete = True
                    if not complete:
                        all_goods_complete = False

                    matched_cards = []
                    seen_cids = set()
                    for card in unsold_cards:
                        if not isinstance(card, dict):
                            continue
                        cid = int(card.get("id") or 0)
                        if cid <= 0 or cid in seen_cids:
                            continue
                        em = sale_ext.extract_email_from_line(str(card.get("secret") or ""))
                        if em and em in all_target_emails:
                            seen_cids.add(cid)
                            matched_cards.append((cid, em))

                    if not matched_cards:
                        continue

                    _delete_matched_cards_on_goods(cli, gid, gname, matched_cards, deleted_records, deleted_by_email)

                    # 每完成一个商品即落库，避免后续商品 403/断网丢失已删除记录
                    if pending_by_email:
                        _persist_deleted_cards_for_emails(d, pending_by_email, deleted_by_email, persisted_emails)
                    if deact_by_email:
                        _persist_deactivated_deleted_cards(
                            d,
                            deact_by_email,
                            deleted_by_email,
                            persisted_deact_emails,
                            already_accounted_emails=persisted_emails,
                        )

                # 3) 全部商品扫描完毕：更新剩余未命中的封号事件与查活标废状态
                if pending_by_email:
                    _persist_deleted_cards_for_emails(d, pending_by_email, deleted_by_email, persisted_emails)
                    if all_goods_complete:
                        now_done = d._now()
                        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                            conn.execute("BEGIN IMMEDIATE")
                            for em, ev_rows in pending_by_email.items():
                                if em in persisted_emails or em in deleted_by_email:
                                    continue
                                for ev in ev_rows:
                                    next_st = "skipped_sold" if str(ev.get("sale_status_at_ban") or "") == sale_ext.SALE_STATUS_SOLD else "not_in_stock"
                                    conn.execute(
                                        """
                                        UPDATE ban_email_events
                                        SET stock_cleanup_status = ?, stock_cleanup_error = '',
                                            stock_cleaned_at = ?, updated_at = ?
                                        WHERE id = ?
                                        """,
                                        (next_st, now_done, now_done, int(ev["id"])),
                                    )
                if deact_by_email:
                    _persist_deactivated_deleted_cards(
                        d,
                        deact_by_email,
                        deleted_by_email,
                        persisted_deact_emails,
                        already_accounted_emails=persisted_emails,
                    )
                    if all_goods_complete:
                        unfound_deact = [
                            r
                            for r in pending_deact_rows
                            if str(r["email"]).strip().lower() not in persisted_deact_emails
                            and str(r["email"]).strip().lower() not in deleted_by_email
                        ]
                        if unfound_deact:
                            rev_cnt, fb_ord_cnt = _reconcile_unfound_deactivated_items(d, cli, unfound_deact)
                            deactivated_reverted += rev_cnt
                            recent_orders_synced += fb_ord_cnt

            return {
                "ok": True,
                "pending_checked": len(pending_rows),
                "deactivated_checked": len(pending_deact_rows),
                "deactivated_reverted": deactivated_reverted,
                "goods_scanned": goods_scanned,
                "cards_deleted": len(deleted_records),
                "deleted_items": deleted_records,
                "recent_orders_synced": recent_orders_synced,
                "skipped_reason": "",
                "error": "",
            }

        except Exception as exc:
            # 异常发生前已经远程删除成功的卡密必须先落库，防止下次同步误判为 not_in_stock
            if delete_stock and deleted_by_email:
                try:
                    if pending_by_email:
                        _persist_deleted_cards_for_emails(d, pending_by_email, deleted_by_email, persisted_emails)
                    if deact_by_email:
                        _persist_deactivated_deleted_cards(
                            d,
                            deact_by_email,
                            deleted_by_email,
                            persisted_deact_emails,
                            already_accounted_emails=persisted_emails,
                        )
                except Exception:
                    logger.exception("[BanMonitor] 异常回滚前落库已删卡密失败")
            err_msg = str(exc) if isinstance(exc, WzypError) else f"{type(exc).__name__}: {exc}"
            if client is None and isinstance(exc, (WzypAuthError, WzypRateLimitError)):
                shop_ext._SCHEDULER_PAUSED_REASON = err_msg
            now_err = d._now()
            if delete_stock and (pending_rows or pending_deact_rows):
                with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    for row in pending_rows:
                        em = str(row["target_email"] or "").lower()
                        if em in persisted_emails or em in deleted_by_email:
                            continue
                        conn.execute(
                            """
                            UPDATE ban_email_events
                            SET stock_cleanup_status = 'failed', stock_cleanup_error = ?, updated_at = ?
                            WHERE id = ? AND stock_cleanup_status IN ('pending', 'failed')
                            """,
                            (err_msg[:300], now_err, int(row["id"])),
                        )
                    for row in pending_deact_rows:
                        em = str(row["email"] or "").lower()
                        if em in persisted_deact_emails or em in deleted_by_email:
                            continue
                        conn.execute(
                            """
                            UPDATE ban_deactivated_cleanups
                            SET status = 'failed', error = ?, attempts = attempts + 1, updated_at = ?
                            WHERE account_id = ? AND status IN ('pending', 'failed')
                            """,
                            (err_msg[:300], now_err, int(row["account_id"])),
                        )
            return {
                "ok": False,
                "pending_checked": len(pending_rows),
                "deactivated_checked": len(pending_deact_rows),
                "deactivated_reverted": deactivated_reverted,
                "goods_scanned": goods_scanned,
                "cards_deleted": len(deleted_records),
                "deleted_items": deleted_records,
                "recent_orders_synced": recent_orders_synced,
                "skipped_reason": "",
                "error": err_msg,
            }
        finally:
            if owned_client and cli is not None:
                cli.close()
    finally:
        _CLEANUP_LOCK.release()


# ---------- 主同步入口：拉邮件 -> 标废 -> 删未售库存 -> 核对补发 ----------
def run_ban_sync(
    *,
    trigger: str = "manual",
    cleanup_stock: bool | None = None,
    reset_cursor: bool = False,
    db_module=None,
    fetch_emails_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
    wzyp_client: WzypClient | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """执行一次增量封号邮件同步：识别多语言封号邮件、自动标废、清理小铺未售库存并生成补发提醒。"""
    d = db_module or _get_db()
    ensure_ban_schema(d)

    if fetch_emails_fn is None and not _cloudmail_configured():
        return {"ok": False, "error": "Cloud Mail 尚未配置（请先在 配置 → 邮箱 / OTP 填写 CLOUDMAIL_API_BASE 与 CLOUDMAIL_AUTH_TOKEN）"}

    if not _BAN_SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "已有封号同步任务正在执行，请稍后再试"}

    started_at = d._now()
    eff_now_ts = int(now_ts if now_ts is not None else time.time())
    do_cleanup = (
        bool(cleanup_stock)
        if cleanup_stock is not None
        else bool(getattr(ban_cfg, "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK", True))
    )

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO ban_monitor_logs(trigger, status, started_at) VALUES(?, 'running', ?)",
            (trigger, started_at),
        )
        log_id = int(cur.lastrowid or 0)
        if reset_cursor:
            last_email_id = 0
            last_utc_time = ""
        else:
            raw_id = _state_get(conn, "last_email_id", "0")
            last_email_id = int(raw_id) if raw_id.isdigit() else 0
            last_utc_time = _state_get(conn, "last_email_create_time_utc", "")
        meta_hint = _state_get(conn, "cloudmail_meta_supported", "")

    emails_scanned = 0
    ban_emails_found = 0
    accounts_deactivated = 0
    stock_deleted = 0
    reissue_alerts_added = 0
    highest_email_id = last_email_id
    cleanup_res: dict[str, Any] = {}

    try:
        fetch_res = _fetch_incremental_cloudmail_emails(
            last_email_id=last_email_id,
            last_utc_time=last_utc_time,
            meta_supported_hint=meta_hint,
            fetch_emails_fn=fetch_emails_fn,
        )
        emails = fetch_res["emails"]
        emails_scanned = len(emails)
        highest_email_id = int(fetch_res["highest_email_id"] or last_email_id)
        highest_utc = str(fetch_res["highest_utc_time"] or last_utc_time)
        meta_mode = str(fetch_res["meta_mode"] or meta_hint)

        new_ban_emails: set[str] = set()
        new_ban_timestamps: list[int] = []
        now_ingest = d._now()

        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for mail in emails:
                matched = classify_ban_email(mail)
                if not matched:
                    continue
                raw_mid = mail.get("emailId") or mail.get("id")
                try:
                    mid = int(raw_mid or 0)
                except (TypeError, ValueError):
                    continue
                if mid <= 0:
                    continue

                exists = conn.execute(
                    "SELECT id FROM ban_email_events WHERE cloudmail_email_id = ?",
                    (mid,),
                ).fetchone()
                if exists is not None:
                    continue

                target_email, rec_source = extract_target_email(mail)
                ban_ts, ban_at_utc, ban_at_local, ban_date = parse_cloudmail_utc_time(mail.get("createTime"))
                subject = str(mail.get("subject") or "").strip()
                send_email = str(mail.get("sendEmail") or mail.get("send_email") or "").strip()
                to_email = str(mail.get("toEmail") or mail.get("to_email") or "").strip()

                acc_info = _mark_accounts_deactivated_in_conn(
                    conn,
                    target_email=target_email,
                    cloudmail_email_id=mid,
                    case_id=matched["case_id"],
                    subject=subject,
                    ban_ts=ban_ts,
                    ban_at_local=ban_at_local,
                    now=now_ingest,
                )
                accounts_deactivated += int(acc_info["newly_deactivated"])
                ban_emails_found += 1
                if target_email:
                    new_ban_emails.add(target_email)
                if ban_ts > 0:
                    new_ban_timestamps.append(ban_ts)

                conn.execute(
                    """
                    INSERT INTO ban_email_events(
                        cloudmail_email_id, case_id, send_email, subject, to_email, target_email,
                        recipient_source, ban_ts, ban_at_utc, ban_at_local, ban_date,
                        account_id, account_plan, account_paid_at, sale_status_at_ban,
                        marked_deactivated, stock_cleanup_status, raw_meta_json, created_at, updated_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        mid,
                        matched["case_id"],
                        send_email,
                        subject,
                        to_email,
                        target_email,
                        rec_source,
                        ban_ts,
                        ban_at_utc,
                        ban_at_local,
                        ban_date,
                        acc_info["account_id"],
                        acc_info["account_plan"],
                        acc_info["account_paid_at"],
                        acc_info["sale_status"],
                        1 if acc_info["account_id"] is not None else 0,
                        json.dumps({"match_rule": matched["match_rule"]}, ensure_ascii=False),
                        now_ingest,
                        now_ingest,
                    ),
                )

            # 推进 Cloud Mail 增量游标水位线
            if highest_email_id > last_email_id:
                _state_set(conn, "last_email_id", str(highest_email_id), now_ingest)
            if highest_utc and highest_utc >= last_utc_time:
                _state_set(conn, "last_email_create_time_utc", highest_utc, now_ingest)
            if meta_mode in ("1", "0"):
                _state_set(conn, "cloudmail_meta_supported", meta_mode, now_ingest)

        # 2) 清理待处理的小铺未售库存，并在有新封号时轻量拉取近期已完成订单用于补发核对
        min_new_ban_ts = min(new_ban_timestamps) if new_ban_timestamps else 0
        if do_cleanup or (new_ban_emails and (wzyp_client is not None or str(getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or "").strip())):
            cleanup_res = cleanup_banned_wzyp_stock(
                db_module=d,
                client=wzyp_client,
                sync_recent_orders=bool(new_ban_emails),
                delete_stock=do_cleanup,
                min_ban_ts=min_new_ban_ts,
                now_ts=eff_now_ts,
                respect_scheduler_pause=(trigger == "scheduled"),
            )
            stock_deleted = int(cleanup_res.get("cards_deleted") or 0)

        # 3) 核对最近订单补发预警（手动同步全量本地复核，定时同步仅核对本次新封号）
        now_reissue = d._now()
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if trigger == "manual":
                all_ban_emails = [
                    str(r["target_email"])
                    for r in conn.execute("SELECT DISTINCT target_email FROM ban_email_events WHERE trim(target_email) != ''").fetchall()
                ]
                reissue_alerts_added += evaluate_reissue_alerts_for_emails_in_conn(conn, all_ban_emails, now=now_reissue)
            elif new_ban_emails:
                reissue_alerts_added += evaluate_reissue_alerts_for_emails_in_conn(conn, new_ban_emails, now=now_reissue)

        finished_at = d._now()
        cleanup_err = str(cleanup_res.get("error") or "")
        summary = {
            "emails_scanned": emails_scanned,
            "pages_fetched": fetch_res["pages_fetched"],
            "ban_emails_found": ban_emails_found,
            "accounts_deactivated": accounts_deactivated,
            "stock_deleted": stock_deleted,
            "reissue_alerts_added": reissue_alerts_added,
            "highest_email_id": highest_email_id,
            "meta_mode": meta_mode,
            "truncated": bool(fetch_res.get("truncated")),
            "cleanup": {
                "ok": cleanup_res.get("ok", True),
                "goods_scanned": cleanup_res.get("goods_scanned", 0),
                "cards_deleted": stock_deleted,
                "recent_orders_synced": cleanup_res.get("recent_orders_synced", 0),
                "skipped_reason": cleanup_res.get("skipped_reason", ""),
                "error": cleanup_err,
            },
        }
        status_str = "partial" if cleanup_err else "success"
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _state_set(conn, "last_sync_at", finished_at, finished_at)
            _state_set(conn, "last_sync_status", status_str, finished_at)
            _state_set(conn, "last_sync_error", cleanup_err, finished_at)
            conn.execute(
                """
                UPDATE ban_monitor_logs
                SET status = ?, finished_at = ?, emails_scanned = ?, ban_emails_found = ?,
                    accounts_deactivated = ?, stock_deleted = ?, reissue_alerts_added = ?,
                    last_email_id = ?, error = ?, summary_json = ?
                WHERE id = ?
                """,
                (
                    status_str,
                    finished_at,
                    emails_scanned,
                    ban_emails_found,
                    accounts_deactivated,
                    stock_deleted,
                    reissue_alerts_added,
                    highest_email_id,
                    cleanup_err,
                    json.dumps(summary, ensure_ascii=False),
                    log_id,
                ),
            )
        return {"ok": True, "log_id": log_id, **summary, "status": get_ban_monitor_status(db_module=d)}

    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        finished_at = d._now()
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _state_set(conn, "last_sync_at", finished_at, finished_at)
            _state_set(conn, "last_sync_status", "failed", finished_at)
            _state_set(conn, "last_sync_error", err_msg, finished_at)
            conn.execute(
                """
                UPDATE ban_monitor_logs
                SET status = 'failed', finished_at = ?, emails_scanned = ?, ban_emails_found = ?,
                    accounts_deactivated = ?, stock_deleted = ?, reissue_alerts_added = ?,
                    last_email_id = ?, error = ?
                WHERE id = ?
                """,
                (
                    finished_at,
                    emails_scanned,
                    ban_emails_found,
                    accounts_deactivated,
                    stock_deleted,
                    reissue_alerts_added,
                    highest_email_id,
                    err_msg,
                    log_id,
                ),
            )
        return {
            "ok": False,
            "error": err_msg,
            "log_id": log_id,
            "emails_scanned": emails_scanned,
            "ban_emails_found": ban_emails_found,
            "accounts_deactivated": accounts_deactivated,
            "stock_deleted": stock_deleted,
            "reissue_alerts_added": reissue_alerts_added,
            "highest_email_id": highest_email_id,
        }
    finally:
        _BAN_SYNC_LOCK.release()


# ---------- 未售封号亏损核算（全部未售封号 Plus + 删库未售库存，不与已售/退款计亏重复） ----------
def compute_unsold_ban_loss_in_conn(
    conn,
    *,
    date_from: str = "",
    date_to: str = "",
    goods_id: int | None = None,
) -> dict[str, Any]:
    """在当前只读连接上精确聚合封号数量、删库数量与未售封号亏损（杜绝与已售订单和退款亏损重复计算）。"""
    df = str(date_from or "").strip()
    dt = str(date_to or "").strip()
    gid_filter = int(goods_id) if (goods_id is not None and int(goods_id) > 0) else None
    default_plus_cost = _configured_default_plus_cost()

    goods_map = {
        int(r["goods_id"]): {
            "name": str(r["name"] or ""),
            "stock_count": int(r["stock_count"] or 0),
            "default_cost": _opt_money(r["default_cost"]),
        }
        for r in conn.execute("SELECT goods_id, name, stock_count, default_cost FROM wzyp_goods").fetchall()
    }

    # 已完成订单发出的邮箱 + 已确认计亏的退款单邮箱（这些账号的成本已在订单成本/退款亏损里扣除，绝不重复算作未售封号亏损）
    sold_order_emails: set[str] = set()
    refund_loss_emails: set[str] = set()
    for r in conn.execute(
        """
        SELECT lower(i.email) AS email, o.remote_status, o.refund_resolution
        FROM wzyp_order_items i
        JOIN wzyp_orders o ON o.trade_no = i.trade_no
        WHERE trim(i.email) != ''
        """
    ).fetchall():
        em = str(r["email"]).lower()
        rst = int(r["remote_status"] or 1)
        if rst == 1:
            sold_order_emails.add(em)
        elif rst == 3 and str(r["refund_resolution"] or "") == "loss":
            refund_loss_emails.add(em)

    # 加载所有 ban_email_events，按去重键聚合（保留最早 ban_ts、合并删库与手工成本）
    dedup_records: dict[str, dict[str, Any]] = {}
    account_ids_needed: set[int] = set()
    emails_seen_in_events: set[str] = set()

    for r in conn.execute(
        """
        SELECT id, cloudmail_email_id, target_email, account_id, subject, case_id,
               ban_ts, ban_at_local, ban_date, stock_cleanup_status, stock_deleted_count,
               deleted_goods_id, deleted_goods_name, manual_loss_cost, snapshot_loss_cost
        FROM ban_email_events
        ORDER BY CASE WHEN ban_ts > 0 THEN ban_ts ELSE 9999999999 END ASC, id ASC
        """
    ).fetchall():
        em = str(r["target_email"] or "").strip().lower()
        aid = int(r["account_id"]) if r["account_id"] is not None else None
        key = f"acc:{aid}" if aid is not None else f"em:{em}"
        if aid is not None:
            account_ids_needed.add(aid)
        if em:
            emails_seen_in_events.add(em)

        rec = dedup_records.get(key)
        if rec is None:
            dedup_records[key] = {
                "key": key,
                "source": "ban_email",
                "event_id": int(r["id"]),
                "cloudmail_email_id": int(r["cloudmail_email_id"]),
                "email": em,
                "account_id": aid,
                "subject": str(r["subject"] or ""),
                "case_id": str(r["case_id"] or ""),
                "ban_ts": int(r["ban_ts"] or 0),
                "ban_at": str(r["ban_at_local"] or ""),
                "ban_date": str(r["ban_date"] or "") or str(r["ban_at_local"] or "")[:10],
                "stock_cleanup_status": str(r["stock_cleanup_status"] or "pending"),
                "stock_deleted_count": int(r["stock_deleted_count"] or 0),
                "deleted_goods_id": int(r["deleted_goods_id"] or 0),
                "deleted_goods_name": str(r["deleted_goods_name"] or ""),
                "manual_loss_cost": _opt_money(r["manual_loss_cost"]),
                "snapshot_loss_cost": _opt_money(r["snapshot_loss_cost"]),
            }
        else:
            rec["stock_deleted_count"] += int(r["stock_deleted_count"] or 0)
            if rec["deleted_goods_id"] <= 0 and int(r["deleted_goods_id"] or 0) > 0:
                rec["deleted_goods_id"] = int(r["deleted_goods_id"])
                rec["deleted_goods_name"] = str(r["deleted_goods_name"] or "")
            if rec["manual_loss_cost"] is None and r["manual_loss_cost"] is not None:
                rec["manual_loss_cost"] = _opt_money(r["manual_loss_cost"])
            if rec["snapshot_loss_cost"] is None and r["snapshot_loss_cost"] is not None:
                rec["snapshot_loss_cost"] = _opt_money(r["snapshot_loss_cost"])
            if rec["stock_cleanup_status"] != "deleted" and str(r["stock_cleanup_status"]) == "deleted":
                rec["stock_cleanup_status"] = "deleted"

    # 加载所有 deactivated 账号（同时补齐 ban_email_events 关联账号的完整 payload，以及历史无邮件记录的 deactivated 账号）
    acc_payload_by_id: dict[int, dict[str, Any]] = {}
    if account_ids_needed:
        aid_list = sorted(account_ids_needed)
        for start in range(0, len(aid_list), 400):
            chunk = aid_list[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for ar in conn.execute(
                f"SELECT id, email, archived, updated_at, payload FROM accounts WHERE id IN ({marks})",
                chunk,
            ).fetchall():
                try:
                    pl = json.loads(ar["payload"] or "{}")
                except Exception:
                    pl = {}
                if not isinstance(pl, dict):
                    pl = {}
                pl["_id"] = int(ar["id"])
                pl["_email"] = str(ar["email"] or "").strip().lower()
                pl["_archived"] = int(ar["archived"] or 0)
                pl["_updated_at"] = str(ar["updated_at"] or "")
                acc_payload_by_id[int(ar["id"])] = pl

    # 加载查活/Codex/设密标废的小铺清理记录（极小表 <1ms），用于合并删库件数并精准区分封号来源
    deact_cleanups_by_aid: dict[int, dict[str, Any]] = {}
    has_deact_tbl = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ban_deactivated_cleanups' LIMIT 1"
        ).fetchone()
        is not None
    )
    if has_deact_tbl:
        for dcr in conn.execute(
            """
            SELECT account_id, source, reason, status, goods_id, deleted_count,
                   deleted_goods_id, deleted_goods_name, deactivated_at
            FROM ban_deactivated_cleanups
            """
        ).fetchall():
            aid_dc = int(dcr["account_id"])
            dc_info = dict(dcr)
            deact_cleanups_by_aid[aid_dc] = dc_info
            # 若同一账号先经查活删库、后收到封号邮件，把已删库信息合并到已有封号事件，绝不重复计亏也不丢删库数
            acc_k = f"acc:{aid_dc}"
            if acc_k in dedup_records and int(dc_info.get("deleted_count") or 0) > 0:
                existing_rec = dedup_records[acc_k]
                if int(existing_rec.get("stock_deleted_count") or 0) == 0:
                    existing_rec["stock_deleted_count"] = int(dc_info["deleted_count"])
                    existing_rec["stock_cleanup_status"] = "deleted"
                if int(existing_rec.get("deleted_goods_id") or 0) <= 0 and int(dc_info.get("deleted_goods_id") or 0) > 0:
                    existing_rec["deleted_goods_id"] = int(dc_info["deleted_goods_id"])
                    existing_rec["deleted_goods_name"] = str(dc_info.get("deleted_goods_name") or "")

    # 利用 idx_accounts_live_expr / idx_accounts_codex_expr 索引查已废账号（避免全表扫描 1.5w+ JSON）
    for ar in conn.execute(
        """
        SELECT id, email, archived, updated_at, payload
        FROM accounts
        WHERE archived IN (0, 1)
          AND lower(COALESCE(CAST(json_extract(payload, '$.live_check_status') AS TEXT), '')) = 'deactivated'
        UNION
        SELECT id, email, archived, updated_at, payload
        FROM accounts
        WHERE archived IN (0, 1)
          AND lower(COALESCE(CAST(json_extract(payload, '$.codex_status') AS TEXT), '')) = 'deactivated'
        ORDER BY archived ASC, id DESC
        """
    ).fetchall():
        aid = int(ar["id"])
        em = str(ar["email"] or "").strip().lower()
        try:
            pl = json.loads(ar["payload"] or "{}")
        except Exception:
            pl = {}
        if not isinstance(pl, dict):
            pl = {}
        pl["_id"] = aid
        pl["_email"] = em
        pl["_archived"] = int(ar["archived"] or 0)
        pl["_updated_at"] = str(ar["updated_at"] or "")
        acc_payload_by_id[aid] = pl

        acc_key = f"acc:{aid}"
        em_key = f"em:{em}"
        if acc_key in dedup_records:
            continue
        if em and em in emails_seen_in_events:
            # 绑定到已有邮件事件上（若历史事件入库时未匹配到 account_id），同时防止同邮箱多条旧记录重复计数
            if em_key in dedup_records and dedup_records[em_key]["account_id"] is None:
                dedup_records[em_key]["account_id"] = aid
                dc_merge = deact_cleanups_by_aid.get(aid)
                if dc_merge and int(dc_merge.get("deleted_count") or 0) > 0:
                    if int(dedup_records[em_key].get("stock_deleted_count") or 0) == 0:
                        dedup_records[em_key]["stock_deleted_count"] = int(dc_merge["deleted_count"])
                        dedup_records[em_key]["stock_cleanup_status"] = "deleted"
                    if int(dedup_records[em_key].get("deleted_goods_id") or 0) <= 0 and int(dc_merge.get("deleted_goods_id") or 0) > 0:
                        dedup_records[em_key]["deleted_goods_id"] = int(dc_merge["deleted_goods_id"])
                        dedup_records[em_key]["deleted_goods_name"] = str(dc_merge.get("deleted_goods_name") or "")
            continue
        if em:
            emails_seen_in_events.add(em)

        dc = deact_cleanups_by_aid.get(aid)
        if dc is not None:
            rec_source = _loss_source_from_deact_source(dc.get("source"))
        elif (
            str(pl.get("live_check_status") or "").strip().lower() == "deactivated"
            and pl.get("live_checked_at")
            and not pl.get("ban_email_at")
        ):
            rec_source = "live_check_deactivated"
        elif str(pl.get("codex_status") or "").strip().lower() == "deactivated" and not pl.get("ban_email_at"):
            rec_source = "codex_deactivated"
        else:
            rec_source = "legacy_deactivated"

        dc_del_cnt = int((dc or {}).get("deleted_count") or 0)
        del_cnt = max(dc_del_cnt, 1 if pl.get("ban_stock_deleted") else 0)
        del_gid = int((dc or {}).get("deleted_goods_id") or 0) or (
            int(pl.get("sale_goods_id") or 0) if del_cnt > 0 else 0
        )
        del_gname = str((dc or {}).get("deleted_goods_name") or "") or (
            str(pl.get("sale_goods_name") or "") if del_cnt > 0 else ""
        )

        ban_at = str(pl.get("ban_email_at") or pl.get("live_checked_at") or (dc or {}).get("deactivated_at") or ar["updated_at"] or "")
        ban_dt = _parse_local_datetime(ban_at)
        ban_ts = int(pl.get("ban_email_ts") or 0) or (int(ban_dt.timestamp()) if ban_dt else 0)
        ban_date = ban_dt.strftime("%Y-%m-%d") if ban_dt else ban_at[:10]
        dedup_records[acc_key] = {
            "key": acc_key,
            "source": rec_source,
            "event_id": None,
            "cloudmail_email_id": None,
            "email": em,
            "account_id": aid,
            "subject": str(pl.get("ban_email_subject") or pl.get("live_check_error") or (dc or {}).get("reason") or "已标废账号"),
            "case_id": str(pl.get("ban_email_case_id") or ""),
            "ban_ts": ban_ts,
            "ban_at": ban_at,
            "ban_date": ban_date,
            "stock_cleanup_status": "deleted" if del_cnt > 0 else str((dc or {}).get("status") or "legacy"),
            "stock_deleted_count": del_cnt,
            "deleted_goods_id": del_gid,
            "deleted_goods_name": del_gname,
            "manual_loss_cost": None,
            "snapshot_loss_cost": None,
        }

    banned_total_count = 0
    banned_email_count = 0
    banned_plus_count = 0
    banned_unsold_count = 0
    stock_deleted_count = 0
    ban_loss = 0.0
    ban_missing_cost_count = 0
    by_date: dict[str, dict[str, Any]] = {}
    by_goods: dict[int, dict[str, Any]] = {}
    loss_items: list[dict[str, Any]] = []

    for rec in dedup_records.values():
        bdate = str(rec["ban_date"] or "")
        if df and (not bdate or bdate < df):
            continue
        if dt and (not bdate or bdate > dt):
            continue

        aid = rec["account_id"]
        pl = acc_payload_by_id.get(aid) if aid is not None else None
        em = rec["email"]
        is_plus = bool(pl and (paid_ext.is_old_rule_paid_account(pl) or str(pl.get("one_stop_paid_at") or "").strip()))
        sale_status = sale_ext.resolve_account_sale_status(pl) if pl else ""
        is_sold = bool(sale_status == sale_ext.SALE_STATUS_SOLD or (em and em in sold_order_emails))
        is_refund_loss = bool(em and em in refund_loss_emails)
        deleted_cnt = int(rec["stock_deleted_count"] or 0)

        acc_goods_id = int(pl.get("sale_goods_id") or 0) if pl else 0
        if acc_goods_id <= 0 and aid is not None:
            dc_g = deact_cleanups_by_aid.get(aid)
            if dc_g is not None:
                acc_goods_id = int(dc_g.get("deleted_goods_id") or dc_g.get("goods_id") or 0)
        eff_goods_id = int(rec["deleted_goods_id"] or 0) or acc_goods_id
        eff_goods_name = (
            rec["deleted_goods_name"]
            or (str(pl.get("sale_goods_name") or "") if pl else "")
            or (goods_map.get(eff_goods_id) or {}).get("name", "")
        )

        if gid_filter is not None and eff_goods_id != gid_filter:
            continue

        banned_total_count += 1
        if rec["source"] == "ban_email":
            banned_email_count += 1
        if is_plus:
            banned_plus_count += 1
        if deleted_cnt > 0:
            stock_deleted_count += deleted_cnt

        # 计亏判定：未售且未在退款亏损中重复计亏，且属于「已开通 Plus」或「已从小铺删库」
        incurs_loss = (not is_sold) and (not is_refund_loss) and (is_plus or deleted_cnt > 0)
        if not incurs_loss:
            continue

        banned_unsold_count += 1
        # 成本优先级：手工覆盖 -> 账号固化成本 -> 删库/封号快照成本 -> 封号时间点历史商品默认成本 -> 全局 Plus 默认兜底成本 -> 缺失
        cost_val: float | None = None
        cost_source = "missing"
        if rec["manual_loss_cost"] is not None:
            cost_val = rec["manual_loss_cost"]
            cost_source = "manual"
        elif pl is not None and _opt_money(pl.get("sale_cost")) is not None:
            cost_val = _opt_money(pl.get("sale_cost"))
            cost_source = "account"
        elif rec.get("snapshot_loss_cost") is not None:
            cost_val = rec["snapshot_loss_cost"]
            cost_source = "goods_default"
        elif eff_goods_id > 0:
            hist_g_cost = shop_ext.resolve_goods_default_cost_for_ts_in_conn(conn, eff_goods_id, int(rec["ban_ts"] or 0))
            if hist_g_cost is not None:
                cost_val = hist_g_cost
                cost_source = "goods_default"
        if cost_val is None:
            if is_plus and default_plus_cost is not None:
                cost_val = default_plus_cost
                cost_source = "default_plus"
            else:
                ban_missing_cost_count += 1

        loss_amount = _round_money(cost_val) if cost_val is not None else 0.0
        ban_loss = _round_money(ban_loss + loss_amount)

        d_key = bdate or "未知日期"
        dbkt = by_date.setdefault(d_key, {"date": d_key, "banned_unsold_count": 0, "stock_deleted": 0, "ban_loss": 0.0})
        dbkt["banned_unsold_count"] += 1
        dbkt["stock_deleted"] += deleted_cnt
        dbkt["ban_loss"] = _round_money(dbkt["ban_loss"] + loss_amount)

        if eff_goods_id > 0:
            g_meta = goods_map.get(eff_goods_id) or {}
            gbkt = by_goods.setdefault(
                eff_goods_id,
                {
                    "goods_id": eff_goods_id,
                    "goods_name": eff_goods_name,
                    "stock_count": int(g_meta.get("stock_count") or 0),
                    "default_cost": g_meta.get("default_cost"),
                    "banned_unsold_count": 0,
                    "stock_deleted": 0,
                    "ban_loss": 0.0,
                },
            )
            gbkt["banned_unsold_count"] += 1
            gbkt["stock_deleted"] += deleted_cnt
            gbkt["ban_loss"] = _round_money(gbkt["ban_loss"] + loss_amount)

        loss_items.append({
            "event_id": rec["event_id"],
            "account_id": aid,
            "email": em,
            "source": rec["source"],
            "ban_at": rec["ban_at"],
            "ban_date": bdate,
            "is_plus": is_plus,
            "stock_deleted_count": deleted_cnt,
            "goods_id": eff_goods_id,
            "goods_name": eff_goods_name,
            "loss_amount": loss_amount,
            "cost_value": cost_val,
            "cost_source": cost_source,
            "subject": rec["subject"],
        })

    loss_items.sort(key=lambda x: (x["ban_at"] or "", x["email"]), reverse=True)
    return {
        "banned_total_count": banned_total_count,
        "banned_email_count": banned_email_count,
        "banned_plus_count": banned_plus_count,
        "banned_unsold_count": banned_unsold_count,
        "stock_deleted_count": stock_deleted_count,
        "ban_loss": ban_loss,
        "ban_missing_cost_count": ban_missing_cost_count,
        "default_plus_cost": default_plus_cost,
        "by_date": by_date,
        "by_goods": by_goods,
        "loss_items": loss_items,
    }


# ---------- 分段封号率统计：1天(0-1) / 2天(1-2) / 3天(2-3) / 4天(3-4) / 4+天(>4) ----------
# (key, label, min_days_exclusive_or_0, max_days_inclusive_or_None, mature_days_threshold)
_BAN_RATE_BUCKETS: tuple[tuple[str, str, float, float | None, float], ...] = (
    ("1d", "1天 (0-1)", 0.0, 1.0, 1.0),
    ("2d", "2天 (1-2)", 1.0, 2.0, 2.0),
    ("3d", "3天 (2-3)", 2.0, 3.0, 3.0),
    ("4d", "4天 (3-4)", 3.0, 4.0, 4.0),
    ("4d_plus", "4+天 (>4)", 4.0, None, 4.0),
)


def get_ban_rate_stats(
    *,
    paid_from: str = "",
    paid_to: str = "",
    now_dt: datetime | None = None,
    db_module=None,
) -> dict[str, Any]:
    """统计已开通 Plus 套餐账号的分段条件封号率（1天/2天/3天/4天/4+天，每档分母均剔除前序阶段已封账号）。"""
    d = db_module or _get_db()
    ensure_ban_schema(d)
    pf = _validate_yyyy_mm_dd(paid_from, "paid_from")
    pt = _validate_yyyy_mm_dd(paid_to, "paid_to")
    eff_now = now_dt if now_dt is not None else datetime.now()
    if eff_now.tzinfo is not None:
        eff_now = eff_now.astimezone().replace(tzinfo=None)

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        # 每个账号/邮箱最早封号邮件时间
        ban_by_aid: dict[int, datetime] = {}
        ban_by_email: dict[str, datetime] = {}
        for r in conn.execute(
            """
            SELECT account_id, target_email, ban_ts, ban_at_local
            FROM ban_email_events
            WHERE ban_ts > 0 OR trim(ban_at_local) != ''
            ORDER BY CASE WHEN ban_ts > 0 THEN ban_ts ELSE 9999999999 END ASC, id ASC
            """
        ).fetchall():
            bdt = datetime.fromtimestamp(int(r["ban_ts"])) if int(r["ban_ts"] or 0) > 0 else _parse_local_datetime(r["ban_at_local"])
            if bdt is None:
                continue
            aid = int(r["account_id"]) if r["account_id"] is not None else None
            em = str(r["target_email"] or "").strip().lower()
            if aid is not None and aid not in ban_by_aid:
                ban_by_aid[aid] = bdt
            if em and em not in ban_by_email:
                ban_by_email[em] = bdt

        paid_rows = conn.execute(
            """
            SELECT id, email, archived, updated_at, payload
            FROM accounts
            WHERE (
                lower(COALESCE(NULLIF(CAST(json_extract(payload, '$.current_plan_type') AS TEXT), ''),
                               CAST(json_extract(payload, '$.plan_type') AS TEXT), '')) LIKE '%plus%'
                AND lower(COALESCE(NULLIF(CAST(json_extract(payload, '$.current_plan_type') AS TEXT), ''),
                                   CAST(json_extract(payload, '$.plan_type') AS TEXT), '')) NOT LIKE '%free%'
            ) OR length(trim(COALESCE(CAST(json_extract(payload, '$.one_stop_paid_at') AS TEXT), ''))) > 0
            ORDER BY archived ASC, id DESC
            """
        ).fetchall()

    win_acc: dict[str, dict[str, Any]] = {
        key: {
            "key": key,
            "label": label,
            "min_days": min_d,
            "max_days": max_d,
            "mature_days": mature_d,
            "mature_total": 0,
            "banned_count": 0,
            "immature_total": 0,
            "immature_banned": 0,
        }
        for key, label, min_d, max_d, mature_d in _BAN_RATE_BUCKETS
    }
    by_day: dict[str, dict[str, Any]] = {}
    seen_paid_emails: set[str] = set()
    total_paid = 0
    total_banned = 0
    missing_paid_at = 0

    for ar in paid_rows:
        aid = int(ar["id"])
        em = str(ar["email"] or "").strip().lower()
        if em:
            if em in seen_paid_emails:
                continue
            seen_paid_emails.add(em)
        try:
            pl = json.loads(ar["payload"] or "{}")
        except Exception:
            pl = {}
        if not isinstance(pl, dict):
            continue

        paid_at_str, _ = paid_ext.compute_account_paid_time(pl)
        paid_dt = _parse_local_datetime(paid_at_str)
        if paid_dt is None:
            missing_paid_at += 1
            continue

        paid_day = paid_dt.strftime("%Y-%m-%d")
        if pf and paid_day < pf:
            continue
        if pt and paid_day > pt:
            continue

        total_paid += 1
        # 确定该账号是否已封及封号时间（封号邮件优先，历史无邮件记录回退 live_checked_at）
        ban_dt = ban_by_aid.get(aid) or (ban_by_email.get(em) if em else None)
        if ban_dt is None:
            l_st = str(pl.get("live_check_status") or "").strip().lower()
            c_st = str(pl.get("codex_status") or "").strip().lower()
            if l_st == "deactivated" or c_st == "deactivated":
                if pl.get("ban_email_ts"):
                    try:
                        ban_dt = datetime.fromtimestamp(int(pl["ban_email_ts"]))
                    except (TypeError, ValueError, OSError):
                        ban_dt = None
                if ban_dt is None:
                    ban_dt = _parse_local_datetime(
                        pl.get("ban_email_at") or pl.get("live_checked_at") or ar["updated_at"]
                    ) or eff_now

        is_banned = ban_dt is not None
        if is_banned:
            total_banned += 1
        age_sec = max(0.0, (eff_now - paid_dt).total_seconds())
        survival_sec = max(0.0, (ban_dt - paid_dt).total_seconds()) if ban_dt is not None else None

        day_rec = by_day.get(paid_day)
        if day_rec is None:
            day_rec = {"paid_date": paid_day, "total": 0, "banned_total": 0}
            for key, _, _, _, _ in _BAN_RATE_BUCKETS:
                day_rec[f"mature_{key}"] = 0
                day_rec[f"banned_{key}"] = 0
                day_rec[f"immature_total_{key}"] = 0
                day_rec[f"immature_banned_{key}"] = 0
                day_rec[f"age_mature_{key}"] = False
            by_day[paid_day] = day_rec

        day_rec["total"] += 1
        if is_banned:
            day_rec["banned_total"] += 1

        for key, _, min_d, max_d, mature_d in _BAN_RATE_BUCKETS:
            min_sec = min_d * 86400.0
            max_sec = max_d * 86400.0 if max_d is not None else None
            mature_sec = mature_d * 86400.0
            is_mature = age_sec >= mature_sec
            if is_mature:
                day_rec[f"age_mature_{key}"] = True

            # 前序阶段已封号的账号一律剔除，绝不进入当前档位分母或分子
            if min_d > 0 and is_banned and survival_sec is not None and survival_sec <= min_sec:
                continue

            if is_banned and survival_sec is not None:
                if min_d == 0.0:
                    hit_bucket = (max_sec is None) or (survival_sec <= max_sec)
                elif max_sec is None:
                    hit_bucket = survival_sec > min_sec
                else:
                    hit_bucket = (survival_sec > min_sec) and (survival_sec <= max_sec)
            else:
                hit_bucket = False

            if is_mature:
                win_acc[key]["mature_total"] += 1
                day_rec[f"mature_{key}"] += 1
                if hit_bucket:
                    win_acc[key]["banned_count"] += 1
                    day_rec[f"banned_{key}"] += 1
            else:
                # 尚未满该档天数，但已经进入该阶段观察期（age >= min_sec）
                if age_sec >= min_sec:
                    win_acc[key]["immature_total"] += 1
                    day_rec[f"immature_total_{key}"] += 1
                if hit_bucket:
                    win_acc[key]["immature_banned"] += 1
                    day_rec[f"immature_banned_{key}"] += 1

    windows_out: dict[str, dict[str, Any]] = {}
    for key, _, _, _, _ in _BAN_RATE_BUCKETS:
        w = win_acc[key]
        m_tot = int(w["mature_total"])
        b_cnt = int(w["banned_count"])
        windows_out[key] = {
            **w,
            "rate_pct": round((b_cnt / m_tot) * 100.0, 2) if m_tot > 0 else None,
        }

    daily_out: list[dict[str, Any]] = []
    for day_rec in sorted(by_day.values(), key=lambda x: x["paid_date"], reverse=True):
        row_out = dict(day_rec)
        tot = row_out["total"]
        row_out["overall_ban_rate_pct"] = round((row_out["banned_total"] / tot) * 100.0, 2) if tot > 0 else 0.0
        for key, _, _, _, _ in _BAN_RATE_BUCKETS:
            mt = row_out[f"mature_{key}"]
            bc = row_out[f"banned_{key}"]
            row_out[f"rate_{key}_pct"] = round((bc / mt) * 100.0, 2) if mt > 0 else None
        daily_out.append(row_out)

    return {
        "as_of": eff_now.isoformat(timespec="seconds"),
        "range": {"paid_from": pf, "paid_to": pt},
        "mode": "conditional_interval",
        "bucket_keys": [b[0] for b in _BAN_RATE_BUCKETS],
        "total_paid_accounts": total_paid,
        "total_banned_paid_accounts": total_banned,
        "overall_ban_rate_pct": round((total_banned / total_paid) * 100.0, 2) if total_paid > 0 else 0.0,
        "missing_paid_at_count": missing_paid_at,
        "windows": windows_out,
        "by_paid_date": daily_out,
    }


# ---------- 状态、配置、查询与补发标记接口 ----------
def get_ban_monitor_status(db_module=None) -> dict[str, Any]:
    d = db_module or _get_db()
    ensure_ban_schema(d)
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        last_email_id_raw = _state_get(conn, "last_email_id", "0")
        last_email_id = int(last_email_id_raw) if last_email_id_raw.isdigit() else 0
        last_utc = _state_get(conn, "last_email_create_time_utc", "")
        meta_supported = _state_get(conn, "cloudmail_meta_supported", "")
        last_sync_at = _state_get(conn, "last_sync_at", "")
        last_sync_status = _state_get(conn, "last_sync_status", "")
        last_sync_error = _state_get(conn, "last_sync_error", "")

        total_events = int(conn.execute("SELECT COUNT(*) FROM ban_email_events").fetchone()[0])
        pending_email_cleanup = int(
            conn.execute("SELECT COUNT(*) FROM ban_email_events WHERE stock_cleanup_status IN ('pending', 'failed')").fetchone()[0]
        )
        pending_deact_cleanup = int(
            conn.execute("SELECT COUNT(*) FROM ban_deactivated_cleanups WHERE status IN ('pending', 'failed')").fetchone()[0]
        )
        pending_cleanup = pending_email_cleanup + pending_deact_cleanup
        email_deleted = int(
            conn.execute("SELECT COALESCE(SUM(stock_deleted_count), 0) FROM ban_email_events").fetchone()[0]
        )
        deact_deleted = int(
            conn.execute("SELECT COALESCE(SUM(deleted_count), 0) FROM ban_deactivated_cleanups").fetchone()[0]
        )
        total_deleted = email_deleted + deact_deleted
        pending_reissue_items = int(
            conn.execute("SELECT COUNT(*) FROM ban_reissue_alerts WHERE status = 'pending'").fetchone()[0]
        )
        pending_reissue_orders = int(
            conn.execute("SELECT COUNT(DISTINCT trade_no) FROM ban_reissue_alerts WHERE status = 'pending'").fetchone()[0]
        )

    return {
        "cloudmail_configured": _cloudmail_configured(),
        "enabled": bool(getattr(ban_cfg, "BAN_MONITOR_ENABLED", True)),
        "interval_minutes": _configured_interval_minutes(),
        "auto_delete_wzyp_stock": bool(getattr(ban_cfg, "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK", True)),
        "reissue_window_minutes": _configured_reissue_window_minutes(),
        "default_plus_cost": _configured_default_plus_cost(),
        "syncing": _BAN_SYNC_LOCK.locked(),
        "last_email_id": last_email_id,
        "last_email_create_time_utc": last_utc,
        "cloudmail_meta_supported": (
            True if meta_supported == "1" else (False if meta_supported == "0" else None)
        ),
        "last_sync_at": last_sync_at,
        "last_sync_status": last_sync_status,
        "last_sync_error": last_sync_error,
        "total_ban_events": total_events,
        "pending_stock_cleanup": pending_cleanup,
        "pending_deactivated_cleanup": pending_deact_cleanup,
        "total_stock_deleted": total_deleted,
        "pending_reissue_count": pending_reissue_orders,
        "pending_reissue_item_count": pending_reissue_items,
    }


def save_ban_monitor_config(data: dict[str, Any], *, db_module=None) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象")

    env_updates: dict[str, str] = {}

    if "enabled" in data or "BAN_MONITOR_ENABLED" in data:
        raw = data.get("enabled", data.get("BAN_MONITOR_ENABLED"))
        flag = raw.strip().lower() in ("true", "1", "yes", "on") if isinstance(raw, str) else bool(raw)
        env_updates["BAN_MONITOR_ENABLED"] = "True" if flag else "False"

    if "interval_minutes" in data or "BAN_MONITOR_INTERVAL_MINUTES" in data:
        raw = data.get("interval_minutes", data.get("BAN_MONITOR_INTERVAL_MINUTES"))
        if isinstance(raw, bool):
            raise ValueError("同步间隔必须是整数（分钟）")
        try:
            iv = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("同步间隔必须是整数（分钟）") from exc
        if iv < 3 or iv > 1440:
            raise ValueError("同步间隔必须在 3 到 1440 分钟之间")
        env_updates["BAN_MONITOR_INTERVAL_MINUTES"] = str(iv)

    if "auto_delete_wzyp_stock" in data or "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK" in data:
        raw = data.get("auto_delete_wzyp_stock", data.get("BAN_MONITOR_AUTO_DELETE_WZYP_STOCK"))
        flag = raw.strip().lower() in ("true", "1", "yes", "on") if isinstance(raw, str) else bool(raw)
        env_updates["BAN_MONITOR_AUTO_DELETE_WZYP_STOCK"] = "True" if flag else "False"

    if "reissue_window_minutes" in data or "BAN_MONITOR_REISSUE_WINDOW_MINUTES" in data:
        raw = data.get("reissue_window_minutes", data.get("BAN_MONITOR_REISSUE_WINDOW_MINUTES"))
        if isinstance(raw, bool):
            raise ValueError("补发提醒窗口必须是整数（分钟）")
        try:
            wm = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("补发提醒窗口必须是整数（分钟）") from exc
        if wm < 0 or wm > 1440:
            raise ValueError("补发提醒窗口必须在 0 到 1440 分钟之间")
        env_updates["BAN_MONITOR_REISSUE_WINDOW_MINUTES"] = str(wm)

    if "default_plus_cost" in data or "BAN_MONITOR_DEFAULT_PLUS_COST" in data:
        raw = data.get("default_plus_cost", data.get("BAN_MONITOR_DEFAULT_PLUS_COST"))
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            env_updates["BAN_MONITOR_DEFAULT_PLUS_COST"] = ""
        else:
            if isinstance(raw, bool):
                raise ValueError("默认 Plus 成本必须是非负数字")
            try:
                num = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("默认 Plus 成本必须是非负数字") from exc
            if not math.isfinite(num) or num < 0 or num > 1000000:
                raise ValueError("默认 Plus 成本必须在 0 到 1000000 之间")
            env_updates["BAN_MONITOR_DEFAULT_PLUS_COST"] = str(round(num, 4))

    if not env_updates:
        raise ValueError("没有需要保存的配置项")

    from config.env_loader import write_env_values

    updated = write_env_values(env_updates)
    ban_cfg.reload()
    if "BAN_MONITOR_REISSUE_WINDOW_MINUTES" in env_updates:
        d = db_module or _get_db()
        ensure_ban_schema(d)
        now_re = d._now()
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            all_emails = [
                str(r["target_email"])
                for r in conn.execute("SELECT DISTINCT target_email FROM ban_email_events WHERE trim(target_email) != ''").fetchall()
            ]
            if all_emails:
                evaluate_reissue_alerts_for_emails_in_conn(conn, all_emails, now=now_re)
    _SCHEDULER_WAKE.set()
    if "unittest" not in sys.modules:
        if bool(getattr(ban_cfg, "BAN_MONITOR_ENABLED", True)):
            ensure_scheduler_started()
        if bool(getattr(ban_cfg, "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK", True)) and str(
            getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or ""
        ).strip():
            _DEACT_WAKE.set()
            ensure_deactivated_cleanup_started(db_module=db_module)
    return {"updated": updated, "status": get_ban_monitor_status(db_module=db_module)}


def list_reissue_alerts(
    *,
    status: str = "pending",
    limit: int = 200,
    db_module=None,
) -> dict[str, Any]:
    """查询补发提醒列表（同时返回明细列表与按订单号聚合的订单列表）。"""
    d = db_module or _get_db()
    ensure_ban_schema(d)
    norm_status = str(status or "pending").strip().lower()
    cap = max(1, min(1000, int(limit or 200)))

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        if norm_status in ("pending", "reissued", "ignored"):
            rows = conn.execute(
                "SELECT * FROM ban_reissue_alerts WHERE status = ? ORDER BY ban_ts DESC, id DESC LIMIT ?",
                (norm_status, cap),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM ban_reissue_alerts ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, ban_ts DESC, id DESC LIMIT ?",
                (cap,),
            ).fetchall()
        pending_orders = int(
            conn.execute("SELECT COUNT(DISTINCT trade_no) FROM ban_reissue_alerts WHERE status = 'pending'").fetchone()[0]
        )
        pending_items = int(
            conn.execute("SELECT COUNT(*) FROM ban_reissue_alerts WHERE status = 'pending'").fetchone()[0]
        )
        reissued_orders = int(
            conn.execute("SELECT COUNT(DISTINCT trade_no) FROM ban_reissue_alerts WHERE status = 'reissued'").fetchone()[0]
        )

    items: list[dict[str, Any]] = []
    orders_grouped: dict[str, dict[str, Any]] = {}
    for r in rows:
        it = dict(r)
        delta = int(it.get("delta_seconds") or 0)
        _, reason_text = _format_reissue_reason(delta)
        it["reason_text"] = reason_text
        items.append(it)

        tn = str(it["trade_no"])
        grp = orders_grouped.setdefault(
            tn,
            {
                "trade_no": tn,
                "goods_id": int(it.get("goods_id") or 0),
                "goods_name": str(it.get("goods_name") or ""),
                "sold_ts": int(it.get("sold_ts") or 0),
                "sold_at": str(it.get("sold_at") or ""),
                "earliest_ban_ts": int(it.get("ban_ts") or 0),
                "earliest_ban_at": str(it.get("ban_at") or ""),
                "status": str(it.get("status") or "pending"),
                "resolved_at": str(it.get("resolved_at") or ""),
                "note": str(it.get("note") or ""),
                "alert_ids": [],
                "emails": [],
                "reasons": [],
                "items": [],
            },
        )
        grp["alert_ids"].append(int(it["id"]))
        grp["emails"].append(str(it["email"]))
        grp["reasons"].append(reason_text)
        grp["items"].append(it)
        if str(it.get("status")) == "pending":
            grp["status"] = "pending"
        if int(it.get("ban_ts") or 0) > 0 and (grp["earliest_ban_ts"] <= 0 or int(it["ban_ts"]) < grp["earliest_ban_ts"]):
            grp["earliest_ban_ts"] = int(it["ban_ts"])
            grp["earliest_ban_at"] = str(it.get("ban_at") or "")

    return {
        "pending_order_count": pending_orders,
        "pending_item_count": pending_items,
        "reissued_order_count": reissued_orders,
        "count": len(items),
        "order_count": len(orders_grouped),
        "orders": list(orders_grouped.values()),
        "items": items,
    }


def resolve_reissue_alert(
    *,
    alert_id: int | None = None,
    trade_no: str | None = None,
    action: str = "reissued",
    note: str = "",
    db_module=None,
) -> dict[str, Any]:
    """将单条补发提醒或整笔订单标记为已补发（reissued）/ 忽略（ignored）/ 恢复待补发（pending）。"""
    d = db_module or _get_db()
    ensure_ban_schema(d)
    act = str(action or "reissued").strip().lower()
    if act not in ("reissued", "ignored", "pending"):
        raise ValueError("action 仅支持 reissued / ignored / pending")
    aid = int(alert_id or 0)
    tn = str(trade_no or "").strip()
    if aid <= 0 and not tn:
        raise ValueError("请提供 alert_id 或 trade_no")

    now = d._now()
    resolved_at = "" if act == "pending" else now
    clean_note = str(note or "").strip()[:300]

    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if tn:
            cur = conn.execute(
                """
                UPDATE ban_reissue_alerts
                SET status = ?, note = CASE WHEN ? != '' THEN ? ELSE note END,
                    resolved_at = ?, updated_at = ?
                WHERE trade_no = ?
                """,
                (act, clean_note, clean_note, resolved_at, now, tn),
            )
            updated = int(cur.rowcount or 0)
        else:
            cur = conn.execute(
                """
                UPDATE ban_reissue_alerts
                SET status = ?, note = CASE WHEN ? != '' THEN ? ELSE note END,
                    resolved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (act, clean_note, clean_note, resolved_at, now, aid),
            )
            updated = int(cur.rowcount or 0)
        if updated <= 0:
            raise ValueError("未找到对应的补发提醒记录")
        pending_orders = int(
            conn.execute("SELECT COUNT(DISTINCT trade_no) FROM ban_reissue_alerts WHERE status = 'pending'").fetchone()[0]
        )
        pending_items = int(
            conn.execute("SELECT COUNT(*) FROM ban_reissue_alerts WHERE status = 'pending'").fetchone()[0]
        )

    return {
        "updated": updated,
        "status": act,
        "pending_order_count": pending_orders,
        "pending_item_count": pending_items,
    }


def list_ban_events(
    *,
    date_from: str = "",
    date_to: str = "",
    cleanup_status: str = "",
    limit: int = 200,
    db_module=None,
) -> list[dict[str, Any]]:
    d = db_module or _get_db()
    ensure_ban_schema(d)
    where: list[str] = []
    params: list[Any] = []
    df = _validate_yyyy_mm_dd(date_from, "date_from")
    dt = _validate_yyyy_mm_dd(date_to, "date_to")
    cs = str(cleanup_status or "").strip().lower()
    if df:
        where.append("e.ban_date >= ?")
        params.append(df)
    if dt:
        where.append("e.ban_date <= ?")
        params.append(dt)
    if cs and cs not in ("all", "*"):
        where.append("e.stock_cleanup_status = ?")
        params.append(cs)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    cap = max(1, min(1000, int(limit or 200)))

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        rows = conn.execute(
            f"""
            SELECT e.*,
                   (SELECT GROUP_CONCAT(DISTINCT i.trade_no)
                    FROM wzyp_order_items i
                    WHERE lower(i.email) = e.target_email) AS related_trade_nos,
                   (SELECT a.status FROM ban_reissue_alerts a
                    WHERE a.email = e.target_email
                    ORDER BY CASE WHEN a.status='pending' THEN 0 ELSE 1 END, a.id DESC LIMIT 1) AS reissue_status
            FROM ban_email_events e
            {where_sql}
            ORDER BY e.ban_ts DESC, e.id DESC
            LIMIT ?
            """,
            [*params, cap],
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        try:
            item["deleted_cards"] = json.loads(item.get("deleted_card_ids_json") or "[]")
        except Exception:
            item["deleted_cards"] = []
        out.append(item)
    return out


def update_ban_loss_cost(
    *,
    event_id: int | None = None,
    account_id: int | None = None,
    unit_cost: Any = None,
    db_module=None,
) -> dict[str, Any]:
    """修改单条封号事件或账号的亏损成本（同步回写 accounts.payload.sale_cost 与 ban_email_events.manual_loss_cost）。"""
    d = db_module or _get_db()
    ensure_ban_schema(d)
    _, clean_cost = sale_ext._validate_optional_cost(unit_cost, allow_unset=True)
    eid = int(event_id or 0)
    aid = int(account_id or 0)
    if eid <= 0 and aid <= 0:
        raise ValueError("请提供 event_id 或 account_id")

    now = d._now()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if eid > 0:
            ev = conn.execute("SELECT id, account_id FROM ban_email_events WHERE id = ?", (eid,)).fetchone()
            if ev is None:
                raise ValueError("封号记录不存在")
            conn.execute(
                "UPDATE ban_email_events SET manual_loss_cost = ?, updated_at = ? WHERE id = ?",
                (clean_cost, now, eid),
            )
            if aid <= 0 and ev["account_id"] is not None:
                aid = int(ev["account_id"])
        if aid > 0:
            rec = conn.execute("SELECT payload FROM accounts WHERE id = ?", (aid,)).fetchone()
            if rec is not None:
                try:
                    pl = json.loads(rec["payload"] or "{}")
                except Exception:
                    pl = {}
                if isinstance(pl, dict):
                    pl["sale_cost"] = clean_cost
                    pl["updated_at"] = now
                    conn.execute(
                        "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
                        (now, json.dumps(pl, ensure_ascii=False), aid),
                    )
            if eid <= 0:
                conn.execute(
                    "UPDATE ban_email_events SET manual_loss_cost = ?, updated_at = ? WHERE account_id = ?",
                    (clean_cost, now, aid),
                )
    return {"event_id": eid or None, "account_id": aid or None, "unit_cost": clean_cost}


def list_ban_sync_logs(*, limit: int = 30, db_module=None) -> list[dict[str, Any]]:
    d = db_module or _get_db()
    ensure_ban_schema(d)
    cap = max(1, min(200, int(limit or 30)))
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        rows = conn.execute("SELECT * FROM ban_monitor_logs ORDER BY id DESC LIMIT ?", (cap,)).fetchall()
    return [dict(r) for r in rows]


# ---------- 与 wzyp_shop_ext 账本/订单同步联动钩子 ----------
def augment_profit_stats(
    stats: dict[str, Any],
    *,
    date_from: str = "",
    date_to: str = "",
    goods_id: int | None = None,
    db_module=None,
) -> dict[str, Any]:
    """将未售封号数量、删库数量、封号亏损（扣减净利润）与待补发订单数注入 `wzyp_shop_ext.get_profit_stats` 结果。"""
    d = db_module or _get_db()
    ensure_ban_schema(d)
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        ban_summary = compute_unsold_ban_loss_in_conn(conn, date_from=date_from, date_to=date_to, goods_id=goods_id)
        pending_reissue_orders = int(
            conn.execute("SELECT COUNT(DISTINCT trade_no) FROM ban_reissue_alerts WHERE status = 'pending'").fetchone()[0]
        )
        pending_reissue_items = int(
            conn.execute("SELECT COUNT(*) FROM ban_reissue_alerts WHERE status = 'pending'").fetchone()[0]
        )

    kpi = dict(stats.get("kpi") or {})
    order_profit = _round_money(kpi.get("net_profit"))
    ban_loss = _round_money(ban_summary["ban_loss"])
    adj_profit = _round_money(order_profit - ban_loss)
    net_income = _round_money(kpi.get("net_income"))

    kpi["order_profit"] = order_profit
    kpi["ban_loss"] = ban_loss
    kpi["ban_count"] = int(ban_summary["banned_unsold_count"])
    kpi["banned_total_count"] = int(ban_summary["banned_total_count"])
    kpi["banned_plus_count"] = int(ban_summary["banned_plus_count"])
    kpi["ban_stock_deleted_count"] = int(ban_summary["stock_deleted_count"])
    kpi["ban_missing_cost_count"] = int(ban_summary["ban_missing_cost_count"])
    kpi["pending_reissue_count"] = pending_reissue_orders
    kpi["pending_reissue_item_count"] = pending_reissue_items
    kpi["net_profit"] = adj_profit
    kpi["profit_margin_pct"] = round((adj_profit / net_income) * 100.0, 2) if net_income > 0 else 0.0

    # 合并每日封号亏损到 daily 趋势并扣减当日净利润
    daily_by_date: dict[str, dict[str, Any]] = {}
    for row in stats.get("daily") or []:
        drow = dict(row)
        drow.setdefault("ban_count", 0)
        drow.setdefault("ban_loss", 0.0)
        daily_by_date[str(drow["date"])] = drow

    for bdate, binfo in (ban_summary.get("by_date") or {}).items():
        drow = daily_by_date.setdefault(
            bdate,
            {
                "date": bdate,
                "orders": 0,
                "quantity": 0,
                "gross_sales": 0.0,
                "fee": 0.0,
                "net_income": 0.0,
                "cost": 0.0,
                "profit": 0.0,
                "refunded": 0,
                "ban_count": 0,
                "ban_loss": 0.0,
            },
        )
        b_loss = _round_money(binfo.get("ban_loss"))
        drow["ban_count"] = int(binfo.get("banned_unsold_count") or 0)
        drow["ban_loss"] = b_loss
        drow["profit"] = _round_money(float(drow.get("profit") or 0.0) - b_loss)

    daily_out = sorted(daily_by_date.values(), key=lambda x: x["date"])

    # 合并按商品封号删库数与亏损
    by_goods_map: dict[int, dict[str, Any]] = {}
    for row in stats.get("by_goods") or []:
        grow = dict(row)
        grow.setdefault("ban_count", 0)
        grow.setdefault("ban_stock_deleted", 0)
        grow.setdefault("ban_loss", 0.0)
        by_goods_map[int(grow["goods_id"])] = grow

    for gid, ginfo in (ban_summary.get("by_goods") or {}).items():
        grow = by_goods_map.get(int(gid))
        if grow is None:
            grow = {
                "goods_id": int(gid),
                "goods_name": str(ginfo.get("goods_name") or f"商品#{gid}"),
                "orders": 0,
                "quantity": 0,
                "gross_sales": 0.0,
                "fee": 0.0,
                "net_income": 0.0,
                "cost": 0.0,
                "profit": 0.0,
                "missing_cost_orders": 0,
                "refunded": 0,
                "stock_count": int(ginfo.get("stock_count") or 0),
                "default_cost": ginfo.get("default_cost"),
                "ban_count": 0,
                "ban_stock_deleted": 0,
                "ban_loss": 0.0,
            }
            by_goods_map[int(gid)] = grow
        g_loss = _round_money(ginfo.get("ban_loss"))
        grow["ban_count"] = int(ginfo.get("banned_unsold_count") or 0)
        grow["ban_stock_deleted"] = int(ginfo.get("stock_deleted") or 0)
        grow["ban_loss"] = g_loss
        grow["profit"] = _round_money(float(grow.get("profit") or 0.0) - g_loss)
        g_inc = _round_money(grow.get("net_income"))
        grow["margin_pct"] = round((grow["profit"] / g_inc) * 100.0, 2) if g_inc > 0 else 0.0

    by_goods_out = sorted(by_goods_map.values(), key=lambda x: (-float(x["net_income"]), -int(x["orders"]), -float(x["ban_loss"])))

    out = dict(stats)
    out["kpi"] = kpi
    out["daily"] = daily_out
    out["by_goods"] = by_goods_out
    out["ban_summary"] = {
        "banned_total_count": ban_summary["banned_total_count"],
        "banned_email_count": ban_summary["banned_email_count"],
        "banned_plus_count": ban_summary["banned_plus_count"],
        "banned_unsold_count": ban_summary["banned_unsold_count"],
        "stock_deleted_count": ban_summary["stock_deleted_count"],
        "ban_loss": ban_summary["ban_loss"],
        "ban_missing_cost_count": ban_summary["ban_missing_cost_count"],
        "default_plus_cost": ban_summary["default_plus_cost"],
        "loss_items": ban_summary["loss_items"][:200],
    }
    return out


# ---------- 后台定时监控线程 ----------
def _scheduler_loop() -> None:
    logger.info("[BanMonitor] 封号邮件增量监控守护线程已启动")
    # 启动后稍作延迟，避免阻塞 WebUI 初始化与首次加载
    _SCHEDULER_WAKE.wait(timeout=15.0)
    while not _SCHEDULER_STOP.is_set():
        _SCHEDULER_WAKE.clear()
        enabled = bool(getattr(ban_cfg, "BAN_MONITOR_ENABLED", True))
        interval_min = _configured_interval_minutes()
        if not enabled or not _cloudmail_configured():
            _SCHEDULER_WAKE.wait(timeout=30.0)
            continue
        try:
            res = run_ban_sync(trigger="scheduled")
            if not res.get("ok") and not res.get("busy"):
                logger.warning("[BanMonitor] 定时同步异常：%s", res.get("error"))
            elif res.get("ban_emails_found") or res.get("stock_deleted") or res.get("reissue_alerts_added"):
                logger.info(
                    "[BanMonitor] 定时同步完成：扫描=%s 新封号=%s 标废=%s 删库=%s 补发提醒=%s",
                    res.get("emails_scanned", 0),
                    res.get("ban_emails_found", 0),
                    res.get("accounts_deactivated", 0),
                    res.get("stock_deleted", 0),
                    res.get("reissue_alerts_added", 0),
                )
        except Exception:
            logger.exception("[BanMonitor] 定时同步线程未捕获异常")
        _SCHEDULER_WAKE.wait(timeout=float(interval_min * 60))


def _deact_cleanup_loop(db_module=None) -> None:
    """去抖合并后台线程：将高并发查活/巡检期间标废的已上架账号合并为单次轻量小铺删库。"""
    logger.info("[BanMonitor] 查活标废自动删库后台线程已启动")
    # 进程启动时最多等待 5 秒再做首检；若期间已被查活入队唤醒则立即进入去抖合批
    if not _DEACT_WAKE.is_set():
        _DEACT_WAKE.wait(timeout=5.0)
    first_boot_check = True
    while not _DEACT_STOP.is_set():
        d = db_module or _get_db()
        if not first_boot_check:
            _DEACT_WAKE.wait(timeout=60.0)
            if _DEACT_STOP.is_set():
                break
        first_boot_check = False
        if not _DEACT_WAKE.is_set():
            # 定时唤醒时做一次 O(1) 极轻索引探测，无 pending 直接继续休眠
            try:
                ensure_ban_schema(d)
                with _read_ctx(d), closing(d._sqlite_conn()) as conn:
                    has_pending = conn.execute(
                        "SELECT 1 FROM ban_deactivated_cleanups WHERE status = 'pending' LIMIT 1"
                    ).fetchone() is not None
            except Exception:
                has_pending = False
            if not has_pending:
                continue

        if not bool(getattr(ban_cfg, "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK", True)):
            _DEACT_WAKE.clear()
            continue
        if not str(getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or "").strip():
            _DEACT_WAKE.clear()
            continue
        if getattr(shop_ext, "_SCHEDULER_PAUSED_REASON", ""):
            _DEACT_WAKE.clear()
            continue

        # 短去抖合批（2 秒静默或最长 6 秒强制刷批），避免 100 线程查活时逐条打小铺接口
        batch_start = time.monotonic()
        while not _DEACT_STOP.is_set():
            now_mono = time.monotonic()
            elapsed = now_mono - batch_start
            since_last = now_mono - _DEACT_LAST_ENQUEUE_MONO if _DEACT_LAST_ENQUEUE_MONO > 0 else _DEACT_DEBOUNCE_SECONDS
            if since_last >= _DEACT_DEBOUNCE_SECONDS or elapsed >= _DEACT_MAX_WAIT_SECONDS:
                break
            sleep_for = min(_DEACT_DEBOUNCE_SECONDS - since_last, _DEACT_MAX_WAIT_SECONDS - elapsed, 0.5)
            if sleep_for > 0:
                _DEACT_STOP.wait(timeout=sleep_for)
        if _DEACT_STOP.is_set():
            break

        # 去抖结束、真正读取 DB 前再 clear，避免去抖期间到达的新项触发多余空轮次，同时不丢失 HTTP 期间的新入队
        _DEACT_WAKE.clear()

        try:
            res = cleanup_banned_wzyp_stock(
                db_module=d,
                delete_stock=True,
                include_deactivated_queue=True,
                only_pending_deactivated=True,
                respect_scheduler_pause=True,
            )
            if res.get("busy"):
                _DEACT_STOP.wait(timeout=2.0)
                _DEACT_WAKE.set()
            elif res.get("cards_deleted") or res.get("deactivated_reverted"):
                logger.info(
                    "[BanMonitor] 查活标废小铺同步完成：检查=%s 删库=%s 回退未上架=%s",
                    res.get("deactivated_checked", 0),
                    res.get("cards_deleted", 0),
                    res.get("deactivated_reverted", 0),
                )
            elif not res.get("ok") and res.get("error"):
                logger.warning("[BanMonitor] 查活标废小铺同步异常：%s", res.get("error"))
        except Exception:
            logger.exception("[BanMonitor] 查活标废自动删库线程未捕获异常")


def ensure_deactivated_cleanup_started(db_module=None) -> bool:
    global _DEACT_THREAD
    with _DEACT_THREAD_LOCK:
        if _DEACT_THREAD is not None and _DEACT_THREAD.is_alive():
            return False
        _DEACT_STOP.clear()
        t = threading.Thread(
            target=_deact_cleanup_loop,
            kwargs={"db_module": db_module},
            name="ban-deact-cleanup",
            daemon=True,
        )
        t.start()
        _DEACT_THREAD = t
        return True


def ensure_scheduler_started() -> bool:
    global _SCHEDULER_THREAD
    with _SCHEDULER_LOCK:
        if _SCHEDULER_THREAD is not None and _SCHEDULER_THREAD.is_alive():
            return False
        _SCHEDULER_STOP.clear()
        t = threading.Thread(target=_scheduler_loop, name="ban-monitor-sync", daemon=True)
        t.start()
        _SCHEDULER_THREAD = t
        return True


# ---------- 最小化钩子挂载（遵循 AGENTS.md） ----------
def install_db(db_module) -> None:
    """挂载封号监控数据表及与 wzyp_shop_ext 的双向联动钩子（幂等）。"""
    global _INSTALLED_DB, db
    with _INSTALL_LOCK:
        db = db_module
        if _INSTALLED_DB:
            return

        orig_ensure = db_module._ensure_sqlite

        @wraps(orig_ensure)
        def _ensure_with_ban() -> None:
            was_ready = bool(getattr(db_module, "_SQLITE_READY", False)) and getattr(
                db_module, "_SQLITE_READY_PATH", None
            ) == db_module._active_sqlite_path()
            orig_ensure()
            with db_module._SQLITE_LOCK:
                _ensure_ban_schema_locked(db_module, force=(not was_ready))

        db_module._ensure_sqlite = _ensure_with_ban

        # 1) 订单入库后即时核对补发提醒
        orig_ingest = shop_ext._ingest_order_detail_in_conn
        if not getattr(orig_ingest, "_ban_monitor_wrapped", False):
            @wraps(orig_ingest)
            def _ingest_with_reissue(conn, *, list_row, detail, now):
                res = orig_ingest(conn, list_row=list_row, detail=detail, now=now)
                tn = str((detail or {}).get("trade_no") or (list_row or {}).get("trade_no") or "").strip()
                if tn:
                    try:
                        added = check_order_items_for_reissue_in_conn(conn, tn, now=now)
                        if added:
                            res["reissue_alerts_added"] = int(res.get("reissue_alerts_added") or 0) + added
                    except Exception:
                        logger.exception("[BanMonitor] 订单 %s 入库补发核对异常", tn)
                return res

            _ingest_with_reissue._ban_monitor_wrapped = True
            shop_ext._ingest_order_detail_in_conn = _ingest_with_reissue

        # 2) 小铺统计页注入封号数量、封号亏损（扣减净利润）与待补发订单数
        orig_get_stats = shop_ext.get_profit_stats
        if not getattr(orig_get_stats, "_ban_monitor_wrapped", False):
            @wraps(orig_get_stats)
            def _get_stats_with_ban(
                *,
                date_from: str = "",
                date_to: str = "",
                goods_id: int | None = None,
                limit_orders: int = 200,
                db_module=None,
            ):
                base = orig_get_stats(
                    date_from=date_from,
                    date_to=date_to,
                    goods_id=goods_id,
                    limit_orders=limit_orders,
                    db_module=db_module,
                )
                return augment_profit_stats(
                    base,
                    date_from=date_from,
                    date_to=date_to,
                    goods_id=goods_id,
                    db_module=db_module or db,
                )

            _get_stats_with_ban._ban_monitor_wrapped = True
            shop_ext.get_profit_stats = _get_stats_with_ban

        # 3) 小铺状态接口附带待补发订单数（便于顶栏/侧边栏角标一次请求拿到）
        orig_get_status = shop_ext.get_shop_status
        if not getattr(orig_get_status, "_ban_monitor_wrapped", False):
            @wraps(orig_get_status)
            def _get_status_with_ban(db_module=None):
                st = orig_get_status(db_module=db_module)
                try:
                    bst = get_ban_monitor_status(db_module=db_module or db)
                    st["pending_reissue_count"] = bst["pending_reissue_count"]
                    st["pending_reissue_item_count"] = bst["pending_reissue_item_count"]
                    st["pending_stock_cleanup"] = bst["pending_stock_cleanup"]
                    st["ban_monitor_enabled"] = bst["enabled"]
                    st["ban_monitor_interval_minutes"] = bst["interval_minutes"]
                except Exception:
                    pass
                return st

            _get_status_with_ban._ban_monitor_wrapped = True
            shop_ext.get_shop_status = _get_status_with_ban

        # 4) 查活 / Codex 标废时零阻塞入队清理链动小铺在售库存（不修改上游 core/db.py）
        orig_update_live = getattr(db_module, "update_account_liveness", None)
        if callable(orig_update_live) and not getattr(orig_update_live, "_ban_monitor_wrapped", False):
            @wraps(orig_update_live)
            def _update_liveness_with_ban(
                acc_id: int,
                result: dict | None = None,
                *,
                expected_account: dict | None = None,
                expected_run_id: str | None = None,
            ) -> bool:
                ok_written = orig_update_live(
                    acc_id,
                    result,
                    expected_account=expected_account,
                    expected_run_id=expected_run_id,
                )
                if ok_written and isinstance(result, dict):
                    st = str(result.get("status") or ("live" if result.get("ok") else "failed")).strip().lower()
                    if not result.get("ok") and st == "deactivated":
                        try:
                            on_account_deactivated(
                                account_id=int(acc_id),
                                source="live_check",
                                reason=str(result.get("error") or "account_deactivated"),
                                deactivated_at=str(result.get("checked_at") or ""),
                                db_module=db_module,
                            )
                        except Exception:
                            logger.exception("[BanMonitor] 查活标废联动入队异常: account_id=%s", acc_id)
                return ok_written

            _update_liveness_with_ban._ban_monitor_wrapped = True
            db_module.update_account_liveness = _update_liveness_with_ban

        orig_update_codex = getattr(db_module, "update_account_codex_status", None)
        if callable(orig_update_codex) and not getattr(orig_update_codex, "_ban_monitor_wrapped", False):
            @wraps(orig_update_codex)
            def _update_codex_with_ban(email: str, codex_status: str, codex_error: str | None = None) -> bool:
                ok_written = orig_update_codex(email, codex_status, codex_error)
                if ok_written and str(codex_status or "").strip().lower() == "deactivated":
                    try:
                        on_account_deactivated(
                            email=str(email or ""),
                            source="codex",
                            reason=str(codex_error or "codex_deactivated"),
                            db_module=db_module,
                        )
                    except Exception:
                        logger.exception("[BanMonitor] Codex 标废联动入队异常: email=%s", email)
                return ok_written

            _update_codex_with_ban._ban_monitor_wrapped = True
            db_module.update_account_codex_status = _update_codex_with_ban

        _INSTALLED_DB = True


def install_webui(app) -> None:
    """注册封号监控与封号率 WebUI 独立路由，并按配置启动后台守护线程（幂等）。"""
    from webui import ban_monitor_routes

    ban_monitor_routes.register_routes(app)
    if "unittest" not in sys.modules:
        if bool(getattr(ban_cfg, "BAN_MONITOR_ENABLED", True)):
            ensure_scheduler_started()
        if bool(getattr(ban_cfg, "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK", True)) and str(
            getattr(wzyp_cfg, "WZYP_MERCHANT_TOKEN", "") or ""
        ).strip():
            ensure_deactivated_cleanup_started()
