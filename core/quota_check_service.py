# -*- coding: utf-8 -*-
"""账号限额类型查询后台队列与持久化服务（独立于查套餐）。"""
from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from typing import Any

from core import db, live_check_service
from core.chatgpt_quota import check_account_quota

logger = logging.getLogger(__name__)

QUOTA_LIGHTWEIGHT_FIELDS = (
    "live_check_status",
    "quota_check_status",
    "quota_check_ok",
    "quota_check_error",
    "quota_check_trigger",
    "quota_check_queued_at",
    "quota_check_started_at",
    "quota_check_completed_at",
    "quota_checked_at",
    "quota_last_success_at",
    "quota_check_network_route",
    "quota_check_proxy_used",
    "quota_type",
    "quota_type_label",
    "quota_plan_type",
    "quota_allowed",
    "quota_limit_reached",
    "quota_primary_window_seconds",
    "quota_primary_used_percent",
    "quota_primary_reset_at",
    "quota_secondary_window_seconds",
    "quota_secondary_used_percent",
    "quota_secondary_reset_at",
    "quota_window_summary",
)

_QUOTA_QUEUE_STALE_SECONDS = 300
_QUOTA_RUN_STALE_SECONDS = 180


def _env_int(name: str, default: int, lower: int, upper: int) -> int:
    try:
        raw = os.environ.get(name, "")
        value = int(raw) if str(raw).strip() else default
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


def _env_float(name: str, default: float, lower: float, upper: float) -> float:
    try:
        raw = os.environ.get(name, "")
        value = float(raw) if str(raw).strip() else default
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


_WORKERS = _env_int("QUOTA_CHECK_WORKERS", 4, 1, 16)
_QUEUE_LIMIT = _env_int("QUOTA_CHECK_QUEUE_LIMIT", 500, _WORKERS, 5000)
_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="quota-check")
_QUEUE_SLOTS = threading.BoundedSemaphore(_QUEUE_LIMIT)
_LOCK = threading.Lock()
_RUNNING: set[int] = set()
_RATE_LOCK = threading.Lock()
_NEXT_REQUEST_AT = 0.0


def _wait_for_rate_slot() -> None:
    """为所有查限额线程分配轻微错开的启动时间，避免同一时刻突刺请求。"""
    global _NEXT_REQUEST_AT
    min_interval = _env_float("QUOTA_CHECK_MIN_INTERVAL", 0.3, 0.0, 30.0)
    jitter = _env_float("QUOTA_CHECK_JITTER", 0.2, 0.0, 30.0)
    with _RATE_LOCK:
        now = time.monotonic()
        scheduled = max(now, _NEXT_REQUEST_AT) + (random.uniform(0.0, jitter) if jitter else 0.0)
        _NEXT_REQUEST_AT = scheduled + min_interval
    wait_seconds = scheduled - now
    if wait_seconds > 0:
        time.sleep(wait_seconds)


def claim_account_quota_check(
    acc_id: int | None = None,
    email: str | None = None,
    trigger: str = "manual",
    *,
    run_id: str | None = None,
) -> bool:
    """原子占用账号的限额查询状态；已有未超时任务时返回 False。"""
    with db._LOCK, db._account_for_update(acc_id, email) as row:
        if row is None:
            return False
        current_status = row.get("quota_check_status")
        if current_status in {"queued", "running"}:
            try:
                stamp_key = "quota_check_queued_at" if current_status == "queued" else "quota_check_started_at"
                stale_after = _QUOTA_QUEUE_STALE_SECONDS if current_status == "queued" else _QUOTA_RUN_STALE_SECONDS
                started_at = datetime.fromisoformat(str(row.get(stamp_key) or ""))
                if (datetime.now() - started_at).total_seconds() < stale_after:
                    return False
            except (TypeError, ValueError):
                pass
        now = _now()
        row["quota_check_status"] = "queued"
        row["quota_check_run_id"] = run_id
        row["quota_check_trigger"] = str(trigger or "manual")
        row["quota_check_queued_at"] = now
        row["quota_check_started_at"] = None
        row["quota_check_completed_at"] = None
        row["quota_check_error"] = None
        row["updated_at"] = now
        return True


