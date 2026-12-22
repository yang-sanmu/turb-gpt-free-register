# -*- coding: utf-8 -*-
"""独立「一条龙」（提链 + 支付直充到账）通用编排与持久化服务。

特性：
  - 完全独立于上游提链队列与巡检队列，采用独立 SQLite 表（one_stop_runs / one_stop_items）；
  - 通过 core/one_stop_providers 渠道抽象支持后续扩展任意一条龙平台，当前内置 sboai_upi（Rolls-bao UPI v1/v2）；
  - 到账时只回写账号轻量字段（one_stop_status / one_stop_paid_at / one_stop_provider / one_stop_run_id），
    绝不伪造 current_plan_type=plus，确保「已开通套餐」筛选严格以实际查套餐结果为准；
  - 提供一键「已到账统一查套餐」「核对最新结果」「查活刷新失败 AT」「导出已到账账号」闭环能力。
"""
from __future__ import annotations

import atexit
import json
import logging
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from core import batch_extract_link_service, db, one_stop_providers, paid_date_filter_ext

logger = logging.getLogger(__name__)

_CONTROL_LOCK = threading.Lock()
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY_DBS: set[str] = set()
_BULK_CHUNK_SIZE = 500

_HISTORY_RETRY_SCOPES = frozenset({"history_failed", "history_skipped_canceled"})


@dataclass
class _RunControl:
    stop_event: threading.Event = field(default_factory=threading.Event)
    stop_requested: bool = False
    stop_mode: str = "local"
    shutting_down: bool = False
    finishing: bool = False
    thread: threading.Thread | None = None


_ACTIVE_CONTROLS: dict[int, _RunControl] = {}
_SYNCING_RUNS: set[int] = set()


def request_shutdown() -> int:
    """进程退出（如 Ctrl+C）时立即唤醒所有在途一条龙守护线程，避免阻塞解释器退出。"""
    with _CONTROL_LOCK:
        controls = list(_ACTIVE_CONTROLS.values())
        for ctrl in controls:
            ctrl.shutting_down = True
            ctrl.stop_requested = True
            ctrl.stop_event.set()
    return len(controls)


atexit.register(request_shutdown)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _now_sec() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _conn():
    db._ensure_sqlite()
    db_path = str(db._active_sqlite_path())
    conn = db._sqlite_conn()
    try:
        if db_path not in _SCHEMA_READY_DBS:
            with _SCHEMA_LOCK:
                if db_path not in _SCHEMA_READY_DBS:
                    _ensure_schema(conn)
                    _SCHEMA_READY_DBS.add(db_path)
    except Exception:
        conn.close()
        raise
    return conn


def _ensure_schema(conn) -> None:
    with conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS one_stop_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL,
                provider TEXT NOT NULL,
                payment_method TEXT NOT NULL,
                created_at TEXT NOT NULL,
                finished_at TEXT,
                payload TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_one_stop_active
               ON one_stop_runs(1)
               WHERE status IN ('queued', 'running')"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS one_stop_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                account_id INTEGER NOT NULL,
                email TEXT NOT NULL,
                status TEXT NOT NULL,
                stage TEXT DEFAULT '',
                remote_task_id TEXT DEFAULT '',
                paid_at TEXT DEFAULT '',
                message TEXT DEFAULT '',
                error TEXT DEFAULT '',
                failure_code TEXT DEFAULT '',
                detail_json TEXT DEFAULT '',
                updated_at TEXT NOT NULL,
                completed_at TEXT DEFAULT '',
                UNIQUE(run_id, account_id)
            )"""
        )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_one_stop_items_run_status
               ON one_stop_items(run_id, status, completed_at DESC, id DESC)"""
        )


def _reset_schema_cache() -> None:
    with _SCHEMA_LOCK:
        _SCHEMA_READY_DBS.clear()


def attach_public_account_fields(out: dict[str, Any], row: dict[str, Any]) -> None:
    """透出账号列表/详情需要的轻量一条龙状态字段（不含任何敏感密钥）。"""
    for key in (
        "one_stop_status",
        "one_stop_provider",
        "one_stop_paid_at",
        "one_stop_run_id",
        "one_stop_stage",
        "one_stop_message",
        "one_stop_error",
    ):
        val = row.get(key)
        if val is not None and val != "":
            out[key] = val


def current_provider_summary(*, provider_name: str | None = None, include_remote: bool = False) -> dict[str, Any]:
    provider = one_stop_providers.get_provider(provider_name) if provider_name else one_stop_providers.active_provider()
    summary = provider.public_summary()
    summary["providers"] = one_stop_providers.list_providers()
    if include_remote:
        if not summary.get("has_cdk", True):
            summary["remote_error"] = "尚未配置客户 CDK，请先在「系统配置 → 一条龙」填写并保存"
        else:
            try:
                remote = provider.query_remote_status(include_emails=False)
                summary.update(remote)
            except Exception as exc:
                summary["remote_error"] = str(exc)
    return summary


def _validate_request(
    *,
    archived: str | bool = "0",
    eligibility: str = "all",
    scope: str = "all",
    skip_succeeded: bool = True,
    account_ids: list[int] | None = None,
    filters: dict[str, str] | None = None,
    source_run_id: int | None = None,
    provider: str | None = None,
    provider_options: dict[str, Any] | None = None,
    auto_list: dict[str, Any] | None = None,
    require_provider_ready: bool = True,
) -> dict[str, Any]:
    if type(archived) is bool:
        archived = "only" if archived else "0"
    if not isinstance(archived, str) or archived not in ("0", "only", "all"):
        raise ValueError("归档范围必须为 0（未归档）、only（已归档）或 all（全部）")
    if not isinstance(eligibility, str) or eligibility not in ("all", "plus_trial"):
        raise ValueError("资格范围必须为 all（所有）或 plus_trial（仅可 Plus 试用）")
    if not isinstance(scope, str) or scope not in ("all", "filtered", "selected", "history_failed", "history_skipped_canceled"):
        raise ValueError("来源范围必须为 all / filtered / selected / history_failed / history_skipped_canceled")
    if not isinstance(skip_succeeded, bool):
        raise ValueError("skip_succeeded 必须为布尔值")

    prov = one_stop_providers.get_provider(provider) if provider else one_stop_providers.active_provider()

    clean_ids: list[int] | None = None
    if scope == "selected":
        if (
            not isinstance(account_ids, list)
            or not account_ids
            or len(account_ids) > 10000
            or any(type(i) is not int or not 0 < i <= 2**63 - 1 for i in account_ids)
        ):
            raise ValueError("已勾选账号必须是 1–10000 个有效账号 ID")
        clean_ids = list(dict.fromkeys(account_ids))
    elif account_ids is not None:
        raise ValueError("只有已勾选范围可以指定 account_ids")

    clean_filters: dict[str, str] | None = None
    if scope == "filtered":
        allowed = {
            "q", "plan", "codex_status", "totp_status", "otp_link_status",
            "sold_status", "listed_status", "date_from", "date_to",
            "paid_from", "paid_to", "email_suffix", "extract_link_status",
        }
        if not isinstance(filters, dict) or set(filters) - allowed or any(
            not isinstance(v, str) or len(v) > 500 for v in filters.values()
        ):
            raise ValueError("筛选条件无效")
        clean_filters = dict(filters)
    elif filters is not None:
        raise ValueError("只有当前筛选范围可以指定 filters")

    clean_source_run_id: int | None = None
    if scope in _HISTORY_RETRY_SCOPES:
        if type(source_run_id) is not int or not 0 < source_run_id <= 2**63 - 1:
            raise ValueError("来源一条龙任务 ID 无效")
        clean_source_run_id = source_run_id
    elif source_run_id is not None:
        raise ValueError("只有历史重试范围可以指定 source_run_id")

    resolved_provider_options: dict[str, Any] = {}
    if require_provider_ready:
        resolved_provider_options = prov.validate_run_options(provider_options)
    elif isinstance(provider_options, dict):
        try:
            resolved_provider_options = prov.validate_run_options(provider_options)
        except ValueError:
            resolved_provider_options = dict(provider_options)

    resolved_auto_list: dict[str, Any] | None = None
    if auto_list is not None:
        if not isinstance(auto_list, dict):
            raise ValueError("auto_list 配置必须是 JSON 对象")
        if bool(auto_list.get("enabled")):
            from core import batch_auto_list_ext
            from core.wzyp_client import WzypConfigError
            if require_provider_ready:
                try:
                    resolved_auto_list = batch_auto_list_ext.validate_auto_list_options(
                        auto_list, source_type=batch_auto_list_ext.SOURCE_ONE_STOP, require_configured=True,
                    )
                except WzypConfigError as exc:
                    raise ValueError(str(exc)) from exc
            else:
                try:
                    resolved_auto_list = batch_auto_list_ext.validate_auto_list_options(
                        auto_list, source_type=batch_auto_list_ext.SOURCE_ONE_STOP, require_configured=False,
                    )
                except Exception:
                    resolved_auto_list = dict(auto_list)

    return {
        "archived": archived,
        "eligibility": eligibility,
        "scope": scope,
        "skip_succeeded": skip_succeeded,
        "account_ids": clean_ids,
        "filters": clean_filters,
        "source_run_id": clean_source_run_id,
        "provider": prov.name,
        "provider_label": prov.label,
        "payment_method": prov.payment_method,
        "provider_options": resolved_provider_options,
        "auto_list": resolved_auto_list,
        "_provider_impl": prov,
    }


