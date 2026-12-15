# -*- coding: utf-8 -*-
"""账号邮箱后缀筛选与一键归档扩展模块（独立模块，最小化上游改动）。

提供两项核心能力（均不侵入上游 core/db.py 与 webui/app.py 主逻辑）：
1. 内容过滤支持邮箱后缀筛选（email_suffix）：
   - 统一提取邮箱 `@` 之后的域名并转小写匹配（支持单后缀或多后缀逗号/数组传入，自动兼容前导 `@`）；
   - 自动创建 SQLite 表达式索引 `idx_accounts_archived_email_suffix` 加速列表筛选、后缀统计与一键归档；
   - 透传到 `/api/accounts`、`/api/accounts/plan-check-status`、巡检/批量任务 `filtered` 范围与一键提链 `filtered` 范围。
2. 一键归档 / 一键恢复：
   - 支持按可选的「邮箱后缀（单选/多选/留空全部）」与「创建日期范围（起始/截止均可留空）」跨全部分页预览与原子归档/恢复；
   - 预览走 WAL 并发读，不阻塞后台任务；执行使用单条 SQLite `UPDATE ... json_set(...)` 原子更新，避免全表反序列化重写。
"""
from __future__ import annotations

from contextlib import closing, nullcontext
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from pathlib import Path
import re
import threading
from typing import Any

_INSTALL_LOCK = threading.RLock()
_INSTALLED_DB = False
_INDEXED_PATH: Path | None = None

_ACTIVE_EMAIL_SUFFIX: ContextVar[tuple[str, ...]] = ContextVar(
    "email_suffix_filter_active",
    default=(),
)

_SPLIT_SUFFIX_RE = re.compile(r"[,;\s]+")
_WILDCARD_SUFFIXES = frozenset({"all", "any", "*"})
_DATE_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:[Zz]|[+-]\d{2}:\d{2})?$"
)
_MAX_EMAIL_SUFFIXES = 200
_MAX_SUFFIX_LEN = 255

# 与 core/db.py 现有域名提取口径保持一致，并排除不含 '@' 的异常字符串。
EMAIL_SUFFIX_SQL_EXPR = (
    "CASE WHEN instr(email, '@') > 0 "
    "THEN lower(trim(substr(email, instr(email, '@') + 1))) "
    "ELSE '' END"
)


def extract_email_suffix(email: Any) -> str:
    """提取邮箱地址 `@` 后的规范化后缀（小写、去首尾空白）；无 `@` 返回空串。"""
    text = str(email or "").strip()
    if "@" not in text:
        return ""
    return text.split("@", 1)[1].strip().lower()


def normalize_email_suffixes(value: Any, *, strict: bool = False) -> tuple[str, ...]:
    """将单个或多个邮箱后缀入参规范化为有序去重元组（去掉前导 `@`，转小写）。"""
    if value is None:
        return ()
    raw_items: list[str] = []
    if isinstance(value, str):
        raw_items.extend(_SPLIT_SUFFIX_RE.split(value.strip()))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            if item is None:
                continue
            if strict and not isinstance(item, str):
                raise ValueError("邮箱后缀必须为字符串或字符串数组")
            raw_items.extend(_SPLIT_SUFFIX_RE.split(str(item).strip()))
    else:
        if strict:
            raise ValueError("邮箱后缀必须为字符串或字符串数组")
        raw_items.extend(_SPLIT_SUFFIX_RE.split(str(value).strip()))

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        token = raw.strip().lstrip("@").strip().lower()
        if not token or token in _WILDCARD_SUFFIXES:
            continue
        if len(token) > _MAX_SUFFIX_LEN:
            if strict:
                raise ValueError(f"邮箱后缀长度不能超过 {_MAX_SUFFIX_LEN} 个字符")
            continue
        if token in seen:
            continue
        if len(cleaned) >= _MAX_EMAIL_SUFFIXES:
            if strict:
                raise ValueError(f"单次最多指定 {_MAX_EMAIL_SUFFIXES} 个邮箱后缀")
            break
        seen.add(token)
        cleaned.append(token)
    return tuple(cleaned)


