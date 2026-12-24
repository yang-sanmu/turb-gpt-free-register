# -*- coding: utf-8 -*-
"""持久化账号批量任务：AT 巡检、全量查套餐（可选 AT 失效自动查活与优惠统计）、全量查活刷新 AT 等。"""
from __future__ import annotations

import logging
import os
import math
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from contextlib import contextmanager

from core.inspection_lease import acquire_inspection_lease

from core import db, live_check_service, plan_check_service
from core.chatgpt_plan import decode_jwt_payload_unverified, normalize_token

logger = logging.getLogger(__name__)
DEFAULT_WORKERS = 3
MAX_WORKERS = 100
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="account-inspection")
_CLAIM_LOCK = threading.Lock()


@dataclass
class _LiveInspectionProgress:
    running_count: int = 0
    stop_requested: bool = False
    finishing: bool = False
    db_path: str = ""


_LIVE_PROGRESS: dict[int, _LiveInspectionProgress] = {}


def _current_db_key() -> str:
    try:
        return str(db._active_sqlite_path().resolve())
    except Exception:
        return ""


def token_needs_refresh(token: str, now: float | None = None) -> bool:
    """只读取 JWT exp，不访问 API；缺失/格式错误也按失效处理。"""
    if not isinstance(token, str):
        return True
    token = normalize_token(token)
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return True
    payload = decode_jwt_payload_unverified(token)
    exp = payload.get("exp") if isinstance(payload, dict) else None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return True
    try:
        return not math.isfinite(exp) or exp <= (time.time() if now is None else now)
    except (ValueError, OverflowError):
        return True


def _check_live(account: dict, executor: ThreadPoolExecutor, trigger: str = "inspection", *, force_quota_check: bool = False) -> dict:
    extra = {"force_quota_check": True} if force_quota_check else {}
    queued = live_check_service.enqueue_account_live_check(
        account_id=account["id"], email=account.get("email", ""),
        trigger=trigger, return_future=True, executor=executor, **extra,
    )
    if not queued.get("accepted"):
        return {"ok": False, "status": "rejected", "error": queued.get("error") or "查活入队被拒绝"}
    return queued["future"].result()


def _check_plan(account: dict, executor: ThreadPoolExecutor) -> dict:
    queued = plan_check_service.enqueue_account_plan_check(
        account_id=account["id"], email=account.get("email", ""),
        access_token=account.get("access_token", ""), trigger="one_click_plan",
        return_future=True, executor=executor,
    )
    if not queued.get("accepted"):
        return {"ok": False, "status": "rejected", "error": queued.get("error") or "套餐查询入队被拒绝"}
    return queued["future"].result()


def _check_quota(account: dict, executor: ThreadPoolExecutor) -> dict:
    from core import quota_check_service

    queued = quota_check_service.enqueue_account_quota_check(
        account_id=account["id"], email=account.get("email", ""),
        access_token=account.get("access_token", ""), trigger="one_click_quota",
        return_future=True, executor=executor,
    )
    if not queued.get("accepted"):
        return {"ok": False, "status": "rejected", "error": queued.get("error") or "限额查询入队被拒绝"}
    return queued["future"].result()


def _change_email(account: dict, selection: dict, executor: ThreadPoolExecutor) -> dict:
    from core import email_change_service

    queued = email_change_service.enqueue(
        account["id"], selection["email_source"], trigger="one_click_email_change", executor=executor,
    )
    if not queued.get("accepted"):
        return {"ok": False, "error": queued.get("error") or "邮箱换绑入队被拒绝"}
    return queued["future"].result()


def _setup_password(account: dict, selection: dict, executor: ThreadPoolExecutor) -> dict:
    from core import password_setup_service

    queued = password_setup_service.enqueue_account_password_setup(
        account_id=int(account["id"]),
        trigger="one_click_password_setup",
        reset_if_exists=bool((selection or {}).get("reset_if_exists")),
        executor=executor,
    )
    if not queued.get("accepted"):
        if queued.get("skipped"):
            return {
                "ok": False,
                "skipped": True,
                "already_has_password": bool(queued.get("already_has_password")),
                "error": queued.get("error") or "账号已跳过",
            }
        return {"ok": False, "error": queued.get("error") or "设置密码入队被拒绝"}
    return queued["future"].result()