def _selection_where(
    conn,
    *,
    archived: str,
    eligibility: str,
    scope: str,
    account_ids: list[int] | None,
    filters: dict[str, str] | None,
    source_run_id: int | None,
) -> tuple[list[str], list[Any]]:
    live_expr = "lower(trim(COALESCE(json_extract(payload, '$.live_check_status'), '')))"
    where = [
        f"{live_expr} != 'deactivated'",
        "length(trim(COALESCE(CAST(json_extract(payload, '$.access_token') AS TEXT), ''))) > 0",
    ]
    params: list[Any] = []
    if eligibility == "plus_trial":
        clauses, values = db._account_filter_sql("plus_trial")
        where.extend(clauses)
        params.extend(values)
    if archived != "all":
        where.append("archived=?")
        params.append(int(archived == "only"))
    if scope == "selected":
        where.append("id IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(account_ids or []))
    elif scope == "filtered":
        flt = filters or {}
        clauses, values = db._account_filter_sql(flt.get("plan"), flt.get("codex_status"), flt.get("totp_status"))
        where.extend(clauses)
        params.extend(values)
        if flt.get("paid_from", "").strip() or flt.get("paid_to", "").strip():
            p_clauses, p_values = paid_date_filter_ext.paid_date_filter_sql(flt.get("paid_from"), flt.get("paid_to"))
            where.extend(p_clauses)
            params.extend(p_values)
        if flt.get("email_suffix", "").strip():
            from core import email_suffix_archive_ext
            s_clauses, s_values = email_suffix_archive_ext.email_suffix_filter_sql(flt.get("email_suffix"))
            where.extend(s_clauses)
            params.extend(s_values)
        if flt.get("extract_link_status", "").strip():
            from core import account_quick_filters_ext
            e_clauses, e_values = account_quick_filters_ext.extract_link_filter_sql(flt.get("extract_link_status"))
            where.extend(e_clauses)
            params.extend(e_values)
        if flt.get("otp_link_status", "").strip():
            from core import otp_gateway_ext
            o_clauses, o_values = otp_gateway_ext.otp_link_filter_sql(flt.get("otp_link_status"))
            where.extend(o_clauses)
            params.extend(o_values)
        if flt.get("sold_status", "").strip() or flt.get("listed_status", "").strip():
            from core import account_sale_status_ext
            if flt.get("sold_status", "").strip():
                sd_clauses, sd_values = account_sale_status_ext.sold_filter_sql(flt.get("sold_status"))
                where.extend(sd_clauses)
                params.extend(sd_values)
            if flt.get("listed_status", "").strip():
                ls_clauses, ls_values = account_sale_status_ext.listed_filter_sql(flt.get("listed_status"))
                where.extend(ls_clauses)
                params.extend(ls_values)
        if flt.get("q", "").strip():
            where.append("lower(payload) LIKE ?")
            params.append("%" + flt["q"].strip().lower() + "%")
        for key, op, suffix in (("date_from", ">=", "T00:00:00"), ("date_to", "<=", "T23:59:59.999999")):
            value = flt.get(key)
            if value:
                where.append(f"created_at {op} ?")
                params.append(value + (suffix if len(value) == 10 else ""))
    elif scope in _HISTORY_RETRY_SCOPES:
        src = conn.execute("SELECT status FROM one_stop_runs WHERE id=?", (source_run_id,)).fetchone()
        if src is None:
            raise ValueError("来源一条龙任务不存在")
        if src["status"] in ("queued", "running"):
            raise ValueError("来源一条龙任务尚未结束，请等待完成后再重试")
        status_cond = (
            "oi.status IN ('skipped', 'canceled')"
            if scope == "history_skipped_canceled"
            else "oi.status = 'failed'"
        )
        where.append(
            f"""EXISTS (
                SELECT 1 FROM one_stop_items oi
                WHERE oi.run_id=?
                  AND oi.account_id=accounts.id
                  AND {status_cond}
            )"""
        )
        params.append(source_run_id)
    return where, params


def _select_accounts(conn, spec: dict[str, Any]) -> tuple[list[tuple[int, str]], int, int, int]:
    skip_succ = bool(spec["skip_succeeded"]) or spec["scope"] in _HISTORY_RETRY_SCOPES
    where_base, params_base = _selection_where(
        conn,
        archived=spec["archived"],
        eligibility=spec["eligibility"],
        scope=spec["scope"],
        account_ids=spec["account_ids"],
        filters=spec["filters"],
        source_run_id=spec["source_run_id"],
    )
    sub_sql = batch_extract_link_service._subscribed_sql()
    os_expr = "lower(trim(COALESCE(json_extract(payload, '$.one_stop_status'), '')))"
    os_paid_expr = "trim(COALESCE(CAST(json_extract(payload, '$.one_stop_paid_at') AS TEXT), ''))"
    ext_expr = "lower(trim(COALESCE(json_extract(payload, '$.extract_link_status'), '')))"
    rows = conn.execute(
        f"""SELECT id, email, ({sub_sql}) AS is_sub, ({os_expr}) AS os_st,
                   ({os_paid_expr}) AS os_paid_at, ({ext_expr}) AS ext_st
            FROM accounts
            WHERE """ + " AND ".join(where_base) + " ORDER BY id DESC",
        params_base,
    ).fetchall()
    selected: list[tuple[int, str]] = []
    skipped_subscribed_count = 0
    busy_excluded_count = 0
    skipped_succeeded_count = 0
    for r in rows:
        if r["is_sub"]:
            skipped_subscribed_count += 1
            continue
        os_st = str(r["os_st"] or "")
        ext_st = str(r["ext_st"] or "")
        if os_st in ("queued", "running", "result_unknown") or ext_st in ("queued", "running"):
            busy_excluded_count += 1
            continue
        if skip_succ and (os_st == "succeeded" or bool(r["os_paid_at"])):
            skipped_succeeded_count += 1
            continue
        selected.append((int(r["id"]), str(r["email"] or "")))
    return selected, skipped_succeeded_count, busy_excluded_count, skipped_subscribed_count


def preview_run(**options) -> dict[str, Any]:
    spec = _validate_request(**options, require_provider_ready=False)
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        selected, skipped_succeeded_count, busy_excluded_count, skipped_subscribed_count = _select_accounts(conn, spec)
    return {
        "total_count": len(selected),
        "skipped_subscribed_count": skipped_subscribed_count,
        "skipped_succeeded_count": skipped_succeeded_count,
        "busy_excluded_count": busy_excluded_count,
        "provider": spec["provider"],
        "provider_label": spec["provider_label"],
        "payment_method": spec["payment_method"],
    }


def _recompute_counts_locked(conn, run_id: int) -> dict[str, int]:
    counts = {
        "pending_count": 0,
        "queued_count": 0,
        "running_count": 0,
        "succeeded_count": 0,
        "failed_count": 0,
        "skipped_count": 0,
        "canceled_count": 0,
        "abandoned_count": 0,
        "unknown_count": 0,
    }
    status_map = {
        "pending": "pending_count",
        "queued": "queued_count",
        "running": "running_count",
        "succeeded": "succeeded_count",
        "failed": "failed_count",
        "skipped": "skipped_count",
        "canceled": "canceled_count",
        "result_unknown": "unknown_count",
    }
    for row in conn.execute(
        """SELECT status,
                  COUNT(*) AS cnt,
                  SUM(CASE WHEN status='canceled' AND stage='abandoned_unknown' THEN 1 ELSE 0 END) AS ab_cnt
           FROM one_stop_items WHERE run_id=? GROUP BY status""",
        (run_id,),
    ):
        key = status_map.get(str(row["status"] or ""))
        if key:
            counts[key] += int(row["cnt"] or 0)
        counts["abandoned_count"] += int(row["ab_cnt"] or 0)
    counts["processed_count"] = (
        counts["succeeded_count"]
        + counts["failed_count"]
        + counts["skipped_count"]
        + counts["canceled_count"]
        + counts["unknown_count"]
    )
    counts["active_count"] = counts["queued_count"] + counts["running_count"]
    return counts


def _update_run_payload(run_id: int, *, status: str | None = None, finished_at: str | None = None, **patch) -> dict | None:
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status, payload FROM one_stop_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload"])
        payload.update(_recompute_counts_locked(conn, run_id))
        payload.update(patch)
        new_status = status if status is not None else row["status"]
        payload["status"] = new_status
        if finished_at is not None:
            payload["finished_at"] = finished_at
        conn.execute(
            "UPDATE one_stop_runs SET status=?, finished_at=COALESCE(?, finished_at), payload=? WHERE id=?",
            (new_status, finished_at, json.dumps(payload, ensure_ascii=False), run_id),
        )
        return payload


def _update_item(
    run_id: int,
    account_id: int,
    *,
    status: str,
    stage: str | None = None,
    remote_task_id: str | None = None,
    paid_at: str | None = None,
    message: str | None = None,
    error: str | None = None,
    failure_code: str | None = None,
    detail: dict[str, Any] | None = None,
    completed: bool = False,
) -> bool:
    now = _now_iso()
    sets = ["status=?", "updated_at=?"]
    params: list[Any] = [status, now]
    optional_cols = {
        "stage": stage,
        "remote_task_id": remote_task_id,
        "paid_at": paid_at,
        "message": message,
        "error": error,
        "failure_code": failure_code,
        "detail_json": json.dumps(detail, ensure_ascii=False) if detail is not None else None,
    }
    for col, val in optional_cols.items():
        if val is not None:
            sets.append(f"{col}=?")
            params.append(val)
    if completed:
        sets.append("completed_at=?")
        params.append(now)

    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            f"UPDATE one_stop_items SET {', '.join(sets)} WHERE run_id=? AND account_id=?",
            [*params, run_id, account_id],
        )
        updated = int(cur.rowcount or 0) > 0
        if updated:
            row = conn.execute("SELECT status, payload FROM one_stop_runs WHERE id=?", (run_id,)).fetchone()
            if row is not None:
                payload = json.loads(row["payload"])
                payload.update(_recompute_counts_locked(conn, run_id))
                conn.execute(
                    "UPDATE one_stop_runs SET payload=? WHERE id=?",
                    (json.dumps(payload, ensure_ascii=False), run_id),
                )
        return updated


def _bulk_update_items(
    run_id: int,
    account_ids: list[int],
    *,
    status: str,
    stage: str | None = None,
    remote_task_id: str | None = None,
    message: str | None = None,
    error: str | None = None,
    failure_code: str | None = None,
    completed: bool = False,
) -> int:
    """批量更新 one_stop_items 并仅在末尾重算一次汇总计数，避免大批量逐条扫描与事务提交。"""
    clean_ids = list(dict.fromkeys(int(x) for x in (account_ids or []) if int(x or 0) > 0))
    if not clean_ids:
        return 0
    now = _now_iso()
    sets = ["status=?", "updated_at=?"]
    params: list[Any] = [status, now]
    for col, val in (
        ("stage", stage),
        ("remote_task_id", remote_task_id),
        ("message", message),
        ("error", error),
        ("failure_code", failure_code),
    ):
        if val is not None:
            sets.append(f"{col}=?")
            params.append(val)
    if completed:
        sets.append("completed_at=?")
        params.append(now)

    total_updated = 0
    set_sql = ", ".join(sets)
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for i in range(0, len(clean_ids), _BULK_CHUNK_SIZE):
            part = clean_ids[i:i + _BULK_CHUNK_SIZE]
            cur = conn.execute(
                f"UPDATE one_stop_items SET {set_sql} WHERE run_id=? AND account_id IN (SELECT value FROM json_each(?))",
                [*params, int(run_id), json.dumps(part)],
            )
            total_updated += int(cur.rowcount or 0)
        if total_updated > 0:
            row = conn.execute("SELECT payload FROM one_stop_runs WHERE id=?", (int(run_id),)).fetchone()
            if row is not None:
                payload = json.loads(row["payload"])
                payload.update(_recompute_counts_locked(conn, int(run_id)))
                conn.execute(
                    "UPDATE one_stop_runs SET payload=? WHERE id=?",
                    (json.dumps(payload, ensure_ascii=False), int(run_id)),
                )
    return total_updated


