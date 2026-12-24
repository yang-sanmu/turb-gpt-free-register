# -*- coding: utf-8 -*-
"""账号批量任务失败分类、逐账号进度追踪、统计汇总与原任务续跑扩展模块（独立模块，最小化上游改动）。

遵循 AGENTS.md：不改动上游核心表结构与主逻辑，通过扩展表 `account_inspection_items` 与
最小 DB / WebUI 钩子提供：
1. 失败细分与统计（兼容新旧任务）：
   - `email_change`（换绑邮箱）：`cooldown_24h`（24小时限制）、`other`（其他失败）、`deactivated`（已废账号）。
   - `plan` / `plan_check`（查套餐）与 `quota`（查限额）：
     - `at_invalid`（AT 失效）：匹配 AT 过期/失效/401/缺失等。
     - `at_refresh_failed`（查AT失败）：原任务以查询 AT 继续时登录/收码/网络失败（非已废）。
     - `other`（其他失败）：非 AT 失效类失败（含查 AT 成功后查套餐/查限额失败的重归类项）。
     - `deactivated`（已废账号）：查 AT 或重试时发现的已废账号，从可重试失败项中移出并单列展示。
2. 逐账号进度持久化（`account_inspection_items`）：
   - 与 `account_inspections` / `account_inspection_failures` 同事务原子提交；
   - 支持全任务类型取消（停止排队）或重启中断后，在原任务上继续剩余项并继承进度。
3. 活跃任务置顶 + 最近活动时间排序：
   - 运行中任务始终置顶；被继续/重试的任务按 `last_activity_at` 浮至最前，未续跑任务保持原顺序。
"""
from __future__ import annotations

import json
import threading
from contextlib import closing
from datetime import datetime
from functools import wraps
from typing import Any

_EXT_LOCK = threading.RLock()
_INSTALLED_DB = False
_INSTALLED_WEBUI = False
_SCHEMA_READY_DB_KEYS: set[tuple[str, int, int]] = set()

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
    "at无效",
    "at 无效",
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
    ("at_refresh_failed", "查AT失败"),
    ("other", "其他失败"),
)

AT_REFRESH_FAILED_STATUSES: tuple[str, ...] = (
    "at_refresh_failed",
    "live_failed",
)

LIVE_RETRYABLE_STATUSES: tuple[str, ...] = (
    "failed",
    "error",
    "rejected",
    "live_failed",
    "at_refresh_failed",
)

FAILURE_CATEGORY_LABELS: dict[str, str] = {
    "cooldown_24h": "24小时限制",
    "at_invalid": "AT 失效",
    "at_refresh_failed": "查AT失败",
    "at_continue": "AT 失效与查AT失败",
    "plan_at_invalid": "查套餐 AT 失效",
    "other": "其他失败",
    "deactivated": "已废账号",
}

TASK_TAB_MODES: tuple[str, ...] = (
    "plan",
    "quota",
    "live",
    "email_change",
    "registration_resume",
    "password_setup",
    "totp_setup",
    "inspection",
)


def validate_task_mode_filter(mode: Any) -> str | None:
    """校验任务历史列表的 mode 分类筛选参数（plan 含兼容 plan_check）。"""
    if mode is None:
        return None
    if not isinstance(mode, str):
        raise ValueError("mode 参数无效")
    clean = mode.strip().lower()
    if not clean or clean == "all":
        return None
    if clean == "plan_check":
        return "plan"
    if clean not in TASK_TAB_MODES:
        raise ValueError("不支持的任务类型筛选")
    return clean


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def now_activity_iso() -> str:
    """微秒级活动时间戳，确保同秒内续跑/重试的任务也能稳定排在最前。"""
    return datetime.now().isoformat(timespec="microseconds")


def _db_file_key(db_module) -> tuple[str, int, int] | None:
    try:
        path = db_module._active_sqlite_path().resolve()
        st = path.stat()
        return (str(path), int(st.st_ino), int(st.st_ctime_ns))
    except Exception:
        return None