def _setup_totp(account: dict, executor: ThreadPoolExecutor) -> dict:
    from core import twofa_service

    queued = twofa_service.enqueue_account_totp_setup(
        account_id=int(account["id"]),
        email=str(account.get("email") or ""),
        access_token=str(account.get("access_token") or ""),
        trigger="one_click_totp_setup",
        proxy=str(account.get("proxy_used") or "") or None,
        executor=executor,
    )
    if not queued.get("accepted"):
        return {"ok": False, "error": queued.get("error") or "开启 2FA 入队被拒绝"}
    return queued["future"].result()


def _resume_registration(account: dict, executor: ThreadPoolExecutor) -> dict:
    from core import registration_service

    try:
        job, created = db.create_registration_resume_job(int(account["id"]))
    except (LookupError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    if not created:
        return {"skipped": True}
    try:
        future = executor.submit(registration_service._run_one_job, job["id"], job["log_file"])
    except Exception as exc:
        db.update_job(
            int(job["id"]),
            status="failed",
            expected_statuses=("pending",),
            error=f"队列提交失败：{type(exc).__name__}: {exc}"[:500],
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )
        return {"ok": False, "job_id": job["id"], "error": f"队列提交失败：{type(exc).__name__}: {exc}"}
    future.result()
    latest = db.get_job(int(job["id"])) or {}
    if latest.get("status") == "success":
        return {"ok": True, "job_id": job["id"]}
    err = str(latest.get("error_message") or ("用户手动停止" if latest.get("status") == "stopped" else "继续注册失败")).strip()
    return {"ok": False, "job_id": job["id"], "error": err}


def validate_workers(workers: int) -> int:
    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"任务线程数必须为 1–{MAX_WORKERS} 的整数")
    return workers


class InspectionStopped(RuntimeError):
    """持久化任务已结束，旧 worker 不再执行后续阶段。"""


def stop_queued_live_checks(inspection_id: int) -> bool:
    cur_db = _current_db_key()
    with _CLAIM_LOCK:
        progress = _LIVE_PROGRESS.get(inspection_id)
        if progress is None or progress.finishing:
            return False
        if progress.db_path and cur_db and progress.db_path != cur_db:
            return False
        progress.stop_requested = True
        return True


def _promo_types(result: dict) -> set[str]:
    """按套餐和优惠力度分类；同一账号同一类型只计一次。"""
    campaigns = result.get("eligible_promo_campaigns")
    if not result.get("ok") or not isinstance(campaigns, dict):
        return set()
    types = set()
    for plan, campaign in campaigns.items():
        if not isinstance(campaign, dict):
            continue
        meta = campaign.get("metadata")
        meta = meta if isinstance(meta, dict) else {}
        discount = meta.get("discount")
        percentage = discount.get("percentage") if isinstance(discount, dict) else None
        if type(percentage) in (int, float) and 0 < percentage <= 100:
            label = f"{percentage:g}%优惠"
        else:
            label = str(meta.get("promotion_type_label") or meta.get("promotion_type") or "未知优惠力度")
        types.add(f"{plan} · {label}")
    return types


