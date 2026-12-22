# -*- coding: utf-8 -*-
"""已开通套餐 / 一条龙到账账号支付日期推算与范围筛选扩展模块（独立模块，最小化上游改动）。

推算口径（按优先级分级，统一转为本地时区 YYYY-MM-DDTHH:MM:SS）：
0. 一条龙实际到账时间（one_stop，最高优先）：
   账号经「一条龙」确认到账后持久化的实际到账时间 one_stop_paid_at；
   即使尚未手动查套餐或查套餐未变 Plus，也按该实际到账时间展示并允许被「支付日期」筛选命中。
   注意：一条龙不篡改 current_plan_type，因此「已开通套餐」筛选仍严格只命中真实 Plus 账号。
1. 周期反推（billing_cycle，兼容原有提链/外部支付主源）：
   使用套餐查询返回的 plan_renews_at（兜底 plan_cancels_at、plan_expires_at - 6h 宽限期），
   按 billing_period（monthly/yearly/quarterly/weekly）在原时区扣减 1 个周期后再转为本地时间。
   注意：绝不使用裸 expires_at（那是登录会话过期时间，并非套餐到期时间）。
2. 最后一次提链成功时间（extract_link，兜底）：
   优先使用持久化字段 extract_link_last_success_at；历史记录回退到
   extract_link_status == 'success' 或 extract_link_ok 为真时的 extract_link_completed_at / checked_at。

筛选规则：
- 传入 paid_from / paid_to 时，命中「旧已开通套餐规则（plan 包含 plus 且不含 free）」或「一条龙已到账（有 one_stop_paid_at）」的账号，
  再按推算/实际本地支付时间做闭区间范围筛选（仅传起始日即 >= 起始日，仅传截止日即 <= 截止日）。
- 当同时选择「已开通套餐」与「支付日期」时，两个条件取交集，实际没到账（查询不是 plus）的账号不会被「已开通套餐」筛出。
"""
from __future__ import annotations

import calendar
from contextvars import ContextVar
from datetime import datetime, timedelta
from functools import wraps
import threading
from typing import Any

_INSTALL_LOCK = threading.RLock()
_INSTALLED_DB = False

_ACTIVE_PAID_RANGE: ContextVar[tuple[str | None, str | None]] = ContextVar(
    "paid_date_filter_active_range",
    default=(None, None),
)
_STATUS_DECORATED_CACHE: ContextVar[dict[int, tuple[str, str]] | None] = ContextVar(
    "paid_date_filter_status_cache",
    default=None,
)

_PLAN_EXPIRES_GRACE_HOURS = 6
_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_FLAGS
    return False


def is_old_rule_paid_account(row: dict[str, Any] | None) -> bool:
    """沿用旧「已开通套餐」判定规则（与 core/db.py plan == 'plus' 完全一致）。"""
    if not isinstance(row, dict):
        return False
    plan = str(row.get("current_plan_type") or row.get("plan_type") or "").strip().lower()
    return "plus" in plan and "free" not in plan


def _parse_iso_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            return datetime.fromisoformat(text + "T00:00:00")
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _to_local_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def _subtract_months(dt: datetime, months: int) -> datetime:
    total = dt.year * 12 + (dt.month - 1) - months
    year, month_zero = divmod(total, 12)
    month = month_zero + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def _subtract_billing_period(dt: datetime, billing_period: Any) -> datetime | None:
    bp = str(billing_period or "").strip().lower()
    if bp in {"monthly", "month", "1m", "every_month"}:
        return _subtract_months(dt, 1)
    if bp in {"yearly", "annual", "annually", "year", "1y"}:
        return _subtract_months(dt, 12)
    if bp in {"quarterly", "quarter", "3m"}:
        return _subtract_months(dt, 3)
    if bp in {"weekly", "week", "1w"}:
        return dt - timedelta(days=7)
    return None


