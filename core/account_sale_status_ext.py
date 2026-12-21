# -*- coding: utf-8 -*-
"""账号统一销售状态分类、成本/利润元数据与多行粘贴批量识别扩展模块（独立模块，最小化上游改动）。

遵循 AGENTS.md：不修改上游 `accounts` 表结构与 `core/db.py` / `webui/app.py` 主逻辑。

提供以下能力：
1. 统一「销售状态」分类（单一状态机，互斥，存储在 accounts.payload JSON 中，同时保持 `sold`/`listed` 兼容字段严格一致）：
   - `unlisted`（未上架，缺省）：`sold=false, listed=false`
   - `listed`（已上架/在售）：`sold=false, listed=true`
   - `sold`（已售）：`sold=true, listed=false`（保留历史 `listed_at` 以便溯源）
   - 历史遗留同时含 `sold=true` 与 `listed=true` 的旧记录，按 `sold` 优先自动归一化为 `sold`。
2. 销售成本与利润元数据（供自动上架与链动小铺同步复用）：
   - `sale_cost`（单号成本）、`sale_goods_id`、`sale_goods_name`、`sale_card_id`、
     `sale_trade_no`、`sale_price`、`sale_fee`、`sale_net_income`、`sale_profit`、`sale_refunded`。
3. 列表筛选与表达式索引：
   - 支持统一参数 `sale_status`（`unlisted` / `listed` / `unsold` / `sold` / `all`），
     并向下兼容 `sold_status` / `listed_status`（基于统一互斥状态计算）；
   - 未知非空值按 fail-closed（`1 = 0`）处理，避免静默放宽筛选范围；
   - 自动创建 SQLite 表达式索引，加速默认筛选（未上架）与分页查询；
   - 透传到 `/api/accounts`、`/api/accounts/plan-check-status`（含 revision 签名）、
     巡检/批量任务、一键提链、一条龙与 OTP 取码链接 `filtered` 范围。
4. 批量状态/成本修改与多行粘贴识别：
   - `POST /api/accounts/sale-status/bulk`：支持统一 `status`（`unlisted`/`listed`/`sold`）及旧版 `field`/`value`，
     支持可选同步更新 `sale_cost`；
   - `POST /api/accounts/sale-cost/bulk`：按 ID 批量/单个设置或清空单号成本（并联动重算已同步订单利润）；
   - `POST /api/accounts/sale-status/preview-by-text` / `apply-by-text`：解析多行文本并安全预览/原子更新，
     `Cache-Control: no-store`，绝不回显密码、2FA 密钥或取码链接。
"""
from __future__ import annotations

from contextlib import closing, nullcontext
from contextvars import ContextVar
from functools import wraps
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import threading
from typing import Any

db: Any = None


def _get_db():
    """延迟获取 core.db，避免 core.db 启动期挂载 install_db 时触发循环导入。"""
    global db
    if db is not None:
        return db
    mod = sys.modules.get("core.db")
    if mod is None:
        import core.db as mod
    db = mod
    return db


SALE_STATUS_UNLISTED = "unlisted"
SALE_STATUS_LISTED = "listed"
SALE_STATUS_SOLD = "sold"
VALID_SALE_STATUSES = frozenset({SALE_STATUS_UNLISTED, SALE_STATUS_LISTED, SALE_STATUS_SOLD})

_VALID_FIELDS = frozenset({"sold", "listed"})
_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})
_WILDCARD_VALUES = frozenset({"", "all", "any", "*"})
_SOLD_TRUE_ALIASES = frozenset({"sold", "1", "true", "yes", "on"})
_SOLD_FALSE_ALIASES = frozenset({"unsold", "0", "false", "no", "off", "not_sold", "available", "none"})
_LISTED_TRUE_ALIASES = frozenset({"listed", "1", "true", "yes", "on"})
_LISTED_FALSE_ALIASES = frozenset({"unlisted", "0", "false", "no", "off", "not_listed", "none"})
_SALE_STATUS_FILTER_ALIASES = {
    "unlisted": "unlisted",
    "not_listed": "unlisted",
    "available": "unlisted",
    "none": "unlisted",
    "listed": "listed",
    "on_sale": "listed",
    "selling": "listed",
    "unsold": "unsold",
    "not_sold": "unsold",
    "sold": "sold",
}
_FILTER_INVALID = "__invalid__"

_SQL_WS_CHARS = "' ' || char(9, 10, 13)"
_MAX_BATCH_ACCOUNTS = 10000
_MAX_PASTE_LINES = 10000
_MAX_PASTE_BYTES = 5 * 1024 * 1024
_MAX_SAMPLE_ITEMS = 200
_MAX_NOT_FOUND_ITEMS = 5000

_ZERO_WIDTH_TRANS = str.maketrans("", "", "\ufeff\u200b\u200c\u200d\u2060")
_EMAIL_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_HEAD_TOKEN_SPLIT_RE = re.compile(r"[\s,，:：;；、|—()（）\[\]【】<>]+")
_SENSITIVE_PREVIEW_SPLIT_RE = re.compile(r"[\s,，:：;；、|—]+")
_WRAP_CHARS = "\"'<>[]()（）【】"


def _sql_bool_flag_expr(json_path: str) -> str:
    return (
        f"CASE WHEN lower(trim(COALESCE(CAST(json_extract(payload, '{json_path}') AS TEXT), ''), "
        f"{_SQL_WS_CHARS})) IN ('1', 'true', 'yes', 'on') THEN 1 ELSE 0 END"
    )


_RAW_SALE_STATUS_SQL_EXPR = (
    f"lower(trim(COALESCE(CAST(json_extract(payload, '$.sale_status') AS TEXT), ''), {_SQL_WS_CHARS}))"
)
_RAW_SOLD_BOOL_SQL_EXPR = _sql_bool_flag_expr("$.sold")
_RAW_LISTED_BOOL_SQL_EXPR = _sql_bool_flag_expr("$.listed")

# 统一销售状态 SQL 表达式：已售优先，其次已上架，其余未上架（自动归一化历史同时含 sold+listed 的记录）
SALE_STATUS_SQL_EXPR = (
    f"(CASE "
    f"WHEN {_RAW_SOLD_BOOL_SQL_EXPR} = 1 OR {_RAW_SALE_STATUS_SQL_EXPR} = 'sold' THEN 'sold' "
    f"WHEN {_RAW_LISTED_BOOL_SQL_EXPR} = 1 OR {_RAW_SALE_STATUS_SQL_EXPR} = 'listed' THEN 'listed' "
    f"ELSE 'unlisted' END)"
)
SOLD_FLAG_SQL_EXPR = f"(CASE WHEN {SALE_STATUS_SQL_EXPR} = 'sold' THEN 1 ELSE 0 END)"
LISTED_FLAG_SQL_EXPR = f"(CASE WHEN {SALE_STATUS_SQL_EXPR} = 'listed' THEN 1 ELSE 0 END)"

_INSTALL_LOCK = threading.RLock()
_INSTALLED_DB = False
_INDEXED_PATH: Path | None = None

_ACTIVE_SALE_STATUS: ContextVar[str | None] = ContextVar(
    "account_sale_status_active_unified",
    default=None,
)
_ACTIVE_SOLD_STATUS: ContextVar[str | None] = ContextVar(
    "account_sale_status_active_sold",
    default=None,
)
_ACTIVE_LISTED_STATUS: ContextVar[str | None] = ContextVar(
    "account_sale_status_active_listed",
    default=None,
)


def is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_FLAGS
    return False


def _clean_timestamp(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, 4)