def mark_account_quota_check_running(
    acc_id: int,
    *,
    run_id: str | None = None,
    expected_account: dict | None = None,
) -> bool:
    """把已排队的限额查询标记为运行中。"""
    with db._LOCK, db._account_for_update(acc_id) as row:
        if row is None or row.get("quota_check_status") not in {"queued", "running"}:
            return False
        if run_id is not None and row.get("quota_check_run_id") not in (None, run_id):
            return False
        if not db._matches_check_snapshot(row, expected_account):
            row.update(
                quota_check_status="failed",
                quota_check_ok=False,
                quota_check_error="账号邮箱/AT 已变更，旧限额查询已取消",
                quota_check_completed_at=_now(),
                updated_at=_now(),
            )
            return False
        row["quota_check_status"] = "running"
        row["quota_check_run_id"] = run_id
        row["quota_check_started_at"] = _now()
        row["quota_check_error"] = None
        row["updated_at"] = _now()
        return True


def update_account_quota_check(
    acc_id: int | None = None,
    email: str | None = None,
    result: dict | None = None,
    *,
    expected_account: dict | None = None,
    expected_run_id: str | None = None,
) -> bool:
    """将限额查询结果落库到 accounts.payload 的独立 quota_* 字段中，不改动套餐字段。"""
    result = result or {}
    with db._LOCK, db._account_for_update(acc_id, email) as row:
        if row is None:
            return False
        if expected_run_id is not None:
            allowed_statuses = {"running"} if result.get("ok") else {"queued", "running"}
            if row.get("quota_check_run_id") != expected_run_id or row.get("quota_check_status") not in allowed_statuses:
                return False
        if not db._matches_check_snapshot(row, expected_account):
            if expected_run_id is not None:
                row.update(
                    quota_check_status="failed",
                    quota_check_ok=False,
                    quota_check_error="账号邮箱/AT 已变更，旧限额结果已丢弃",
                    quota_check_completed_at=_now(),
                    updated_at=_now(),
                )
            return False

        ok = bool(result.get("ok"))
        now = _now()
        row["quota_check_status"] = "success" if ok else "failed"
        row["quota_check_ok"] = ok
        row["quota_checked_at"] = result.get("checked_at") or now
        row["quota_check_completed_at"] = now
        row["quota_check_http_status"] = result.get("http_status")
        row["quota_check_error"] = None if ok else result.get("error")
        row["quota_check_network_route"] = result.get("network_route")
        row["quota_check_proxy_used"] = result.get("proxy_used")

        if ok:
            # 仅成功时刷新限额详情；失败保留上次成功的限额类型，避免临时报错清空历史结果。
            for key in (
                "quota_type",
                "quota_type_label",
                "quota_plan_type",
                "quota_allowed",
                "quota_limit_reached",
                "quota_primary_window_seconds",
                "quota_primary_used_percent",
                "quota_primary_reset_after_seconds",
                "quota_primary_reset_at",
                "quota_secondary_window_seconds",
                "quota_secondary_used_percent",
                "quota_secondary_reset_after_seconds",
                "quota_secondary_reset_at",
                "quota_window_summary",
            ):
                row[key] = result.get(key)
            row["quota_last_success_at"] = result.get("checked_at") or now

        row["quota_check_result_json"] = json.dumps(result, ensure_ascii=False)
        row["updated_at"] = now
        return True


