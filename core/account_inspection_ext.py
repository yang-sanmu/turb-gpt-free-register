# -*- coding: utf-8 -*-
"""账号批量任务失败分类、统计汇总与按分类重试/刷新 AT 扩展模块（独立模块，最小化上游改动）。

提供两类失败细分与联动能力，兼容新任务与已保存明细的历史任务（不改动上游 status 枚举与表结构）：
1. 一键换绑邮箱（email_change）：
   - `cooldown_24h`（24小时限制）：匹配 OpenAI `sensitive_action_cooldown`、`email_change_account_too_new`
     及明确 24 小时冷却提示。
   - `other`（其他失败）：除 24 小时限制外的换绑失败（网络/SSL/CF 403/OTP 超时/401 等），方便一键重试。
2. 一键查套餐（plan / plan_check）：
   - `at_invalid`（AT 失效）：匹配 AT 过期/失效、401、token 为空或缺少 access_token。
   - `other`（其他失败）：网络/SSL/超时/403/5xx 等非 AT 失效类失败。
   - 支持对历史查套餐任务的 `at_invalid` 失败项单独发起 `mode='live'`（查活刷新 AT，同会话自动补查套餐），
     以及仅重试 `other` 失败项。
"""
from __future__ import annotations

import json
import threading
from contextlib import closing
from functools import wraps
from typing import Any

_EXT_LOCK = threading.RLock()
_INSTALLED_DB = False

EMAIL_CHANGE_COOLDOWN_PATTERNS: tuple[str, ...] = (
    "sensitive_action_cooldown",
    "email_change_account_too_new",
    "not allowed within 24 hours of account creation",
    "on hold for 24 hours",
    "24小时限制",
    "24 小时限制",
    "24小时内不允许",
    "24小时冷却",
    "24 小时冷却",
)

PLAN_AT_INVALID_PATTERNS: tuple[str, ...] = (
    "at已过期",
    "at 已过期",
    "at失效",
    "at 失效",
    "token 为空",
    "token为空",
    "缺少 access_token",
    "缺少access_token",
    "missing token",
    "missing access_token",
    "invalid token",
    "invalid_token",
    "token expired",
    "token_expired",
    "expired token",
    "invalidated oauth token",
    "access_token 失效",
    "access_token 过期",
    "access_token 已过期",
    "http 401",
    "返回 401",
    "401 unauthorized",
    "reauth_required",
)

EMAIL_CHANGE_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("cooldown_24h", "24小时限制"),
    ("other", "其他失败"),
)

PLAN_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("at_invalid", "AT 失效"),
    ("other", "其他失败"),
)

FAILURE_CATEGORY_LABELS: dict[str, str] = {
    "cooldown_24h": "24小时限制",
    "at_invalid": "AT 失效",
    "plan_at_invalid": "查套餐 AT 失效",
    "other": "其他失败",
}


def is_email_change_cooldown_24h(error: Any) -> bool:
    """判断换绑邮箱失败原因是否属于 OpenAI 24 小时限制。"""
    text = str(error or "").strip().lower()
    if not text:
        return False
    return any(pattern in text for pattern in EMAIL_CHANGE_COOLDOWN_PATTERNS)


def is_plan_at_invalid(error: Any) -> bool:
    """判断套餐查询失败原因是否属于 AT 失效/过期/缺失。"""
    text = str(error or "").strip().lower()
    if not text:
        return False
    return any(pattern in text for pattern in PLAN_AT_INVALID_PATTERNS)


def classify_failure(status: Any, error: Any) -> tuple[str, str]:
    """根据失败明细的 status 和 error 返回 `(category_key, category_label)`；未归类返回 `('', '')`。"""
    st = str(status or "").strip().lower()
    if st == "email_change_failed":
        if is_email_change_cooldown_24h(error):
            return "cooldown_24h", FAILURE_CATEGORY_LABELS["cooldown_24h"]
        return "other", FAILURE_CATEGORY_LABELS["other"]
    if st in ("plan_failed", "plan_check_failed"):
        if is_plan_at_invalid(error):
            return "at_invalid", FAILURE_CATEGORY_LABELS["at_invalid"]
        return "other", FAILURE_CATEGORY_LABELS["other"]
    return "", ""