def _clean_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def resolve_account_sale_status(row: dict[str, Any] | None) -> str:
    """将账号记录归一化为单一互斥销售状态：unlisted / listed / sold。"""
    if not isinstance(row, dict):
        return SALE_STATUS_UNLISTED
    raw_status = str(row.get("sale_status") or "").strip().lower()
    if is_truthy_flag(row.get("sold")) or raw_status == SALE_STATUS_SOLD:
        return SALE_STATUS_SOLD
    if is_truthy_flag(row.get("listed")) or raw_status == SALE_STATUS_LISTED:
        return SALE_STATUS_LISTED
    return SALE_STATUS_UNLISTED


def compact_sale_status_fields(row: dict[str, Any] | None) -> dict[str, Any]:
    """返回账号列表/轮询使用的统一销售状态、成本与利润摘要字段。"""
    status = resolve_account_sale_status(row)
    out: dict[str, Any] = {
        "sale_status": status,
        "sold": status == SALE_STATUS_SOLD,
        "listed": status == SALE_STATUS_LISTED,
    }
    if not isinstance(row, dict):
        return out

    sold_at = _clean_timestamp(row.get("sold_at"))
    listed_at = _clean_timestamp(row.get("listed_at"))
    if sold_at:
        out["sold_at"] = sold_at
    if listed_at:
        out["listed_at"] = listed_at

    sale_cost = _clean_optional_float(row.get("sale_cost"))
    if sale_cost is not None:
        out["sale_cost"] = sale_cost
    sale_goods_id = _clean_optional_int(row.get("sale_goods_id"))
    if sale_goods_id is not None:
        out["sale_goods_id"] = sale_goods_id
    sale_goods_name = _clean_text(row.get("sale_goods_name"))
    if sale_goods_name:
        out["sale_goods_name"] = sale_goods_name
    sale_card_id = _clean_optional_int(row.get("sale_card_id"))
    if sale_card_id is not None:
        out["sale_card_id"] = sale_card_id
    sale_trade_no = _clean_text(row.get("sale_trade_no"))
    if sale_trade_no:
        out["sale_trade_no"] = sale_trade_no
    for key in ("sale_price", "sale_fee", "sale_net_income", "sale_profit"):
        val = _clean_optional_float(row.get(key))
        if val is not None:
            out[key] = val
    if is_truthy_flag(row.get("sale_refunded")):
        out["sale_refunded"] = True
    return out