def _apply_account_one_stop_fields(
    row: dict[str, Any],
    *,
    run_id: int,
    provider: str,
    status: str,
    stage: str = "",
    paid_at: str | None = None,
    message: str = "",
    error: str | None = None,
    protect_other_succeeded: bool = True,
    now: str | None = None,
) -> bool:
    cur_st = str(row.get("one_stop_status") or "").strip().lower()
    cur_rid = row.get("one_stop_run_id")
    if protect_other_succeeded and status != "succeeded" and cur_st == "succeeded" and cur_rid not in (None, run_id):
        return False
    ts = now or _now_sec()
    row["one_stop_status"] = status
    if provider:
        row["one_stop_provider"] = provider
    row["one_stop_run_id"] = int(run_id)
    if stage:
        row["one_stop_stage"] = stage
    if message:
        row["one_stop_message"] = message[:300]
    if status == "succeeded":
        eff_paid_at = str(paid_at or ts).strip() or ts
        # 同一批次内保留首次确认的精确到账时间；新批次到账则刷新为最新实际到账时间
        if not (cur_st == "succeeded" and cur_rid == run_id and row.get("one_stop_paid_at")):
            row["one_stop_paid_at"] = eff_paid_at
        row["one_stop_completed_at"] = eff_paid_at
        row["one_stop_error"] = None
    elif status in ("failed", "canceled", "result_unknown", "stopped"):
        row["one_stop_completed_at"] = ts
        row["one_stop_error"] = str(error or message)[:500] if (error or message) else None
    elif status in ("queued", "running"):
        row["one_stop_started_at"] = row.get("one_stop_started_at") or ts
        row["one_stop_error"] = None
    row["updated_at"] = ts
    return True


def _update_account_one_stop(
    account_id: int,
    *,
    run_id: int,
    provider: str,
    status: str,
    stage: str = "",
    paid_at: str | None = None,
    message: str = "",
    error: str | None = None,
    protect_other_succeeded: bool = True,
) -> bool:
    """原子回写账号轻量一条龙字段，绝不篡改 current_plan_type / plan_type。"""
    try:
        with db._LOCK, db._account_for_update(account_id) as row:
            if row is None:
                return False
            return _apply_account_one_stop_fields(
                row,
                run_id=run_id,
                provider=provider,
                status=status,
                stage=stage,
                paid_at=paid_at,
                message=message,
                error=error,
                protect_other_succeeded=protect_other_succeeded,
            )
    except Exception:
        logger.exception("[一条龙] 回写账号状态异常 account_id=%s", account_id)
        return False


def _bulk_update_accounts_one_stop(
    account_ids: list[int],
    *,
    run_id: int,
    provider: str,
    status: str,
    stage: str = "",
    message: str = "",
    error: str | None = None,
    protect_other_succeeded: bool = True,
    only_if_status: set[str] | frozenset[str] | None = None,
) -> int:
    """复用单连接按 500 条分批回写 accounts 轻量一条龙字段，避免大库数千次开关连接与事务提交。"""
    clean_ids = list(dict.fromkeys(int(x) for x in (account_ids or []) if int(x or 0) > 0))
    if not clean_ids:
        return 0
    db._ensure_sqlite()
    ts = _now_sec()
    updated = 0
    try:
        with closing(db._sqlite_conn()) as conn:
            for i in range(0, len(clean_ids), _BULK_CHUNK_SIZE):
                part = clean_ids[i:i + _BULK_CHUNK_SIZE]
                with db._LOCK:
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        fetched = conn.execute(
                            "SELECT id, payload FROM accounts WHERE id IN (SELECT value FROM json_each(?))",
                            (json.dumps(part),),
                        ).fetchall()
                        batch_params: list[tuple[Any, ...]] = []
                        for rec in fetched:
                            raw_payload = rec["payload"]
                            if not raw_payload:
                                continue
                            try:
                                row = json.loads(raw_payload)
                            except Exception:
                                continue
                            if not isinstance(row, dict):
                                continue
                            row.setdefault("id", int(rec["id"]))
                            if only_if_status is not None:
                                cur_st = str(row.get("one_stop_status") or "").strip().lower()
                                if row.get("one_stop_run_id") != int(run_id) or cur_st not in only_if_status:
                                    continue
                            changed = _apply_account_one_stop_fields(
                                row,
                                run_id=run_id,
                                provider=provider,
                                status=status,
                                stage=stage,
                                message=message,
                                error=error,
                                protect_other_succeeded=protect_other_succeeded,
                                now=ts,
                            )
                            if not changed:
                                continue
                            new_copy_line = db._account_line(row)
                            if row.get("copy_line") != new_copy_line:
                                row["copy_line"] = new_copy_line
                            batch_params.append((
                                str(row.get("email") or ""),
                                str(row.get("status") or ""),
                                int(bool(row.get("archived"))),
                                str(row.get("created_at") or row.get("imported_at") or ""),
                                str(row.get("updated_at") or ""),
                                json.dumps(row, ensure_ascii=False),
                                int(rec["id"]),
                            ))
                        if batch_params:
                            conn.executemany(
                                "UPDATE accounts SET email=?,status=?,archived=?,created_at=?,updated_at=?,payload=? WHERE id=?",
                                batch_params,
                            )
                            updated += len(batch_params)
    except Exception:
        logger.exception("[一条龙] 批量回写账号状态异常 run_id=%s count=%s", run_id, len(clean_ids))
    return updated


def _claim_account_for_run(
    account_id: int,
    *,
    run_id: int,
    provider: str,
    skip_succeeded: bool,
) -> tuple[str, dict[str, Any] | None, str]:
    with db._LOCK, db._account_for_update(account_id) as row:
        if row is None:
            return "skipped", None, "账号已被删除"
        if str(row.get("live_check_status") or "").strip().lower() == "deactivated":
            return "skipped", dict(row), "账号已废，自动跳过"
        subscribed_plan = batch_extract_link_service._subscribed_plan_label(row)
        if subscribed_plan is not None:
            reason = (
                f"账号已开通套餐（{subscribed_plan}），自动跳过"
                if subscribed_plan
                else "账号已开通套餐，自动跳过"
            )
            return "skipped", dict(row), reason
        token = str(row.get("access_token") or "").strip()
        if not token:
            return "missing_token", dict(row), "缺少 access_token"
        os_st = str(row.get("one_stop_status") or "").strip().lower()
        if os_st in ("queued", "running"):
            return "skipped", dict(row), "该账号正在其他一条龙任务中"
        if os_st == "result_unknown":
            return "skipped", dict(row), "该账号存在待核对的一条龙任务，请先核对结果"
        if skip_succeeded and (os_st == "succeeded" or str(row.get("one_stop_paid_at") or "").strip()):
            return "skipped", dict(row), "该账号已有了一条龙到账记录，自动跳过"
        ext_st = str(row.get("extract_link_status") or "").strip().lower()
        if ext_st in ("queued", "running"):
            return "skipped", dict(row), "该账号正在提链任务中"

        now = _now_sec()
        row["one_stop_status"] = "queued"
        row["one_stop_provider"] = provider
        row["one_stop_run_id"] = int(run_id)
        row["one_stop_stage"] = "queued"
        row["one_stop_started_at"] = now
        row["one_stop_error"] = None
        row["one_stop_message"] = "已加入一条龙批次"
        row["updated_at"] = now
        return "claimed", dict(row), ""