def ensure_ext_schema(conn, *, db_module=None, force: bool = False) -> None:
    """幂等创建扩展表 `account_inspection_items`（不改动上游表结构，且不使用 executescript 避免隐式提交事务）。"""
    key = _db_file_key(db_module) if db_module is not None else None
    if not force and key is not None and key in _SCHEMA_READY_DB_KEYS:
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_inspection_items (
            inspection_id INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            seq INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            outcome_stage TEXT NOT NULL DEFAULT '',
            failure_status TEXT NOT NULL DEFAULT '',
            promo_types_json TEXT NOT NULL DEFAULT '[]',
            no_promo INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (inspection_id, account_id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_inspection_items_state
            ON account_inspection_items (inspection_id, state, seq)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_inspection_round_items (
            inspection_id INTEGER NOT NULL,
            round_no INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            seq INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            PRIMARY KEY (inspection_id, round_no, account_id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_inspection_round_items_state
            ON account_inspection_round_items (inspection_id, round_no, state, seq)
        """
    )
    if key is not None:
        _SCHEMA_READY_DB_KEYS.add(key)


def _items_table_exists(conn) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_inspection_items'"
    ).fetchone()
    return row is not None


def _round_items_table_exists(conn) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_inspection_round_items'"
    ).fetchone()
    return row is not None


def is_email_change_cooldown_24h(error: Any) -> bool:
    """判断换绑邮箱失败原因是否属于 OpenAI 24 小时限制。"""
    text = str(error or "").strip().lower()
    if not text:
        return False
    return any(pattern in text for pattern in EMAIL_CHANGE_COOLDOWN_PATTERNS)


def is_plan_at_invalid(error: Any) -> bool:
    """判断套餐/限额查询失败原因是否属于 AT 失效/过期/缺失。"""
    text = str(error or "").strip().lower()
    if not text:
        return False
    return any(pattern in text for pattern in PLAN_AT_INVALID_PATTERNS)


def classify_failure(status: Any, error: Any, *, mode: str | None = None) -> tuple[str, str]:
    """根据失败明细的 status 和 error 返回 `(category_key, category_label)`；未归类返回 `('', '')`。"""
    st = str(status or "").strip().lower()
    if st == "deactivated":
        return "deactivated", FAILURE_CATEGORY_LABELS["deactivated"]
    if st == "email_change_failed":
        if is_email_change_cooldown_24h(error):
            return "cooldown_24h", FAILURE_CATEGORY_LABELS["cooldown_24h"]
        return "other", FAILURE_CATEGORY_LABELS["other"]
    if st in ("plan_failed", "plan_check_failed", "quota_failed"):
        if is_plan_at_invalid(error):
            return "at_invalid", FAILURE_CATEGORY_LABELS["at_invalid"]
        return "other", FAILURE_CATEGORY_LABELS["other"]
    if st in AT_REFRESH_FAILED_STATUSES:
        return "at_refresh_failed", FAILURE_CATEGORY_LABELS["at_refresh_failed"]
    if mode in ("plan", "plan_check", "quota") and st in ("failed", "error", "rejected"):
        return "at_refresh_failed", FAILURE_CATEGORY_LABELS["at_refresh_failed"]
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
    """校验预览/启动新任务时的 failure_category 参数，返回规范化值或 None。"""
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
    if mode == "quota":
        if cat not in ("at_invalid", "other"):
            raise ValueError("查限额失败分类仅支持 at_invalid 或 other")
        return cat
    if mode == "live":
        if scope == "history_failed":
            if cat not in ("at_invalid", "at_refresh_failed", "at_continue", "other"):
                raise ValueError("查活刷新历史失败项仅支持 at_invalid、at_refresh_failed、at_continue 或 other")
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
    allowed_all = {"cooldown_24h", "at_invalid", "at_refresh_failed", "other", "deactivated"}
    if cat not in allowed_all:
        raise ValueError("category 仅支持 all、cooldown_24h、at_invalid、at_refresh_failed、other 或 deactivated")
    if mode == "email_change":
        if cat not in ("cooldown_24h", "other", "deactivated"):
            raise ValueError("换绑邮箱任务仅支持 cooldown_24h、other 或 deactivated 分类")
    elif mode in ("plan", "plan_check", "quota", "live", "inspection"):
        if cat not in ("at_invalid", "at_refresh_failed", "other", "deactivated"):
            raise ValueError("该任务仅支持 at_invalid、at_refresh_failed、other 或 deactivated 分类")
    elif mode:
        if cat != "deactivated":
            raise ValueError("当前任务类型不支持按该失败分类筛选")
    return cat


def _failure_stats_by_task(conn, task_ids: list[int]) -> dict[int, dict[str, int]]:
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
            SUM(CASE WHEN status IN ('plan_failed', 'plan_check_failed') AND NOT {at_sql} THEN 1 ELSE 0 END) AS plan_other,
            SUM(CASE WHEN status = 'quota_failed' AND {at_sql} THEN 1 ELSE 0 END) AS quota_at_invalid,
            SUM(CASE WHEN status = 'quota_failed' AND NOT {at_sql} THEN 1 ELSE 0 END) AS quota_other,
            SUM(CASE WHEN status IN ('at_refresh_failed', 'live_failed') THEN 1 ELSE 0 END) AS at_refresh_failed,
            SUM(CASE WHEN status IN ('failed', 'error', 'rejected') THEN 1 ELSE 0 END) AS live_raw_failed,
            SUM(CASE WHEN status = 'registration_resume_failed' THEN 1 ELSE 0 END) AS resume_failed,
            SUM(CASE WHEN status = 'password_setup_failed' THEN 1 ELSE 0 END) AS password_failed,
            SUM(CASE WHEN status = 'totp_setup_failed' THEN 1 ELSE 0 END) AS totp_failed,
            SUM(CASE WHEN status = 'deactivated' THEN 1 ELSE 0 END) AS deactivated_found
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
            "quota_at_invalid": int(row["quota_at_invalid"] or 0),
            "quota_other": int(row["quota_other"] or 0),
            "at_refresh_failed": int(row["at_refresh_failed"] or 0),
            "live_raw_failed": int(row["live_raw_failed"] or 0),
            "resume_failed": int(row["resume_failed"] or 0),
            "password_failed": int(row["password_failed"] or 0),
            "totp_failed": int(row["totp_failed"] or 0),
            "deactivated_found": int(row["deactivated_found"] or 0),
        }
    return result


def _pending_counts_by_task(conn, task_ids: list[int]) -> dict[int, int]:
    unique_ids = list(dict.fromkeys(int(tid) for tid in task_ids if int(tid) > 0))
    if not unique_ids or not _items_table_exists(conn):
        return {}
    marks = ",".join("?" for _ in unique_ids)
    rows = conn.execute(
        f"""
        SELECT inspection_id, COUNT(*) AS cnt
        FROM account_inspection_items
        WHERE inspection_id IN ({marks}) AND state = 'pending'
        GROUP BY inspection_id
        """,
        unique_ids,
    ).fetchall()
    return {int(row["inspection_id"]): int(row["cnt"] or 0) for row in rows}


def count_pending_items(conn, inspection_id: int) -> int:
    if not _items_table_exists(conn):
        return 0
    row = conn.execute(
        "SELECT COUNT(*) FROM account_inspection_items WHERE inspection_id=? AND state='pending'",
        (int(inspection_id),),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def count_pending_items_for_db(db_module, inspection_id: int) -> int:
    with closing(db_module._inspection_conn()) as conn:
        return count_pending_items(conn, inspection_id)


def count_round_pending_items(conn, inspection_id: int, round_no: int) -> int:
    if int(round_no or 0) <= 0 or not _round_items_table_exists(conn):
        return 0
    row = conn.execute(
        """SELECT COUNT(*)
        FROM account_inspection_round_items ri
        INNER JOIN account_inspection_failures f
            ON f.inspection_id = ri.inspection_id AND f.account_id = ri.account_id
        WHERE ri.inspection_id=? AND ri.round_no=? AND ri.state='pending'""",
        (int(inspection_id), int(round_no)),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _round_pending_counts_by_task(conn, tasks: list[dict[str, Any]]) -> dict[int, int]:
    """统计被停止/中断的重试或查 AT 轮次剩余未执行账号数（兼容新表与升级前已停轮次）。"""
    result: dict[int, int] = {}
    has_round_table = _round_items_table_exists(conn)
    for task in tasks:
        if not isinstance(task, dict) or not task.get("id"):
            continue
        status = str(task.get("status") or "")
        if status not in ("stopped", "interrupted", "failed"):
            continue
        cur = task.get("current_round")
        if not isinstance(cur, dict):
            continue
        if cur.get("action") not in ("retry_failed", "at_refresh"):
            continue
        if cur.get("status") not in ("stopped", "interrupted", "failed"):
            continue
        tid = int(task["id"])
        round_no = int(cur.get("round") or 0)
        if cur.get("round_items_tracked") and has_round_table and round_no > 0:
            result[tid] = count_round_pending_items(conn, tid, round_no)
            continue
        # 兼容升级前已停止的重试/查 AT 轮次：按轮次筛选口径 + failed_at < started_at 精确统计未执行项
        started_at = str(cur.get("started_at") or "")
        expected_rem = max(0, int(cur.get("total") or 0) - int(cur.get("processed") or 0))
        if expected_rem <= 0 or not task.get("failure_details_available"):
            result[tid] = 0
            continue
        from core import account_inspection_continue_ext as cont_ext

        try:
            raw_targets = cont_ext._select_continue_targets(
                conn,
                task,
                action=str(cur.get("action") or ""),
                stage=cur.get("stage"),
                failure_category=cur.get("failure_category"),
            )
            if started_at:
                rem = sum(1 for item in raw_targets if str(item.get("failed_at") or "") < started_at)
            else:
                rem = len(raw_targets)
            result[tid] = rem
        except Exception:
            result[tid] = 0
    return result


def _attach_task_enrichments(
    task: dict[str, Any] | None,
    stats_map: dict[int, dict[str, int]],
    pending_map: dict[int, int],
    round_pending_map: dict[int, int] | None = None,
) -> None:
    if not isinstance(task, dict):
        return
    tid = int(task.get("id") or 0)
    mode = str(task.get("mode") or "")
    status = str(task.get("status") or "")
    items_tracked = bool(task.get("items_tracked"))
    pending_count = int(pending_map.get(tid, 0)) if items_tracked else 0
    task["pending_count"] = pending_count
    task["can_resume_pending"] = bool(
        items_tracked and pending_count > 0 and status in ("stopped", "interrupted", "failed")
    )
    round_pending = int((round_pending_map or {}).get(tid, 0))
    cur = task.get("current_round")
    can_resume_round = bool(
        round_pending > 0
        and status in ("stopped", "interrupted", "failed")
        and isinstance(cur, dict)
        and cur.get("action") in ("retry_failed", "at_refresh")
        and cur.get("status") in ("stopped", "interrupted", "failed")
    )
    if can_resume_round:
        task["round_pending_count"] = round_pending
        task["can_resume_round"] = True

    if not task.get("failure_details_available") or tid not in stats_map:
        return

    raw = stats_map[tid]
    deact_found = int(raw.get("deactivated_found", 0))
    if deact_found > 0:
        task["deactivated_found_count"] = deact_found

    if mode == "email_change":
        cool = int(raw.get("ec_cooldown_24h", 0))
        other = int(raw.get("ec_other", 0))
        task["failure_category_counts"] = {
            "cooldown_24h": cool,
            "other": other,
        }
        task["retryable_counts"] = {
            "total": cool + other,
            "cooldown_24h": cool,
            "other": other,
        }
    elif mode in ("plan", "plan_check"):
        at_inv = int(raw.get("plan_at_invalid", 0))
        other = int(raw.get("plan_other", 0))
        at_ref = int(raw.get("at_refresh_failed", 0))
        live_raw = int(raw.get("live_raw_failed", 0))
        cat_counts: dict[str, int] = {
            "at_invalid": at_inv,
            "other": other,
        }
        if at_ref > 0:
            cat_counts["at_refresh_failed"] = at_ref
        task["failure_category_counts"] = cat_counts
        task["retryable_counts"] = {
            "total": at_inv + at_ref + other,
            "at_invalid": at_inv,
            "at_refresh_failed": at_ref,
            "at_continue": at_inv + at_ref + live_raw,
            "other": other,
            "live": live_raw,
            "plan": at_inv + other,
        }
    elif mode == "quota":
        at_inv = int(raw.get("quota_at_invalid", 0))
        other = int(raw.get("quota_other", 0))
        at_ref = int(raw.get("at_refresh_failed", 0)) + int(raw.get("live_raw_failed", 0))
        cat_counts = {
            "at_invalid": at_inv,
            "other": other,
        }
        if at_ref > 0:
            cat_counts["at_refresh_failed"] = at_ref
        task["failure_category_counts"] = cat_counts
        task["retryable_counts"] = {
            "total": at_inv + at_ref + other,
            "at_invalid": at_inv,
            "at_refresh_failed": at_ref,
            "at_continue": at_inv + at_ref,
            "other": other,
        }
    elif mode in ("live", "inspection"):
        live_retryable = int(raw.get("live_raw_failed", 0)) + int(raw.get("at_refresh_failed", 0))
        plan_retryable = int(raw.get("plan_at_invalid", 0)) + int(raw.get("plan_other", 0))
        task["retryable_counts"] = {
            "live": live_retryable,
            "plan": plan_retryable,
            "total": live_retryable + plan_retryable,
        }
    elif mode == "registration_resume":
        task["retryable_counts"] = {"total": int(raw.get("resume_failed", 0))}
    elif mode == "password_setup":
        task["retryable_counts"] = {"total": int(raw.get("password_failed", 0))}
    elif mode == "totp_setup":
        task["retryable_counts"] = {"total": int(raw.get("totp_failed", 0))}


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
        elif mode == "quota":
            err_expr = "CAST(json_extract(payload, '$.quota_check_error') AS TEXT)"
            cond = plan_at_invalid_sql(err_expr)
            where.append(f"{quota} = 'failed'")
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
        elif mode == "quota":
            if source_mode != "quota":
                raise ValueError("来源任务不是查限额任务")
            cond = plan_at_invalid_sql("f.error")
            cat_sql = cond if cat == "at_invalid" else f"NOT {cond}"
            where.append(
                f"""EXISTS (SELECT 1 FROM account_inspection_failures f
                WHERE f.inspection_id=? AND f.account_id=accounts.id
                  AND lower(f.email)=lower(accounts.email)
                  AND f.status = 'quota_failed'
                  AND {cat_sql}
                  AND NOT ({quota}='success' AND
                    COALESCE(json_extract(payload, '$.quota_check_completed_at'),
                             json_extract(payload, '$.quota_checked_at'), '') >= f.failed_at))"""
            )
            params.append(source_id)
        elif mode == "live":
            if source_mode not in ("plan", "plan_check", "quota", "live", "inspection"):
                raise ValueError("来源任务不包含套餐或限额查询失败项")
            cond = plan_at_invalid_sql("f.error")
            if source_mode == "quota":
                stage_st = "f.status = 'quota_failed'"
                done_expr = f"""NOT ({quota}='success' AND
                    COALESCE(json_extract(payload, '$.quota_check_completed_at'),
                             json_extract(payload, '$.quota_checked_at'), '') >= f.failed_at)"""
            else:
                stage_st = "f.status IN ('plan_failed','plan_check_failed')"
                done_expr = f"""NOT ({plan}='success' AND
                    COALESCE(json_extract(payload, '$.plan_check_completed_at'),
                             json_extract(payload, '$.plan_checked_at'), '') >= f.failed_at)"""
            if cat == "at_invalid":
                match_sql = f"({stage_st} AND {cond})"
            elif cat == "at_refresh_failed":
                match_sql = "f.status IN ('at_refresh_failed','live_failed','failed','error','rejected')"
            elif cat == "at_continue":
                match_sql = f"(({stage_st} AND {cond}) OR f.status IN ('at_refresh_failed','live_failed','failed','error','rejected'))"
            else:
                match_sql = f"({stage_st} AND NOT {cond})"
            where.append(
                f"""EXISTS (SELECT 1 FROM account_inspection_failures f
                WHERE f.inspection_id=? AND f.account_id=accounts.id
                  AND lower(f.email)=lower(accounts.email)
                  AND {match_sql}
                  AND NOT ({live}='live' AND
                    COALESCE(json_extract(payload, '$.live_check_completed_at'),
                             json_extract(payload, '$.live_checked_at'), '') >= f.failed_at)
                  AND {done_expr})"""
            )
            params.append(source_id)

    sql = "SELECT id FROM accounts WHERE " + " AND ".join(where) + " ORDER BY id DESC"
    return [row[0] for row in conn.execute(sql, params)]


def build_item_update_for_run(
    run: dict,
    *,
    account_id: int | None,
    failure: dict | None,
    counts: dict[str, int],
    plan_result: dict | None = None,
) -> dict[str, Any] | None:
    """为 `account_inspection_service._run` 的单账号持久化生成原子项更新结构。"""
    if account_id is None or not counts.get("processed_count"):
        return None
    failure_status = str((failure or {}).get("status") or "").strip().lower()
    if counts.get("skipped_count"):
        state = "skipped"
    elif failure_status == "deactivated":
        state = "deactivated"
    elif failure is not None:
        state = "failed"
    else:
        state = "success"

    promo_types: list[str] = []
    no_promo = False
    if plan_result is not None and plan_result.get("ok"):
        from core import account_inspection_service as svc
        promo_types = sorted(svc._promo_types(plan_result))
        no_promo = bool(plan_result.get("eligible_promo_campaigns") == {})

    return {
        "account_id": int(account_id),
        "state": state,
        "outcome_stage": str(run.get("mode") or ""),
        "failure_status": failure_status,
        "promo_types": promo_types,
        "no_promo": no_promo,
    }


def apply_resume_round_progress(
    run: dict,
    *,
    failure: dict | None,
    counts: dict[str, int],
) -> dict[str, Any]:
    """在 resume_pending 轮次中同步递减 cancelled_count 并更新 current_round，返回回滚快照。"""
    snapshot: dict[str, Any] = {}
    if not counts.get("processed_count"):
        return snapshot
    if "cancelled_count" in run:
        snapshot["cancelled_count"] = run["cancelled_count"]
        if int(run.get("cancelled_count") or 0) > 0:
            run["cancelled_count"] = max(0, int(run["cancelled_count"]) - int(counts["processed_count"]))
    cur = run.get("current_round")
    if isinstance(cur, dict) and cur.get("action") == "resume_pending":
        snapshot["current_round"] = dict(cur)
        updated = dict(cur)
        updated["processed"] = int(updated.get("processed") or 0) + 1
        failure_status = str((failure or {}).get("status") or "").strip().lower()
        if counts.get("skipped_count"):
            updated["skipped"] = int(updated.get("skipped") or 0) + 1
        elif failure_status == "deactivated":
            updated["deactivated"] = int(updated.get("deactivated") or 0) + 1
        elif failure is not None:
            updated["failed"] = int(updated.get("failed") or 0) + 1
            cat_key, _ = classify_failure(
                failure.get("status"),
                failure.get("error"),
                mode=str(run.get("mode") or "") or None,
            )
            if cat_key and cat_key != "deactivated":
                cats = dict(updated.get("failure_categories") or {})
                cats[cat_key] = int(cats.get(cat_key) or 0) + 1
                updated["failure_categories"] = cats
        else:
            updated["succeeded"] = int(updated.get("succeeded") or 0) + 1
        run["current_round"] = updated
    return snapshot


def install_db(db_module) -> None:
    """将失败分类统计、逐账号追踪、活动排序与过滤查询安装到 core.db（幂等）。"""
    global _INSTALLED_DB
    with _EXT_LOCK:
        if _INSTALLED_DB:
            return
        d = db_module
        orig_ensure_sqlite = d._ensure_sqlite
        orig_selection_ids = d._inspection_selection_ids
        orig_create_inspection = d.create_account_inspection
        orig_save_inspection = d.save_account_inspection
        orig_list_inspections = d.list_account_inspections
        orig_list_failures = d.list_account_inspection_failures
        orig_recover_interrupted = d.recover_interrupted_account_inspections

        @wraps(orig_ensure_sqlite)
        def _ensure_sqlite_with_ext():
            was_ready = bool(getattr(d, "_SQLITE_READY", False))
            orig_ensure_sqlite()
            key = _db_file_key(d)
            if was_ready and key is not None and key in _SCHEMA_READY_DB_KEYS:
                return
            with closing(d._sqlite_conn()) as conn, conn:
                ensure_ext_schema(conn, db_module=d, force=not was_ready)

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

        @wraps(orig_create_inspection)
        def _create_account_inspection_tracked(*args, **kwargs):
            run, created = orig_create_inspection(*args, **kwargs)
            if created and isinstance(run, dict) and run.get("id"):
                ids = list(dict.fromkeys(int(x) for x in (run.get("account_ids") or [])))
                ts = str(run.get("created_at") or now_iso())
                run["items_tracked"] = True
                run["pending_count"] = len(ids)
                with closing(d._inspection_conn()) as conn, conn:
                    ensure_ext_schema(conn, db_module=d)
                    if ids:
                        conn.executemany(
                            """INSERT OR IGNORE INTO account_inspection_items
                            (inspection_id, account_id, seq, state, outcome_stage, failure_status, promo_types_json, no_promo, updated_at)
                            VALUES (?, ?, ?, 'pending', '', '', '[]', 0, ?)""",
                            [(int(run["id"]), aid, seq, ts) for seq, aid in enumerate(ids)],
                        )
                    conn.execute(
                        "UPDATE account_inspections SET payload=? WHERE id=?",
                        (d._inspection_payload(run), int(run["id"])),
                    )
            return run, created

        @wraps(orig_save_inspection)
        def _save_account_inspection_tracked(
            run: dict,
            *,
            failure: dict | None = None,
            item_update: dict | None = None,
        ) -> bool:
            if item_update is None:
                return orig_save_inspection(run, failure=failure)
            with closing(d._inspection_conn()) as conn, conn:
                ensure_ext_schema(conn, db_module=d)
                cursor = conn.execute(
                    """UPDATE account_inspections SET status=?,payload=?
                    WHERE id=? AND status IN ('queued', 'running')""",
                    (run["status"], d._inspection_payload(run), run["id"]),
                )
                saved = cursor.rowcount == 1
                if not saved:
                    return False

                acc_id = int(item_update["account_id"])
                round_no = int(item_update.get("round_no") or 0)
                if round_no > 0:
                    conn.execute(
                        """UPDATE account_inspection_round_items SET state='done'
                        WHERE inspection_id=? AND round_no=? AND account_id=?""",
                        (int(run["id"]), round_no, acc_id),
                    )
                if item_update.get("round_only_done"):
                    return True
                if item_update.get("delete_failure"):
                    conn.execute(
                        "DELETE FROM account_inspection_failures WHERE inspection_id=? AND account_id=?",
                        (int(run["id"]), acc_id),
                    )
                elif failure is not None:
                    if item_update.get("upsert_failure"):
                        conn.execute(
                            """INSERT INTO account_inspection_failures
                            (inspection_id,account_id,email,status,error,failed_at) VALUES (?,?,?,?,?,?)
                            ON CONFLICT(inspection_id,account_id) DO UPDATE SET
                                email=excluded.email,
                                status=excluded.status,
                                error=excluded.error,
                                failed_at=excluded.failed_at""",
                            (
                                int(run["id"]),
                                int(failure["account_id"]),
                                str(failure.get("email") or "")[:320],
                                str(failure.get("status") or "failed")[:40],
                                str(failure.get("error") or "查活失败，未返回具体原因")[:2000],
                                str(failure.get("failed_at") or now_iso()),
                            ),
                        )
                    else:
                        conn.execute(
                            """INSERT INTO account_inspection_failures
                            (inspection_id,account_id,email,status,error,failed_at) VALUES (?,?,?,?,?,?)
                            ON CONFLICT(inspection_id,account_id) DO NOTHING""",
                            (
                                int(run["id"]),
                                int(failure["account_id"]),
                                str(failure.get("email") or "")[:320],
                                str(failure.get("status") or "failed")[:40],
                                str(failure.get("error") or "查活失败，未返回具体原因")[:2000],
                                str(failure.get("failed_at") or now_iso()),
                            ),
                        )

                promo_json = json.dumps(list(item_update.get("promo_types") or []), ensure_ascii=False)
                conn.execute(
                    """INSERT INTO account_inspection_items
                    (inspection_id, account_id, seq, state, outcome_stage, failure_status, promo_types_json, no_promo, updated_at)
                    VALUES (
                        ?, ?,
                        COALESCE((SELECT seq FROM account_inspection_items WHERE inspection_id=? AND account_id=?), -1),
                        ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT(inspection_id, account_id) DO UPDATE SET
                        state=excluded.state,
                        outcome_stage=excluded.outcome_stage,
                        failure_status=excluded.failure_status,
                        promo_types_json=excluded.promo_types_json,
                        no_promo=excluded.no_promo,
                        updated_at=excluded.updated_at""",
                    (
                        int(run["id"]),
                        acc_id,
                        int(run["id"]),
                        acc_id,
                        str(item_update.get("state") or "success"),
                        str(item_update.get("outcome_stage") or ""),
                        str(item_update.get("failure_status") or ""),
                        promo_json,
                        int(bool(item_update.get("no_promo"))),
                        now_iso(),
                    ),
                )
                return True

        @wraps(orig_list_inspections)
        def _list_account_inspections_enriched(
            limit: int = 50,
            offset: int = 0,
            *,
            mode: str | None = None,
        ) -> dict:
            clean_mode = validate_task_mode_filter(mode)
            norm_mode_sql = (
                "CASE "
                "WHEN COALESCE(NULLIF(CAST(json_extract(payload, '$.mode') AS TEXT), ''), 'inspection') = 'plan_check' "
                "THEN 'plan' "
                "ELSE COALESCE(NULLIF(CAST(json_extract(payload, '$.mode') AS TEXT), ''), 'inspection') "
                "END"
            )
            where_sql = ""
            where_params: list[Any] = []
            if clean_mode is not None:
                where_sql = f"WHERE {norm_mode_sql} = ?"
                where_params.append(clean_mode)

            with closing(d._inspection_conn()) as conn:
                conn.execute("BEGIN")
                rows = conn.execute(
                    f"""
                    SELECT payload FROM account_inspections
                    {where_sql}
                    ORDER BY
                        CASE WHEN status IN ('queued', 'running') THEN 0 ELSE 1 END ASC,
                        COALESCE(
                            NULLIF(CAST(json_extract(payload, '$.last_activity_at') AS TEXT), ''),
                            NULLIF(CAST(json_extract(payload, '$.created_at') AS TEXT), ''),
                            ''
                        ) DESC,
                        id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [*where_params, limit, offset],
                ).fetchall()
                active_row = conn.execute(
                    "SELECT payload FROM account_inspections WHERE status IN ('queued','running')"
                ).fetchone()
                mode_rows = conn.execute(
                    f"SELECT {norm_mode_sql} AS norm_mode, COUNT(*) AS cnt FROM account_inspections GROUP BY norm_mode"
                ).fetchall()
                mode_counts: dict[str, int] = {}
                unfiltered_total = 0
                for mr in mode_rows:
                    cnt = int(mr["cnt"] or 0)
                    if cnt <= 0:
                        continue
                    unfiltered_total += cnt
                    mkey = str(mr["norm_mode"] or "inspection")
                    mode_counts[mkey] = int(mode_counts.get(mkey, 0)) + cnt
                mode_counts["all"] = unfiltered_total
                total = unfiltered_total if clean_mode is None else int(mode_counts.get(clean_mode, 0))

                def public(payload):
                    return {k: v for k, v in json.loads(payload).items() if k != "account_ids"}

                items = [public(r[0]) for r in rows]
                active = public(active_row[0]) if active_row else None

                all_tasks = [*items, *([active] if isinstance(active, dict) else [])]
                fail_candidates = [
                    int(t["id"])
                    for t in all_tasks
                    if isinstance(t, dict) and t.get("failure_details_available") and t.get("id")
                ]
                pending_candidates = [
                    int(t["id"])
                    for t in all_tasks
                    if isinstance(t, dict) and t.get("items_tracked") and t.get("id")
                ]
                stats_map = _failure_stats_by_task(conn, fail_candidates) if fail_candidates else {}
                pending_map = _pending_counts_by_task(conn, pending_candidates) if pending_candidates else {}
                round_pending_map = _round_pending_counts_by_task(conn, all_tasks)

            for task in items:
                _attach_task_enrichments(task, stats_map, pending_map, round_pending_map)
            _attach_task_enrichments(active, stats_map, pending_map, round_pending_map)
            out: dict[str, Any] = dict(
                items=items,
                total=total,
                mode=clean_mode or "all",
                mode_counts=mode_counts,
                active=active,
            )
            if clean_mode is not None:
                out["unfiltered_total"] = unfiltered_total
            return out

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

                stats_map = _failure_stats_by_task(conn, [int(inspection_id)]) if details_available else {}
                raw = stats_map.get(int(inspection_id)) or {}
                deact_found = int(raw.get("deactivated_found", 0))
                category_counts: list[dict[str, Any]] = []
                if details_available:
                    if mode == "email_change":
                        category_counts = [
                            {"key": "cooldown_24h", "label": "24小时限制", "count": int(raw.get("ec_cooldown_24h", 0))},
                            {"key": "other", "label": "其他失败", "count": int(raw.get("ec_other", 0))},
                        ]
                        if deact_found > 0:
                            category_counts.append({"key": "deactivated", "label": "已废账号", "count": deact_found})
                    elif mode in ("plan", "plan_check"):
                        category_counts = [
                            {"key": "at_invalid", "label": "AT 失效", "count": int(raw.get("plan_at_invalid", 0))},
                        ]
                        at_ref = int(raw.get("at_refresh_failed", 0)) + int(raw.get("live_raw_failed", 0))
                        if at_ref > 0:
                            category_counts.append({"key": "at_refresh_failed", "label": "查AT失败", "count": at_ref})
                        category_counts.append({"key": "other", "label": "其他失败", "count": int(raw.get("plan_other", 0))})
                        if deact_found > 0:
                            category_counts.append({"key": "deactivated", "label": "已废账号", "count": deact_found})
                    elif mode == "quota":
                        category_counts = [
                            {"key": "at_invalid", "label": "AT 失效", "count": int(raw.get("quota_at_invalid", 0))},
                        ]
                        at_ref = int(raw.get("at_refresh_failed", 0)) + int(raw.get("live_raw_failed", 0))
                        if at_ref > 0:
                            category_counts.append({"key": "at_refresh_failed", "label": "查AT失败", "count": at_ref})
                        category_counts.append({"key": "other", "label": "其他失败", "count": int(raw.get("quota_other", 0))})
                        if deact_found > 0:
                            category_counts.append({"key": "deactivated", "label": "已废账号", "count": deact_found})
                    elif deact_found > 0:
                        category_counts = [
                            {"key": "deactivated", "label": "已废账号", "count": deact_found},
                        ]

                where = ["inspection_id=?"]
                params: list[Any] = [inspection_id]
                if clean_cat is not None:
                    if clean_cat == "deactivated":
                        where.append("status='deactivated'")
                    elif clean_cat == "at_refresh_failed":
                        if mode in ("plan", "plan_check", "quota"):
                            where.append("status IN ('at_refresh_failed','live_failed','failed','error','rejected')")
                        else:
                            where.append("status IN ('at_refresh_failed','live_failed')")
                    elif mode == "email_change":
                        cond = email_change_cooldown_sql("error")
                        where.append("status='email_change_failed'")
                        where.append(cond if clean_cat == "cooldown_24h" else f"NOT {cond}")
                    elif mode in ("plan", "plan_check"):
                        cond = plan_at_invalid_sql("error")
                        where.append("status IN ('plan_failed','plan_check_failed')")
                        where.append(cond if clean_cat == "at_invalid" else f"NOT {cond}")
                    elif mode == "quota":
                        cond = plan_at_invalid_sql("error")
                        where.append("status='quota_failed'")
                        where.append(cond if clean_cat == "at_invalid" else f"NOT {cond}")
                    else:
                        if clean_cat == "cooldown_24h":
                            where.append(f"status='email_change_failed' AND {email_change_cooldown_sql('error')}")
                        elif clean_cat == "at_invalid":
                            where.append(f"status IN ('plan_failed','plan_check_failed','quota_failed') AND {plan_at_invalid_sql('error')}")
                        else:
                            where.append(
                                f"((status='email_change_failed' AND NOT {email_change_cooldown_sql('error')}) "
                                f"OR (status IN ('plan_failed','plan_check_failed','quota_failed') AND NOT {plan_at_invalid_sql('error')}))"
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
                pending_map = _pending_counts_by_task(conn, [int(inspection_id)]) if run.get("items_tracked") else {}
                round_pending_map = _round_pending_counts_by_task(conn, [run])

            items: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                cat_key, cat_label = classify_failure(item.get("status"), item.get("error"), mode=mode or None)
                if cat_key:
                    item["failure_category"] = cat_key
                    item["failure_category_label"] = cat_label
                items.append(item)

            task_public = {k: v for k, v in run.items() if k != "account_ids"}
            _attach_task_enrichments(task_public, stats_map, pending_map, round_pending_map)

            return dict(
                task=task_public,
                items=items,
                total=total,
                unfiltered_total=unfiltered_total,
                category=clean_cat or "all",
                category_counts=category_counts,
                details_available=details_available,
                limit=limit,
                offset=offset,
            )

        @wraps(orig_recover_interrupted)
        def _recover_interrupted_with_ext(error: str = "WebUI 重启，账号任务已中断；统计保留已完成部分") -> int:
            with closing(d._inspection_conn()) as conn:
                if not conn.execute(
                    "SELECT 1 FROM account_inspections WHERE status IN ('queued','running') LIMIT 1"
                ).fetchone():
                    return 0
                with conn:
                    ensure_ext_schema(conn, db_module=d)
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    rows = conn.execute(
                        "SELECT payload FROM account_inspections WHERE status IN ('queued','running')"
                    ).fetchall()
                    ts = now_iso()
                    for row in rows:
                        run = json.loads(row[0])
                        run.update(status="interrupted", finished_at=ts, error=error)
                        if run.get("items_tracked"):
                            run["cancelled_count"] = count_pending_items(conn, int(run["id"]))
                        if isinstance(run.get("current_round"), dict):
                            cur = dict(run["current_round"])
                            cur["status"] = "interrupted"
                            if not cur.get("finished_at"):
                                cur["finished_at"] = ts
                            run["current_round"] = cur
                        conn.execute(
                            "UPDATE account_inspections SET status=?,payload=? WHERE id=?",
                            (run["status"], d._inspection_payload(run), run["id"]),
                        )
                    return len(rows)

        d._ensure_sqlite = _ensure_sqlite_with_ext
        d._inspection_selection_ids = _inspection_selection_ids_with_category
        d.create_account_inspection = _create_account_inspection_tracked
        d.save_account_inspection = _save_account_inspection_tracked
        d.list_account_inspections = _list_account_inspections_enriched
        d.list_account_inspection_failures = _list_account_inspection_failures_categorized
        d.recover_interrupted_account_inspections = _recover_interrupted_with_ext
        _INSTALLED_DB = True


def install_webui(app) -> None:
    """将原任务继续/重试/以查询 AT 继续的 WebUI 路由注册到 Flask app（幂等）。"""
    global _INSTALLED_WEBUI
    from flask import jsonify, request
    from core import account_inspection_continue_ext as cont_ext

    # 允许在多测例中多次调用 create_app(app) 注册路由，仅按 app 实例去重
    if getattr(app, "_account_inspection_ext_installed", False):
        return

    allowed_keys = {
        "action",
        "workers",
        "stage",
        "failure_category",
        "email_source",
        "skip_same_domain",
        "email_domains",
    }

    def _parse_continue_body(data):
        if not isinstance(data, dict):
            raise ValueError("请求体必须是有效的 JSON 对象")
        unknown = set(data) - allowed_keys
        if unknown:
            raise ValueError("请求含未知继续任务参数")
        return data

    @app.post("/api/accounts/inspections/<int:inspection_id>/continue/preview")
    def api_preview_continue_account_inspection(inspection_id):
        data = request.get_json(silent=True)
        try:
            opts = _parse_continue_body(data)
            result = cont_ext.preview_continue_inspection(inspection_id, **opts)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, **result})

    @app.post("/api/accounts/inspections/<int:inspection_id>/continue")
    def api_continue_account_inspection(inspection_id):
        data = request.get_json(silent=True)
        try:
            opts = _parse_continue_body(data)
            task, started = cont_ext.start_continue_inspection(inspection_id, **opts)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(
            {
                "ok": started,
                "task": task,
                "error": "" if started else "有未完成的账号任务，请查看进度并等待完成",
            }
        ), (202 if started else 409)

    # 包装 GET /api/accounts/inspections 以支持按任务类型 ?mode= 分类分页筛选（0 修改 webui/app.py）
    orig_list_view = app.view_functions.get("api_account_inspections")
    if callable(orig_list_view):
        from core import account_inspection_service as insp_service

        @wraps(orig_list_view)
        def api_account_inspections_filtered():
            raw_mode = request.args.get("mode")
            if raw_mode is None or str(raw_mode).strip() in ("", "all"):
                return orig_list_view()
            try:
                page = int(request.args.get("page", 1))
                if not 1 <= page <= 1 + (2**63 - 1) // 20:
                    raise ValueError("page 超出范围")
            except (ValueError, TypeError):
                return jsonify({"ok": False, "error": "page 必须为正整数且不能超出范围"}), 400
            try:
                clean_mode = validate_task_mode_filter(raw_mode)
                result = insp_service.list_inspections(limit=20, offset=(page - 1) * 20, mode=clean_mode)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            return jsonify({"ok": True, **result})

        app.view_functions["api_account_inspections"] = api_account_inspections_filtered

    app._account_inspection_ext_installed = True
    _INSTALLED_WEBUI = True
