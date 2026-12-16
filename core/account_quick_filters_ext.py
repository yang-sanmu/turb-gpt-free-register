# -*- coding: utf-8 -*-
"""账号快捷过滤扩展模块：未开通套餐 & 提链成功（独立模块，最小化上游改动）。

提供两项可自由组合的后端筛选能力（不侵入上游 core/db.py 与 webui/app.py 主逻辑）：
1. 未开通套餐（plan=unsubscribed，兼容 not_subscribed / not_paid / unpaid / no_plan）：
   - 与一键提链服务（batch_extract_link_service._subscribed_sql）保持完全一致的判定口径：
     排除 current_plan_type / plan_type / subscription_plan 为任意付费套餐、
     has_active_subscription 为真、或未早于最近一次成功套餐查询的付费 quota_plan_type 账号；
     保留 free（含待查资格/可试用）及尚未查套餐的账号。
2. 提链成功（extract_link_status=success，兼容 succeeded / ok；并支持常规提链状态值）：
   - 独立于套餐筛选维度，可与「未开通套餐」「已开通套餐」「有套餐优惠」「free不可试用套餐」
     「邮箱后缀」「日期筛选」等任意条件自由组合；
   - 自动创建 SQLite 表达式索引 `idx_accounts_subscribed_expr` 与 `idx_accounts_extract_link_expr`
     加速账号列表查询、状态轮询、巡检/批量任务与一键提链的 `filtered` 范围筛选。
"""
from __future__ import annotations

from contextlib import closing
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import threading
from typing import Any

_INSTALL_LOCK = threading.RLock()
_INSTALLED_DB = False
_INDEXED_PATH: Path | None = None

_ACTIVE_EXTRACT_LINK_STATUS: ContextVar[str | None] = ContextVar(
    "account_quick_filters_extract_link_status",
    default=None,
)

_UNSUBSCRIBED_PLAN_VALUES = frozenset({
    "unsubscribed",
    "not_subscribed",
    "not_paid",
    "unpaid",
    "no_plan",
})

_NON_PAID_PLAN_NORMALIZED = frozenset({
    "",
    "free",
    "chatgptfreeplan",
    "chatgptfree",
    "freeplan",
    "freetier",
    "-",
    "none",
    "null",
    "unknown",
    "false",
    "0",
})
_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})
_WILDCARD_VALUES = frozenset({"", "all", "any", "*"})
_EXTRACT_SUCCESS_ALIASES = frozenset({"success", "succeeded", "ok"})
_EXTRACT_NONE_ALIASES = frozenset({"none", "unset", "never", "empty"})
_EXTRACT_PENDING_ALIASES = frozenset({"pending", "busy"})
_SQL_WS_CHARS = "' ' || char(9, 10, 13)"


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_FLAGS
    return False


def _is_paid_plan_value(value: Any) -> bool:
    """判断单个套餐字段值是否代表已开通付费套餐（与 batch_extract_link_service 保持一致）。"""
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    normalized = text.replace("-", "").replace("_", "").replace(" ", "")
    if text in _NON_PAID_PLAN_NORMALIZED or normalized in _NON_PAID_PLAN_NORMALIZED:
        return False
    if text.startswith(("free(", "free ", "free（")):
        return False
    return True


def _sql_text_trimmed(json_path: str) -> str:
    return (
        f"CASE WHEN json_type(payload, '{json_path}') = 'text' "
        f"THEN trim(json_extract(payload, '{json_path}'), {_SQL_WS_CHARS}) ELSE '' END"
    )


def _sql_text_lower(json_path: str) -> str:
    return f"lower({_sql_text_trimmed(json_path)})"


def _sql_flag_lower(json_path: str) -> str:
    return (
        f"lower(trim(COALESCE(CAST(json_extract(payload, '{json_path}') AS TEXT), ''), "
        f"{_SQL_WS_CHARS}))"
    )


def _paid_plan_sql(expr: str) -> str:
    normalized = f"replace(replace(replace({expr}, '-', ''), '_', ''), ' ', '')"
    non_paid_list = (
        "'', 'free', 'chatgptfreeplan', 'chatgptfree', 'freeplan', 'freetier', "
        "'-', 'none', 'null', 'unknown', 'false', '0'"
    )
    return (
        f"({expr} NOT IN ({non_paid_list}) "
        f"AND {normalized} NOT IN ({non_paid_list}) "
        f"AND {expr} NOT LIKE 'free(%' "
        f"AND {expr} NOT LIKE 'free %' "
        f"AND {expr} NOT LIKE 'free（%')"
    )