def recover_interrupted_quota_checks() -> int:
    """WebUI 启动时将上次进程遗留的 queued/running 限额查询恢复为 failed。"""
    db._ensure_sqlite()
    with closing(db._sqlite_conn()) as conn:
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM accounts WHERE json_extract(payload, '$.quota_check_status') IN ('queued', 'running')"
            ).fetchall()
        ]
    if not ids:
        return 0
    recovered = 0
    now = _now()
    for acc_id in ids:
        with db._LOCK, db._account_for_update(acc_id) as row:
            if row is None or row.get("quota_check_status") not in {"queued", "running"}:
                continue
            row["quota_check_status"] = "failed"
            row["quota_check_ok"] = False
            row["quota_check_error"] = "WebUI 重启导致查限额中断，请重新查询"
            row["quota_check_completed_at"] = now
            row["updated_at"] = now
            recovered += 1
    return recovered


def extract_quota_snapshot_from_row(row: dict[str, Any]) -> dict[str, Any]:
    """从账号字典提取轻量限额展示快照（不含敏感字段）。"""
    out: dict[str, Any] = {
        "account_id": row.get("id"),
        "account_plan_type": str(row.get("current_plan_type") or row.get("plan_type") or "").strip(),
        "has_access_token": bool(str(row.get("access_token") or "").strip()),
    }
    for key in QUOTA_LIGHTWEIGHT_FIELDS:
        val = row.get(key)
        if val is not None and val != "":
            out[key] = val
    return out


def get_accounts_quota_snapshot(account_ids: list[int]) -> dict[int, dict[str, Any]]:
    """一次查询批量读取多个账号的限额状态快照（供提链成功页加载与轮询使用）。"""
    clean_ids: list[int] = []
    seen: set[int] = set()
    for raw in account_ids or []:
        try:
            acc_id = int(raw)
        except (TypeError, ValueError):
            continue
        if acc_id <= 0 or acc_id in seen:
            continue
        seen.add(acc_id)
        clean_ids.append(acc_id)
    if not clean_ids:
        return {}

    db._ensure_sqlite()
    snapshots: dict[int, dict[str, Any]] = {}
    with closing(db._sqlite_conn()) as conn:
        rows = conn.execute(
            "SELECT id, payload FROM accounts WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(clean_ids),),
        ).fetchall()
    for row in rows:
        acc_id = int(row["id"])
        try:
            data = json.loads(row["payload"]) if row["payload"] else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("id", acc_id)
        snapshots[acc_id] = extract_quota_snapshot_from_row(data)
    return snapshots


def _refresh_quota_token(account_id: int, expected_account: dict, run_id: str) -> tuple[str, str]:
    """仅为仍在执行的原账号查活。只取新 AT，不把登录会话写进限额结果。"""
    account = db.get_account(account_id)
    if (not account or account.get("quota_check_run_id") != run_id
            or account.get("quota_check_status") != "running"
            or not db._matches_check_snapshot(account, expected_account)):
        return "", "账号或限额任务已变更，取消自动查活"
    if account.get("live_check_status") == "deactivated":
        return "", "账号已废，跳过自动查活"

    # 查活使用自己的队列和网络配置，完成后新 AT 已落库。附带的查套餐失败不影响查限额。
    queued = live_check_service.enqueue_account_live_check(
        account_id=account_id, email=expected_account["email"], trigger="quota_refresh", return_future=True,
    )
    if not queued.get("accepted"):
        return "", "AT 已失效，" + (queued.get("error") or "自动查活未能入队")
    live = queued["future"].result()
    if live.get("status") == "deactivated":
        return "", "自动查活确认账号已废，停止查限额"
    if not live.get("ok"):
        return "", "AT 已失效，自动查活失败，请查看查活日志"
    token = str(live.get("access_token") or "").strip()
    if not token or token == expected_account["access_token"]:
        return "", "自动查活未获取新 AT，停止查限额"
    return token, ""