def _run(run: dict, live_progress: _LiveInspectionProgress | None = None, *, resume_ids: list[int] | None = None) -> None:
    from core import account_inspection_ext as inspection_ext

    # 每个 ID 只进入一次共享迭代器；领取与统计各自加锁。
    if resume_ids is not None:
        account_ids = list(dict.fromkeys(int(x) for x in resume_ids))
    else:
        account_ids = list(dict.fromkeys(run["account_ids"]))
        run["account_ids"] = account_ids
        run["total_count"] = len(account_ids)
    run.setdefault("plan_failure_details_count", 0)
    run.setdefault("promo_type_counts", {})
    run.setdefault("no_promo_count", 0)
    run.setdefault("skipped_count", 0)
    run.setdefault("deactivated_skipped_count", 0)
    run.setdefault("processed_count", 0)
    run.setdefault("failure_count", 0)
    run.setdefault("email_change_success_count", 0)
    run.setdefault("email_change_failed_count", 0)
    run.setdefault("password_setup_success_count", 0)
    run.setdefault("password_setup_failed_count", 0)
    run.setdefault("quota_success_count", 0)
    run.setdefault("quota_failed_count", 0)
    mode = run.get("mode", "inspection")
    if mode == "totp_setup":
        run.setdefault("totp_setup_success_count", 0)
        run.setdefault("totp_setup_failed_count", 0)
    pending = iter(account_ids)
    stats_lock = threading.Lock()
    stopped = threading.Event()
    worker_ctx = threading.local()

    def persist(failure=None, item_update=None):
        kwargs = {}
        if failure is not None:
            kwargs["failure"] = failure
        if item_update is not None:
            kwargs["item_update"] = item_update
        saved = db.save_account_inspection(run, **kwargs)
        if not saved:
            raise InspectionStopped("账号任务已结束或被中断")

    def record(*, failure=None, plan_result=None, **counts):
        if failure is not None:
            counts["failure_count"] = 1
        item_update = inspection_ext.build_item_update_for_run(
            run,
            account_id=getattr(worker_ctx, "account_id", None),
            failure=failure,
            counts=counts,
            plan_result=plan_result,
        )
        with stats_lock:
            previous = {key: run[key] for key in counts}
            if plan_result is not None:
                previous["promo_type_counts"] = run["promo_type_counts"]
                updated = run["promo_type_counts"].copy()
                for promo_type in _promo_types(plan_result):
                    updated[promo_type] = updated.get(promo_type, 0) + 1
                run["promo_type_counts"] = updated
            for key, value in counts.items():
                run[key] += value
            if resume_ids is not None:
                previous.update(inspection_ext.apply_resume_round_progress(run, failure=failure, counts=counts))
            try:
                persist(failure, item_update=item_update)
            except BaseException:
                # 明细落库失败时不能让 finally 单独保存已经增加的失败计数。
                run.update(previous)
                raise

    def inspect_account(account_id, stage_executor):
        account = db.get_account(account_id)
        if account is None:
            record(skipped_count=1, processed_count=1)
            return
        if str(account.get("live_check_status") or "").strip().lower() == "deactivated":
            record(skipped_count=1, processed_count=1, deactivated_skipped_count=1, failure=dict(
                account_id=account_id, email=account.get("email", ""), status="deactivated_skipped",
                error="账号已标记为已废，本次任务跳过，不执行 AT 检查、查活及查套餐。" +
                      (" 原因：" + str(account["live_check_error"]) if account.get("live_check_error") else ""),
            ))
            return
        from core import registration_stage_guard_ext as stage_guard
        if stage_guard.blocks_run_live(account, mode=mode, selection=run.get("selection")):
            record(skipped_count=1, processed_count=1)
            return
        if run.get("selection") and (
            account.get("live_check_status") in {"queued", "running"}
            or account.get("plan_check_status") in {"queued", "running"}
            or account.get("quota_check_status") in {"queued", "running"}
            or account.get("email_change_status") in {"queued", "running"}
            or account.get("password_setup_status") in {"queued", "running"}
            or account.get("totp_setup_status") in {"queued", "running"}
            or not db.inspection_retry_still_eligible(account_id, run)
        ):
            record(skipped_count=1, processed_count=1)
            return
        if mode == "totp_setup":
            if (
                str(account.get("totp_secret") or "").strip()
                or not str(account.get("access_token") or "").strip()
                or not str(account.get("email") or "").strip()
            ):
                record(skipped_count=1, processed_count=1)
                return
            try:
                result = _setup_totp(account, stage_executor)
            except Exception as exc:
                logger.exception("批量开启 2FA 异常 account_id=%s", account_id)
                result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            ok = bool(result.get("ok"))
            record(
                checked_count=1,
                processed_count=1,
                failure=None if ok else dict(
                    account_id=account_id,
                    email=account.get("email", ""),
                    status="totp_setup_failed",
                    error=result.get("error") or "开启 2FA 失败",
                ),
                **{"totp_setup_success_count" if ok else "totp_setup_failed_count": 1},
            )
            return
        if mode == "password_setup":
            from core import password_setup_service

            if password_setup_service.account_has_password(account):
                record(skipped_count=1, processed_count=1)
                return
            try:
                result = _setup_password(account, run.get("selection") or {}, stage_executor)
            except Exception as exc:
                logger.exception("批量设置密码异常 account_id=%s", account_id)
                result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if result.get("skipped"):
                failure_detail = None
                if result.get("already_has_password"):
                    failure_detail = dict(
                        account_id=account_id,
                        email=account.get("email", ""),
                        status="password_already_set",
                        error=result.get("error") or "服务端已存在密码，已安全跳过",
                    )
                record(skipped_count=1, processed_count=1, failure=failure_detail)
                return
            ok = bool(result.get("ok"))
            record(
                checked_count=1,
                processed_count=1,
                failure=None if ok else dict(
                    account_id=account_id,
                    email=account.get("email", ""),
                    status="deactivated" if result.get("deactivated") else "password_setup_failed",
                    error=result.get("error") or "设置密码失败",
                ),
                **{"password_setup_success_count" if ok else "password_setup_failed_count": 1},
            )
            return
        if mode == "registration_resume":
            if str(account.get("access_token") or "").strip() or not db._matches_codex_status_filter(account, "password_registered"):
                record(skipped_count=1, processed_count=1)
                return
            try:
                result = _resume_registration(account, stage_executor)
            except Exception as exc:
                logger.exception("批量继续注册异常 account_id=%s", account_id)
                result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if result.get("skipped"):
                record(skipped_count=1, processed_count=1)
                return
            ok = bool(result.get("ok"))
            record(checked_count=1, processed_count=1,
                   failure=None if ok else dict(account_id=account_id, email=account.get("email", ""),
                                               status="registration_resume_failed",
                                               error=result.get("error") or "继续注册失败"),
                   **{"registration_resume_success_count" if ok else "registration_resume_failed_count": 1})
            return
        if mode == "email_change":
            from core.email_change_options import matches_skipped_domain

            if matches_skipped_domain(account.get("email", ""), run["selection"]):
                record(skipped_count=1, processed_count=1)
                return
            try:
                result = _change_email(account, run["selection"], stage_executor)
            except Exception as exc:
                logger.exception("批量换绑邮箱异常 account_id=%s", account_id)
                result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            ok = bool(result.get("ok"))
            record(checked_count=1, processed_count=1,
                   failure=None if ok else dict(account_id=account_id, email=account.get("email", ""),
                                               status="email_change_failed", error=result.get("error") or "邮箱换绑失败"),
                   **{"email_change_success_count" if ok else "email_change_failed_count": 1})
            return
        plan_auto_live = (mode == "plan_check") or (
            mode == "plan" and bool((run.get("selection") or {}).get("auto_live_on_invalid"))
        )
        if mode == "plan" and not plan_auto_live:
            try:
                result = _check_plan(account, stage_executor)
            except Exception as exc:
                logger.exception("批量查套餐异常 account_id=%s", account_id)
                result = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            ok = bool(result.get("ok"))
            record(checked_count=1, processed_count=1, plan_result=result,
                   failure=None if ok else dict(account_id=account_id, email=account.get("email", ""),
                                               status="plan_failed", error=result.get("error") or "套餐查询失败"),
                   plan_failure_details_count=int(not ok),
                   no_promo_count=int(ok and result.get("eligible_promo_campaigns") == {}),
                   **{"plan_success_count" if ok else "plan_failed_count": 1})
            return
        if plan_auto_live:
            invalid = token_needs_refresh(account.get("access_token", ""))
            if not invalid:
                try:
                    if mode == "plan_check":
                        queued = plan_check_service.enqueue_account_plan_check(
                            account_id=account_id, email=account.get("email", ""),
                            access_token=account.get("access_token", ""), trigger="bulk_plan",
                            return_future=True, executor=stage_executor,
                        )
                        plan_result = queued["future"].result() if queued.get("accepted") else {"ok": False, "error": queued.get("error") or "套餐查询入队被拒绝"}
                    else:
                        plan_result = _check_plan(account, stage_executor)
                except Exception as exc:
                    logger.exception("批量套餐查询异常 account_id=%s", account_id)
                    plan_result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
                if not plan_result.get("needs_live_check"):
                    ok = bool(plan_result.get("ok"))
                    fail_status = "plan_check_failed" if mode == "plan_check" else "plan_failed"
                    failure = None if ok else dict(account_id=account_id, email=account.get("email", ""),
                                                  status=fail_status, error=plan_result.get("error") or "套餐查询失败，未返回具体原因")
                    record(failure=failure, plan_result=plan_result,
                           **{"plan_success_count" if ok else "plan_failed_count": 1},
                           checked_count=1, processed_count=1, plan_failure_details_count=int(not ok),
                           no_promo_count=int(ok and plan_result.get("eligible_promo_campaigns") == {}))
                    return
        if mode == "quota":
            try:
                result = _check_quota(account, stage_executor)
            except Exception as exc:
                logger.exception("批量查限额异常 account_id=%s", account_id)
                result = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            ok = bool(result.get("ok"))
            record(checked_count=1, processed_count=1,
                   failure=None if ok else dict(account_id=account_id, email=account.get("email", ""),
                                               status="quota_failed", error=result.get("error") or "限额查询失败"),
                   **{"quota_success_count" if ok else "quota_failed_count": 1})
            return
        if mode == "inspection":
            invalid = token_needs_refresh(account.get("access_token", ""))
            record(checked_count=1, invalid_count=int(invalid), processed_count=int(not invalid))
            if not invalid:
                return
        try:
            live_result = (_check_live(account, stage_executor, trigger="one_click_live") if mode == "live"
                           else _check_live(account, stage_executor))
        except Exception as exc:
            logger.exception("巡检查活异常 account_id=%s", account_id)
            live_result = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
        live_ok = bool(live_result.get("ok"))
        counts = {"live_success_count" if live_ok else "live_failed_count": 1, "processed_count": 1}
        if mode == "live":
            counts["checked_count"] = 1
        elif plan_auto_live:
            counts.update(checked_count=1, invalid_count=1)
        if live_ok:
            plan_res = live_result.get("plan_result") or {}
            plan_ok = bool(plan_res.get("ok"))
            counts["plan_success_count" if plan_ok else "plan_failed_count"] = 1
            if plan_auto_live:
                counts["no_promo_count"] = int(plan_ok and plan_res.get("eligible_promo_campaigns") == {})
            if isinstance(live_result.get("quota_result"), dict):
                quota_ok = bool(live_result["quota_result"].get("ok"))
                counts["quota_success_count" if quota_ok else "quota_failed_count"] = 1
        failure = None if live_ok else dict(account_id=account_id, email=account.get("email", ""),
                                            status=live_result.get("status") or "failed",
                                            error=live_result.get("error") or "查活失败，未返回具体原因")
        if live_ok and not plan_ok:
            if plan_auto_live:
                counts["plan_failure_details_count"] = 1
            failure = dict(
                account_id=account_id,
                email=account.get("email", ""),
                status="plan_check_failed" if mode == "plan_check" else "plan_failed",
                error=(live_result.get("plan_result") or {}).get("error") or "查活成功后套餐查询失败，未返回具体原因",
            )
        record(failure=failure, plan_result=live_result.get("plan_result") if plan_auto_live and live_ok else None, **counts)

    def worker(stage_executor):
        while True:
            with _CLAIM_LOCK:
                if stopped.is_set() or (live_progress is not None and live_progress.stop_requested):
                    return
                account_id = next(pending, None)
                if account_id is None:
                    return
                if live_progress is not None:
                    live_progress.running_count += 1
            try:
                worker_ctx.account_id = account_id
                inspect_account(account_id, stage_executor)
            except BaseException:
                # 一个 worker 发生存储/执行故障后，不应让其他 worker 继续领取整份清单。
                # 已在执行中的账号仍完成收尾，避免遗留会话和队列占用。
                stopped.set()
                raise
            finally:
                worker_ctx.account_id = None
                if live_progress is not None:
                    with _CLAIM_LOCK:
                        live_progress.running_count -= 1

    try:
        workers = validate_workers(run.get("workers", DEFAULT_WORKERS))
        run["status"] = "running"
        if isinstance(run.get("current_round"), dict):
            run["current_round"] = {**run["current_round"], "status": "running"}
        persist()
        # 独立阶段线程池，不受手动查活固定线程数限制；仍复用统一账号占用与限流。
        # 阶段执行与等待它的巡检 worker 分池，避免线程池饥饿死锁。
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="inspection-stage") as stages:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="inspection-worker") as pool:
                futures = [pool.submit(worker, stages) for _ in range(min(workers, len(account_ids)))]
                for future in futures:
                    future.result()
        run["status"] = "completed"
    except InspectionStopped as exc:
        run.update(status="interrupted", error=str(exc))
    except Exception as exc:
        logger.exception("账号巡检异常")
        run.update(status="failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")
    finally:
        if live_progress is not None:
            with _CLAIM_LOCK:
                live_progress.finishing = True
                stop_requested = live_progress.stop_requested
            if run.get("items_tracked"):
                remaining = inspection_ext.count_pending_items_for_db(db, int(run["id"]))
            else:
                remaining = max(0, run["total_count"] - run["processed_count"])
            if stop_requested and run["status"] == "completed" and remaining > 0:
                run.update(status="stopped", cancelled_count=remaining)
            elif run["status"] == "completed" and remaining == 0:
                run["cancelled_count"] = 0
        if isinstance(run.get("current_round"), dict):
            cur = dict(run["current_round"])
            cur["status"] = run["status"]
            cur["finished_at"] = datetime.now().isoformat(timespec="seconds")
            run["current_round"] = cur
            run["last_activity_at"] = inspection_ext.now_activity_iso()
        run["finished_at"] = datetime.now().isoformat(timespec="seconds")
        db.save_account_inspection(run)