def _sql_success_timestamp(last_success_path: str, checked_at_path: str, status_path: str, ok_path: str) -> str:
    last_ts = _sql_text_trimmed(last_success_path)
    checked_ts = _sql_text_trimmed(checked_at_path)
    st_expr = _sql_text_lower(status_path)
    ok_expr = _sql_flag_lower(ok_path)
    return (
        f"COALESCE(NULLIF({last_ts}, ''), "
        f"CASE WHEN {st_expr} = 'success' OR {ok_expr} IN ('1', 'true', 'yes', 'on') "
        f"THEN {checked_ts} ELSE '' END)"
    )


def _effective_success_timestamp(
    row: dict[str, Any],
    *,
    last_success_key: str,
    checked_at_key: str,
    status_key: str,
    ok_key: str,
) -> str:
    last_raw = row.get(last_success_key)
    last_ts = last_raw.strip() if isinstance(last_raw, str) else ""
    if last_ts:
        return last_ts
    st_raw = row.get(status_key)
    st = st_raw.strip().lower() if isinstance(st_raw, str) else ""
    if st == "success" or _is_truthy_flag(row.get(ok_key)):
        checked_raw = row.get(checked_at_key)
        return checked_raw.strip() if isinstance(checked_raw, str) else ""
    return ""


def _subscribed_condition_sql() -> str:
    cur_plan = _sql_text_lower("$.current_plan_type")
    plan_type = _sql_text_lower("$.plan_type")
    sub_plan = _sql_text_lower("$.subscription_plan")
    active_sub = _sql_flag_lower("$.has_active_subscription")
    quota_plan = _sql_text_lower("$.quota_plan_type")
    plan_ts = _sql_success_timestamp(
        "$.plan_last_success_at", "$.plan_checked_at", "$.plan_check_status", "$.plan_check_ok"
    )
    quota_ts = _sql_success_timestamp(
        "$.quota_last_success_at", "$.quota_checked_at", "$.quota_check_status", "$.quota_check_ok"
    )
    quota_paid = (
        f"({_paid_plan_sql(quota_plan)} "
        f"AND ({plan_ts} = '' OR {quota_ts} = '' OR {quota_ts} >= {plan_ts}))"
    )
    return (
        f"({_paid_plan_sql(cur_plan)} "
        f"OR {_paid_plan_sql(plan_type)} "
        f"OR {_paid_plan_sql(sub_plan)} "
        f"OR {active_sub} IN ('1', 'true', 'yes', 'on') "
        f"OR {quota_paid})"
    )


SUBSCRIBED_FLAG_SQL_EXPR = f"CASE WHEN {_subscribed_condition_sql()} THEN 1 ELSE 0 END"
EXTRACT_LINK_STATUS_SQL_EXPR = _sql_text_lower("$.extract_link_status")


def is_unsubscribed_plan_filter(plan_filter: Any) -> bool:
    return str(plan_filter or "").strip().lower() in _UNSUBSCRIBED_PLAN_VALUES


def is_account_subscribed(row: dict[str, Any] | None) -> bool:
    """Python 侧已开通付费套餐判定（与 SUBSCRIBED_FLAG_SQL_EXPR / batch_extract_link_service 完全一致）。"""
    if not isinstance(row, dict):
        return False
    for key in ("current_plan_type", "plan_type", "subscription_plan"):
        if _is_paid_plan_value(row.get(key)):
            return True
    if _is_truthy_flag(row.get("has_active_subscription")):
        return True
    if _is_paid_plan_value(row.get("quota_plan_type")):
        plan_ts = _effective_success_timestamp(
            row,
            last_success_key="plan_last_success_at",
            checked_at_key="plan_checked_at",
            status_key="plan_check_status",
            ok_key="plan_check_ok",
        )
        quota_ts = _effective_success_timestamp(
            row,
            last_success_key="quota_last_success_at",
            checked_at_key="quota_checked_at",
            status_key="quota_check_status",
            ok_key="quota_check_ok",
        )
        if not plan_ts or not quota_ts or quota_ts >= plan_ts:
            return True
    return False


def account_matches_unsubscribed_filter(row: dict[str, Any] | None) -> bool:
    if not isinstance(row, dict):
        return False
    return not is_account_subscribed(row)


def unsubscribed_plan_filter_sql() -> tuple[list[str], list[Any]]:
    """构造「未开通套餐」筛选的 SQLite WHERE 条件（与表达式索引完全匹配）。"""
    return [f"{SUBSCRIBED_FLAG_SQL_EXPR} = ?"], [0]