def email_suffix_filter_sql(email_suffix: Any) -> tuple[list[str], list[Any]]:
    """构造邮箱后缀筛选的 SQLite WHERE 条件（与表达式索引完全匹配）。"""
    suffixes = normalize_email_suffixes(email_suffix)
    if not suffixes:
        return [], []
    if len(suffixes) == 1:
        return [f"{EMAIL_SUFFIX_SQL_EXPR} = ?"], [suffixes[0]]
    marks = ",".join("?" for _ in suffixes)
    return [f"{EMAIL_SUFFIX_SQL_EXPR} IN ({marks})"], list(suffixes)


def account_matches_email_suffix(row: dict[str, Any] | None, email_suffix: Any) -> bool:
    """Python 侧等价匹配函数（用于一致性测试与校验）。"""
    suffixes = normalize_email_suffixes(email_suffix)
    if not suffixes:
        return True
    if not isinstance(row, dict):
        return False
    return extract_email_suffix(row.get("email")) in suffixes


def _normalize_archived_scope(archived: str | bool | None) -> str:
    if isinstance(archived, bool):
        return "only" if archived else "0"
    raw = str(archived if archived is not None else "0").strip().lower()
    if raw in {"", "0", "false", "no", "unarchived"}:
        return "0"
    if raw in {"1", "true", "yes", "only", "archived"}:
        return "only"
    if raw in {"all", "include"}:
        return "all"
    raise ValueError("archived 必须为 0、only 或 all")


def _normalize_archive_date_bound(value: Any, *, end_of_day: bool, label: str) -> tuple[str | None, str | None]:
    """校验并返回 (原始规范展示值, SQLite created_at 比较边界)。"""
    if value is None:
        return None, None
    if not isinstance(value, str):
        raise ValueError(f"{label}必须为字符串，请使用 YYYY-MM-DD")
    text = value.strip()
    if not text:
        return None, None
    if _DATE_YMD_RE.match(text):
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"{label}格式无效，请使用 YYYY-MM-DD") from exc
        bound = text + ("T23:59:59.999999" if end_of_day else "T00:00:00")
        return text, bound
    if not _ISO_DT_RE.match(text):
        raise ValueError(f"{label}格式无效，请使用 YYYY-MM-DD")
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise ValueError(f"{label}格式无效，请使用 YYYY-MM-DD") from exc
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    normalized = dt.isoformat(timespec="microseconds" if dt.microsecond else "seconds")
    return text, normalized


def build_one_click_archive_where(
    *,
    archived: bool = True,
    email_suffix: Any = None,
    date_from: Any = None,
    date_to: Any = None,
) -> tuple[list[str], list[Any], dict[str, Any]]:
    """校验一键归档/恢复参数并生成 SQL WHERE 条件。

    说明：
    - `archived=True` 表示归档，仅命中当前未归档（`archived=0`）账号；
    - `archived=False` 表示恢复，仅命中当前已归档（`archived=1`）账号；
    - `email_suffix`、`date_from`、`date_to` 均为可选项，留空表示不限该维度。
    """
    if not isinstance(archived, bool):
        raise ValueError("archived 必须为布尔值（true 归档 / false 恢复）")

    suffixes = normalize_email_suffixes(email_suffix, strict=True)
    raw_from, bound_from = _normalize_archive_date_bound(date_from, end_of_day=False, label="起始日期")
    raw_to, bound_to = _normalize_archive_date_bound(date_to, end_of_day=True, label="截止日期")
    if bound_from and bound_to and bound_from > bound_to:
        raise ValueError("起始日期不能晚于截止日期")

    where = ["archived=?"]
    params: list[Any] = [0 if archived else 1]

    if suffixes:
        s_where, s_params = email_suffix_filter_sql(suffixes)
        where.extend(s_where)
        params.extend(s_params)

    if bound_from or bound_to:
        # 防止历史缺失 created_at（空字符串）的行在仅传截止日期时被 `"" <= date_to` 误命中。
        where.append("created_at != ''")
        if bound_from:
            where.append("created_at >= ?")
            params.append(bound_from)
        if bound_to:
            where.append("created_at <= ?")
            params.append(bound_to)

    spec = {
        "archived": archived,
        "email_suffixes": list(suffixes),
        "date_from": raw_from or "",
        "date_to": raw_to or "",
        "has_conditions": bool(suffixes or bound_from or bound_to),
    }
    return where, params, spec