def _compute_paid_time_from_fields(
    plan_renews_at: Any,
    renews_at: Any,
    plan_cancels_at: Any,
    cancels_at: Any,
    plan_expires_at: Any,
    billing_period: Any,
    extract_link_last_success_at: Any,
    extract_link_status: Any,
    extract_link_ok: Any,
    extract_link_completed_at: Any,
    extract_link_checked_at: Any,
) -> tuple[str | None, str | None]:
    """基于最小标量字段集合计算本地支付时间与来源，避免反序列化整行 JSON。"""
    # 1) 主源：续费/取消/到期日按计费周期反推
    if str(billing_period or "").strip():
        anchors = (
            (plan_renews_at, 0),
            (renews_at, 0),
            (plan_cancels_at, 0),
            (cancels_at, 0),
            (plan_expires_at, _PLAN_EXPIRES_GRACE_HOURS),
        )
        for raw_anchor, grace_hours in anchors:
            anchor_dt = _parse_iso_datetime(raw_anchor)
            if anchor_dt is None:
                continue
            if grace_hours:
                anchor_dt = anchor_dt - timedelta(hours=grace_hours)
            started_dt = _subtract_billing_period(anchor_dt, billing_period)
            if started_dt is not None:
                local_dt = _to_local_naive(started_dt)
                return local_dt.isoformat(timespec="seconds"), "billing_cycle"

    # 2) 兜底：最后一次提链成功时间
    extract_raw = extract_link_last_success_at
    if not str(extract_raw or "").strip():
        st = str(extract_link_status or "").strip().lower()
        if st == "success" or _is_truthy(extract_link_ok):
            extract_raw = extract_link_completed_at or extract_link_checked_at
    extract_dt = _parse_iso_datetime(extract_raw)
    if extract_dt is not None:
        local_dt = _to_local_naive(extract_dt)
        return local_dt.isoformat(timespec="seconds"), "extract_link"

    return None, None


def _normalize_one_stop_paid_at(value: Any) -> str | None:
    dt = _parse_iso_datetime(value)
    if dt is None:
        return None
    return _to_local_naive(dt).isoformat(timespec="seconds")