def _run_quota_check(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str,
    proxy: str | None,
    run_id: str,
) -> dict:
    expected_account = {"email": email, "access_token": access_token}
    try:
        for attempt in range(2):
            _wait_for_rate_slot()
            # 重查前再次核对任务、邮箱和已落库的新 AT，不能沿用旧快照或覆盖并发修改。
            if not mark_account_quota_check_running(account_id, run_id=run_id, expected_account=expected_account):
                return {"ok": False, "error": "账号已删除、邮箱/AT 已变更或查限额任务已被重置"}
            result = check_account_quota(
                expected_account["access_token"],
                proxy=proxy,
                timeout=_env_float("QUOTA_CHECK_TIMEOUT", 15.0, 1.0, 60.0),
                max_attempts=_env_int("QUOTA_CHECK_MAX_ATTEMPTS", 3, 1, 4),
                retry_delay=_env_float("QUOTA_CHECK_RETRY_DELAY", 1.5, 0.0, 30.0),
            )
            if result.get("ok") or not (result.get("needs_live_check") or result.get("http_status") == 401):
                break
            if attempt:
                result = {**result, "error": "自动查活已刷新 AT，但查限额仍提示 AT 失效"}
                break
            new_token, error = _refresh_quota_token(account_id, expected_account, run_id)
            if error:
                result = {**result, "error": error}
                break
            expected_account = {"email": email, "access_token": new_token}
        if not update_account_quota_check(
            acc_id=account_id,
            result=result,
            expected_account=expected_account,
            expected_run_id=run_id,
        ):
            return {"ok": False, "error": "账号已删除或邮箱/AT 已变更，丢弃旧限额结果"}
        if result.get("ok"):
            logger.info(
                "[Quota] 查限额成功: %s, plan=%s, quota_type=%s(%s), trigger=%s",
                email,
                result.get("quota_plan_type") or "unknown",
                result.get("quota_type") or "unknown",
                result.get("quota_type_label") or "-",
                trigger,
            )
        else:
            logger.warning(
                "[Quota] 查限额失败: %s, trigger=%s, error=%s",
                email,
                trigger,
                result.get("error") or "未知错误",
            )
        return result
    except Exception as exc:
        result = {
            "ok": False,
            "checked_at": _now(),
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
        }
        try:
            update_account_quota_check(
                acc_id=account_id,
                result=result,
                expected_account=expected_account,
                expected_run_id=run_id,
            )
        except Exception:
            logger.exception("[Quota] 写入查限额异常状态失败: account_id=%s", account_id)
        logger.exception("[Quota] 查限额异常: %s", email)
        return result
    finally:
        with _LOCK:
            _RUNNING.discard(int(account_id))
        _QUEUE_SLOTS.release()


def _release_cancelled_check(future, account_id: int, run_id: str) -> None:
    if not future.cancelled():
        return
    result = {
        "ok": False,
        "status": "failed",
        "error": "任务在开始执行前被取消",
        "checked_at": _now(),
    }
    try:
        update_account_quota_check(acc_id=account_id, result=result, expected_run_id=run_id)
    except Exception:
        logger.exception("[Quota] 写入取消状态失败: account_id=%s", account_id)
    finally:
        with _LOCK:
            _RUNNING.discard(account_id)
        _QUEUE_SLOTS.release()


def _claim_quota_slot(account_id: int, trigger: str, *, run_id: str) -> dict | None:
    with _LOCK:
        if account_id in _RUNNING:
            return {"accepted": False, "busy": True, "error": "该账号正在查限额"}
        _RUNNING.add(account_id)
    if not _QUEUE_SLOTS.acquire(blocking=False):
        with _LOCK:
            _RUNNING.discard(account_id)
        return {"accepted": False, "busy": False, "queue_full": True, "error": "查限额队列已满，请稍后重试"}

    try:
        claimed = claim_account_quota_check(acc_id=account_id, trigger=trigger, run_id=run_id)
    except Exception:
        with _LOCK:
            _RUNNING.discard(account_id)
        _QUEUE_SLOTS.release()
        raise
    if not claimed:
        with _LOCK:
            _RUNNING.discard(account_id)
        _QUEUE_SLOTS.release()
        return {"accepted": False, "busy": True, "error": "该账号正在查限额"}

    return None