_STARTUP_RECOVERED = set()
_STARTUP_RECOVERY_LOCK = threading.Lock()


@contextmanager
def startup_recovery_guard():
    """巡检仍持有进程锁时，不允许恢复它和阶段任务。"""
    lease = acquire_inspection_lease()
    try:
        yield lease is not None
    finally:
        if lease is not None:
            lease.close()


@contextmanager
def app_startup_recovery_guard():
    """同一进程/数据库实例只做一次应用启动恢复。"""
    db._ensure_sqlite()
    path = db._active_sqlite_path().resolve()
    key = (os.getpid(), str(path), path.stat().st_ino)
    with _STARTUP_RECOVERY_LOCK:
        if key in _STARTUP_RECOVERED:
            # 常规队列不能重复恢复，但已释放所有权锁的孤儿巡检仍需解锁。
            with startup_recovery_guard() as can_recover:
                if can_recover:
                    _recover_orphaned_inspections()
            yield False
            return
        with startup_recovery_guard() as can_recover:
            yield can_recover
            # yield 抛错时不缓存成功，下次初始化仍能重试。
            if can_recover:
                _STARTUP_RECOVERED.add(key)


def _run_with_lease(run, lease, *, live_progress=None):
    try:
        _run(run, live_progress)
    finally:
        if live_progress is not None:
            with _CLAIM_LOCK:
                _LIVE_PROGRESS.pop(run["id"], None)
        lease.close()