def _read_ctx(db_module):
    lock = getattr(db_module, "_LOCK", None)
    bypass = getattr(lock, "bypass", None)
    return bypass() if callable(bypass) else nullcontext()


def _ensure_email_suffix_index_locked(db_module) -> None:
    """在持有 db._SQLITE_LOCK 且已完成建表时，幂等创建邮箱后缀表达式索引。"""
    global _INDEXED_PATH
    active_path = db_module._active_sqlite_path()
    if _INDEXED_PATH == active_path:
        return
    with closing(db_module._sqlite_conn()) as conn, conn:
        conn.execute(
            f"""
            CREATE INDEX IF NOT EXISTS idx_accounts_archived_email_suffix
                ON accounts(archived, {EMAIL_SUFFIX_SQL_EXPR}, id DESC)
            """
        )
    _INDEXED_PATH = active_path


def ensure_email_suffix_index(db_module) -> None:
    """在当前活跃数据库上幂等创建邮箱后缀表达式索引（不得在已持有写事务的连接内调用）。"""
    active_path = db_module._active_sqlite_path()
    if (
        getattr(db_module, "_SQLITE_READY", False)
        and getattr(db_module, "_SQLITE_READY_PATH", None) == active_path
        and _INDEXED_PATH == active_path
    ):
        return
    db_module._ensure_sqlite()
    with db_module._SQLITE_LOCK:
        _ensure_email_suffix_index_locked(db_module)


def list_account_email_suffixes(
    db_module,
    *,
    archived: str | bool | None = "0",
) -> dict[str, Any]:
    """按归档范围统计账号邮箱后缀分布（按数量降序、后缀升序）。"""
    scope = _normalize_archived_scope(archived)
    ensure_email_suffix_index(db_module)
    where = ["1=1"]
    params: list[Any] = []
    if scope != "all":
        where.append("archived=?")
        params.append(int(scope == "only"))
    clause = " AND ".join(where)
    with _read_ctx(db_module), closing(db_module._sqlite_conn()) as conn:
        total_accounts = int(
            conn.execute(f"SELECT COUNT(*) FROM accounts WHERE {clause}", params).fetchone()[0]
        )
        rows = conn.execute(
            f"""
            SELECT {EMAIL_SUFFIX_SQL_EXPR} AS suffix, COUNT(*) AS cnt
            FROM accounts
            WHERE {clause}
            GROUP BY suffix
            HAVING suffix != ''
            ORDER BY cnt DESC, suffix ASC
            """,
            params,
        ).fetchall()
    items = [{"suffix": str(r["suffix"]), "count": int(r["cnt"])} for r in rows]
    return {
        "archived": scope,
        "items": items,
        "total_accounts": total_accounts,
    }


def preview_one_click_archive(
    db_module,
    *,
    archived: bool = True,
    email_suffix: Any = None,
    date_from: Any = None,
    date_to: Any = None,
) -> dict[str, Any]:
    """预览一键归档/恢复将命中的账号数量及后缀分布。"""
    where, params, spec = build_one_click_archive_where(
        archived=archived,
        email_suffix=email_suffix,
        date_from=date_from,
        date_to=date_to,
    )
    ensure_email_suffix_index(db_module)
    clause = " AND ".join(where)
    with _read_ctx(db_module), closing(db_module._sqlite_conn()) as conn:
        total_count = int(
            conn.execute(f"SELECT COUNT(*) FROM accounts WHERE {clause}", params).fetchone()[0]
        )
        breakdown_rows = conn.execute(
            f"""
            SELECT {EMAIL_SUFFIX_SQL_EXPR} AS suffix, COUNT(*) AS cnt
            FROM accounts
            WHERE {clause}
            GROUP BY suffix
            HAVING suffix != ''
            ORDER BY cnt DESC, suffix ASC
            LIMIT 20
            """,
            params,
        ).fetchall()
    return {
        **spec,
        "total_count": total_count,
        "suffix_breakdown": [{"suffix": str(r["suffix"]), "count": int(r["cnt"])} for r in breakdown_rows],
    }