def enqueue_account_quota_check(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str = "manual",
    proxy: str | None = None,
    return_future: bool = False,
    executor: ThreadPoolExecutor | None = None,
) -> dict:
    """将单账号限额查询加入独立后台队列。"""
    account_id = int(account_id)
    email = str(email or "").strip()
    access_token = str(access_token or "").strip()
    run_id = uuid.uuid4().hex
    rejected = _claim_quota_slot(account_id, trigger, run_id=run_id)
    if rejected is not None:
        return rejected

    try:
        future = (executor or _EXECUTOR).submit(
            _run_quota_check,
            account_id=account_id,
            email=email,
            access_token=access_token,
            trigger=str(trigger or "manual"),
            proxy=proxy,
            run_id=run_id,
        )
        future.add_done_callback(lambda done: _release_cancelled_check(done, account_id, run_id))
    except Exception as exc:
        with _LOCK:
            _RUNNING.discard(account_id)
        _QUEUE_SLOTS.release()
        result = {
            "ok": False,
            "checked_at": _now(),
            "error": f"查限额入队失败: {type(exc).__name__}: {str(exc)[:160]}",
        }
        update_account_quota_check(acc_id=account_id, result=result, expected_run_id=run_id)
        return {"accepted": False, "busy": False, "error": result["error"]}

    return {
        "accepted": True,
        **({"future": future} if return_future else {}),
        "busy": False,
        "account_id": account_id,
        "email": email,
        "status": "queued",
        "trigger": str(trigger or "manual"),
    }


def enqueue_accounts_quota_bulk(
    account_ids: list[Any],
    *,
    trigger: str = "manual_bulk",
    proxy: str | None = None,
    max_batch: int = 500,
) -> dict:
    """批量校验并入队多个账号的限额查询。"""
    if not isinstance(account_ids, list) or not account_ids:
        raise ValueError("account_ids 必须是非空数组")
    if len(account_ids) > max_batch:
        raise ValueError(f"单次最多查询 {max_batch} 个账号")

    items: list[dict] = []
    skipped: list[dict] = []
    seen: set[int] = set()
    for raw in account_ids:
        try:
            acc_id = int(raw)
        except Exception:
            skipped.append({"id": raw, "reason": "ID 非法"})
            continue
        if acc_id <= 0:
            skipped.append({"id": raw, "reason": "ID 非法"})
            continue
        if acc_id in seen:
            continue
        seen.add(acc_id)
        acc = db.get_account(acc_id)
        if not acc:
            skipped.append({"id": acc_id, "reason": "账号不存在"})
            continue
        if not (acc.get("access_token") or "").strip():
            skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "缺少 access_token"})
            continue
        items.append(acc)

    started: list[dict] = []
    busy: list[dict] = []
    failed: list[dict] = []
    for acc in items:
        queued = enqueue_account_quota_check(
            account_id=int(acc["id"]),
            email=acc.get("email") or "",
            access_token=acc.get("access_token") or "",
            trigger=trigger,
            proxy=proxy,
        )
        entry = {"id": acc.get("id"), "email": acc.get("email"), **queued}
        if queued.get("accepted"):
            started.append(entry)
        elif queued.get("busy"):
            busy.append(entry)
        else:
            failed.append(entry)

    return {
        "ok": True,
        "started": started,
        "started_count": len(started),
        "busy": busy,
        "busy_count": len(busy),
        "failed": failed,
        "failed_count": len(failed),
        "skipped": skipped,
        "skipped_count": len(skipped),
    }


def queue_settings() -> dict:
    return {
        "workers": _WORKERS,
        "queue_limit": _QUEUE_LIMIT,
        "min_interval": _env_float("QUOTA_CHECK_MIN_INTERVAL", 0.3, 0.0, 30.0),
        "jitter": _env_float("QUOTA_CHECK_JITTER", 0.2, 0.0, 30.0),
    }