def _release_cancelled_inspection(future, run, lease):
    if not future.cancelled():
        return
    with _CLAIM_LOCK:
        _LIVE_PROGRESS.pop(run["id"], None)
    try:
        cancelled = dict(run, status="interrupted", finished_at=datetime.now().isoformat(timespec="seconds"),
                         error="巡检在开始执行前被取消")
        db.save_account_inspection(cancelled)
    except Exception:
        logger.exception("写入巡检取消状态失败")
    finally:
        lease.close()


def _recover_orphaned_inspections() -> None:
    # 调用方必须持有进程锁；此时不会有执行中的巡检，可以清理异常退出遗留状态。
    db.recover_interrupted_account_inspections(
        error="账号任务执行器已退出或任务异常中断，已释放任务占用；统计保留已完成部分")


def list_inspections(limit: int = 50, offset: int = 0, *, mode: str | None = None) -> dict:
    # 不依赖重启：最后一次数据库写入失败时，下一次轮询也能解除虚假的忙碌状态。
    lease = acquire_inspection_lease()
    try:
        if lease is not None:
            _recover_orphaned_inspections()
        result = (
            db.list_account_inspections(limit=limit, offset=offset, mode=mode)
            if mode is not None
            else db.list_account_inspections(limit=limit, offset=offset)
        )
        active = result["active"]
        if active:
            cur_db = _current_db_key()
            with _CLAIM_LOCK:
                progress = _LIVE_PROGRESS.get(active["id"])
                if progress is not None and (not progress.db_path or not cur_db or progress.db_path == cur_db):
                    active.update(
                        can_stop=not (progress.stop_requested or progress.finishing),
                        stop_requested=progress.stop_requested,
                        running_count=progress.running_count,
                    )
        return result
    finally:
        if lease is not None:
            lease.close()