def _sql_any_pattern(col_expr: str, patterns: tuple[str, ...]) -> str:
    """生成与 Python 子串匹配完全等价的 SQLite instr 表达式（无 LIKE 通配符转义问题）。"""
    parts = []
    for pattern in patterns:
        escaped = pattern.replace("'", "''")
        parts.append(f"instr(lower(COALESCE({col_expr}, '')), '{escaped}') > 0")
    return "(" + " OR ".join(parts) + ")"


def email_change_cooldown_sql(col_expr: str) -> str:
    return _sql_any_pattern(col_expr, EMAIL_CHANGE_COOLDOWN_PATTERNS)


def plan_at_invalid_sql(col_expr: str) -> str:
    return _sql_any_pattern(col_expr, PLAN_AT_INVALID_PATTERNS)


def validate_failure_category(*, mode: str, scope: str, failure_category: Any) -> str | None:
    """校验预览/启动任务时的 failure_category 参数，返回规范化值或 None。"""
    if failure_category is None:
        return None
    if not isinstance(failure_category, str):
        raise ValueError("failure_category 必须为字符串")
    cat = failure_category.strip().lower()
    if not cat or cat == "all":
        return None
    if scope not in ("failed", "history_failed"):
        raise ValueError("只有失败重试范围可以指定 failure_category")
    if mode == "email_change":
        if cat not in ("cooldown_24h", "other"):
            raise ValueError("换绑邮箱失败分类仅支持 cooldown_24h 或 other")
        return cat
    if mode in ("plan", "plan_check"):
        if cat not in ("at_invalid", "other"):
            raise ValueError("查套餐失败分类仅支持 at_invalid 或 other")
        return cat
    if mode == "live":
        if scope == "history_failed":
            if cat not in ("at_invalid", "other"):
                raise ValueError("查活刷新历史查套餐失败项仅支持 at_invalid 或 other")
            return cat
        if scope == "failed":
            if cat != "plan_at_invalid":
                raise ValueError("查活最近一次失败分类仅支持 plan_at_invalid")
            return cat
    raise ValueError("当前任务类型不支持按 failure_category 筛选")


def validate_failure_list_category(category: Any, *, mode: str | None = None) -> str | None:
    """校验失败详情列表 API 的 category 查询参数。"""
    if category is None:
        return None
    if not isinstance(category, str):
        raise ValueError("category 参数无效")
    cat = category.strip().lower()
    if not cat or cat == "all":
        return None
    allowed_all = {"cooldown_24h", "at_invalid", "other"}
    if cat not in allowed_all:
        raise ValueError("category 仅支持 all、cooldown_24h、at_invalid 或 other")
    if mode == "email_change":
        if cat not in ("cooldown_24h", "other"):
            raise ValueError("换绑邮箱任务仅支持 cooldown_24h 或 other 分类")
    elif mode in ("plan", "plan_check", "live", "inspection"):
        if cat not in ("at_invalid", "other"):
            raise ValueError("该任务仅支持 at_invalid 或 other 分类")
    elif mode:
        raise ValueError("当前任务类型不支持按失败分类筛选")
    return cat


def _failure_category_counts_by_task(conn, task_ids: list[int]) -> dict[int, dict[str, int]]:
    unique_ids = list(dict.fromkeys(int(tid) for tid in task_ids if int(tid) > 0))
    if not unique_ids:
        return {}
    ec_sql = email_change_cooldown_sql("error")
    at_sql = plan_at_invalid_sql("error")
    marks = ",".join("?" for _ in unique_ids)
    rows = conn.execute(
        f"""
        SELECT
            inspection_id,
            SUM(CASE WHEN status = 'email_change_failed' AND {ec_sql} THEN 1 ELSE 0 END) AS ec_cooldown_24h,
            SUM(CASE WHEN status = 'email_change_failed' AND NOT {ec_sql} THEN 1 ELSE 0 END) AS ec_other,
            SUM(CASE WHEN status IN ('plan_failed', 'plan_check_failed') AND {at_sql} THEN 1 ELSE 0 END) AS plan_at_invalid,
            SUM(CASE WHEN status IN ('plan_failed', 'plan_check_failed') AND NOT {at_sql} THEN 1 ELSE 0 END) AS plan_other
        FROM account_inspection_failures
        WHERE inspection_id IN ({marks})
        GROUP BY inspection_id
        """,
        unique_ids,
    ).fetchall()
    result: dict[int, dict[str, int]] = {}
    for row in rows:
        result[int(row["inspection_id"])] = {
            "ec_cooldown_24h": int(row["ec_cooldown_24h"] or 0),
            "ec_other": int(row["ec_other"] or 0),
            "plan_at_invalid": int(row["plan_at_invalid"] or 0),
            "plan_other": int(row["plan_other"] or 0),
        }
    return result