def normalize_extract_link_filter(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _WILDCARD_VALUES:
        return None
    if text in _EXTRACT_SUCCESS_ALIASES:
        return "success"
    if text in _EXTRACT_NONE_ALIASES:
        return "none"
    if text in _EXTRACT_PENDING_ALIASES:
        return "pending"
    return text


def extract_link_filter_sql(extract_link_status: Any) -> tuple[list[str], list[Any]]:
    """构造提链状态筛选的 SQLite WHERE 条件（与表达式索引完全匹配）。"""
    norm = normalize_extract_link_filter(extract_link_status)
    if not norm:
        return [], []
    if norm == "none":
        return [f"{EXTRACT_LINK_STATUS_SQL_EXPR} = ?"], [""]
    if norm == "pending":
        return [f"{EXTRACT_LINK_STATUS_SQL_EXPR} IN (?, ?)"], ["queued", "running"]
    return [f"{EXTRACT_LINK_STATUS_SQL_EXPR} = ?"], [norm]


def account_matches_extract_link_filter(row: dict[str, Any] | None, extract_link_status: Any) -> bool:
    """Python 侧提链状态等价匹配函数（用于一致性测试与校验）。"""
    norm = normalize_extract_link_filter(extract_link_status)
    if not norm:
        return True
    if not isinstance(row, dict):
        return False
    raw = row.get("extract_link_status")
    cur = raw.strip().lower() if isinstance(raw, str) else ""
    if norm == "none":
        return cur == ""
    if norm == "pending":
        return cur in {"queued", "running"}
    return cur == norm


def _ensure_quick_filter_indexes_locked(db_module) -> None:
    """在持有 db._SQLITE_LOCK 且已完成建表时，幂等创建快捷筛选表达式索引。"""
    global _INDEXED_PATH
    active_path = db_module._active_sqlite_path()
    if _INDEXED_PATH == active_path:
        return
    with closing(db_module._sqlite_conn()) as conn, conn:
        conn.executescript(
            f"""
            CREATE INDEX IF NOT EXISTS idx_accounts_subscribed_expr
                ON accounts(archived, {SUBSCRIBED_FLAG_SQL_EXPR}, id DESC);
            CREATE INDEX IF NOT EXISTS idx_accounts_extract_link_expr
                ON accounts(archived, {EXTRACT_LINK_STATUS_SQL_EXPR}, id DESC);
            CREATE INDEX IF NOT EXISTS idx_accounts_extract_link_sub_expr
                ON accounts(archived, {EXTRACT_LINK_STATUS_SQL_EXPR}, {SUBSCRIBED_FLAG_SQL_EXPR}, id DESC);
            """
        )
    _INDEXED_PATH = active_path


def ensure_quick_filter_indexes(db_module) -> None:
    """在当前活跃数据库上幂等创建快捷筛选表达式索引。"""
    active_path = db_module._active_sqlite_path()
    if (
        getattr(db_module, "_SQLITE_READY", False)
        and getattr(db_module, "_SQLITE_READY_PATH", None) == active_path
        and _INDEXED_PATH == active_path
    ):
        return
    db_module._ensure_sqlite()
    with db_module._SQLITE_LOCK:
        _ensure_quick_filter_indexes_locked(db_module)


def install_db(db_module) -> None:
    """将「未开通套餐」与「提链成功」筛选挂载到 core.db（幂等，不侵入上游 SQL 主逻辑）。"""
    global _INSTALLED_DB
    with _INSTALL_LOCK:
        if _INSTALLED_DB:
            return
        db = db_module

        orig_ensure_sqlite = db._ensure_sqlite
        orig_account_matches_plan_filter = db._account_matches_plan_filter
        orig_account_filter_sql = db._account_filter_sql
        orig_list_accounts = db.list_accounts
        orig_list_accounts_page = db.list_accounts_page
        orig_list_plan_statuses = db.list_account_plan_check_statuses
        orig_inspection_selection_ids = db._inspection_selection_ids

        @wraps(orig_ensure_sqlite)
        def _ensure_sqlite_with_quick_filter_indexes() -> None:
            global _INDEXED_PATH
            active_path = db._active_sqlite_path()
            if db._SQLITE_READY and db._SQLITE_READY_PATH == active_path and _INDEXED_PATH == active_path:
                return
            with db._SQLITE_LOCK:
                active_path = db._active_sqlite_path()
                was_ready = bool(db._SQLITE_READY and db._SQLITE_READY_PATH == active_path)
                if was_ready and _INDEXED_PATH == active_path:
                    return
                orig_ensure_sqlite()
                if not was_ready:
                    _INDEXED_PATH = None
                _ensure_quick_filter_indexes_locked(db)

        @wraps(orig_account_matches_plan_filter)
        def _account_matches_plan_filter_with_unsubscribed(
            row: dict,
            plan_filter: str | None = None,
        ) -> bool:
            if is_unsubscribed_plan_filter(plan_filter):
                return account_matches_unsubscribed_filter(row)
            return orig_account_matches_plan_filter(row, plan_filter)

        @wraps(orig_account_filter_sql)
        def _account_filter_sql_with_quick_filters(
            plan_filter: str | None = None,
            codex_filter: str | None = None,
            totp_filter: str | None = None,
            *args,
            extract_link_status: Any = None,
            extract_link_filter: Any = None,
            **kwargs,
        ) -> tuple[list[str], list[Any]]:
            is_unsub = is_unsubscribed_plan_filter(plan_filter)
            delegate_plan = None if is_unsub else plan_filter
            where, params = orig_account_filter_sql(delegate_plan, codex_filter, totp_filter, *args, **kwargs)
            if is_unsub:
                u_where, u_params = unsubscribed_plan_filter_sql()
                where = [*where, *u_where]
                params = [*params, *u_params]
            explicit_ext = extract_link_status if extract_link_status is not None else extract_link_filter
            eff_ext = (
                normalize_extract_link_filter(explicit_ext)
                if explicit_ext is not None
                else _ACTIVE_EXTRACT_LINK_STATUS.get()
            )
            if eff_ext:
                e_where, e_params = extract_link_filter_sql(eff_ext)
                where = [*where, *e_where]
                params = [*params, *e_params]
            return where, params

        def _wrap_extract_link_query(fn):
            @wraps(fn)
            def _wrapped(
                *args,
                extract_link_status: Any = None,
                extract_link_filter: Any = None,
                **kwargs,
            ):
                cur = _ACTIVE_EXTRACT_LINK_STATUS.get()
                explicit = extract_link_status if extract_link_status is not None else extract_link_filter
                eff = normalize_extract_link_filter(explicit) if explicit is not None else cur
                if eff == cur:
                    return fn(*args, **kwargs)
                token = _ACTIVE_EXTRACT_LINK_STATUS.set(eff)
                try:
                    return fn(*args, **kwargs)
                finally:
                    _ACTIVE_EXTRACT_LINK_STATUS.reset(token)

            return _wrapped

        @wraps(orig_inspection_selection_ids)
        def _inspection_selection_ids_with_quick_filters(conn, *, archived, mode, selection, only_account_id=None):
            flt = (selection or {}).get("filters") if (selection or {}).get("scope") == "filtered" else None
            eff = normalize_extract_link_filter((flt or {}).get("extract_link_status"))
            cur = _ACTIVE_EXTRACT_LINK_STATUS.get()
            if eff == cur:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            token = _ACTIVE_EXTRACT_LINK_STATUS.set(eff)
            try:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            finally:
                _ACTIVE_EXTRACT_LINK_STATUS.reset(token)

        db._ensure_sqlite = _ensure_sqlite_with_quick_filter_indexes
        db._account_matches_plan_filter = _account_matches_plan_filter_with_unsubscribed
        db._account_filter_sql = _account_filter_sql_with_quick_filters
        db.list_accounts = _wrap_extract_link_query(orig_list_accounts)
        db.list_accounts_page = _wrap_extract_link_query(orig_list_accounts_page)
        db.list_account_plan_check_statuses = _wrap_extract_link_query(orig_list_plan_statuses)
        db._inspection_selection_ids = _inspection_selection_ids_with_quick_filters

        _INSTALLED_DB = True


def _extract_request_extract_link_arg(request_obj) -> str | None:
    raw = (
        request_obj.args.get("extract_link_status")
        or request_obj.args.get("extract_status")
        or request_obj.args.get("extract_link_filter")
        or ""
    )
    return normalize_extract_link_filter(raw)


def install_webui(app) -> None:
    """将 extract_link_status 筛选透传挂载到 Flask app（幂等）。"""
    from flask import request

    for endpoint in ("api_accounts", "api_account_plan_check_status"):
        orig_view = app.view_functions.get(endpoint)
        if orig_view is None or getattr(orig_view, "_quick_filters_ext_wrapped", False):
            continue

        def _make_wrapped(view_fn):
            @wraps(view_fn)
            def _wrapped(*args, **kwargs):
                eff = _extract_request_extract_link_arg(request)
                if not eff:
                    return view_fn(*args, **kwargs)
                token = _ACTIVE_EXTRACT_LINK_STATUS.set(eff)
                try:
                    return view_fn(*args, **kwargs)
                finally:
                    _ACTIVE_EXTRACT_LINK_STATUS.reset(token)

            _wrapped._quick_filters_ext_wrapped = True
            return _wrapped

        app.view_functions[endpoint] = _make_wrapped(orig_view)