def archive_accounts_one_click(
    db_module,
    *,
    archived: bool = True,
    email_suffix: Any = None,
    date_from: Any = None,
    date_to: Any = None,
) -> dict[str, Any]:
    """按可选邮箱后缀与创建日期范围原子执行一键归档或一键恢复。"""
    where, params, spec = build_one_click_archive_where(
        archived=archived,
        email_suffix=email_suffix,
        date_from=date_from,
        date_to=date_to,
    )
    ensure_email_suffix_index(db_module)
    clause = " AND ".join(where)
    with db_module._LOCK:
        db_module._ensure_sqlite()
        now = db_module._now()
        target_int = 1 if archived else 0
        json_bool_sql = "json('true')" if archived else "json('false')"
        archived_at_val = now if archived else None
        with closing(db_module._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"""
                UPDATE accounts
                SET archived = ?,
                    updated_at = ?,
                    payload = json_set(
                        payload,
                        '$.archived', {json_bool_sql},
                        '$.archived_at', ?,
                        '$.updated_at', ?
                    )
                WHERE {clause}
                """,
                [target_int, now, archived_at_val, now, *params],
            )
            updated_count = int(cur.rowcount or 0)
    return {
        **spec,
        "updated_count": updated_count,
        "archived_at": now if archived and updated_count > 0 else None,
    }


def install_db(db_module) -> None:
    """将邮箱后缀筛选与一键归档能力挂载到 core.db（幂等，不侵入上游 SQL 主逻辑）。"""
    global _INSTALLED_DB
    with _INSTALL_LOCK:
        if _INSTALLED_DB:
            return
        db = db_module

        orig_ensure_sqlite = db._ensure_sqlite
        orig_account_filter_sql = db._account_filter_sql
        orig_list_accounts = db.list_accounts
        orig_list_accounts_page = db.list_accounts_page
        orig_list_plan_statuses = db.list_account_plan_check_statuses
        orig_inspection_selection_ids = db._inspection_selection_ids

        @wraps(orig_ensure_sqlite)
        def _ensure_sqlite_with_suffix_index() -> None:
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
                _ensure_email_suffix_index_locked(db)

        @wraps(orig_account_filter_sql)
        def _account_filter_sql_with_suffix(
            plan_filter: str | None = None,
            codex_filter: str | None = None,
            totp_filter: str | None = None,
            *args,
            email_suffix: Any = None,
            **kwargs,
        ) -> tuple[list[str], list[Any]]:
            where, params = orig_account_filter_sql(plan_filter, codex_filter, totp_filter, *args, **kwargs)
            eff = normalize_email_suffixes(email_suffix) if email_suffix is not None else _ACTIVE_EMAIL_SUFFIX.get()
            if eff:
                s_where, s_params = email_suffix_filter_sql(eff)
                where = [*where, *s_where]
                params = [*params, *s_params]
            return where, params

        def _wrap_suffix_query(fn):
            @wraps(fn)
            def _wrapped(*args, email_suffix: Any = None, **kwargs):
                cur = _ACTIVE_EMAIL_SUFFIX.get()
                eff = normalize_email_suffixes(email_suffix) if email_suffix is not None else cur
                if eff == cur:
                    return fn(*args, **kwargs)
                token = _ACTIVE_EMAIL_SUFFIX.set(eff)
                try:
                    return fn(*args, **kwargs)
                finally:
                    _ACTIVE_EMAIL_SUFFIX.reset(token)

            return _wrapped

        @wraps(orig_inspection_selection_ids)
        def _inspection_selection_ids_with_suffix(conn, *, archived, mode, selection, only_account_id=None):
            flt = (selection or {}).get("filters") if (selection or {}).get("scope") == "filtered" else None
            eff = normalize_email_suffixes((flt or {}).get("email_suffix"))
            cur = _ACTIVE_EMAIL_SUFFIX.get()
            if eff == cur:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            token = _ACTIVE_EMAIL_SUFFIX.set(eff)
            try:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            finally:
                _ACTIVE_EMAIL_SUFFIX.reset(token)

        db._ensure_sqlite = _ensure_sqlite_with_suffix_index
        db._account_filter_sql = _account_filter_sql_with_suffix
        db.list_accounts = _wrap_suffix_query(orig_list_accounts)
        db.list_accounts_page = _wrap_suffix_query(orig_list_accounts_page)
        db.list_account_plan_check_statuses = _wrap_suffix_query(orig_list_plan_statuses)
        db._inspection_selection_ids = _inspection_selection_ids_with_suffix
        db.list_account_email_suffixes = lambda archived="0": list_account_email_suffixes(db, archived=archived)
        db.preview_one_click_archive = lambda **kw: preview_one_click_archive(db, **kw)
        db.archive_accounts_one_click = lambda **kw: archive_accounts_one_click(db, **kw)

        _INSTALLED_DB = True