class _RunContextImpl:
    def __init__(
        self,
        *,
        run_id: int,
        provider_name: str,
        items: list[dict[str, Any]],
        options: dict[str, Any],
        provider_options: dict[str, Any],
        control: _RunControl | None = None,
    ):
        self.run_id = int(run_id)
        self.provider_name = provider_name
        self.items = items
        self.options = options
        self.provider_options = provider_options
        self._control = control
        self._skip_succeeded = bool(options.get("skip_succeeded", True)) or options.get("scope") in _HISTORY_RETRY_SCOPES

    def is_stop_requested(self) -> bool:
        if self._control is None:
            return False
        with _CONTROL_LOCK:
            return self._control.stop_requested

    def get_stop_mode(self) -> str:
        if self._control is None:
            return "local"
        with _CONTROL_LOCK:
            return str(self._control.stop_mode or "local")

    def is_shutting_down(self) -> bool:
        if self._control is None:
            return False
        with _CONTROL_LOCK:
            return self._control.shutting_down

    def wait_interruptible(self, seconds: float) -> bool:
        if self._control is None:
            time.sleep(max(0.0, seconds))
            return False
        end = time.monotonic() + max(0.0, seconds)
        while True:
            if self._control.stop_event.is_set():
                return True
            rem = end - time.monotonic()
            if rem <= 0:
                return False
            self._control.stop_event.wait(min(0.5, rem))

    def load_checkpoint(self) -> dict[str, Any]:
        with closing(_conn()) as conn:
            row = conn.execute("SELECT payload FROM one_stop_runs WHERE id=?", (self.run_id,)).fetchone()
        if row is None:
            return {}
        payload = json.loads(row["payload"])
        cp = payload.get("checkpoint")
        return dict(cp) if isinstance(cp, dict) else {}

    def save_checkpoint(self, checkpoint: dict[str, Any]) -> None:
        _update_run_payload(self.run_id, checkpoint=checkpoint)

    def get_run_meta(self) -> dict[str, Any]:
        with closing(_conn()) as conn:
            row = conn.execute("SELECT status, payload FROM one_stop_runs WHERE id=?", (self.run_id,)).fetchone()
        if row is None:
            return {}
        payload = json.loads(row["payload"])
        return {
            "status": str(row["status"] or ""),
            "error": str(payload.get("error") or ""),
            "remote_summary": payload.get("remote_summary") if isinstance(payload.get("remote_summary"), dict) else {},
            "remote_balance": payload.get("remote_balance") if isinstance(payload.get("remote_balance"), dict) else {},
            "import_stats": payload.get("import_stats") if isinstance(payload.get("import_stats"), dict) else {},
            "import_warnings": payload.get("import_warnings") if isinstance(payload.get("import_warnings"), list) else [],
        }

    def update_remote_snapshot(
        self,
        *,
        remote_balance: dict[str, Any] | None = None,
        remote_summary: dict[str, Any] | None = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        patch: dict[str, Any] = {}
        if remote_balance is not None:
            patch["remote_balance"] = remote_balance
        if remote_summary is not None:
            patch["remote_summary"] = remote_summary
        if error is not None:
            patch["error"] = str(error)[:500]
        if extra:
            patch.update(extra)
        if patch:
            _update_run_payload(self.run_id, **patch)

    def claim_account(self, account_id: int) -> tuple[str, dict[str, Any] | None, str]:
        return _claim_account_for_run(
            account_id,
            run_id=self.run_id,
            provider=self.provider_name,
            skip_succeeded=self._skip_succeeded,
        )

    def release_item_to_pending(self, account_id: int, message: str = "等待下一分片导入") -> None:
        """将刚占位但本分片因体积上限未纳入的账号干净退回 pending，不残留脏状态。"""
        try:
            with db._LOCK, db._account_for_update(account_id) as row:
                if row is not None and row.get("one_stop_run_id") == self.run_id and row.get("one_stop_status") == "queued":
                    row["one_stop_status"] = None
                    row["one_stop_stage"] = None
                    row["one_stop_run_id"] = None
                    row["one_stop_message"] = None
                    row["one_stop_error"] = None
                    row["updated_at"] = _now_sec()
        except Exception:
            logger.exception("[一条龙] 释放分片溢出占位异常 account_id=%s", account_id)
        now = _now_iso()
        with closing(_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE one_stop_items
                   SET status='pending', stage='pending', message=?, error='', failure_code='',
                       completed_at='', updated_at=?
                   WHERE run_id=? AND account_id=?""",
                (str(message or "等待下一分片导入")[:300], now, self.run_id, account_id),
            )
            row = conn.execute("SELECT payload FROM one_stop_runs WHERE id=?", (self.run_id,)).fetchone()
            if row is not None:
                payload = json.loads(row["payload"])
                payload.update(_recompute_counts_locked(conn, self.run_id))
                conn.execute(
                    "UPDATE one_stop_runs SET payload=? WHERE id=?",
                    (json.dumps(payload, ensure_ascii=False), self.run_id),
                )

    def mark_item_progress(
        self,
        account_id: int,
        *,
        status: str = "running",
        stage: str = "",
        remote_task_id: str | None = None,
        message: str = "",
    ) -> None:
        _update_account_one_stop(
            account_id,
            run_id=self.run_id,
            provider=self.provider_name,
            status=status,
            stage=stage,
            message=message,
        )
        _update_item(
            self.run_id,
            account_id,
            status=status,
            stage=stage,
            remote_task_id=remote_task_id,
            message=message[:300],
        )

    def mark_item_succeeded(
        self,
        account_id: int,
        *,
        paid_at: str | None = None,
        remote_task_id: str | None = None,
        message: str = "一条龙已到账（待手动查套餐确认）",
        detail: dict[str, Any] | None = None,
    ) -> bool:
        eff_paid_at = str(paid_at or _now_sec()).strip() or _now_sec()
        with closing(_conn()) as conn:
            existing = conn.execute(
                "SELECT status, paid_at FROM one_stop_items WHERE run_id=? AND account_id=?",
                (self.run_id, account_id),
            ).fetchone()
        if existing is not None and str(existing["status"] or "") == "succeeded":
            return False
        final_paid_at = (str(existing["paid_at"] or "").strip() if existing is not None else "") or eff_paid_at
        _update_account_one_stop(
            account_id,
            run_id=self.run_id,
            provider=self.provider_name,
            status="succeeded",
            stage="succeeded",
            paid_at=final_paid_at,
            message=message,
            protect_other_succeeded=False,
        )
        updated = _update_item(
            self.run_id,
            account_id,
            status="succeeded",
            stage="succeeded",
            remote_task_id=remote_task_id,
            paid_at=final_paid_at,
            message=message[:300],
            error="",
            detail=detail,
            completed=True,
        )
        if updated:
            try:
                from core import batch_auto_list_ext
                batch_auto_list_ext.on_one_stop_item_succeeded(self.run_id, account_id)
            except Exception:
                logger.exception("[一条龙] 触发自动上架小铺钩子异常 run_id=%s account_id=%s", self.run_id, account_id)
        return updated

    def mark_item_failed(
        self,
        account_id: int,
        error: str,
        *,
        stage: str = "",
        failure_code: str = "",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> None:
        err_text = str(error or "一条龙失败")[:1000]
        if update_account:
            _update_account_one_stop(
                account_id,
                run_id=self.run_id,
                provider=self.provider_name,
                status="failed",
                stage=stage or "failed",
                message=err_text[:300],
                error=err_text[:500],
            )
        _update_item(
            self.run_id,
            account_id,
            status="failed",
            stage=stage or "failed",
            remote_task_id=remote_task_id,
            message=err_text[:300],
            error=err_text,
            failure_code=failure_code[:80],
            completed=True,
        )

    def mark_item_skipped(
        self,
        account_id: int,
        message: str,
        *,
        stage: str = "skipped",
        remote_task_id: str | None = None,
    ) -> None:
        msg = str(message or "已跳过")[:500]
        # 若此前占位过（如远端重复跳过），恢复账号 one_stop_status 不留脏 queued 状态
        try:
            with db._LOCK, db._account_for_update(account_id) as row:
                if row is not None and row.get("one_stop_run_id") == self.run_id and row.get("one_stop_status") in ("queued", "running"):
                    row["one_stop_status"] = "skipped"
                    row["one_stop_stage"] = stage
                    row["one_stop_message"] = msg[:300]
                    row["updated_at"] = _now_sec()
        except Exception:
            pass
        _update_item(
            self.run_id,
            account_id,
            status="skipped",
            stage=stage,
            remote_task_id=remote_task_id,
            message=msg[:300],
            completed=True,
        )

    def mark_item_canceled(
        self,
        account_id: int,
        message: str,
        *,
        stage: str = "canceled",
        failure_code: str = "CANCELED",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> None:
        msg = str(message or "已取消")[:1000]
        if update_account:
            _update_account_one_stop(
                account_id,
                run_id=self.run_id,
                provider=self.provider_name,
                status="stopped",
                stage=stage,
                message=msg[:300],
                error=msg[:500],
            )
        _update_item(
            self.run_id,
            account_id,
            status="canceled",
            stage=stage,
            remote_task_id=remote_task_id,
            message=msg[:300],
            error=msg,
            failure_code=failure_code[:80],
            completed=True,
        )

    def mark_item_unknown(
        self,
        account_id: int,
        message: str,
        *,
        stage: str = "unknown",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> None:
        msg = str(message or "结果待核对，请点击「核对最新结果」")[:1000]
        if update_account:
            _update_account_one_stop(
                account_id,
                run_id=self.run_id,
                provider=self.provider_name,
                status="result_unknown",
                stage=stage,
                message=msg[:300],
                error=msg[:500],
            )
        _update_item(
            self.run_id,
            account_id,
            status="result_unknown",
            stage=stage,
            remote_task_id=remote_task_id,
            message=msg[:300],
            error=msg,
            completed=True,
        )

    def mark_items_progress(
        self,
        account_ids: list[int],
        *,
        status: str = "running",
        stage: str = "",
        remote_task_id: str | None = None,
        message: str = "",
    ) -> int:
        _bulk_update_accounts_one_stop(
            account_ids,
            run_id=self.run_id,
            provider=self.provider_name,
            status=status,
            stage=stage,
            message=message,
        )
        return _bulk_update_items(
            self.run_id,
            account_ids,
            status=status,
            stage=stage,
            remote_task_id=remote_task_id,
            message=message[:300],
        )

    def mark_items_failed(
        self,
        account_ids: list[int],
        error: str,
        *,
        stage: str = "",
        failure_code: str = "",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> int:
        err_text = str(error or "一条龙失败")[:1000]
        if update_account:
            _bulk_update_accounts_one_stop(
                account_ids,
                run_id=self.run_id,
                provider=self.provider_name,
                status="failed",
                stage=stage or "failed",
                message=err_text[:300],
                error=err_text[:500],
            )
        return _bulk_update_items(
            self.run_id,
            account_ids,
            status="failed",
            stage=stage or "failed",
            remote_task_id=remote_task_id,
            message=err_text[:300],
            error=err_text,
            failure_code=failure_code[:80],
            completed=True,
        )

    def mark_items_canceled(
        self,
        account_ids: list[int],
        message: str,
        *,
        stage: str = "canceled",
        failure_code: str = "CANCELED",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> int:
        msg = str(message or "已取消")[:1000]
        if update_account:
            _bulk_update_accounts_one_stop(
                account_ids,
                run_id=self.run_id,
                provider=self.provider_name,
                status="stopped",
                stage=stage,
                message=msg[:300],
                error=msg[:500],
            )
        return _bulk_update_items(
            self.run_id,
            account_ids,
            status="canceled",
            stage=stage,
            remote_task_id=remote_task_id,
            message=msg[:300],
            error=msg,
            failure_code=failure_code[:80],
            completed=True,
        )

    def mark_items_unknown(
        self,
        account_ids: list[int],
        message: str,
        *,
        stage: str = "unknown",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> int:
        msg = str(message or "结果待核对，请点击「核对最新结果」")[:1000]
        if update_account:
            _bulk_update_accounts_one_stop(
                account_ids,
                run_id=self.run_id,
                provider=self.provider_name,
                status="result_unknown",
                stage=stage,
                message=msg[:300],
                error=msg[:500],
            )
        return _bulk_update_items(
            self.run_id,
            account_ids,
            status="result_unknown",
            stage=stage,
            remote_task_id=remote_task_id,
            message=msg[:300],
            error=msg,
            completed=True,
        )

    def cancel_remaining_pending(self, reason: str) -> int:
        return _cancel_remaining_pending_items(self.run_id, reason)

    def list_run_items(self) -> list[dict[str, Any]]:
        with closing(_conn()) as conn:
            rows = conn.execute(
                """SELECT id, run_id, account_id, email, status, stage, remote_task_id,
                          paid_at, message, error, failure_code, updated_at, completed_at
                   FROM one_stop_items
                   WHERE run_id=?
                   ORDER BY id ASC""",
                (self.run_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def _cancel_remaining_pending_items(run_id: int, reason: str = "用户已停止排队") -> int:
    now = _now_iso()
    pending_ids: list[int] = []
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        pending_ids = [
            int(r["account_id"])
            for r in conn.execute(
                "SELECT account_id FROM one_stop_items WHERE run_id=? AND status='pending'",
                (run_id,),
            ).fetchall()
        ]
        cur = conn.execute(
            """UPDATE one_stop_items
               SET status='canceled', stage='canceled', message=?, updated_at=?, completed_at=?
               WHERE run_id=? AND status='pending'""",
            (reason[:300], now, now, run_id),
        )
        row = conn.execute("SELECT payload FROM one_stop_runs WHERE id=?", (run_id,)).fetchone()
        if row is not None:
            payload = json.loads(row["payload"])
            payload.update(_recompute_counts_locked(conn, run_id))
            conn.execute(
                "UPDATE one_stop_runs SET payload=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), run_id),
            )
        canceled = int(cur.rowcount or 0)
    # 防御性释放：若账号表存在属于本 run 的残留 queued 占位，批量解除避免锁死账号
    if pending_ids:
        _bulk_update_accounts_one_stop(
            pending_ids,
            run_id=run_id,
            provider="",
            status="stopped",
            stage="canceled",
            message=reason[:300],
            only_if_status={"queued"},
        )
    return canceled


def _finalize_orphaned_inflight_items(run_id: int, provider: str, reason: str) -> int:
    """异常退出兜底：把仍停留在 queued/running 的明细与账号统一收口为 result_unknown，防止永久锁死账号。"""
    now = _now_iso()
    orphan_ids: list[int] = []
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        orphan_ids = [
            int(r["account_id"])
            for r in conn.execute(
                "SELECT account_id FROM one_stop_items WHERE run_id=? AND status IN ('queued', 'running')",
                (run_id,),
            ).fetchall()
        ]
        if not orphan_ids:
            return 0
        conn.execute(
            """UPDATE one_stop_items
               SET status='result_unknown', stage='aborted', message=?, error=?, updated_at=?, completed_at=?
               WHERE run_id=? AND status IN ('queued', 'running')""",
            (reason[:300], reason[:1000], now, now, run_id),
        )
        row = conn.execute("SELECT payload FROM one_stop_runs WHERE id=?", (run_id,)).fetchone()
        if row is not None:
            payload = json.loads(row["payload"])
            payload.update(_recompute_counts_locked(conn, run_id))
            conn.execute(
                "UPDATE one_stop_runs SET payload=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), run_id),
            )
    _bulk_update_accounts_one_stop(
        orphan_ids,
        run_id=run_id,
        provider=provider,
        status="result_unknown",
        stage="aborted",
        message=reason,
        error=reason,
    )
    return len(orphan_ids)


def _execute_run(
    run_id: int,
    items: list[dict[str, Any]],
    spec: dict[str, Any],
    control: _RunControl,
    *,
    resume: bool = False,
) -> None:
    final_status = "completed"
    run_error = ""
    prov = spec["_provider_impl"]
    ctx = _RunContextImpl(
        run_id=run_id,
        provider_name=prov.name,
        items=items,
        options=spec,
        provider_options=spec["provider_options"],
        control=control,
    )
    try:
        _update_run_payload(run_id, status="running")
        if resume:
            final_status = prov.resume_run(ctx) or "completed"
        else:
            final_status = prov.execute_run(ctx) or "completed"
    except Exception as exc:
        with _CONTROL_LOCK:
            if control.shutting_down:
                return
        logger.exception("[一条龙] 任务 #%s 执行异常 provider=%s", run_id, prov.name)
        final_status = "failed"
        run_error = f"{type(exc).__name__}: {exc}"[:500]
        _cancel_remaining_pending_items(run_id, f"任务异常终止：{run_error}")
        _finalize_orphaned_inflight_items(run_id, prov.name, f"任务异常中断，请点击「核对最新结果」确认远端状态：{run_error}")
    finally:
        with _CONTROL_LOCK:
            control.finishing = True
            shutting_down = control.shutting_down
            _ACTIVE_CONTROLS.pop(run_id, None)
        # 若由进程退出（Ctrl+C）触发，保留 running 状态交由下次启动的 recover_interrupted_runs 原子批量收口，避免写一半被中断
        if shutting_down:
            return
        patch: dict[str, Any] = {}
        if run_error:
            patch["error"] = run_error
        _update_run_payload(run_id, status=final_status, finished_at=_now_sec(), **patch)


def start_run(**options) -> tuple[dict[str, Any], bool]:
    spec = _validate_request(**options, require_provider_ready=True)
    now = _now_sec()
    now_ms = _now_iso()

    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        active_row = conn.execute(
            "SELECT payload FROM one_stop_runs WHERE status IN ('queued', 'running')"
        ).fetchone()
        if active_row is not None:
            return _decorate_run(json.loads(active_row["payload"])), False

        selected, skipped_succeeded_count, busy_excluded_count, skipped_subscribed_count = _select_accounts(conn, spec)
        if not selected:
            raise ValueError("当前范围没有可执行一条龙的账号（已排除已废、无 AT、已开通套餐、忙碌及已到账的账号）")

        run_payload: dict[str, Any] = {
            "status": "queued",
            "provider": spec["provider"],
            "provider_label": spec["provider_label"],
            "payment_method": spec["payment_method"],
            "archived": spec["archived"],
            "eligibility": spec["eligibility"],
            "scope": spec["scope"],
            "skip_succeeded": spec["skip_succeeded"],
            "source_run_id": spec["source_run_id"],
            "provider_options": spec["provider_options"],
            "auto_list": spec.get("auto_list"),
            "created_at": now,
            "finished_at": None,
            "total_count": len(selected),
            "pending_count": len(selected),
            "queued_count": 0,
            "running_count": 0,
            "active_count": 0,
            "succeeded_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "canceled_count": 0,
            "unknown_count": 0,
            "processed_count": 0,
            "skipped_subscribed_excluded_count": skipped_subscribed_count,
            "skipped_succeeded_excluded_count": skipped_succeeded_count,
            "busy_excluded_count": busy_excluded_count,
            "remote_balance": {},
            "remote_summary": {},
            "checkpoint": {},
            "error": "",
        }
        cur = conn.execute(
            """INSERT INTO one_stop_runs(status, provider, payment_method, created_at, finished_at, payload)
               VALUES (?, ?, ?, ?, NULL, ?)""",
            ("queued", spec["provider"], spec["payment_method"], now, json.dumps(run_payload, ensure_ascii=False)),
        )
        run_id = int(cur.lastrowid)
        run_payload["id"] = run_id
        conn.execute(
            "UPDATE one_stop_runs SET payload=? WHERE id=?",
            (json.dumps(run_payload, ensure_ascii=False), run_id),
        )
        conn.executemany(
            """INSERT INTO one_stop_items(run_id, account_id, email, status, stage, updated_at)
               VALUES (?, ?, ?, 'pending', 'pending', ?)""",
            [(run_id, acc_id, email, now_ms) for acc_id, email in selected],
        )

    if spec.get("auto_list"):
        try:
            from core import batch_auto_list_ext
            batch_auto_list_ext.ensure_one_stop_stream_job(run_id, spec["auto_list"])
        except Exception as exc:
            _update_run_payload(run_id, status="failed", finished_at=_now_sec(), error=f"初始化自动上架失败：{exc}")
            raise

    items = [{"account_id": acc_id, "email": email} for acc_id, email in selected]
    control = _RunControl()
    with _CONTROL_LOCK:
        _ACTIVE_CONTROLS[run_id] = control
    # 使用 daemon=True 线程而非 ThreadPoolExecutor：避免 Ctrl+C 退出时被 concurrent.futures._python_exit 无限期 join
    thread = threading.Thread(
        target=_execute_run,
        args=(run_id, items, spec, control),
        name=f"one-stop-{run_id}",
        daemon=True,
    )
    control.thread = thread
    try:
        thread.start()
    except Exception as exc:
        with _CONTROL_LOCK:
            _ACTIVE_CONTROLS.pop(run_id, None)
        _update_run_payload(run_id, status="failed", finished_at=_now_sec(), error=f"后台启动失败：{exc}")
        raise
    return _decorate_run(run_payload), True


_VALID_STOP_MODES = frozenset({"local", "pause", "end", "cancel_waiting"})
_VALID_REMOTE_ACTIONS = frozenset({"pause", "end", "cancel_waiting"})


def stop_run(run_id: int, *, mode: str = "local") -> bool:
    """停止本地排队与跟踪；若渠道支持远端控制且传入 mode（pause/end/cancel_waiting），唤醒执行线程同步执行远端控制。"""
    clean_mode = str(mode or "local").strip().lower()
    if clean_mode not in _VALID_STOP_MODES:
        raise ValueError(f"不支持的停止模式：{clean_mode}")
    if clean_mode != "local":
        with closing(_conn()) as conn:
            row = conn.execute("SELECT status, provider, payload FROM one_stop_runs WHERE id=?", (int(run_id),)).fetchone()
        if row is not None:
            payload = json.loads(row["payload"])
            cp = payload.get("checkpoint") if isinstance(payload.get("checkpoint"), dict) else {}
            prov = one_stop_providers.get_provider(str(row["provider"] or ""))
            prov.validate_remote_action(payload, cp, clean_mode, is_active=row["status"] in ("queued", "running"))
    with _CONTROL_LOCK:
        control = _ACTIVE_CONTROLS.get(int(run_id))
        if control is None or control.finishing:
            return False
        control.stop_mode = clean_mode
        control.stop_requested = True
        control.stop_event.set()
    _update_run_payload(int(run_id), stop_requested=True, stop_mode=clean_mode)
    return True


def execute_run_remote_action(run_id: int, action: str) -> tuple[dict[str, Any], bool]:
    """对一条龙任务执行渠道远端控制动作（如 pause / end / cancel_waiting）。

    返回 (result_dict, is_async)：
      - 若任务正在运行：唤醒执行线程异步执行远端动作，返回 (payload, True)（HTTP 202）；
      - 若任务处于非运行态：直接调用渠道 execute_remote_action 同步执行并刷新结果，返回 (payload, False)（HTTP 200）。
    """
    rid = int(run_id)
    clean_action = str(action or "").strip().lower()
    if clean_action not in _VALID_REMOTE_ACTIONS:
        raise ValueError(f"不支持的远端控制动作：{clean_action}")

    with closing(_conn()) as conn:
        row = conn.execute("SELECT status, provider, payload FROM one_stop_runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise LookupError("一条龙任务不存在")
        provider_name = str(row["provider"] or "")
        payload = json.loads(row["payload"])
        is_db_active = str(row["status"] or "") in ("queued", "running")

    prov = one_stop_providers.get_provider(provider_name)
    if not bool(getattr(prov, "supports_remote_stop", False)):
        raise ValueError(f"渠道 {prov.label or prov.name} 暂不支持远端控制操作")
    cp = payload.get("checkpoint") if isinstance(payload.get("checkpoint"), dict) else {}
    prov.validate_remote_action(payload, cp, clean_action, is_active=is_db_active)

    # 1. 若任务仍在运行，直接通过停止信号交由执行线程同步远端状态后退出，避免并发写冲突
    with _CONTROL_LOCK:
        control = _ACTIVE_CONTROLS.get(rid)
        if control is not None and not control.finishing:
            control.stop_mode = clean_action
            control.stop_requested = True
            control.stop_event.set()
            active_handled = True
        else:
            active_handled = False
    if active_handled:
        updated = _update_run_payload(rid, stop_requested=True, stop_mode=clean_action)
        action_msg = {
            "pause": "已请求暂停远端批次并停止跟踪",
            "end": "已请求结束远端批次并同步最终结果",
            "cancel_waiting": "已请求撤回远端等待任务并停止跟踪",
        }.get(clean_action, "已请求执行远端动作")
        return {
            "action": clean_action,
            "message": action_msg,
            "run": _decorate_run(updated) if updated else None,
        }, True

    # 2. 非运行态：在 _SYNCING_RUNS 互斥保护下同步执行远端控制并核对最新结果
    with _CONTROL_LOCK:
        if rid in _SYNCING_RUNS:
            raise ValueError("该任务正在核对或执行远端操作，请稍候")
        _SYNCING_RUNS.add(rid)
    try:
        with closing(_conn()) as conn:
            row = conn.execute("SELECT status, provider, payload FROM one_stop_runs WHERE id=?", (rid,)).fetchone()
            if row is None:
                raise LookupError("一条龙任务不存在")
            if row["status"] in ("queued", "running"):
                raise ValueError("任务正在启动或收尾中，请稍候重试")
            payload = json.loads(row["payload"])

        ctx = _RunContextImpl(
            run_id=rid,
            provider_name=prov.name,
            items=[],
            options=payload,
            provider_options=payload.get("provider_options") or {},
            control=None,
        )
        res = prov.execute_remote_action(ctx, clean_action)
        updated_run = _update_run_payload(rid)
        return {
            **res,
            "run": _decorate_run(updated_run) if updated_run else None,
        }, False
    finally:
        with _CONTROL_LOCK:
            _SYNCING_RUNS.discard(rid)


def execute_provider_action(
    provider_name: str | None,
    action: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """执行不绑定具体本地任务的渠道远端动作（如清空远端 AT 池、结束远端活跃批次）。"""
    prov = one_stop_providers.get_provider(provider_name) if provider_name else one_stop_providers.active_provider()
    try:
        res = prov.execute_provider_action(str(action or "").strip().lower(), params or {})
    except NotImplementedError as exc:
        raise ValueError(str(exc)) from exc
    return {
        "provider": prov.name,
        "provider_label": prov.label,
        **res,
    }


def resume_run(run_id: int) -> tuple[dict[str, Any], bool]:
    """原地续跑已停止/中断/失败的一条龙任务（由各子渠道定制实现 resume_run）。

    若已有其他进行中的一条龙任务，返回 (active_run, False)。
    """
    rid = int(run_id)
    now_ms = _now_iso()
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        with _CONTROL_LOCK:
            if rid in _SYNCING_RUNS:
                raise ValueError("该任务正在核对最新结果，请稍候完成后再续跑")
        active_row = conn.execute(
            "SELECT payload FROM one_stop_runs WHERE status IN ('queued', 'running')"
        ).fetchone()
        if active_row is not None:
            return _decorate_run(json.loads(active_row["payload"])), False
        row = conn.execute("SELECT status, provider, payload FROM one_stop_runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise LookupError("一条龙任务不存在")
        cur_status = str(row["status"] or "")
        if cur_status not in ("stopped", "interrupted", "failed"):
            raise ValueError(f"当前任务状态（{cur_status}）不支持原地续跑")
        prov = one_stop_providers.get_provider(row["provider"])
        if not bool(getattr(prov, "supports_resume", False)):
            raise ValueError(f"渠道 {prov.label or prov.name} 暂不支持原地续跑")
        payload = json.loads(row["payload"])

        resumable_cnt = int(
            conn.execute(
                """SELECT COUNT(*) FROM one_stop_items
                   WHERE run_id=?
                     AND (status='result_unknown' OR (status='canceled' AND stage != 'abandoned_unknown'))""",
                (rid,),
            ).fetchone()[0]
        )
        if resumable_cnt <= 0:
            raise ValueError("该任务没有可继续的待核对或取消项")

        # 仅将明确未导入的 canceled 项重置为 pending；已进入 checkpoint 分片的项与 result_unknown 交由渠道 resume_run 定制处理
        checkpoint = payload.get("checkpoint") if isinstance(payload.get("checkpoint"), dict) else {}
        imported_ids: set[int] = set()
        for ch in checkpoint.get("chunks") or []:
            if isinstance(ch, dict) and str(ch.get("state") or "") != "rejected":
                for aid in ch.get("account_ids") or []:
                    try:
                        imported_ids.add(int(aid))
                    except (TypeError, ValueError):
                        pass
        cancel_rows = conn.execute(
            """SELECT account_id FROM one_stop_items
               WHERE run_id=? AND status='canceled'
                 AND stage NOT IN ('target_reached', 'manual_stop', 'abandoned_unknown')""",
            (rid,),
        ).fetchall()
        to_reset_pending = [int(r["account_id"]) for r in cancel_rows if int(r["account_id"]) not in imported_ids]
        for i in range(0, len(to_reset_pending), _BULK_CHUNK_SIZE):
            part = to_reset_pending[i:i + _BULK_CHUNK_SIZE]
            conn.execute(
                """UPDATE one_stop_items
                   SET status='pending', stage='pending', message='等待继续导入…', error='', failure_code='',
                       completed_at='', updated_at=?
                   WHERE run_id=? AND account_id IN (SELECT value FROM json_each(?))""",
                (now_ms, rid, json.dumps(part)),
            )

        payload.pop("stop_requested", None)
        payload.pop("stop_mode", None)
        payload["status"] = "queued"
        payload["finished_at"] = None
        payload["error"] = ""
        payload["resume_count"] = int(payload.get("resume_count") or 0) + 1
        payload.update(_recompute_counts_locked(conn, rid))
        conn.execute(
            "UPDATE one_stop_runs SET status='queued', finished_at=NULL, payload=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False), rid),
        )

    spec = {
        "archived": payload.get("archived", "0"),
        "eligibility": payload.get("eligibility", "all"),
        "scope": payload.get("scope", "all"),
        "skip_succeeded": True,
        "provider": prov.name,
        "provider_label": prov.label,
        "payment_method": prov.payment_method,
        "provider_options": payload.get("provider_options") or {},
        "_provider_impl": prov,
    }
    control = _RunControl()
    with _CONTROL_LOCK:
        _ACTIVE_CONTROLS[rid] = control
    thread = threading.Thread(
        target=_execute_run,
        args=(rid, [], spec, control),
        kwargs={"resume": True},
        name=f"one-stop-resume-{rid}",
        daemon=True,
    )
    control.thread = thread
    try:
        thread.start()
    except Exception as exc:
        with _CONTROL_LOCK:
            _ACTIVE_CONTROLS.pop(rid, None)
        _cancel_remaining_pending_items(rid, f"续跑后台启动失败：{exc}")
        _update_run_payload(rid, status="stopped", finished_at=_now_sec(), error=f"续跑后台启动失败：{exc}")
        raise
    return _decorate_run(payload), True


def unlock_unknown_items(run_id: int) -> dict[str, Any]:
    """放弃继续跟踪并将本任务中所有 result_unknown 项解锁（批量写回 accounts，不覆盖已到账或其他批次）。"""
    rid = int(run_id)
    now_ms = _now_iso()
    abandon_msg = "用户已放弃继续跟踪并解锁（原待核对项）"
    unknown_ids: list[int] = []
    provider = ""
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        with _CONTROL_LOCK:
            if rid in _SYNCING_RUNS:
                raise ValueError("该任务正在核对最新结果，请稍候完成后再解锁")
        row = conn.execute("SELECT status, provider, payload FROM one_stop_runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise LookupError("一条龙任务不存在")
        if str(row["status"] or "") in ("queued", "running"):
            raise ValueError("任务正在运行中，请先停止本地跟踪再解锁")
        provider = str(row["provider"] or "")
        payload = json.loads(row["payload"])
        unknown_ids = [
            int(r["account_id"])
            for r in conn.execute(
                "SELECT account_id FROM one_stop_items WHERE run_id=? AND status='result_unknown'",
                (rid,),
            ).fetchall()
        ]
        if not unknown_ids:
            return {"unlocked_count": 0, "run": _decorate_run(payload)}
        conn.execute(
            """UPDATE one_stop_items
               SET status='canceled', stage='abandoned_unknown', failure_code='ABANDONED_UNKNOWN',
                   message=?, error=?, updated_at=?, completed_at=?
               WHERE run_id=? AND status='result_unknown'""",
            (abandon_msg, abandon_msg, now_ms, now_ms, rid),
        )
        payload.update(_recompute_counts_locked(conn, rid))
        payload["error"] = f"已放弃并解锁 {len(unknown_ids)} 条待核对账号，可新建任务重跑（切勿再充值原 CDK 续跑以免重复扣费）"
        conn.execute(
            "UPDATE one_stop_runs SET payload=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False), rid),
        )

    _bulk_update_accounts_one_stop(
        unknown_ids,
        run_id=rid,
        provider=provider,
        status="stopped",
        stage="abandoned_unknown",
        message=abandon_msg,
        error=abandon_msg,
        only_if_status={"result_unknown"},
    )
    return {"unlocked_count": len(unknown_ids), "run": _decorate_run(payload)}


def _decorate_run(run: dict[str, Any]) -> dict[str, Any]:
    out = dict(run)
    # 不向前端透出内部 checkpoint 细节（仅保留安全基线摘要供远端进度条扣除）
    cp = out.pop("checkpoint", None)
    cp_dict = cp if isinstance(cp, dict) else {}
    out["baseline_counts"] = {
        "succeeded": int(cp_dict.get("baseline_succeeded_count") or 0),
        "failed": int(cp_dict.get("baseline_failed_count") or 0),
        "expired": int(cp_dict.get("baseline_expired_count") or 0),
        "had_inflight_before": bool(cp_dict.get("had_remote_inflight_before")),
    }
    run_id = int(out.get("id") or 0)
    with _CONTROL_LOCK:
        control = _ACTIVE_CONTROLS.get(run_id)
        if control is not None:
            out["can_stop"] = not control.finishing and not control.stop_requested
            out["stop_requested"] = control.stop_requested
        else:
            out["can_stop"] = False
    status_str = str(out.get("status") or "")
    is_active = status_str in ("queued", "running")
    prov = None
    try:
        prov = one_stop_providers.get_provider(out.get("provider"))
        out["supports_remote_stop"] = bool(prov.supports_remote_stop)
        out["supports_resume"] = bool(getattr(prov, "supports_resume", False))
        out["can_sync"] = (not is_active) and bool(prov.supports_sync)
    except Exception:
        out["supports_remote_stop"] = False
        out["supports_resume"] = False
        out["can_sync"] = False
    unknown_cnt = int(out.get("unknown_count") or 0)
    resumable_canceled = max(0, int(out.get("canceled_count") or 0) - int(out.get("abandoned_count") or 0))
    out["can_resume"] = (
        (not is_active)
        and status_str in ("stopped", "interrupted", "failed")
        and out["supports_resume"]
        and (unknown_cnt > 0 or resumable_canceled > 0)
    )
    out["can_unlock_unknown"] = (not is_active) and unknown_cnt > 0
    out["can_check_plan"] = int(out.get("succeeded_count") or 0) > 0
    if prov is not None:
        try:
            extra_caps = prov.describe_run_capabilities(out, cp_dict, is_active=is_active)
            if isinstance(extra_caps, dict):
                out.update(extra_caps)
        except Exception:
            logger.exception("[一条龙] 渠道能力标记计算异常 provider=%s run_id=%s", out.get("provider"), run_id)
    return out


def list_runs(limit: int = 20, offset: int = 0) -> dict[str, Any]:
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT payload FROM one_stop_runs ORDER BY id DESC LIMIT ? OFFSET ?",
            (max(1, min(100, int(limit))), max(0, int(offset))),
        ).fetchall()
        active_row = conn.execute(
            "SELECT payload FROM one_stop_runs WHERE status IN ('queued', 'running')"
        ).fetchone()
        total = int(conn.execute("SELECT COUNT(*) FROM one_stop_runs").fetchone()[0])
    items = [_decorate_run(json.loads(r["payload"])) for r in rows]
    active = _decorate_run(json.loads(active_row["payload"])) if active_row else None
    return {"items": items, "total": total, "active": active}


def _account_plan_snapshots(account_ids: list[int]) -> dict[int, dict[str, Any]]:
    unique_ids = list(dict.fromkeys(int(x) for x in account_ids if int(x or 0) > 0))
    if not unique_ids:
        return {}
    from core import db_perf_ext, quota_check_service
    rows = db_perf_ext.get_accounts_by_ids(db, unique_ids)
    out: dict[int, dict[str, Any]] = {}
    for aid, acc in rows.items():
        cur_plan = str(acc.get("current_plan_type") or acc.get("plan_type") or "").strip()
        is_plus = paid_date_filter_ext.is_old_rule_paid_account(acc)
        q_snap = quota_check_service.extract_quota_snapshot_from_row(acc)
        q_snap.pop("account_id", None)
        out[aid] = {
            **q_snap,
            "current_plan_type": cur_plan,
            "is_confirmed_plus": is_plus,
            "live_check_status": str(acc.get("live_check_status") or ""),
            "live_check_error": str(acc.get("live_check_error") or ""),
            "live_checked_at": str(acc.get("live_checked_at") or ""),
            "plan_check_status": str(acc.get("plan_check_status") or ""),
            "plan_checked_at": str(acc.get("plan_checked_at") or ""),
            "plan_check_error": str(acc.get("plan_check_error") or ""),
            "plan_expires_at": str(acc.get("plan_expires_at") or acc.get("plan_renews_at") or ""),
            "quota_type_label": str(acc.get("quota_type_label") or ""),
        }
    return out


def get_run_detail(
    run_id: int,
    *,
    succeeded_limit: int = 200,
    succeeded_offset: int = 0,
    failed_limit: int = 100,
    failed_offset: int = 0,
    skipped_canceled_limit: int = 100,
    skipped_canceled_offset: int = 0,
    active_limit: int = 100,
) -> dict[str, Any] | None:
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        row = conn.execute("SELECT payload FROM one_stop_runs WHERE id=?", (int(run_id),)).fetchone()
        if row is None:
            return None
        run = _decorate_run(json.loads(row["payload"]))
        succeeded_rows = conn.execute(
            """SELECT id, account_id, email, status, stage, remote_task_id, paid_at,
                      message, completed_at, updated_at
               FROM one_stop_items
               WHERE run_id=? AND status='succeeded'
               ORDER BY completed_at DESC, id DESC
               LIMIT ? OFFSET ?""",
            (int(run_id), max(1, min(1000, int(succeeded_limit))), max(0, int(succeeded_offset))),
        ).fetchall()
        succeeded_total = int(
            conn.execute(
                "SELECT COUNT(*) FROM one_stop_items WHERE run_id=? AND status='succeeded'",
                (int(run_id),),
            ).fetchone()[0]
        )
        active_rows = conn.execute(
            """SELECT id, account_id, email, status, stage, remote_task_id, message, updated_at
               FROM one_stop_items
               WHERE run_id=? AND status IN ('queued', 'running', 'pending')
               ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, updated_at DESC
               LIMIT ?""",
            (int(run_id), max(1, min(500, int(active_limit)))),
        ).fetchall()
        failed_rows = conn.execute(
            """SELECT id, account_id, email, status, stage, remote_task_id,
                      message, error, failure_code, completed_at, updated_at
               FROM one_stop_items
               WHERE run_id=? AND status='failed'
               ORDER BY completed_at DESC, id DESC
               LIMIT ? OFFSET ?""",
            (int(run_id), max(1, min(500, int(failed_limit))), max(0, int(failed_offset))),
        ).fetchall()
        failed_total = int(
            conn.execute(
                "SELECT COUNT(*) FROM one_stop_items WHERE run_id=? AND status='failed'",
                (int(run_id),),
            ).fetchone()[0]
        )
        skipped_canceled_rows = conn.execute(
            """SELECT id, account_id, email, status, stage, remote_task_id,
                      message, error, failure_code, completed_at, updated_at
               FROM one_stop_items
               WHERE run_id=? AND status IN ('skipped', 'canceled', 'result_unknown')
               ORDER BY CASE WHEN status='result_unknown' THEN 0 ELSE 1 END, completed_at DESC, id DESC
               LIMIT ? OFFSET ?""",
            (int(run_id), max(1, min(500, int(skipped_canceled_limit))), max(0, int(skipped_canceled_offset))),
        ).fetchall()
        skipped_canceled_total = int(
            conn.execute(
                """SELECT COUNT(*) FROM one_stop_items
                   WHERE run_id=? AND status IN ('skipped', 'canceled', 'result_unknown')""",
                (int(run_id),),
            ).fetchone()[0]
        )

    succeeded = [dict(r) for r in succeeded_rows]
    if succeeded:
        snaps = _account_plan_snapshots([int(it["account_id"]) for it in succeeded])
        for it in succeeded:
            snap = snaps.get(int(it["account_id"]))
            if snap:
                it.update(snap)

    detail_out = {
        "run": run,
        "succeeded": succeeded,
        "succeeded_total": succeeded_total,
        "active_items": [dict(r) for r in active_rows],
        "failed": [dict(r) for r in failed_rows],
        "failed_total": failed_total,
        "skipped_canceled": [dict(r) for r in skipped_canceled_rows],
        "skipped_canceled_total": skipped_canceled_total,
    }
    try:
        from core import batch_auto_list_ext
        batch_auto_list_ext.attach_run_detail_fields(batch_auto_list_ext.SOURCE_ONE_STOP, int(run_id), detail_out)
    except Exception:
        logger.exception("[一条龙] 附加上架状态失败 run_id=%s", run_id)
    return detail_out


def sync_run(run_id: int) -> dict[str, Any]:
    rid = int(run_id)
    with _CONTROL_LOCK:
        if rid in _SYNCING_RUNS:
            raise ValueError("该任务正在核对最新结果，请勿重复点击")
        _SYNCING_RUNS.add(rid)
    try:
        with closing(_conn()) as conn:
            row = conn.execute("SELECT status, provider, payload FROM one_stop_runs WHERE id=?", (rid,)).fetchone()
            if row is None:
                raise LookupError("一条龙任务不存在")
            if row["status"] in ("queued", "running"):
                raise ValueError("任务正在自动跟踪中，无需手动核对")
            payload = json.loads(row["payload"])

        prov = one_stop_providers.get_provider(row["provider"])
        ctx = _RunContextImpl(
            run_id=rid,
            provider_name=prov.name,
            items=[],
            options=payload,
            provider_options=payload.get("provider_options") or {},
            control=None,
        )
        stats = prov.sync_run(ctx)
        updated_run = _update_run_payload(rid)
        return {
            **stats,
            "run": _decorate_run(updated_run) if updated_run else None,
        }
    finally:
        with _CONTROL_LOCK:
            _SYNCING_RUNS.discard(rid)


def _collect_succeeded_ids_for_plan_check(
    run_id: int,
    *,
    only_unconfirmed_plus: bool = True,
) -> dict[str, Any]:
    if not isinstance(only_unconfirmed_plus, bool):
        raise ValueError("only_unconfirmed_plus 必须为布尔值")
    with closing(_conn()) as conn:
        row = conn.execute("SELECT id FROM one_stop_runs WHERE id=?", (int(run_id),)).fetchone()
        if row is None:
            raise LookupError("一条龙任务不存在")
        item_rows = conn.execute(
            """SELECT account_id FROM one_stop_items
               WHERE run_id=? AND status='succeeded'
               ORDER BY completed_at DESC, id DESC""",
            (int(run_id),),
        ).fetchall()
    succeeded_ids = list(dict.fromkeys(int(r["account_id"]) for r in item_rows if int(r["account_id"] or 0) > 0))
    snaps = _account_plan_snapshots(succeeded_ids)

    candidate_ids: list[int] = []
    already_plus_count = 0
    missing_count = 0
    for aid in succeeded_ids:
        snap = snaps.get(aid)
        if snap is None:
            missing_count += 1
            continue
        if snap["is_confirmed_plus"]:
            already_plus_count += 1
            if only_unconfirmed_plus:
                continue
        candidate_ids.append(aid)

    return {
        "run_id": int(run_id),
        "succeeded_count": len(succeeded_ids),
        "already_plus_count": already_plus_count,
        "missing_count": missing_count,
        "candidate_ids": candidate_ids,
        "only_unconfirmed_plus": only_unconfirmed_plus,
    }


def preview_plan_check_for_run(
    run_id: int,
    *,
    only_unconfirmed_plus: bool = True,
    mode: str = "plan",
) -> dict[str, Any]:
    from core import account_inspection_service

    clean_mode = str(mode or "plan").strip().lower()
    if clean_mode not in ("plan", "live"):
        raise ValueError("核验模式必须为 live（刷新AT+查套餐）或 plan（仅查套餐）")
    collected = _collect_succeeded_ids_for_plan_check(run_id, only_unconfirmed_plus=only_unconfirmed_plus)
    candidate_ids = collected["candidate_ids"]
    if candidate_ids:
        insp_preview = account_inspection_service.preview_inspection(
            archived="all",
            mode=clean_mode,
            scope="selected",
            account_ids=candidate_ids,
        )
        eligible_count = int(insp_preview.get("total_count") or 0)
    else:
        eligible_count = 0
    return {
        "run_id": collected["run_id"],
        "mode": clean_mode,
        "succeeded_count": collected["succeeded_count"],
        "already_plus_count": collected["already_plus_count"],
        "candidate_count": len(candidate_ids),
        "eligible_count": eligible_count,
        "excluded_count": max(0, len(candidate_ids) - eligible_count) + collected["missing_count"],
        "only_unconfirmed_plus": only_unconfirmed_plus,
        "default_workers": account_inspection_service.DEFAULT_WORKERS,
        "max_workers": account_inspection_service.MAX_WORKERS,
    }


def start_plan_check_for_run(
    run_id: int,
    *,
    only_unconfirmed_plus: bool = True,
    workers: int | None = None,
    mode: str = "plan",
) -> tuple[dict[str, Any], bool, dict[str, Any]]:
    """对一条龙任务中已到账账号一键发起核验：mode='live'（刷新AT+自动查套餐，推荐）或 mode='plan'（仅用当前AT查套餐）。"""
    from core import account_inspection_service

    clean_mode = str(mode or "plan").strip().lower()
    if clean_mode not in ("plan", "live"):
        raise ValueError("核验模式必须为 live（刷新AT+查套餐）或 plan（仅查套餐）")
    if workers is None:
        workers_val = account_inspection_service.DEFAULT_WORKERS
    elif type(workers) is not int or not 1 <= workers <= account_inspection_service.MAX_WORKERS:
        raise ValueError(f"并发线程数必须为 1–{account_inspection_service.MAX_WORKERS} 的整数")
    else:
        workers_val = workers

    collected = _collect_succeeded_ids_for_plan_check(run_id, only_unconfirmed_plus=only_unconfirmed_plus)
    if not collected["succeeded_count"]:
        raise ValueError("该任务暂无已到账账号")
    candidate_ids = collected["candidate_ids"]
    if not candidate_ids:
        raise ValueError("所有已到账账号均已确认为 Plus 或已被删除，无需重复核验")

    task, created = account_inspection_service.start_inspection(
        workers=workers_val,
        archived="all",
        mode=clean_mode,
        scope="selected",
        account_ids=candidate_ids,
    )
    summary = {
        "run_id": collected["run_id"],
        "mode": clean_mode,
        "succeeded_count": collected["succeeded_count"],
        "already_plus_count": collected["already_plus_count"],
        "candidate_count": len(candidate_ids),
    }
    return task, created, summary


def start_quota_check_for_run(
    run_id: int,
    *,
    account_ids: list[int] | None = None,
    only_unconfirmed_plus: bool = False,
    proxy: str | None = None,
) -> dict[str, Any]:
    """对一条龙任务中已到账账号一键批量查限额（使用现有 AT，不自动查活；AT 过期请先执行一键刷新 AT）。"""
    from core import quota_check_service

    if not isinstance(only_unconfirmed_plus, bool):
        raise ValueError("only_unconfirmed_plus 必须为布尔值")
    collected = _collect_succeeded_ids_for_plan_check(
        run_id,
        only_unconfirmed_plus=only_unconfirmed_plus,
    )
    if not collected["succeeded_count"]:
        raise ValueError("该任务暂无可查限额的已到账账号")
    allowed_ids = collected["candidate_ids"]
    allowed_set = set(allowed_ids)

    if account_ids is not None:
        if not isinstance(account_ids, list) or not account_ids:
            raise ValueError("account_ids 必须是非空数组")
        target_ids: list[int] = []
        seen: set[int] = set()
        for raw in account_ids:
            try:
                aid = int(raw)
            except (TypeError, ValueError):
                continue
            if aid in allowed_set and aid not in seen:
                seen.add(aid)
                target_ids.append(aid)
    else:
        target_ids = list(allowed_ids)

    if not target_ids:
        raise ValueError("当前范围内暂无可查限额的已到账账号")

    res = quota_check_service.enqueue_accounts_quota_bulk(
        target_ids,
        trigger="one_stop_bulk",
        proxy=proxy,
    )
    res["run_id"] = int(run_id)
    res["total_targets"] = len(target_ids)
    return res


def preview_live_refresh_for_failed(run_id: int) -> dict[str, Any]:
    from core import account_inspection_service

    with closing(_conn()) as conn:
        row = conn.execute("SELECT id FROM one_stop_runs WHERE id=?", (int(run_id),)).fetchone()
        if row is None:
            raise LookupError("一条龙任务不存在")
        item_rows = conn.execute(
            """SELECT account_id FROM one_stop_items
               WHERE run_id=? AND status='failed'
               ORDER BY completed_at DESC, id DESC""",
            (int(run_id),),
        ).fetchall()
    failed_ids = list(dict.fromkeys(int(r["account_id"]) for r in item_rows if int(r["account_id"] or 0) > 0))
    if failed_ids:
        insp_preview = account_inspection_service.preview_inspection(
            archived="all",
            mode="live",
            scope="selected",
            account_ids=failed_ids,
        )
        eligible_count = int(insp_preview.get("total_count") or 0)
    else:
        eligible_count = 0
    return {
        "run_id": int(run_id),
        "failed_count": len(failed_ids),
        "eligible_count": eligible_count,
        "default_workers": account_inspection_service.DEFAULT_WORKERS,
        "max_workers": account_inspection_service.MAX_WORKERS,
    }


def start_live_refresh_for_failed(
    run_id: int,
    *,
    workers: int | None = None,
) -> tuple[dict[str, Any], bool, dict[str, Any]]:
    from core import account_inspection_service

    if workers is None:
        workers_val = account_inspection_service.DEFAULT_WORKERS
    elif type(workers) is not int or not 1 <= workers <= account_inspection_service.MAX_WORKERS:
        raise ValueError(f"并发线程数必须为 1–{account_inspection_service.MAX_WORKERS} 的整数")
    else:
        workers_val = workers

    with closing(_conn()) as conn:
        row = conn.execute("SELECT id FROM one_stop_runs WHERE id=?", (int(run_id),)).fetchone()
        if row is None:
            raise LookupError("一条龙任务不存在")
        item_rows = conn.execute(
            """SELECT account_id FROM one_stop_items
               WHERE run_id=? AND status='failed'
               ORDER BY completed_at DESC, id DESC""",
            (int(run_id),),
        ).fetchall()
    failed_ids = list(dict.fromkeys(int(r["account_id"]) for r in item_rows if int(r["account_id"] or 0) > 0))
    if not failed_ids:
        raise ValueError("该任务暂无失败账号")

    task, created = account_inspection_service.start_inspection(
        workers=workers_val,
        archived="all",
        mode="live",
        scope="selected",
        account_ids=failed_ids,
    )
    return task, created, {"run_id": int(run_id), "failed_count": len(failed_ids)}


def list_run_account_ids(run_id: int, *, tab: str = "succeeded") -> list[int] | None:
    """返回一条龙任务指定 Tab 下的去重账号 ID 列表（不限分页）。"""
    clean_tab = str(tab or "succeeded").strip().lower()
    tab_where = {
        "succeeded": "status='succeeded'",
        "active": "status IN ('queued', 'running', 'pending')",
        "failed": "status='failed'",
        "skipped_canceled": "status IN ('skipped', 'canceled', 'result_unknown')",
        "all": "1=1",
    }
    cond = tab_where.get(clean_tab)
    if cond is None:
        raise ValueError("tab 必须为 succeeded / active / failed / skipped_canceled / all")
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        if conn.execute("SELECT 1 FROM one_stop_runs WHERE id=?", (int(run_id),)).fetchone() is None:
            return None
        rows = conn.execute(
            f"SELECT account_id FROM one_stop_items WHERE run_id=? AND {cond} ORDER BY completed_at DESC, id DESC",
            (int(run_id),),
        ).fetchall()
    return list(dict.fromkeys(int(r["account_id"]) for r in rows if int(r["account_id"] or 0) > 0))


def export_succeeded_items(run_id: int) -> list[dict[str, Any]] | None:
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        exists = conn.execute("SELECT 1 FROM one_stop_runs WHERE id=?", (int(run_id),)).fetchone()
        if exists is None:
            return None
        rows = conn.execute(
            """SELECT account_id, email, paid_at, remote_task_id, completed_at
               FROM one_stop_items
               WHERE run_id=? AND status='succeeded'
               ORDER BY completed_at DESC, id DESC""",
            (int(run_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def recover_interrupted_runs(reason: str = "WebUI 重启导致一条龙跟踪中断，可点击「核对最新结果」同步最新到账") -> int:
    now = _now_sec()
    now_ms = _now_iso()
    unknown_reason = "WebUI 重启中断追踪，远端订单可能仍在执行，请点击「核对最新结果」同步到账状态"
    with closing(_conn()) as conn, conn:
        if not conn.execute("SELECT 1 FROM one_stop_runs WHERE status IN ('queued', 'running') LIMIT 1").fetchone():
            return 0
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id, provider, payload FROM one_stop_runs WHERE status IN ('queued', 'running')"
        ).fetchall()
        unknown_by_run: dict[tuple[int, str], list[int]] = {}
        pending_by_run: dict[tuple[int, str], list[int]] = {}
        for row in rows:
            run_id = int(row["id"])
            provider = str(row["provider"] or "")
            payload = json.loads(row["payload"])
            pending_rows = conn.execute(
                "SELECT account_id FROM one_stop_items WHERE run_id=? AND status='pending'",
                (run_id,),
            ).fetchall()
            if pending_rows:
                pending_by_run[(run_id, provider)] = [int(r["account_id"]) for r in pending_rows]
                conn.execute(
                    """UPDATE one_stop_items
                       SET status='canceled', stage='interrupted', message=?, updated_at=?, completed_at=?
                       WHERE run_id=? AND status='pending'""",
                    ("WebUI 重启导致中断，该账号未提交到远端", now_ms, now_ms, run_id),
                )
            in_flight = conn.execute(
                "SELECT account_id FROM one_stop_items WHERE run_id=? AND status IN ('queued', 'running')",
                (run_id,),
            ).fetchall()
            if in_flight:
                unknown_by_run[(run_id, provider)] = [int(r["account_id"]) for r in in_flight]
                conn.execute(
                    """UPDATE one_stop_items
                       SET status='result_unknown', stage='interrupted', message=?, error=?, updated_at=?, completed_at=?
                       WHERE run_id=? AND status IN ('queued', 'running')""",
                    (unknown_reason, unknown_reason, now_ms, now_ms, run_id),
                )
            payload.update(_recompute_counts_locked(conn, run_id))
            payload["status"] = "interrupted"
            payload["finished_at"] = now
            payload["error"] = reason
            conn.execute(
                "UPDATE one_stop_runs SET status='interrupted', finished_at=?, payload=? WHERE id=?",
                (now, json.dumps(payload, ensure_ascii=False), run_id),
            )

    for (run_id, provider), acc_ids in unknown_by_run.items():
        _bulk_update_accounts_one_stop(
            acc_ids,
            run_id=run_id,
            provider=provider,
            status="result_unknown",
            stage="interrupted",
            message=unknown_reason,
            error=unknown_reason,
        )
    for (run_id, provider), acc_ids in pending_by_run.items():
        _bulk_update_accounts_one_stop(
            acc_ids,
            run_id=run_id,
            provider=provider,
            status="stopped",
            stage="interrupted",
            message="WebUI 重启导致中断，该账号未提交到远端",
            only_if_status={"queued"},
        )
    return len(rows)