def normalize_sale_status_filter(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _WILDCARD_VALUES:
        return None
    return _SALE_STATUS_FILTER_ALIASES.get(text, _FILTER_INVALID)


def normalize_sold_filter(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _WILDCARD_VALUES:
        return None
    if text in _SOLD_TRUE_ALIASES:
        return "sold"
    if text in _SOLD_FALSE_ALIASES:
        return "unsold"
    return _FILTER_INVALID


def normalize_listed_filter(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _WILDCARD_VALUES:
        return None
    if text in _LISTED_TRUE_ALIASES:
        return "listed"
    if text in _LISTED_FALSE_ALIASES:
        return "unlisted"
    return _FILTER_INVALID


def sale_status_filter_sql(sale_status: Any) -> tuple[list[str], list[Any]]:
    norm = normalize_sale_status_filter(sale_status)
    if norm is None:
        return [], []
    if norm in (SALE_STATUS_UNLISTED, SALE_STATUS_LISTED, SALE_STATUS_SOLD):
        return [f"{SALE_STATUS_SQL_EXPR} = ?"], [norm]
    if norm == "unsold":
        return [f"{SALE_STATUS_SQL_EXPR} != ?"], [SALE_STATUS_SOLD]
    return ["1 = 0"], []


def sold_filter_sql(sold_status: Any) -> tuple[list[str], list[Any]]:
    norm = normalize_sold_filter(sold_status)
    if norm is None:
        return [], []
    if norm == "sold":
        return [f"{SALE_STATUS_SQL_EXPR} = ?"], [SALE_STATUS_SOLD]
    if norm == "unsold":
        return [f"{SALE_STATUS_SQL_EXPR} != ?"], [SALE_STATUS_SOLD]
    return ["1 = 0"], []


def listed_filter_sql(listed_status: Any) -> tuple[list[str], list[Any]]:
    norm = normalize_listed_filter(listed_status)
    if norm is None:
        return [], []
    if norm == "listed":
        return [f"{SALE_STATUS_SQL_EXPR} = ?"], [SALE_STATUS_LISTED]
    if norm == "unlisted":
        return [f"{SALE_STATUS_SQL_EXPR} != ?"], [SALE_STATUS_LISTED]
    return ["1 = 0"], []


def account_matches_sale_status_filter(row: dict[str, Any] | None, sale_status: Any) -> bool:
    norm = normalize_sale_status_filter(sale_status)
    if norm is None:
        return True
    if norm == _FILTER_INVALID:
        return False
    cur = resolve_account_sale_status(row)
    if norm == "unsold":
        return cur != SALE_STATUS_SOLD
    return cur == norm


def account_matches_sold_filter(row: dict[str, Any] | None, sold_status: Any) -> bool:
    norm = normalize_sold_filter(sold_status)
    if norm is None:
        return True
    if norm == _FILTER_INVALID:
        return False
    is_sold = resolve_account_sale_status(row) == SALE_STATUS_SOLD
    return is_sold if norm == "sold" else (not is_sold)


def account_matches_listed_filter(row: dict[str, Any] | None, listed_status: Any) -> bool:
    norm = normalize_listed_filter(listed_status)
    if norm is None:
        return True
    if norm == _FILTER_INVALID:
        return False
    is_listed = resolve_account_sale_status(row) == SALE_STATUS_LISTED
    return is_listed if norm == "listed" else (not is_listed)


def _is_valid_email(candidate: str) -> bool:
    if not candidate or len(candidate) > 254 or "/" in candidate or "\\" in candidate:
        return False
    if candidate.count("@") != 1:
        return False
    local, domain = candidate.split("@", 1)
    if not local or len(local) > 64 or not domain or len(domain) > 253:
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        return False
    labels = domain.split(".")
    if len(labels[-1]) < 2 or any(not lbl or lbl.startswith("-") or lbl.endswith("-") for lbl in labels):
        return False
    return bool(_EMAIL_RE.match(candidate))


def _safe_invalid_preview(head: str) -> str:
    """生成不含密码/2FA/链接的安全片段，用于无法识别行的展示。"""
    text = str(head or "").strip()
    if not text:
        return "（首列为空）"
    if text.lower().startswith(("http://", "https://")):
        return "（仅包含链接，缺少账号邮箱）"
    parts = _SENSITIVE_PREVIEW_SPLIT_RE.split(text, 1)
    safe = parts[0].strip()
    has_more = len(parts) > 1 and bool(parts[1].strip())
    if not safe:
        return "（格式无法识别）"
    if len(safe) > 48:
        return safe[:48] + "…"
    return (safe + "…") if has_more else safe


def extract_email_from_line(raw_line: str) -> str | None:
    """从单行账号或凭据文本中提取规范化（小写）邮箱。"""
    cleaned = str(raw_line or "").translate(_ZERO_WIDTH_TRANS).strip()
    if not cleaned:
        return None
    head = cleaned.split("---", 1)[0].strip()
    if not head:
        return None
    direct = head.strip(_WRAP_CHARS).strip()
    if _is_valid_email(direct):
        return direct.lower()
    head_no_url = _URL_RE.sub(" ", head)
    for token in _HEAD_TOKEN_SPLIT_RE.split(head_no_url):
        cand = token.strip(_WRAP_CHARS).strip()
        if _is_valid_email(cand):
            return cand.lower()
    return None


def parse_account_lines(
    raw_text: Any,
    *,
    max_lines: int = _MAX_PASTE_LINES,
) -> dict[str, Any]:
    """解析多行账号/凭据文本，返回去重后的小写邮箱列表与统计明细。"""
    if raw_text is None:
        raw_text = ""
    if not isinstance(raw_text, str):
        raise ValueError("粘贴内容必须是字符串")
    if len(raw_text) > _MAX_PASTE_BYTES or len(raw_text.encode("utf-8", errors="ignore")) > _MAX_PASTE_BYTES:
        raise ValueError("粘贴内容过大，请分批处理（单次上限 5 MB）")
    max_total_lines = max(max_lines * 5, 50000)
    if raw_text.count("\n") > max_total_lines or raw_text.count("\r") > max_total_lines:
        raise ValueError(f"粘贴总行数过多（上限 {max_total_lines} 行），请清理空行后分批粘贴")

    lines = raw_text.splitlines()
    emails: list[str] = []
    seen: set[str] = set()
    invalid_lines: list[dict[str, Any]] = []
    blank_count = 0
    non_empty_lines = 0
    duplicate_count = 0
    invalid_count = 0

    for idx, raw_line in enumerate(lines, start=1):
        cleaned = raw_line.translate(_ZERO_WIDTH_TRANS).strip()
        if not cleaned:
            blank_count += 1
            continue
        non_empty_lines += 1
        if non_empty_lines > max_lines:
            raise ValueError(f"单次最多处理 {max_lines} 行非空账号，请分批粘贴")
        email = extract_email_from_line(cleaned)
        if not email:
            invalid_count += 1
            if len(invalid_lines) < _MAX_SAMPLE_ITEMS:
                head = cleaned.split("---", 1)[0].strip()
                invalid_lines.append({
                    "line_no": idx,
                    "preview": _safe_invalid_preview(head),
                    "reason": "未识别到有效邮箱",
                })
            continue
        if email in seen:
            duplicate_count += 1
            continue
        seen.add(email)
        emails.append(email)

    return {
        "total_lines": len(lines),
        "non_empty_lines": non_empty_lines,
        "blank_count": blank_count,
        "unique_email_count": len(emails),
        "duplicate_count": duplicate_count,
        "invalid_count": invalid_count,
        "invalid_lines": invalid_lines,
        "invalid_truncated": invalid_count > len(invalid_lines),
        "emails": emails,
    }


def _resolve_target_status(
    *,
    status: Any = None,
    field: Any = None,
    value: Any = None,
) -> tuple[str, str, bool]:
    """将统一 `status` 或旧版 `(field, value)` 解析为 `(target_status, compat_field, compat_value)`。"""
    if status is not None and str(status).strip() != "":
        norm = str(status).strip().lower()
        if norm not in VALID_SALE_STATUSES:
            raise ValueError("status 必须为 unlisted、listed 或 sold")
        if norm == SALE_STATUS_SOLD:
            return SALE_STATUS_SOLD, "sold", True
        if norm == SALE_STATUS_LISTED:
            return SALE_STATUS_LISTED, "listed", True
        return SALE_STATUS_UNLISTED, "listed", False

    norm_field = str(field or "").strip().lower()
    if norm_field not in _VALID_FIELDS:
        raise ValueError("status 必须为 unlisted/listed/sold，或提供 field（sold/listed）与布尔 value")
    if not isinstance(value, bool):
        raise ValueError("value 必须为布尔值（true 或 false）")
    if norm_field == "sold":
        return (SALE_STATUS_SOLD if value else SALE_STATUS_UNLISTED), "sold", value
    return (SALE_STATUS_LISTED if value else SALE_STATUS_UNLISTED), "listed", value


def _validate_optional_cost(raw_cost: Any, *, allow_unset: bool = True) -> tuple[bool, float | None]:
    """校验可选单号成本；返回 `(should_update, cost_value)`。"""
    if raw_cost is _UNSET:
        return False, None
    if raw_cost is None or (isinstance(raw_cost, str) and not raw_cost.strip()):
        if not allow_unset:
            raise ValueError("成本不能为空")
        return True, None
    if isinstance(raw_cost, bool):
        raise ValueError("成本必须是非负数字")
    try:
        val = float(raw_cost)
    except (TypeError, ValueError) as exc:
        raise ValueError("成本必须是非负数字") from exc
    if not math.isfinite(val) or val < 0 or val > 1_000_000:
        raise ValueError("成本必须是 0 到 1000000 之间的数字")
    return True, round(val, 4)


_UNSET = object()


def _validate_account_ids(account_ids: Any) -> list[int]:
    if not isinstance(account_ids, list) or not account_ids:
        raise ValueError("account_ids 必须是非空数组")
    if len(account_ids) > _MAX_BATCH_ACCOUNTS:
        raise ValueError(f"单次最多操作 {_MAX_BATCH_ACCOUNTS} 个账号")
    cleaned: list[int] = []
    seen: set[int] = set()
    for raw in account_ids:
        if isinstance(raw, (bool, float)):
            raise ValueError("账号 ID 必须是正整数")
        try:
            num = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("账号 ID 必须是正整数") from exc
        if num <= 0 or num > 2**63 - 1:
            raise ValueError("账号 ID 必须是正整数")
        if num not in seen:
            seen.add(num)
            cleaned.append(num)
    return cleaned


def _validate_expected_emails(expected_emails: Any) -> dict[int, str]:
    """校验可选的 `{account_id: email}` 并发防串改映射，防止预览后账号换绑仍被误改。"""
    if expected_emails is None:
        return {}
    if not isinstance(expected_emails, dict):
        raise ValueError("expected_emails 必须为对象")
    if len(expected_emails) > _MAX_BATCH_ACCOUNTS:
        raise ValueError(f"expected_emails 最多包含 {_MAX_BATCH_ACCOUNTS} 条记录")
    out: dict[int, str] = {}
    for raw_id, raw_email in expected_emails.items():
        if isinstance(raw_id, (bool, float)):
            raise ValueError("expected_emails 的键必须是正整数账号 ID")
        try:
            aid = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("expected_emails 的键必须是正整数账号 ID") from exc
        if aid <= 0 or aid > 2**63 - 1:
            raise ValueError("expected_emails 的键必须是正整数账号 ID")
        if not isinstance(raw_email, str) or not raw_email.strip():
            raise ValueError("expected_emails 的值必须是非空邮箱字符串")
        out[aid] = raw_email.strip().lower()
    return out


def _read_ctx(db_module):
    lock = getattr(db_module, "_LOCK", None)
    bypass = getattr(lock, "bypass", None)
    return bypass() if callable(bypass) else nullcontext()


def _ensure_sale_status_indexes_locked(db_module) -> None:
    global _INDEXED_PATH
    active_path = db_module._active_sqlite_path()
    if _INDEXED_PATH == active_path:
        return
    with closing(db_module._sqlite_conn()) as conn, conn:
        conn.executescript(
            f"""
            CREATE INDEX IF NOT EXISTS idx_accounts_unified_sale_status_expr
                ON accounts(archived, {SALE_STATUS_SQL_EXPR}, id DESC);
            CREATE INDEX IF NOT EXISTS idx_accounts_sale_status_expr
                ON accounts(archived, {SOLD_FLAG_SQL_EXPR}, {LISTED_FLAG_SQL_EXPR}, id DESC);
            CREATE INDEX IF NOT EXISTS idx_accounts_sold_status_expr
                ON accounts(archived, {SOLD_FLAG_SQL_EXPR}, id DESC);
            CREATE INDEX IF NOT EXISTS idx_accounts_listed_status_expr
                ON accounts(archived, {LISTED_FLAG_SQL_EXPR}, id DESC);
            """
        )
    _INDEXED_PATH = active_path


def ensure_sale_status_indexes(db_module=None) -> None:
    d = db_module or _get_db()
    active_path = d._active_sqlite_path()
    if (
        getattr(d, "_SQLITE_READY", False)
        and getattr(d, "_SQLITE_READY_PATH", None) == active_path
        and _INDEXED_PATH == active_path
    ):
        return
    d._ensure_sqlite()
    with d._SQLITE_LOCK:
        _ensure_sale_status_indexes_locked(d)


def _fetch_compact_sale_status_map(db_module, acc_ids: list[int]) -> dict[int, dict[str, Any]]:
    unique_ids = list(dict.fromkeys(int(x) for x in acc_ids if int(x) > 0))
    if not unique_ids:
        return {}
    db_module._ensure_sqlite()
    out: dict[int, dict[str, Any]] = {}
    with _read_ctx(db_module), closing(db_module._sqlite_conn()) as conn:
        for start in range(0, len(unique_ids), 400):
            chunk = unique_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT id, "
                "json_extract(payload, '$.sale_status') AS sale_status, "
                "json_extract(payload, '$.sold') AS sold, "
                "json_extract(payload, '$.sold_at') AS sold_at, "
                "json_extract(payload, '$.listed') AS listed, "
                "json_extract(payload, '$.listed_at') AS listed_at, "
                "json_extract(payload, '$.sale_cost') AS sale_cost, "
                "json_extract(payload, '$.sale_goods_id') AS sale_goods_id, "
                "json_extract(payload, '$.sale_goods_name') AS sale_goods_name, "
                "json_extract(payload, '$.sale_card_id') AS sale_card_id, "
                "json_extract(payload, '$.sale_trade_no') AS sale_trade_no, "
                "json_extract(payload, '$.sale_price') AS sale_price, "
                "json_extract(payload, '$.sale_fee') AS sale_fee, "
                "json_extract(payload, '$.sale_net_income') AS sale_net_income, "
                "json_extract(payload, '$.sale_profit') AS sale_profit, "
                "json_extract(payload, '$.sale_refunded') AS sale_refunded "
                f"FROM accounts WHERE id IN ({marks})",
                chunk,
            ).fetchall()
            for rec in rows:
                out[int(rec["id"])] = compact_sale_status_fields(dict(rec))
    return out


def _resolve_emails_in_conn(
    conn,
    *,
    emails: list[str],
    target_status: str,
    include_archived: bool,
) -> dict[str, Any]:
    by_email: dict[str, list[dict[str, Any]]] = {}
    for start in range(0, len(emails), 400):
        chunk = emails[start : start + 400]
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT id, email, archived, "
            f"{SALE_STATUS_SQL_EXPR} AS cur_status "
            f"FROM accounts WHERE account_email_lower(email) IN ({marks}) "
            "ORDER BY archived ASC, id DESC",
            chunk,
        ).fetchall()
        for rec in rows:
            key = str(rec["email"] or "").lower()
            by_email.setdefault(key, []).append({
                "id": int(rec["id"]),
                "email": str(rec["email"] or ""),
                "archived": bool(int(rec["archived"] or 0)),
                "cur_status": str(rec["cur_status"] or SALE_STATUS_UNLISTED),
            })

    will_update_ids: list[int] = []
    will_update_expected_emails: dict[str, str] = {}
    will_update_sample: list[dict[str, Any]] = []
    already_ids: list[int] = []
    already_sample: list[dict[str, Any]] = []
    not_found: list[str] = []
    not_found_count = 0
    archived_excluded: list[str] = []
    archived_excluded_count = 0
    archived_matched_count = 0
    seen_row_ids: set[int] = set()

    for email in emails:
        matches = by_email.get(email)
        if not matches:
            not_found_count += 1
            if len(not_found) < _MAX_NOT_FOUND_ITEMS:
                not_found.append(email)
            continue
        active_matches = [m for m in matches if not m["archived"]]
        if not include_archived and not active_matches:
            archived_excluded_count += 1
            if len(archived_excluded) < _MAX_SAMPLE_ITEMS:
                archived_excluded.append(email)
            continue
        target_matches = matches if include_archived else active_matches
        for m in target_matches:
            rid = m["id"]
            if rid in seen_row_ids:
                continue
            seen_row_ids.add(rid)
            if m["archived"]:
                archived_matched_count += 1
            item = {
                "id": rid,
                "email": m["email"],
                "archived": m["archived"],
                "current_status": m["cur_status"],
            }
            if m["cur_status"] == target_status:
                already_ids.append(rid)
                if len(already_sample) < _MAX_SAMPLE_ITEMS:
                    already_sample.append(item)
            else:
                will_update_ids.append(rid)
                will_update_expected_emails[str(rid)] = m["email"].lower()
                if len(will_update_sample) < _MAX_SAMPLE_ITEMS:
                    will_update_sample.append(item)

    return {
        "will_update_ids": will_update_ids,
        "will_update_expected_emails": will_update_expected_emails,
        "will_update_count": len(will_update_ids),
        "will_update_sample": will_update_sample,
        "will_update_truncated": len(will_update_ids) > len(will_update_sample),
        "already_target_ids": already_ids,
        "already_target_count": len(already_ids),
        "already_target_sample": already_sample,
        "already_target_truncated": len(already_ids) > len(already_sample),
        "matched_count": len(will_update_ids) + len(already_ids),
        "archived_matched_count": archived_matched_count,
        "not_found_count": not_found_count,
        "not_found": not_found,
        "not_found_truncated": not_found_count > len(not_found),
        "archived_excluded_count": archived_excluded_count,
        "archived_excluded": archived_excluded,
        "archived_excluded_truncated": archived_excluded_count > len(archived_excluded),
    }


def apply_unified_sale_status_in_conn(
    conn,
    *,
    target_status: str,
    target_ids: list[int],
    now: str,
    update_cost: bool = False,
    sale_cost: float | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> int:
    """在已加锁 SQLite 事务中原子写入统一互斥销售状态及可选元数据。"""
    if not target_ids:
        return 0
    if target_status not in VALID_SALE_STATUSES:
        raise ValueError("target_status 必须为 unlisted、listed 或 sold")

    total_changed = 0
    extra = dict(extra_fields or {})
    for start in range(0, len(target_ids), 400):
        chunk = target_ids[start : start + 400]
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT id, payload FROM accounts WHERE id IN ({marks})",
            chunk,
        ).fetchall()
        for rec in rows:
            try:
                payload = json.loads(rec["payload"] or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}

            prev_status = resolve_account_sale_status(payload)
            payload["sale_status"] = target_status
            if target_status == SALE_STATUS_SOLD:
                payload["sold"] = True
                if prev_status != SALE_STATUS_SOLD or not _clean_timestamp(payload.get("sold_at")):
                    payload["sold_at"] = extra.get("sold_at") or now
                payload["listed"] = False
                # 保留历史 listed_at，方便后续追溯上架时间
            elif target_status == SALE_STATUS_LISTED:
                payload["listed"] = True
                if prev_status != SALE_STATUS_LISTED or not _clean_timestamp(payload.get("listed_at")):
                    payload["listed_at"] = extra.get("listed_at") or now
                payload["sold"] = False
                payload["sold_at"] = None
                payload["sale_trade_no"] = None
                payload["sale_fee"] = None
                payload["sale_net_income"] = None
                payload["sale_profit"] = None
                payload["sale_refunded"] = False
            else:
                payload["sold"] = False
                payload["sold_at"] = None
                payload["listed"] = False
                payload["listed_at"] = None
                payload["sale_goods_id"] = None
                payload["sale_goods_name"] = None
                payload["sale_card_id"] = None
                payload["sale_trade_no"] = None
                payload["sale_price"] = None
                payload["sale_fee"] = None
                payload["sale_net_income"] = None
                payload["sale_profit"] = None
                payload["sale_refunded"] = False

            if update_cost:
                payload["sale_cost"] = sale_cost
                # 若已有实收，顺便重算单号快照利润
                net_inc = _clean_optional_float(payload.get("sale_net_income"))
                if net_inc is not None:
                    payload["sale_profit"] = round(net_inc - sale_cost, 4) if sale_cost is not None else None

            for k, v in extra.items():
                if k in ("sold_at", "listed_at"):
                    continue
                payload[k] = v

            payload["updated_at"] = now
            cur = conn.execute(
                "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
                (now, json.dumps(payload, ensure_ascii=False), int(rec["id"])),
            )
            total_changed += int(cur.rowcount or 0)
    return total_changed


def update_accounts_sale_status_by_ids(
    db_module=None,
    *,
    status: str | None = None,
    field: str | None = None,
    value: bool | None = None,
    account_ids: list[int],
    expected_emails: dict[Any, str] | None = None,
    exclude_archived: bool = False,
    sale_cost: Any = _UNSET,
) -> dict[str, Any]:
    """按账号 ID 原子批量更新统一销售状态（互斥：unlisted / listed / sold），支持可选同步写入单号成本。"""
    d = db_module or _get_db()
    target_status, compat_field, compat_val = _resolve_target_status(status=status, field=field, value=value)
    ordered_ids = _validate_account_ids(account_ids)
    norm_expected = _validate_expected_emails(expected_emails)
    if not isinstance(exclude_archived, bool):
        raise ValueError("exclude_archived 必须为布尔值")
    should_update_cost, clean_cost = _validate_optional_cost(sale_cost)

    d._ensure_sqlite()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        found: dict[int, dict[str, Any]] = {}
        for start in range(0, len(ordered_ids), 400):
            chunk = ordered_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for rec in conn.execute(
                "SELECT id, email, archived, "
                f"{SALE_STATUS_SQL_EXPR} AS cur_status, "
                "json_extract(payload, '$.sold') AS raw_sold, "
                "json_extract(payload, '$.listed') AS raw_listed, "
                "json_extract(payload, '$.sale_cost') AS cur_cost "
                f"FROM accounts WHERE id IN ({marks})",
                chunk,
            ).fetchall():
                found[int(rec["id"])] = {
                    "id": int(rec["id"]),
                    "email": str(rec["email"] or ""),
                    "archived": bool(int(rec["archived"] or 0)),
                    "cur_status": str(rec["cur_status"] or SALE_STATUS_UNLISTED),
                    "raw_sold": is_truthy_flag(rec["raw_sold"]),
                    "raw_listed": is_truthy_flag(rec["raw_listed"]),
                    "cur_cost": _clean_optional_float(rec["cur_cost"]),
                }

        to_update_ids: list[int] = []
        updated_sample: list[dict[str, Any]] = []
        already_ids: list[int] = []
        not_found_ids: list[int] = []
        email_changed_ids: list[int] = []
        archived_skipped_ids: list[int] = []
        for aid in ordered_ids:
            rec = found.get(aid)
            if rec is None:
                not_found_ids.append(aid)
                continue
            exp_email = norm_expected.get(aid)
            if exp_email is not None and rec["email"].strip().lower() != exp_email:
                email_changed_ids.append(aid)
                continue
            if exclude_archived and rec["archived"]:
                archived_skipped_ids.append(aid)
                continue
            same_status = rec["cur_status"] == target_status and not (rec["raw_sold"] and rec["raw_listed"])
            same_cost = (not should_update_cost) or (rec["cur_cost"] == clean_cost)
            if same_status and same_cost:
                already_ids.append(aid)
                continue
            to_update_ids.append(aid)
            if len(updated_sample) < _MAX_SAMPLE_ITEMS:
                updated_sample.append({
                    "id": aid,
                    "email": rec["email"],
                    "archived": rec["archived"],
                    "sale_status": target_status,
                    "sold": target_status == SALE_STATUS_SOLD,
                    "listed": target_status == SALE_STATUS_LISTED,
                })

        now = d._now()
        updated_count = apply_unified_sale_status_in_conn(
            conn,
            target_status=target_status,
            target_ids=to_update_ids,
            now=now,
            update_cost=should_update_cost,
            sale_cost=clean_cost,
        )

    if to_update_ids:
        _notify_wzyp_status_changed(d, to_update_ids, target_status)
    if should_update_cost and to_update_ids:
        _notify_wzyp_cost_changed(d, to_update_ids, clean_cost)

    return {
        "status": target_status,
        "sale_status": target_status,
        "field": compat_field,
        "value": compat_val,
        "requested_count": len(ordered_ids),
        "updated_count": updated_count,
        "updated_ids": to_update_ids,
        "updated": updated_sample,
        "already_target_count": len(already_ids),
        "already_target_ids": already_ids,
        "not_found_count": len(not_found_ids),
        "not_found_ids": not_found_ids,
        "email_changed_count": len(email_changed_ids),
        "email_changed_ids": email_changed_ids,
        "archived_skipped_count": len(archived_skipped_ids),
        "archived_skipped_ids": archived_skipped_ids,
        "updated_at": now if updated_count > 0 else None,
    }


def update_accounts_sale_cost_by_ids(
    db_module=None,
    *,
    account_ids: list[int],
    sale_cost: Any,
) -> dict[str, Any]:
    """按账号 ID 批量/单个设置或清空单号成本（不改变销售状态，并联动重算关联卡网订单利润）。"""
    d = db_module or _get_db()
    ordered_ids = _validate_account_ids(account_ids)
    _, clean_cost = _validate_optional_cost(sale_cost, allow_unset=True)

    d._ensure_sqlite()
    updated_ids: list[int] = []
    not_found_ids: list[int] = []
    now = d._now()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        found_rows: dict[int, str] = {}
        for start in range(0, len(ordered_ids), 400):
            chunk = ordered_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for rec in conn.execute(
                f"SELECT id, payload FROM accounts WHERE id IN ({marks})",
                chunk,
            ).fetchall():
                found_rows[int(rec["id"])] = str(rec["payload"] or "{}")

        for aid in ordered_ids:
            raw_payload = found_rows.get(aid)
            if raw_payload is None:
                not_found_ids.append(aid)
                continue
            try:
                payload = json.loads(raw_payload)
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload["sale_cost"] = clean_cost
            net_inc = _clean_optional_float(payload.get("sale_net_income"))
            if net_inc is not None:
                payload["sale_profit"] = round(net_inc - clean_cost, 4) if clean_cost is not None else None
            payload["updated_at"] = now
            conn.execute(
                "UPDATE accounts SET updated_at = ?, payload = ? WHERE id = ?",
                (now, json.dumps(payload, ensure_ascii=False), aid),
            )
            updated_ids.append(aid)

    recalculated_orders = _notify_wzyp_cost_changed(d, updated_ids, clean_cost)
    return {
        "sale_cost": clean_cost,
        "requested_count": len(ordered_ids),
        "updated_count": len(updated_ids),
        "updated_ids": updated_ids,
        "not_found_count": len(not_found_ids),
        "not_found_ids": not_found_ids,
        "recalculated_orders": recalculated_orders,
        "updated_at": now if updated_ids else None,
    }


def _notify_wzyp_cost_changed(db_module, account_ids: list[int], sale_cost: float | None) -> int:
    """若已加载链动小铺扩展，联动同步 wzyp_listings / wzyp_order_items 成本并重算订单利润。"""
    if not account_ids:
        return 0
    try:
        from core import wzyp_shop_ext
        fn = getattr(wzyp_shop_ext, "on_accounts_cost_updated", None)
        if callable(fn):
            return int(fn(db_module, account_ids, sale_cost) or 0)
    except Exception:
        return 0
    return 0


def _notify_wzyp_status_changed(db_module, account_ids: list[int], target_status: str) -> None:
    """若已加载链动小铺扩展，在手动变更销售状态时同步更新 wzyp_listings 状态。"""
    if not account_ids:
        return
    try:
        from core import wzyp_shop_ext
        fn = getattr(wzyp_shop_ext, "on_accounts_sale_status_updated", None)
        if callable(fn):
            fn(db_module, account_ids, target_status)
    except Exception:
        return


def preview_accounts_sale_status_by_text(
    db_module=None,
    *,
    status: str | None = None,
    field: str | None = None,
    value: bool | None = None,
    text: str,
    include_archived: bool = True,
) -> dict[str, Any]:
    """解析多行粘贴文本并只读预览命中情况（走 WAL 并发读，不回显凭据敏感段）。"""
    d = db_module or _get_db()
    target_status, compat_field, compat_val = _resolve_target_status(status=status, field=field, value=value)
    if not isinstance(include_archived, bool):
        raise ValueError("include_archived 必须为布尔值")
    parsed = parse_account_lines(text)
    emails = parsed.pop("emails")

    if not emails:
        return {
            "status": target_status,
            "sale_status": target_status,
            "field": compat_field,
            "value": compat_val,
            "include_archived": include_archived,
            **parsed,
            "will_update_ids": [],
            "will_update_expected_emails": {},
            "will_update_count": 0,
            "will_update_sample": [],
            "will_update_truncated": False,
            "already_target_ids": [],
            "already_target_count": 0,
            "already_target_sample": [],
            "already_target_truncated": False,
            "matched_count": 0,
            "archived_matched_count": 0,
            "not_found_count": 0,
            "not_found": [],
            "not_found_truncated": False,
            "archived_excluded_count": 0,
            "archived_excluded": [],
            "archived_excluded_truncated": False,
        }

    ensure_sale_status_indexes(d)
    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        resolved = _resolve_emails_in_conn(
            conn,
            emails=emails,
            target_status=target_status,
            include_archived=include_archived,
        )
    return {
        "status": target_status,
        "sale_status": target_status,
        "field": compat_field,
        "value": compat_val,
        "include_archived": include_archived,
        **parsed,
        **resolved,
    }


def apply_accounts_sale_status_by_text(
    db_module=None,
    *,
    status: str | None = None,
    field: str | None = None,
    value: bool | None = None,
    text: str,
    include_archived: bool = True,
    sale_cost: Any = _UNSET,
) -> dict[str, Any]:
    """单事务原子解析多行粘贴文本并更新命中账号的统一销售状态。"""
    d = db_module or _get_db()
    target_status, compat_field, compat_val = _resolve_target_status(status=status, field=field, value=value)
    if not isinstance(include_archived, bool):
        raise ValueError("include_archived 必须为布尔值")
    should_update_cost, clean_cost = _validate_optional_cost(sale_cost)
    parsed = parse_account_lines(text)
    if parsed["non_empty_lines"] == 0:
        raise ValueError("请先粘贴至少一行账号内容")
    emails = parsed.pop("emails")

    d._ensure_sqlite()
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        resolved = _resolve_emails_in_conn(
            conn,
            emails=emails,
            target_status=target_status,
            include_archived=include_archived,
        )
        now = d._now()
        updated_count = apply_unified_sale_status_in_conn(
            conn,
            target_status=target_status,
            target_ids=resolved["will_update_ids"],
            now=now,
            update_cost=should_update_cost,
            sale_cost=clean_cost,
        )
    if resolved["will_update_ids"]:
        _notify_wzyp_status_changed(d, resolved["will_update_ids"], target_status)
    if should_update_cost and resolved["will_update_ids"]:
        _notify_wzyp_cost_changed(d, resolved["will_update_ids"], clean_cost)
    return {
        "status": target_status,
        "sale_status": target_status,
        "field": compat_field,
        "value": compat_val,
        "include_archived": include_archived,
        **parsed,
        **resolved,
        "updated_count": updated_count,
        "updated_ids": resolved["will_update_ids"],
        "updated_at": now if updated_count > 0 else None,
    }


def install_db(db_module) -> None:
    """将统一销售状态筛选与表达式索引挂载到 core.db（幂等，零侵入上游 SQL 主逻辑）。"""
    global _INSTALLED_DB, db
    with _INSTALL_LOCK:
        if _INSTALLED_DB:
            return
        d = db_module
        db = d

        orig_ensure_sqlite = d._ensure_sqlite
        orig_account_filter_sql = d._account_filter_sql
        orig_list_accounts = d.list_accounts
        orig_list_accounts_page = d.list_accounts_page
        orig_list_plan_statuses = d.list_account_plan_check_statuses
        orig_inspection_selection_ids = d._inspection_selection_ids

        @wraps(orig_ensure_sqlite)
        def _ensure_sqlite_with_sale_status_indexes() -> None:
            global _INDEXED_PATH
            active_path = d._active_sqlite_path()
            if d._SQLITE_READY and d._SQLITE_READY_PATH == active_path and _INDEXED_PATH == active_path:
                return
            with d._SQLITE_LOCK:
                active_path = d._active_sqlite_path()
                was_ready = bool(d._SQLITE_READY and d._SQLITE_READY_PATH == active_path)
                if was_ready and _INDEXED_PATH == active_path:
                    return
                orig_ensure_sqlite()
                if not was_ready:
                    _INDEXED_PATH = None
                _ensure_sale_status_indexes_locked(d)

        @wraps(orig_account_filter_sql)
        def _account_filter_sql_with_sale_status(
            *args,
            sale_status: Any = None,
            sold_status: Any = None,
            sold_filter: Any = None,
            listed_status: Any = None,
            listed_filter: Any = None,
            **kwargs,
        ) -> tuple[list[str], list[Any]]:
            where, params = orig_account_filter_sql(*args, **kwargs)
            eff_unified = (
                normalize_sale_status_filter(sale_status)
                if sale_status is not None
                else _ACTIVE_SALE_STATUS.get()
            )
            if eff_unified:
                u_where, u_params = sale_status_filter_sql(eff_unified)
                where = [*where, *u_where]
                params = [*params, *u_params]
            explicit_sold = sold_status if sold_status is not None else sold_filter
            explicit_listed = listed_status if listed_status is not None else listed_filter
            eff_sold = normalize_sold_filter(explicit_sold) if explicit_sold is not None else _ACTIVE_SOLD_STATUS.get()
            eff_listed = (
                normalize_listed_filter(explicit_listed)
                if explicit_listed is not None
                else _ACTIVE_LISTED_STATUS.get()
            )
            if eff_sold:
                s_where, s_params = sold_filter_sql(eff_sold)
                where = [*where, *s_where]
                params = [*params, *s_params]
            if eff_listed:
                l_where, l_params = listed_filter_sql(eff_listed)
                where = [*where, *l_where]
                params = [*params, *l_params]
            return where, params

        def _wrap_sale_status_query(fn):
            @wraps(fn)
            def _wrapped(
                *args,
                sale_status: Any = None,
                sold_status: Any = None,
                sold_filter: Any = None,
                listed_status: Any = None,
                listed_filter: Any = None,
                **kwargs,
            ):
                cur_unified = _ACTIVE_SALE_STATUS.get()
                cur_sold = _ACTIVE_SOLD_STATUS.get()
                cur_listed = _ACTIVE_LISTED_STATUS.get()
                eff_unified = normalize_sale_status_filter(sale_status) if sale_status is not None else cur_unified
                explicit_sold = sold_status if sold_status is not None else sold_filter
                explicit_listed = listed_status if listed_status is not None else listed_filter
                eff_sold = normalize_sold_filter(explicit_sold) if explicit_sold is not None else cur_sold
                eff_listed = normalize_listed_filter(explicit_listed) if explicit_listed is not None else cur_listed
                tok_unified = _ACTIVE_SALE_STATUS.set(eff_unified) if eff_unified != cur_unified else None
                tok_sold = _ACTIVE_SOLD_STATUS.set(eff_sold) if eff_sold != cur_sold else None
                tok_listed = _ACTIVE_LISTED_STATUS.set(eff_listed) if eff_listed != cur_listed else None
                try:
                    return fn(*args, **kwargs)
                finally:
                    if tok_listed is not None:
                        _ACTIVE_LISTED_STATUS.reset(tok_listed)
                    if tok_sold is not None:
                        _ACTIVE_SOLD_STATUS.reset(tok_sold)
                    if tok_unified is not None:
                        _ACTIVE_SALE_STATUS.reset(tok_unified)

            return _wrapped

        @wraps(orig_list_plan_statuses)
        def _list_plan_statuses_with_sale_status(
            *args,
            sale_status: Any = None,
            sold_status: Any = None,
            sold_filter: Any = None,
            listed_status: Any = None,
            listed_filter: Any = None,
            **kwargs,
        ):
            cur_unified = _ACTIVE_SALE_STATUS.get()
            cur_sold = _ACTIVE_SOLD_STATUS.get()
            cur_listed = _ACTIVE_LISTED_STATUS.get()
            eff_unified = normalize_sale_status_filter(sale_status) if sale_status is not None else cur_unified
            explicit_sold = sold_status if sold_status is not None else sold_filter
            explicit_listed = listed_status if listed_status is not None else listed_filter
            eff_sold = normalize_sold_filter(explicit_sold) if explicit_sold is not None else cur_sold
            eff_listed = normalize_listed_filter(explicit_listed) if explicit_listed is not None else cur_listed
            tok_unified = _ACTIVE_SALE_STATUS.set(eff_unified) if eff_unified != cur_unified else None
            tok_sold = _ACTIVE_SOLD_STATUS.set(eff_sold) if eff_sold != cur_sold else None
            tok_listed = _ACTIVE_LISTED_STATUS.set(eff_listed) if eff_listed != cur_listed else None
            try:
                snapshot = orig_list_plan_statuses(*args, **kwargs)
            finally:
                if tok_listed is not None:
                    _ACTIVE_LISTED_STATUS.reset(tok_listed)
                if tok_sold is not None:
                    _ACTIVE_SOLD_STATUS.reset(tok_sold)
                if tok_unified is not None:
                    _ACTIVE_SALE_STATUS.reset(tok_unified)

            if isinstance(snapshot, dict):
                items = snapshot.get("items") or []
                ids = [int(it["id"]) for it in items if isinstance(it, dict) and it.get("id") is not None]
                status_map = _fetch_compact_sale_status_map(d, ids) if ids else {}
                sig_rows = []
                for it in items:
                    if not isinstance(it, dict) or it.get("id") is None:
                        continue
                    aid = int(it["id"])
                    fields = status_map.get(aid) or {
                        "sale_status": SALE_STATUS_UNLISTED,
                        "sold": False,
                        "listed": False,
                    }
                    it.update({
                        "sale_status": fields.get("sale_status", SALE_STATUS_UNLISTED),
                        "sold": bool(fields.get("sold", False)),
                        "sold_at": fields.get("sold_at") or None,
                        "listed": bool(fields.get("listed", False)),
                        "listed_at": fields.get("listed_at") or None,
                        "sale_cost": fields.get("sale_cost"),
                        "sale_goods_id": fields.get("sale_goods_id"),
                        "sale_goods_name": fields.get("sale_goods_name") or None,
                        "sale_card_id": fields.get("sale_card_id"),
                        "sale_trade_no": fields.get("sale_trade_no") or None,
                        "sale_price": fields.get("sale_price"),
                        "sale_fee": fields.get("sale_fee"),
                        "sale_net_income": fields.get("sale_net_income"),
                        "sale_profit": fields.get("sale_profit"),
                        "sale_refunded": bool(fields.get("sale_refunded", False)),
                    })
                    sig_rows.append((
                        aid,
                        fields.get("sale_status", SALE_STATUS_UNLISTED),
                        fields.get("sold_at", ""),
                        fields.get("listed_at", ""),
                        fields.get("sale_cost"),
                        fields.get("sale_profit"),
                        bool(fields.get("sale_refunded", False)),
                    ))
                sig = hashlib.sha1(
                    json.dumps(sig_rows, separators=(",", ":")).encode("utf-8")
                ).hexdigest()[:8]
                snapshot["revision"] = f"{snapshot.get('revision') or ''}:{sig}"
            return snapshot

        @wraps(orig_inspection_selection_ids)
        def _inspection_selection_ids_with_sale_status(conn, *, archived, mode, selection, only_account_id=None):
            flt = (selection or {}).get("filters") if (selection or {}).get("scope") == "filtered" else None
            eff_unified = normalize_sale_status_filter((flt or {}).get("sale_status"))
            eff_sold = normalize_sold_filter((flt or {}).get("sold_status"))
            eff_listed = normalize_listed_filter((flt or {}).get("listed_status"))
            cur_unified = _ACTIVE_SALE_STATUS.get()
            cur_sold = _ACTIVE_SOLD_STATUS.get()
            cur_listed = _ACTIVE_LISTED_STATUS.get()
            tok_unified = _ACTIVE_SALE_STATUS.set(eff_unified) if eff_unified != cur_unified else None
            tok_sold = _ACTIVE_SOLD_STATUS.set(eff_sold) if eff_sold != cur_sold else None
            tok_listed = _ACTIVE_LISTED_STATUS.set(eff_listed) if eff_listed != cur_listed else None
            try:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            finally:
                if tok_listed is not None:
                    _ACTIVE_LISTED_STATUS.reset(tok_listed)
                if tok_sold is not None:
                    _ACTIVE_SOLD_STATUS.reset(tok_sold)
                if tok_unified is not None:
                    _ACTIVE_SALE_STATUS.reset(tok_unified)

        d._ensure_sqlite = _ensure_sqlite_with_sale_status_indexes
        d._account_filter_sql = _account_filter_sql_with_sale_status
        d.list_accounts = _wrap_sale_status_query(orig_list_accounts)
        d.list_accounts_page = _wrap_sale_status_query(orig_list_accounts_page)
        d.list_account_plan_check_statuses = _list_plan_statuses_with_sale_status
        d._inspection_selection_ids = _inspection_selection_ids_with_sale_status
        d.update_accounts_sale_status = lambda **kw: update_accounts_sale_status_by_ids(d, **kw)
        d.update_accounts_sale_cost = lambda **kw: update_accounts_sale_cost_by_ids(d, **kw)
        d.preview_accounts_sale_status_by_text = lambda **kw: preview_accounts_sale_status_by_text(d, **kw)
        d.apply_accounts_sale_status_by_text = lambda **kw: apply_accounts_sale_status_by_text(d, **kw)

        _INSTALLED_DB = True


def _extract_request_sale_status_arg(request_obj) -> str | None:
    raw = request_obj.args.get("sale_status") or ""
    return normalize_sale_status_filter(raw)


def _extract_request_sold_arg(request_obj) -> str | None:
    raw = request_obj.args.get("sold_status") or request_obj.args.get("sold_filter") or ""
    return normalize_sold_filter(raw)


def _extract_request_listed_arg(request_obj) -> str | None:
    raw = request_obj.args.get("listed_status") or request_obj.args.get("listed_filter") or ""
    return normalize_listed_filter(raw)


def _read_json_body(request_obj) -> dict[str, Any]:
    raw = request_obj.get_json(silent=True)
    if raw is None:
        if (request_obj.data or b"").strip():
            raise ValueError("请求体 JSON 格式无效")
        return {}
    if not isinstance(raw, dict):
        raise ValueError("请求体必须为 JSON 对象")
    return raw


def install_webui(app) -> None:
    """挂载统一销售状态列表字段、筛选透传与批量/成本/粘贴接口到 Flask app（幂等）。"""
    from flask import jsonify, make_response, request
    from webui import app as webui_app_mod

    install_db(_get_db())

    def _no_store(payload: dict[str, Any], status: int = 200):
        resp = make_response(jsonify(payload), status)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        return resp

    # 1) 账号精简列表附带统一 sale_status、sold / listed 及成本利润元数据
    orig_compact = webui_app_mod._compact_account_for_list
    if not getattr(orig_compact, "_sale_status_ext_wrapped", False):
        @wraps(orig_compact)
        def _compact_with_sale_status(row: dict) -> dict:
            out = orig_compact(row)
            out.update(compact_sale_status_fields(row))
            return out

        _compact_with_sale_status._sale_status_ext_wrapped = True
        webui_app_mod._compact_account_for_list = _compact_with_sale_status

    # 2) /api/accounts 与 /api/accounts/plan-check-status 透传 sale_status / sold_status / listed_status
    for endpoint in ("api_accounts", "api_account_plan_check_status"):
        orig_view = app.view_functions.get(endpoint)
        if orig_view is None or getattr(orig_view, "_sale_status_ext_wrapped", False):
            continue

        def _make_wrapped(view_fn):
            @wraps(view_fn)
            def _wrapped(*args, **kwargs):
                eff_unified = _extract_request_sale_status_arg(request)
                eff_sold = _extract_request_sold_arg(request)
                eff_listed = _extract_request_listed_arg(request)
                cur_unified = _ACTIVE_SALE_STATUS.get()
                cur_sold = _ACTIVE_SOLD_STATUS.get()
                cur_listed = _ACTIVE_LISTED_STATUS.get()
                tok_unified = _ACTIVE_SALE_STATUS.set(eff_unified) if eff_unified != cur_unified else None
                tok_sold = _ACTIVE_SOLD_STATUS.set(eff_sold) if eff_sold != cur_sold else None
                tok_listed = _ACTIVE_LISTED_STATUS.set(eff_listed) if eff_listed != cur_listed else None
                try:
                    return view_fn(*args, **kwargs)
                finally:
                    if tok_listed is not None:
                        _ACTIVE_LISTED_STATUS.reset(tok_listed)
                    if tok_sold is not None:
                        _ACTIVE_SOLD_STATUS.reset(tok_sold)
                    if tok_unified is not None:
                        _ACTIVE_SALE_STATUS.reset(tok_unified)

            _wrapped._sale_status_ext_wrapped = True
            return _wrapped

        app.view_functions[endpoint] = _make_wrapped(orig_view)

    # 3) 按 ID 批量/单个更新销售状态（支持 status 或旧版 field/value，及可选 sale_cost）
    if "api_accounts_sale_status_bulk" not in app.view_functions:
        @app.post("/api/accounts/sale-status/bulk")
        def api_accounts_sale_status_bulk():
            try:
                body = _read_json_body(request)
                ids = body.get("account_ids") if "account_ids" in body else body.get("ids")
                raw_cost = body["sale_cost"] if "sale_cost" in body else _UNSET
                result = update_accounts_sale_status_by_ids(
                    _get_db(),
                    status=body.get("status") if "status" in body else body.get("sale_status"),
                    field=body.get("field"),
                    value=body.get("value"),
                    account_ids=ids,
                    expected_emails=body.get("expected_emails"),
                    exclude_archived=body.get("exclude_archived", False),
                    sale_cost=raw_cost,
                )
            except ValueError as exc:
                return _no_store({"ok": False, "error": str(exc)}, 400)
            return _no_store({"ok": True, **result})

    # 4) 按 ID 批量/单个更新单号成本
    if "api_accounts_sale_cost_bulk" not in app.view_functions:
        @app.post("/api/accounts/sale-cost/bulk")
        def api_accounts_sale_cost_bulk():
            try:
                body = _read_json_body(request)
                ids = body.get("account_ids") if "account_ids" in body else body.get("ids")
                if "sale_cost" not in body and "cost" not in body:
                    raise ValueError("缺少 sale_cost 字段")
                raw_cost = body["sale_cost"] if "sale_cost" in body else body.get("cost")
                result = update_accounts_sale_cost_by_ids(
                    _get_db(),
                    account_ids=ids,
                    sale_cost=raw_cost,
                )
            except ValueError as exc:
                return _no_store({"ok": False, "error": str(exc)}, 400)
            return _no_store({"ok": True, **result})

    # 5) 多行粘贴预览接口（不修改数据，不回显敏感凭据段）
    if "api_accounts_sale_status_preview_by_text" not in app.view_functions:
        @app.post("/api/accounts/sale-status/preview-by-text")
        def api_accounts_sale_status_preview_by_text():
            try:
                body = _read_json_body(request)
                include_archived = body.get("include_archived", True)
                result = preview_accounts_sale_status_by_text(
                    _get_db(),
                    status=body.get("status") if "status" in body else body.get("sale_status"),
                    field=body.get("field"),
                    value=body.get("value"),
                    text=body.get("text", ""),
                    include_archived=include_archived,
                )
            except ValueError as exc:
                return _no_store({"ok": False, "error": str(exc)}, 400)
            return _no_store({"ok": True, **result})

    # 6) 多行粘贴原子更新接口
    if "api_accounts_sale_status_apply_by_text" not in app.view_functions:
        @app.post("/api/accounts/sale-status/apply-by-text")
        def api_accounts_sale_status_apply_by_text():
            try:
                body = _read_json_body(request)
                include_archived = body.get("include_archived", True)
                raw_cost = body["sale_cost"] if "sale_cost" in body else _UNSET
                result = apply_accounts_sale_status_by_text(
                    _get_db(),
                    status=body.get("status") if "status" in body else body.get("sale_status"),
                    field=body.get("field"),
                    value=body.get("value"),
                    text=body.get("text", ""),
                    include_archived=include_archived,
                    sale_cost=raw_cost,
                )
            except ValueError as exc:
                return _no_store({"ok": False, "error": str(exc)}, 400)
            return _no_store({"ok": True, **result})