def _extract_request_suffix_arg(request_obj) -> tuple[str, ...]:
    raw_list = request_obj.args.getlist("email_suffix")
    if not raw_list:
        return ()
    return normalize_email_suffixes(raw_list)


def _extract_body_one_click_params(data: Any) -> dict[str, Any]:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("请求体必须为 JSON 对象")
    archived = data.get("archived", True)
    if not isinstance(archived, bool):
        raise ValueError("archived 必须为布尔值（true 归档 / false 恢复）")
    raw_suffix_parts: list[str] = []
    for key in ("email_suffix", "email_suffixes"):
        val = data.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            raw_suffix_parts.append(val)
        elif isinstance(val, (list, tuple)):
            if any(not isinstance(item, str) for item in val):
                raise ValueError("邮箱后缀数组元素必须为字符串")
            raw_suffix_parts.extend(val)
        else:
            raise ValueError("邮箱后缀必须为字符串或字符串数组")
    merged_suffixes = normalize_email_suffixes(raw_suffix_parts, strict=True) if raw_suffix_parts else ()
    return {
        "archived": archived,
        "email_suffix": merged_suffixes,
        "date_from": data.get("date_from"),
        "date_to": data.get("date_to"),
    }


def install_webui(app) -> None:
    """将邮箱后缀过滤透传与一键归档接口挂载到 Flask app（幂等）。"""
    from flask import jsonify, request
    from core import db

    # 1) 为 /api/accounts 与 /api/accounts/plan-check-status 透传 email_suffix
    for endpoint in ("api_accounts", "api_account_plan_check_status"):
        orig_view = app.view_functions.get(endpoint)
        if orig_view is None or getattr(orig_view, "_email_suffix_ext_wrapped", False):
            continue

        def _make_wrapped(view_fn):
            @wraps(view_fn)
            def _wrapped(*args, **kwargs):
                suffixes = _extract_request_suffix_arg(request)
                if not suffixes:
                    return view_fn(*args, **kwargs)
                token = _ACTIVE_EMAIL_SUFFIX.set(suffixes)
                try:
                    return view_fn(*args, **kwargs)
                finally:
                    _ACTIVE_EMAIL_SUFFIX.reset(token)

            _wrapped._email_suffix_ext_wrapped = True
            return _wrapped

        app.view_functions[endpoint] = _make_wrapped(orig_view)

    # 2) 注册邮箱后缀统计与一键归档预览/执行接口
    if "api_account_email_suffixes" not in app.view_functions:
        @app.get("/api/accounts/email-suffixes")
        def api_account_email_suffixes():
            archived = request.args.get("archived", default="0")
            try:
                result = list_account_email_suffixes(db, archived=archived)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            return jsonify({"ok": True, **result})

    if "api_accounts_archive_one_click_preview" not in app.view_functions:
        @app.post("/api/accounts/archive-one-click/preview")
        def api_accounts_archive_one_click_preview():
            raw = request.get_json(silent=True)
            if raw is None and (request.data or b"").strip():
                return jsonify({"ok": False, "error": "请求体 JSON 格式无效"}), 400
            try:
                params = _extract_body_one_click_params(raw)
                result = preview_one_click_archive(db, **params)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            return jsonify({"ok": True, **result})

    if "api_accounts_archive_one_click" not in app.view_functions:
        @app.post("/api/accounts/archive-one-click")
        def api_accounts_archive_one_click():
            raw = request.get_json(silent=True)
            if raw is None and (request.data or b"").strip():
                return jsonify({"ok": False, "error": "请求体 JSON 格式无效"}), 400
            try:
                params = _extract_body_one_click_params(raw)
                result = archive_accounts_one_click(db, **params)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            return jsonify({"ok": True, **result})