def _validate_selection(*, workers=DEFAULT_WORKERS, archived="0", mode="inspection", scope="all",
                        account_ids=None, filters=None, source_inspection_id=None,
                        email_source=None, skip_same_domain=False, email_domains=None,
                        reset_if_exists=False, auto_live_on_invalid=False,
                        failure_category=None, date_from=None, date_to=None):
    workers = validate_workers(workers)
    if not isinstance(mode, str) or mode not in ("inspection", "plan", "plan_check", "quota", "live", "email_change", "registration_resume", "password_setup", "totp_setup"):
        raise ValueError("任务类型必须为 inspection（巡检）、plan（查套餐）、plan_check（兼容查套餐）、quota（查限额）、live（查活刷新 AT）、email_change（换绑邮箱）、registration_resume（继续注册）、password_setup（设置密码）或 totp_setup（开启 2FA）")
    for value in (date_from, date_to):
        if value is not None and (not isinstance(value, str) or len(value) != 10):
            raise ValueError("创建日期必须为 YYYY-MM-DD")
        if value is not None:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                raise ValueError("创建日期必须为 YYYY-MM-DD") from None
    if date_from and date_to and date_from > date_to:
        raise ValueError("开始日期不能晚于结束日期")
    if type(auto_live_on_invalid) is not bool:
        raise ValueError("auto_live_on_invalid 必须为布尔值")
    if type(archived) is bool:
        archived = "only" if archived else "0"
    if not isinstance(archived, str) or archived not in ("0", "only", "all"):
        raise ValueError("归档范围必须为 0（未归档）、only（已归档）或 all（全部）")
    if not isinstance(scope, str) or scope not in {"all", "filtered", "selected", "failed", "history_failed"}:
        raise ValueError("执行范围无效")
    if scope in {"failed", "history_failed"} and mode == "inspection":
        raise ValueError("重试失败项请选择查活或查套餐")
    selection = {"scope": scope}
    if mode == "email_change":
        from core.email_change_options import validate_options
        selection.update(validate_options(email_source, skip_same_domain, email_domains))
    elif email_source is not None or skip_same_domain is not False or email_domains is not None:
        raise ValueError("只有换绑邮箱任务可以指定邮箱来源和跳过域名")
    if type(reset_if_exists) is not bool:
        raise ValueError("reset_if_exists 必须为布尔值")
    if mode == "password_setup":
        selection["reset_if_exists"] = reset_if_exists
    elif reset_if_exists is not False:
        raise ValueError("只有设置密码任务可以指定若存在密码则重设密码")
    if mode == "plan":
        if auto_live_on_invalid:
            selection["auto_live_on_invalid"] = True
    elif auto_live_on_invalid is not False:
        raise ValueError("只有查套餐任务可以指定 AT 失效时自动查活")
    if scope == "selected":
        if not isinstance(account_ids, list) or not account_ids or len(account_ids) > 10000 or any(
            type(i) is not int or not 0 < i <= 2**63 - 1 for i in account_ids
        ):
            raise ValueError("已勾选账号必须是 1–10000 个有效账号 ID")
        selection["account_ids"] = list(dict.fromkeys(account_ids))
    elif account_ids is not None:
        raise ValueError("只有已勾选范围可以指定 account_ids")
    if scope == "filtered":
        allowed = {"q", "plan", "codex_status", "totp_status", "otp_link_status", "sold_status", "listed_status", "date_from", "date_to", "paid_from", "paid_to", "email_suffix", "extract_link_status"}
        if not isinstance(filters, dict) or set(filters) - allowed or any(
            not isinstance(v, str) or len(v) > 500 for v in filters.values()
        ):
            raise ValueError("筛选条件无效")
        selection["filters"] = dict(filters)
    elif filters is not None:
        raise ValueError("只有当前筛选范围可以指定 filters")
    if scope == "history_failed":
        if type(source_inspection_id) is not int or not 0 < source_inspection_id <= 2**63 - 1:
            raise ValueError("来源任务 ID 无效")
        selection["source_inspection_id"] = source_inspection_id
    elif source_inspection_id is not None:
        raise ValueError("只有历史失败重试可以指定来源任务")
    from core import account_inspection_ext
    clean_failure_category = account_inspection_ext.validate_failure_category(
        mode=mode, scope=scope, failure_category=failure_category,
    )
    if clean_failure_category is not None:
        selection["failure_category"] = clean_failure_category
    return workers, archived, mode, selection