def compute_account_paid_time(row: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """返回账号的 (plan_paid_at, plan_paid_at_source)：
    0) 一条龙实际到账时间（one_stop_paid_at，不要求已查出 Plus）；
    1) 已开通 Plus 账号的周期反推（billing_cycle）；
    2) 已开通 Plus 账号的最后一次提链成功时间（extract_link）。
    """
    if not isinstance(row, dict):
        return None, None
    one_stop_ts = _normalize_one_stop_paid_at(row.get("one_stop_paid_at"))
    if one_stop_ts is not None:
        return one_stop_ts, "one_stop"
    if not is_old_rule_paid_account(row):
        return None, None
    return _compute_paid_time_from_fields(
        row.get("plan_renews_at"),
        row.get("renews_at"),
        row.get("plan_cancels_at"),
        row.get("cancels_at"),
        row.get("plan_expires_at"),
        row.get("billing_period"),
        row.get("extract_link_last_success_at"),
        row.get("extract_link_status"),
        row.get("extract_link_ok"),
        row.get("extract_link_completed_at"),
        row.get("extract_link_checked_at"),
    )


def _sqlite_account_paid_at(
    one_stop_paid_at: Any,
    current_plan_type: Any,
    plan_type: Any,
    plan_renews_at: Any,
    renews_at: Any,
    plan_cancels_at: Any,
    cancels_at: Any,
    plan_expires_at: Any,
    billing_period: Any,
    extract_link_last_success_at: Any,
    extract_link_status: Any,
    extract_link_ok: Any,
    extract_link_completed_at: Any,
    extract_link_checked_at: Any,
) -> str:
    one_stop_ts = _normalize_one_stop_paid_at(one_stop_paid_at)
    if one_stop_ts is not None:
        return one_stop_ts
    if not is_old_rule_paid_account({"current_plan_type": current_plan_type, "plan_type": plan_type}):
        return ""
    paid_at, _ = _compute_paid_time_from_fields(
        plan_renews_at,
        renews_at,
        plan_cancels_at,
        cancels_at,
        plan_expires_at,
        billing_period,
        extract_link_last_success_at,
        extract_link_status,
        extract_link_ok,
        extract_link_completed_at,
        extract_link_checked_at,
    )
    return paid_at or ""


def _sqlite_account_paid_in_range(
    one_stop_paid_at: Any,
    current_plan_type: Any,
    plan_type: Any,
    plan_renews_at: Any,
    renews_at: Any,
    plan_cancels_at: Any,
    cancels_at: Any,
    plan_expires_at: Any,
    billing_period: Any,
    extract_link_last_success_at: Any,
    extract_link_status: Any,
    extract_link_ok: Any,
    extract_link_completed_at: Any,
    extract_link_checked_at: Any,
    bound_from: Any,
    bound_to: Any,
) -> int:
    paid_at = _sqlite_account_paid_at(
        one_stop_paid_at,
        current_plan_type,
        plan_type,
        plan_renews_at,
        renews_at,
        plan_cancels_at,
        cancels_at,
        plan_expires_at,
        billing_period,
        extract_link_last_success_at,
        extract_link_status,
        extract_link_ok,
        extract_link_completed_at,
        extract_link_checked_at,
    )
    if not paid_at:
        return 0
    if bound_from and paid_at < str(bound_from):
        return 0
    if bound_to and paid_at > str(bound_to):
        return 0
    return 1


def register_sqlite_functions(conn) -> None:
    """在 SQLite 连接上注册支付日期范围判定 UDF。"""
    conn.create_function("account_paid_in_range", 16, _sqlite_account_paid_in_range, deterministic=True)


def _normalize_paid_bound(value: str | None, *, end_of_day: bool) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text + ("T23:59:59.999999" if end_of_day else "T00:00:00")
    dt = _parse_iso_datetime(text)
    if dt is not None:
        local_dt = _to_local_naive(dt)
        return local_dt.isoformat(timespec="microseconds" if local_dt.microsecond else "seconds")
    return text.replace(" ", "T", 1)


_SQL_PAID_IN_RANGE_EXPR = (
    "account_paid_in_range("
    "json_extract(payload, '$.one_stop_paid_at'), "
    "json_extract(payload, '$.current_plan_type'), "
    "json_extract(payload, '$.plan_type'), "
    "json_extract(payload, '$.plan_renews_at'), "
    "json_extract(payload, '$.renews_at'), "
    "json_extract(payload, '$.plan_cancels_at'), "
    "json_extract(payload, '$.cancels_at'), "
    "json_extract(payload, '$.plan_expires_at'), "
    "json_extract(payload, '$.billing_period'), "
    "json_extract(payload, '$.extract_link_last_success_at'), "
    "json_extract(payload, '$.extract_link_status'), "
    "json_extract(payload, '$.extract_link_ok'), "
    "json_extract(payload, '$.extract_link_completed_at'), "
    "json_extract(payload, '$.extract_link_checked_at'), "
    "?, ?)"
)

_SQL_OLD_PLAN_EXPR = (
    "lower(COALESCE(NULLIF(CAST(json_extract(payload, '$.current_plan_type') AS TEXT), ''), "
    "CAST(json_extract(payload, '$.plan_type') AS TEXT), ''))"
)
_SQL_ONE_STOP_PAID_EXPR = "trim(COALESCE(CAST(json_extract(payload, '$.one_stop_paid_at') AS TEXT), ''))"


def paid_date_filter_sql(
    paid_from: str | None = None,
    paid_to: str | None = None,
) -> tuple[list[str], list[Any]]:
    """构造支付日期范围筛选的 SQLite WHERE 条件：
    命中「已开通 Plus（兼容周期反推/提链时间）」或「一条龙已到账（实际到账时间）」。
    """
    bound_from = _normalize_paid_bound(paid_from, end_of_day=False)
    bound_to = _normalize_paid_bound(paid_to, end_of_day=True)
    if not bound_from and not bound_to:
        return [], []

    where = [
        f"id IN (SELECT id FROM accounts WHERE ({_SQL_OLD_PLAN_EXPR} LIKE ? AND {_SQL_OLD_PLAN_EXPR} NOT LIKE ?) OR length({_SQL_ONE_STOP_PAID_EXPR}) > 0)",
        f"{_SQL_PAID_IN_RANGE_EXPR} = 1",
    ]
    params: list[Any] = ["%plus%", "%free%", bound_from or "", bound_to or ""]
    return where, params


def account_matches_paid_date_filter(
    row: dict[str, Any],
    paid_from: str | None = None,
    paid_to: str | None = None,
) -> bool:
    """Python 侧等价匹配函数（用于一致性测试与校验）。"""
    bound_from = _normalize_paid_bound(paid_from, end_of_day=False)
    bound_to = _normalize_paid_bound(paid_to, end_of_day=True)
    if not bound_from and not bound_to:
        return True
    paid_at, _ = compute_account_paid_time(row)
    if not paid_at:
        return False
    if bound_from and paid_at < bound_from:
        return False
    if bound_to and paid_at > bound_to:
        return False
    return True


def _clean_date_arg(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def install_db(db_module) -> None:
    """把支付日期计算与筛选挂载到 core.db（幂等，不侵入上游 SQL 逻辑）。"""
    global _INSTALLED_DB
    with _INSTALL_LOCK:
        if _INSTALLED_DB:
            return
        db = db_module

        orig_sqlite_conn = db._sqlite_conn
        orig_decorate_account = db._decorate_account
        orig_account_filter_sql = db._account_filter_sql
        orig_list_accounts = db.list_accounts
        orig_list_accounts_page = db.list_accounts_page
        orig_list_plan_statuses = db.list_account_plan_check_statuses
        orig_inspection_selection_ids = db._inspection_selection_ids
        orig_update_account_extract = db.update_account_extract

        @wraps(orig_sqlite_conn)
        def _sqlite_conn_with_paid_udf():
            conn = orig_sqlite_conn()
            try:
                register_sqlite_functions(conn)
            except BaseException:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            return conn

        @wraps(orig_decorate_account)
        def _decorate_account_with_paid(row: dict) -> dict:
            decorated = orig_decorate_account(row)
            paid_at, paid_source = compute_account_paid_time(decorated)
            if paid_at:
                decorated["plan_paid_at"] = paid_at
                decorated["plan_paid_at_source"] = paid_source
                cache = _STATUS_DECORATED_CACHE.get()
                if cache is not None and decorated.get("id") is not None:
                    cache[int(decorated["id"])] = (paid_at, paid_source or "")
            else:
                decorated.pop("plan_paid_at", None)
                decorated.pop("plan_paid_at_source", None)
            return decorated

        @wraps(orig_account_filter_sql)
        def _account_filter_sql_with_paid(
            plan_filter: str | None = None,
            codex_filter: str | None = None,
            totp_filter: str | None = None,
            *,
            paid_from: str | None = None,
            paid_to: str | None = None,
        ) -> tuple[list[str], list[Any]]:
            where, params = orig_account_filter_sql(plan_filter, codex_filter, totp_filter)
            cur_from, cur_to = _ACTIVE_PAID_RANGE.get()
            eff_from = _clean_date_arg(paid_from) if paid_from is not None else cur_from
            eff_to = _clean_date_arg(paid_to) if paid_to is not None else cur_to
            if eff_from or eff_to:
                p_where, p_params = paid_date_filter_sql(eff_from, eff_to)
                where = [*where, *p_where]
                params = [*params, *p_params]
            return where, params

        def _wrap_paid_query(fn):
            @wraps(fn)
            def _wrapped(*args, paid_from: str | None = None, paid_to: str | None = None, **kwargs):
                cur_from, cur_to = _ACTIVE_PAID_RANGE.get()
                eff_from = _clean_date_arg(paid_from) if paid_from is not None else cur_from
                eff_to = _clean_date_arg(paid_to) if paid_to is not None else cur_to
                if eff_from == cur_from and eff_to == cur_to:
                    return fn(*args, **kwargs)
                token = _ACTIVE_PAID_RANGE.set((eff_from, eff_to))
                try:
                    return fn(*args, **kwargs)
                finally:
                    _ACTIVE_PAID_RANGE.reset(token)

            return _wrapped

        @wraps(orig_list_plan_statuses)
        def _list_plan_statuses_with_paid(
            *args,
            paid_from: str | None = None,
            paid_to: str | None = None,
            **kwargs,
        ) -> dict:
            cur_from, cur_to = _ACTIVE_PAID_RANGE.get()
            eff_from = _clean_date_arg(paid_from) if paid_from is not None else cur_from
            eff_to = _clean_date_arg(paid_to) if paid_to is not None else cur_to
            range_token = _ACTIVE_PAID_RANGE.set((eff_from, eff_to))
            cache: dict[int, tuple[str, str]] = {}
            cache_token = _STATUS_DECORATED_CACHE.set(cache)
            try:
                snapshot = orig_list_plan_statuses(*args, **kwargs)
            finally:
                _STATUS_DECORATED_CACHE.reset(cache_token)
                _ACTIVE_PAID_RANGE.reset(range_token)
            for item in snapshot.get("items") or []:
                aid = item.get("id")
                if aid is None:
                    continue
                pair = cache.get(int(aid))
                if pair:
                    item["plan_paid_at"] = pair[0]
                    if pair[1]:
                        item["plan_paid_at_source"] = pair[1]
            return snapshot

        @wraps(orig_inspection_selection_ids)
        def _inspection_selection_ids_with_paid(conn, *, archived, mode, selection, only_account_id=None):
            flt = (selection or {}).get("filters") if (selection or {}).get("scope") == "filtered" else None
            p_from = _clean_date_arg((flt or {}).get("paid_from"))
            p_to = _clean_date_arg((flt or {}).get("paid_to"))
            if not p_from and not p_to:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            token = _ACTIVE_PAID_RANGE.set((p_from, p_to))
            try:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            finally:
                _ACTIVE_PAID_RANGE.reset(token)

        @wraps(orig_update_account_extract)
        def _update_account_extract_preserve_last_success(
            acc_id: int,
            result: dict | None = None,
            *,
            expected_run_id: str | None = None,
        ) -> bool:
            updated = orig_update_account_extract(acc_id, result, expected_run_id=expected_run_id)
            if not updated:
                return False
            if getattr(orig_update_account_extract, "_persists_last_success_at", False):
                return True
            res = result or {}
            status = str(res.get("status") or ("success" if res.get("ok") else "failed"))
            ok = bool(res.get("ok")) and status == "success"
            if ok:
                # 兜底：若底层未在同事务内写入 extract_link_last_success_at，则补充持久化，
                # 避免后续重新提链或提链失败把最后一次提链成功时间覆盖掉。
                with db._LOCK, db._account_for_update(acc_id) as row:
                    if row is not None and (expected_run_id is None or row.get("extract_link_run_id") == expected_run_id):
                        stamp = (
                            row.get("extract_link_completed_at")
                            or row.get("extract_link_checked_at")
                            or db._now()
                        )
                        row["extract_link_last_success_at"] = stamp
            return True

        db._sqlite_conn = _sqlite_conn_with_paid_udf
        db._decorate_account = _decorate_account_with_paid
        db._account_filter_sql = _account_filter_sql_with_paid
        db.list_accounts = _wrap_paid_query(orig_list_accounts)
        db.list_accounts_page = _wrap_paid_query(orig_list_accounts_page)
        db.list_account_plan_check_statuses = _list_plan_statuses_with_paid
        db._inspection_selection_ids = _inspection_selection_ids_with_paid
        db.update_account_extract = _update_account_extract_preserve_last_success

        _INSTALLED_DB = True


def install_webui(app) -> None:
    """将支付日期筛选参数透传与精简列表字段补充挂载到 Flask app（幂等）。"""
    from flask import request
    from webui import app as webui_app_mod

    # 1) 补充 _compact_account_for_list 输出 plan_paid_at / plan_paid_at_source
    orig_compact = webui_app_mod._compact_account_for_list
    if not getattr(orig_compact, "_paid_date_ext_wrapped", False):
        @wraps(orig_compact)
        def _compact_with_paid(row: dict) -> dict:
            out = orig_compact(row)
            paid_at = row.get("plan_paid_at")
            paid_source = row.get("plan_paid_at_source")
            if paid_at:
                out["plan_paid_at"] = paid_at
                if paid_source:
                    out["plan_paid_at_source"] = paid_source
            return out

        _compact_with_paid._paid_date_ext_wrapped = True
        webui_app_mod._compact_account_for_list = _compact_with_paid

    # 2) 为 /api/accounts 与 /api/accounts/plan-check-status 透传 paid_from / paid_to
    for endpoint in ("api_accounts", "api_account_plan_check_status"):
        orig_view = app.view_functions.get(endpoint)
        if orig_view is None or getattr(orig_view, "_paid_date_ext_wrapped", False):
            continue

        def _make_wrapped(view_fn):
            @wraps(view_fn)
            def _wrapped(*args, **kwargs):
                p_from = _clean_date_arg(request.args.get("paid_from"))
                p_to = _clean_date_arg(request.args.get("paid_to"))
                if not p_from and not p_to:
                    return view_fn(*args, **kwargs)
                token = _ACTIVE_PAID_RANGE.set((p_from, p_to))
                try:
                    return view_fn(*args, **kwargs)
                finally:
                    _ACTIVE_PAID_RANGE.reset(token)

            _wrapped._paid_date_ext_wrapped = True
            return _wrapped

        app.view_functions[endpoint] = _make_wrapped(orig_view)