def _attach_category_counts(task: dict[str, Any] | None, stats_map: dict[int, dict[str, int]]) -> None:
    if not isinstance(task, dict):
        return
    mode = str(task.get("mode") or "")
    if mode not in ("email_change", "plan", "plan_check"):
        return
    if not task.get("failure_details_available"):
        return
    tid = int(task.get("id") or 0)
    raw = stats_map.get(tid) or {}
    if mode == "email_change":
        task["failure_category_counts"] = {
            "cooldown_24h": int(raw.get("ec_cooldown_24h", 0)),
            "other": int(raw.get("ec_other", 0)),
        }
    else:
        task["failure_category_counts"] = {
            "at_invalid": int(raw.get("plan_at_invalid", 0)),
            "other": int(raw.get("plan_other", 0)),
        }


def _select_ids_with_failure_category(conn, *, archived: str, mode: str, selection: dict, only_account_id=None) -> list[int]:
    """按 failure_category 筛选可执行账号 ID（与上游 _inspection_selection_ids 共用基础过滤口径）。"""
    scope = selection["scope"]
    cat = validate_failure_category(
        mode=mode,
        scope=scope,
        failure_category=selection.get("failure_category"),
    )
    assert cat is not None

    status = lambda key: f"lower(trim(COALESCE(json_extract(payload, '$.{key}'), '')))"
    live, plan, quota = status("live_check_status"), status("plan_check_status"), status("quota_check_status")
    email_change = status("email_change_status")
    password_setup = status("password_setup_status")
    totp_setup = status("totp_setup_status")

    where = [
        f"{live} NOT IN ('deactivated','queued','running')",
        f"{plan} NOT IN ('queued','running')",
        f"{quota} NOT IN ('queued','running')",
        f"{email_change} NOT IN ('queued','running')",
        f"{password_setup} NOT IN ('queued','running')",
        f"{totp_setup} NOT IN ('queued','running')",
    ]
    params: list[Any] = []

    if mode == "email_change" and selection.get("skip_same_domain"):
        where.append("lower(trim(substr(email, instr(email, '@') + 1))) NOT IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(selection["email_domains"]))

    if archived != "all":
        where.append("archived=?")
        params.append(int(archived == "only"))
    if only_account_id is not None:
        where.append("id=?")
        params.append(only_account_id)

    if scope == "failed":
        if mode == "email_change":
            err_expr = "CAST(json_extract(payload, '$.email_change_error') AS TEXT)"
            cond = email_change_cooldown_sql(err_expr)
            where.append(f"{email_change} = 'failed'")
            where.append(cond if cat == "cooldown_24h" else f"NOT {cond}")
        elif mode in ("plan", "plan_check"):
            err_expr = "CAST(json_extract(payload, '$.plan_check_error') AS TEXT)"
            cond = plan_at_invalid_sql(err_expr)
            where.append(f"{plan} = 'failed'")
            where.append(cond if cat == "at_invalid" else f"NOT {cond}")
        elif mode == "live" and cat == "plan_at_invalid":
            err_expr = "CAST(json_extract(payload, '$.plan_check_error') AS TEXT)"
            cond = plan_at_invalid_sql(err_expr)
            plan_ts = "COALESCE(json_extract(payload, '$.plan_check_completed_at'), json_extract(payload, '$.plan_checked_at'), '')"
            live_ts = "COALESCE(json_extract(payload, '$.live_check_completed_at'), json_extract(payload, '$.live_checked_at'), '')"
            where.append(f"{plan} = 'failed'")
            where.append(cond)
            where.append(
                f"NOT ({live} = 'live' AND {plan_ts} != '' AND {live_ts} > {plan_ts})"
            )
    elif scope == "history_failed":
        source_id = selection["source_inspection_id"]
        source_row = conn.execute("SELECT payload FROM account_inspections WHERE id=?", (source_id,)).fetchone()
        if source_row is None:
            raise ValueError("来源任务不存在")
        source = json.loads(source_row[0])
        if not source.get("failure_details_available"):
            raise ValueError("该历史任务未保存失败明细，无法重试")
        if source.get("status") in {"queued", "running"}:
            raise ValueError("来源任务尚未结束，请等待完成后重试")
        source_mode = str(source.get("mode") or "")

        if mode == "email_change":
            if source_mode != "email_change":
                raise ValueError("来源任务不是邮箱换绑任务")
            cond = email_change_cooldown_sql("f.error")
            cat_sql = cond if cat == "cooldown_24h" else f"NOT {cond}"
            where.append(
                f"""EXISTS (SELECT 1 FROM account_inspection_failures f
                WHERE f.inspection_id=? AND f.account_id=accounts.id
                  AND lower(f.email)=lower(accounts.email)
                  AND f.status='email_change_failed'
                  AND {cat_sql}
                  AND NOT ({email_change}='success' AND
                    COALESCE(json_extract(payload, '$.email_change_completed_at'), '') >= f.failed_at))"""
            )
            params.append(source_id)
        elif mode in ("plan", "plan_check"):
            if source_mode not in ("plan", "plan_check", "live", "inspection"):
                raise ValueError("来源任务不包含套餐查询失败项")
            cond = plan_at_invalid_sql("f.error")
            cat_sql = cond if cat == "at_invalid" else f"NOT {cond}"
            where.append(
                f"""EXISTS (SELECT 1 FROM account_inspection_failures f
                WHERE f.inspection_id=? AND f.account_id=accounts.id
                  AND lower(f.email)=lower(accounts.email)
                  AND f.status IN ('plan_failed','plan_check_failed')
                  AND {cat_sql}
                  AND NOT ({plan}='success' AND
                    COALESCE(json_extract(payload, '$.plan_check_completed_at'),
                             json_extract(payload, '$.plan_checked_at'), '') >= f.failed_at))"""
            )
            params.append(source_id)
        elif mode == "live":
            if source_mode not in ("plan", "plan_check", "live", "inspection"):
                raise ValueError("来源任务不包含套餐查询失败项")
            cond = plan_at_invalid_sql("f.error")
            cat_sql = cond if cat == "at_invalid" else f"NOT {cond}"
            where.append(
                f"""EXISTS (SELECT 1 FROM account_inspection_failures f
                WHERE f.inspection_id=? AND f.account_id=accounts.id
                  AND lower(f.email)=lower(accounts.email)
                  AND f.status IN ('plan_failed','plan_check_failed')
                  AND {cat_sql}
                  AND NOT ({live}='live' AND
                    COALESCE(json_extract(payload, '$.live_check_completed_at'),
                             json_extract(payload, '$.live_checked_at'), '') >= f.failed_at)
                  AND NOT ({plan}='success' AND
                    COALESCE(json_extract(payload, '$.plan_check_completed_at'),
                             json_extract(payload, '$.plan_checked_at'), '') >= f.failed_at))"""
            )
            params.append(source_id)

    sql = "SELECT id FROM accounts WHERE " + " AND ".join(where) + " ORDER BY id DESC"
    return [row[0] for row in conn.execute(sql, params)]


def install_db(db_module) -> None:
    """将失败分类统计、过滤查询与分类重试选择安装到 core.db（幂等）。"""
    global _INSTALLED_DB
    with _EXT_LOCK:
        if _INSTALLED_DB:
            return
        d = db_module
        orig_selection_ids = d._inspection_selection_ids
        orig_list_inspections = d.list_account_inspections
        orig_list_failures = d.list_account_inspection_failures

        @wraps(orig_selection_ids)
        def _inspection_selection_ids_with_category(conn, *, archived, mode, selection, only_account_id=None):
            if isinstance(selection, dict) and selection.get("failure_category"):
                return _select_ids_with_failure_category(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            return orig_selection_ids(
                conn,
                archived=archived,
                mode=mode,
                selection=selection,
                only_account_id=only_account_id,
            )

        @wraps(orig_list_inspections)
        def _list_account_inspections_enriched(limit: int = 50, offset: int = 0) -> dict:
            result = orig_list_inspections(limit=limit, offset=offset)
            items = result.get("items") or []
            active = result.get("active")
            candidates: list[int] = []
            for task in [*items, *([active] if isinstance(active, dict) else [])]:
                if (
                    isinstance(task, dict)
                    and task.get("failure_details_available")
                    and task.get("mode") in ("email_change", "plan", "plan_check")
                    and task.get("id")
                    and (
                        task.get("status") in ("queued", "running")
                        or int(task.get("failure_count") or 0) > 0
                        or int(task.get("email_change_failed_count") or 0) > 0
                        or int(task.get("plan_failed_count") or 0) > 0
                    )
                ):
                    candidates.append(int(task["id"]))
            stats_map: dict[int, dict[str, int]] = {}
            if candidates:
                with closing(d._inspection_conn()) as conn:
                    stats_map = _failure_category_counts_by_task(conn, candidates)
            for task in items:
                _attach_category_counts(task, stats_map)
            _attach_category_counts(active, stats_map)
            return result

        @wraps(orig_list_failures)
        def _list_account_inspection_failures_categorized(
            inspection_id: int,
            limit: int = 20,
            offset: int = 0,
            *,
            category: str | None = None,
        ) -> dict | None:
            with closing(d._inspection_conn()) as conn:
                conn.execute("BEGIN")
                task_row = conn.execute(
                    "SELECT payload FROM account_inspections WHERE id=?",
                    (inspection_id,),
                ).fetchone()
                if task_row is None:
                    return None
                run = json.loads(task_row[0])
                mode = str(run.get("mode") or "")
                details_available = bool(run.get("failure_details_available"))
                clean_cat = validate_failure_list_category(category, mode=mode or None)

                unfiltered_total = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM account_inspection_failures WHERE inspection_id=?",
                        (inspection_id,),
                    ).fetchone()[0]
                )

                category_counts: list[dict[str, Any]] = []
                if details_available and mode in ("email_change", "plan", "plan_check"):
                    stats_map = _failure_category_counts_by_task(conn, [int(inspection_id)])
                    raw = stats_map.get(int(inspection_id)) or {}
                    if mode == "email_change":
                        category_counts = [
                            {"key": "cooldown_24h", "label": "24小时限制", "count": int(raw.get("ec_cooldown_24h", 0))},
                            {"key": "other", "label": "其他失败", "count": int(raw.get("ec_other", 0))},
                        ]
                    else:
                        category_counts = [
                            {"key": "at_invalid", "label": "AT 失效", "count": int(raw.get("plan_at_invalid", 0))},
                            {"key": "other", "label": "其他失败", "count": int(raw.get("plan_other", 0))},
                        ]

                where = ["inspection_id=?"]
                params: list[Any] = [inspection_id]
                if clean_cat is not None:
                    if mode == "email_change":
                        cond = email_change_cooldown_sql("error")
                        where.append("status='email_change_failed'")
                        where.append(cond if clean_cat == "cooldown_24h" else f"NOT {cond}")
                    elif mode in ("plan", "plan_check"):
                        cond = plan_at_invalid_sql("error")
                        where.append("status IN ('plan_failed','plan_check_failed')")
                        where.append(cond if clean_cat == "at_invalid" else f"NOT {cond}")
                    else:
                        if clean_cat == "cooldown_24h":
                            where.append(f"status='email_change_failed' AND {email_change_cooldown_sql('error')}")
                        elif clean_cat == "at_invalid":
                            where.append(f"status IN ('plan_failed','plan_check_failed') AND {plan_at_invalid_sql('error')}")
                        else:
                            where.append(
                                f"((status='email_change_failed' AND NOT {email_change_cooldown_sql('error')}) "
                                f"OR (status IN ('plan_failed','plan_check_failed') AND NOT {plan_at_invalid_sql('error')}))"
                            )

                where_sql = " AND ".join(where)
                rows = conn.execute(
                    f"""SELECT account_id,email,status,error,failed_at
                    FROM account_inspection_failures WHERE {where_sql}
                    ORDER BY account_id LIMIT ? OFFSET ?""",
                    [*params, limit, offset],
                ).fetchall()
                total = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM account_inspection_failures WHERE {where_sql}",
                        params,
                    ).fetchone()[0]
                )

            items: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                cat_key, cat_label = classify_failure(item.get("status"), item.get("error"))
                if cat_key:
                    item["failure_category"] = cat_key
                    item["failure_category_label"] = cat_label
                items.append(item)

            return dict(
                task={k: v for k, v in run.items() if k != "account_ids"},
                items=items,
                total=total,
                unfiltered_total=unfiltered_total,
                category=clean_cat or "all",
                category_counts=category_counts,
                details_available=details_available,
                limit=limit,
                offset=offset,
            )

        d._inspection_selection_ids = _inspection_selection_ids_with_category
        d.list_account_inspections = _list_account_inspections_enriched
        d.list_account_inspection_failures = _list_account_inspection_failures_categorized
        _INSTALLED_DB = True