def preview_inspection(**options):
    _, archived, mode, selection = _validate_selection(**options)
    return db.preview_account_inspection(archived=archived, mode=mode, selection=selection)


def start_inspection(workers: int = DEFAULT_WORKERS, archived: str | bool = "0", mode: str = "inspection", *,
                     scope="all", account_ids=None, filters=None, source_inspection_id=None,
                     email_source=None, skip_same_domain=False, email_domains=None,
                     reset_if_exists=False, auto_live_on_invalid=False, failure_category=None,
                     date_from: str | None = None, date_to: str | None = None) -> tuple[dict, bool]:
    workers, archived, mode, selection = _validate_selection(
        workers=workers, archived=archived, mode=mode, scope=scope, account_ids=account_ids,
        filters=filters, source_inspection_id=source_inspection_id,
        email_source=email_source, skip_same_domain=skip_same_domain, email_domains=email_domains,
        reset_if_exists=reset_if_exists, auto_live_on_invalid=auto_live_on_invalid,
        failure_category=failure_category, date_from=date_from, date_to=date_to)
    if mode == "totp_setup":
        from config import email as _email_cfg
        if not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False)):
            raise ValueError("启用 2FA 需要先开启 USE_EMAIL_SERVICE 自动收取邮箱验证码")
    lease = acquire_inspection_lease()
    if lease is None:
        active = db.list_account_inspections()["active"]
        return active or {"status": "queued", "error": "账号任务正在启动或收尾，请稍后重试"}, False
    submitted = False
    try:
        _recover_orphaned_inspections()
        if mode == "plan_check" and scope == "all" and account_ids is None and filters is None and source_inspection_id is None:
            run, created = db.create_account_inspection(
                workers=workers, archived=archived, mode=mode, date_from=date_from, date_to=date_to,
            )
        else:
            run, created = db.create_account_inspection(
                workers=workers, archived=archived, mode=mode, selection=selection,
                date_from=date_from, date_to=date_to,
            )
        if created:
            cur_db = _current_db_key()
            live_progress = _LiveInspectionProgress(db_path=cur_db)
            with _CLAIM_LOCK:
                for old_id, old_prog in list(_LIVE_PROGRESS.items()):
                    if old_prog.db_path == cur_db:
                        _LIVE_PROGRESS.pop(old_id, None)
                _LIVE_PROGRESS[run["id"]] = live_progress
            try:
                future = _EXECUTOR.submit(_run_with_lease, run.copy(), lease, live_progress=live_progress)
                submitted = True
                future.add_done_callback(lambda done: _release_cancelled_inspection(done, run, lease))
            except Exception as exc:
                with _CLAIM_LOCK:
                    _LIVE_PROGRESS.pop(run["id"], None)
                run.update(status="failed", error=str(exc)[:200], finished_at=datetime.now().isoformat(timespec="seconds"))
                db.save_account_inspection(run)
                raise
        return {k: v for k, v in run.items() if k != "account_ids"}, created
    finally:
        if not submitted:
            lease.close()
