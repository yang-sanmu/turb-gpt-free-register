# -*- coding: utf-8 -*-
"""账号批量任务原位继续（取消续跑 / 失败重试 / 查套餐与查限额 AT 失效以查 AT 继续）执行引擎。

独立扩展模块，复用 core.account_inspection_service 的进程租约、线程池、停止排队控制与阶段执行器，
在不新建任务的前提下实时更新原任务进度、成功/失败计数、分类统计与失败明细。
"""
from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import Any

from core import account_inspection_ext as ext
from core import account_inspection_service as service
from core import db

logger = logging.getLogger(__name__)

VALID_ACTIONS = ("resume_pending", "resume_round", "retry_failed", "at_refresh")


def _default_workers_for(task: dict, action: str) -> int:
    if action == "resume_round":
        cur = task.get("current_round")
        raw = int((cur.get("workers") if isinstance(cur, dict) else None) or task.get("workers") or service.DEFAULT_WORKERS)
        return max(1, min(service.MAX_WORKERS, raw))
    raw = int(task.get("workers") or service.DEFAULT_WORKERS)
    raw = max(1, min(service.MAX_WORKERS, raw))
    if action == "at_refresh":
        return min(raw, 10)
    return raw


def _action_label(*, mode: str, action: str, stage: str | None, failure_category: str | None) -> str:
    if action == "resume_pending":
        return "继续剩余项"
    if action == "at_refresh":
        if failure_category == "at_invalid":
            return "以查询AT继续（AT失效）"
        if failure_category == "at_refresh_failed":
            return "重试查AT失败项"
        return "以查询AT继续"
    if mode == "email_change":
        if failure_category == "other":
            return "重试其他失败"
        if failure_category == "cooldown_24h":
            return "重试24h限制"
        return "重试换绑失败项"
    if mode in ("plan", "plan_check"):
        if stage == "live":
            return "重试查活失败项"
        if failure_category == "other":
            return "重试其他失败"
        if failure_category == "at_invalid":
            return "重试AT失效项"
        return "重试套餐失败项"
    if mode == "quota":
        if failure_category == "other":
            return "重试其他失败"
        if failure_category == "at_invalid":
            return "重试AT失效项"
        return "重试限额失败项"
    if mode in ("live", "inspection"):
        return "重试套餐失败项" if stage == "plan" else "重试查活失败项"
    if mode == "registration_resume":
        return "重试续注册失败项"
    if mode == "password_setup":
        return "重试设密失败项"
    if mode == "totp_setup":
        return "重试2FA失败项"
    return "重试失败项"


def _validate_continue_options(
    task: dict,
    *,
    action: Any = None,
    workers: Any = None,
    stage: Any = None,
    failure_category: Any = None,
    email_source: Any = None,
    skip_same_domain: Any = None,
    email_domains: Any = None,
) -> dict[str, Any]:
    mode = str(task.get("mode") or "inspection")
    if not isinstance(action, str) or action.strip() not in VALID_ACTIONS:
        raise ValueError("action 必须为 resume_pending、resume_round、retry_failed 或 at_refresh")
    clean_action = action.strip()

    if workers is None:
        clean_workers = _default_workers_for(task, clean_action)
    else:
        clean_workers = service.validate_workers(workers)

    clean_stage: str | None = None
    if stage is not None and str(stage).strip() != "":
        if not isinstance(stage, str) or stage.strip().lower() not in ("live", "plan"):
            raise ValueError("stage 仅支持 live 或 plan")
        clean_stage = stage.strip().lower()
        if clean_action != "retry_failed":
            raise ValueError("只有 retry_failed 可以指定 stage")
        if mode not in ("live", "inspection", "plan", "plan_check"):
            raise ValueError("当前任务类型不支持指定 stage")

    clean_cat: str | None = None
    if failure_category is not None and str(failure_category).strip() != "":
        if not isinstance(failure_category, str):
            raise ValueError("failure_category 必须为字符串")
        raw_cat = failure_category.strip().lower()
        if raw_cat != "all":
            clean_cat = raw_cat

    effective_action = clean_action
    effective_stage = clean_stage
    effective_cat = clean_cat
    effective_label = ""

    if clean_action == "resume_pending":
        if clean_cat is not None:
            raise ValueError("继续剩余项不支持指定 failure_category")
    elif clean_action == "resume_round":
        if clean_cat is not None:
            raise ValueError("继续本轮不支持指定 failure_category")
        cur = task.get("current_round")
        if not isinstance(cur, dict) or cur.get("action") not in ("retry_failed", "at_refresh"):
            raise ValueError("当前任务没有可继续的已停止重试/查AT轮次")
        if cur.get("status") not in ("stopped", "interrupted", "failed"):
            raise ValueError("当前轮次未处于可继续状态")
        effective_action = str(cur.get("action"))
        effective_stage = cur.get("stage")
        effective_cat = cur.get("failure_category")
        effective_label = f"继续{cur.get('label') or '本轮'}"
    elif clean_action == "at_refresh":
        if mode not in ("plan", "plan_check", "quota"):
            raise ValueError("只有查套餐或查限额任务支持以查询 AT 继续")
        if clean_cat is None:
            clean_cat = "at_continue"
        elif clean_cat not in ("at_continue", "at_invalid", "at_refresh_failed"):
            raise ValueError("以查询 AT 继续仅支持 at_continue、at_invalid 或 at_refresh_failed")
        effective_cat = clean_cat
    elif clean_action == "retry_failed":
        if clean_cat is not None:
            if mode == "email_change":
                if clean_cat not in ("other", "cooldown_24h"):
                    raise ValueError("换绑重试失败分类仅支持 other 或 cooldown_24h")
            elif mode in ("plan", "plan_check", "quota") and clean_stage != "live":
                if clean_cat not in ("other", "at_invalid"):
                    raise ValueError("查套餐/查限额重试失败分类仅支持 other 或 at_invalid")
            else:
                raise ValueError("当前任务类型不支持按 failure_category 重试")
        effective_cat = clean_cat

    updated_email_selection: dict[str, Any] | None = None
    has_email_override = (
        email_source is not None
        or skip_same_domain is not None
        or email_domains is not None
    )
    if has_email_override:
        if mode != "email_change":
            raise ValueError("只有换绑邮箱任务可以修改邮箱来源或跳过域名")
        from core.email_change_options import validate_options

        base_sel = dict(task.get("selection") or {})
        eff_source = base_sel.get("email_source") if email_source is None else email_source
        eff_skip = bool(base_sel.get("skip_same_domain")) if skip_same_domain is None else skip_same_domain
        eff_domains = base_sel.get("email_domains") if email_domains is None else email_domains
        validated = validate_options(eff_source, eff_skip, eff_domains)
        updated_email_selection = {**base_sel, **validated}

    return {
        "action": clean_action,
        "effective_action": effective_action,
        "workers": clean_workers,
        "stage": effective_stage,
        "failure_category": effective_cat,
        "email_selection": updated_email_selection,
        "action_label": effective_label or _action_label(
            mode=mode,
            action=effective_action,
            stage=effective_stage,
            failure_category=effective_cat,
        ),
    }


def _select_continue_targets(
    conn,
    task: dict,
    *,
    action: str,
    stage: str | None,
    failure_category: str | None,
) -> list[dict[str, Any]]:
    tid = int(task["id"])
    mode = str(task.get("mode") or "inspection")

    if action == "resume_pending":
        if not task.get("items_tracked"):
            raise ValueError("该历史任务未记录逐账号进度，无法继续剩余项")
        if not ext._items_table_exists(conn):
            return []
        rows = conn.execute(
            """SELECT account_id FROM account_inspection_items
            WHERE inspection_id=? AND state='pending'
            ORDER BY seq ASC""",
            (tid,),
        ).fetchall()
        return [{"account_id": int(r[0])} for r in rows]

    if action == "resume_round":
        cur = task.get("current_round")
        if not isinstance(cur, dict) or cur.get("action") not in ("retry_failed", "at_refresh"):
            raise ValueError("当前任务没有可继续的已停止轮次")
        round_no = int(cur.get("round") or 0)
        if cur.get("round_items_tracked") and round_no > 0 and ext._round_items_table_exists(conn):
            rows = conn.execute(
                """SELECT f.account_id, f.email, f.status, f.error, f.failed_at
                FROM account_inspection_round_items ri
                INNER JOIN account_inspection_failures f
                    ON f.inspection_id = ri.inspection_id AND f.account_id = ri.account_id
                WHERE ri.inspection_id=? AND ri.round_no=? AND ri.state='pending'
                ORDER BY ri.seq ASC""",
                (tid, round_no),
            ).fetchall()
            return [dict(r) for r in rows]
        # 兼容升级前已停止的重试/查 AT 轮次：精确排除本轮已执行过的失败项
        expected_rem = max(0, int(cur.get("total") or 0) - int(cur.get("processed") or 0))
        if expected_rem <= 0:
            return []
        raw_targets = _select_continue_targets(
            conn,
            task,
            action=str(cur.get("action")),
            stage=cur.get("stage"),
            failure_category=cur.get("failure_category"),
        )
        started_at = str(cur.get("started_at") or "")
        if started_at:
            return [t for t in raw_targets if str(t.get("failed_at") or "") < started_at]
        return raw_targets

    if not task.get("failure_details_available"):
        raise ValueError("该历史任务未保存失败明细，无法在原任务重试")

    where = ["inspection_id=?"]
    params: list[Any] = [tid]

    if action == "at_refresh":
        stage_st = "status = 'quota_failed'" if mode == "quota" else "status IN ('plan_failed','plan_check_failed')"
        at_sql = ext.plan_at_invalid_sql("error")
        if failure_category == "at_invalid":
            where.append(f"({stage_st} AND {at_sql})")
        elif failure_category == "at_refresh_failed":
            where.append("status IN ('at_refresh_failed','live_failed','failed','error','rejected')")
        else:
            where.append(f"(({stage_st} AND {at_sql}) OR status IN ('at_refresh_failed','live_failed','failed','error','rejected'))")
    elif action == "retry_failed":
        if mode == "email_change":
            where.append("status = 'email_change_failed'")
            if failure_category == "cooldown_24h":
                where.append(ext.email_change_cooldown_sql("error"))
            elif failure_category == "other":
                where.append(f"NOT {ext.email_change_cooldown_sql('error')}")
        elif mode in ("plan", "plan_check"):
            if stage == "live":
                where.append("status IN ('at_refresh_failed','live_failed','failed','error','rejected')")
            else:
                where.append("status IN ('plan_failed','plan_check_failed')")
                if failure_category == "at_invalid":
                    where.append(ext.plan_at_invalid_sql("error"))
                elif failure_category == "other":
                    where.append(f"NOT {ext.plan_at_invalid_sql('error')}")
        elif mode == "quota":
            where.append("status = 'quota_failed'")
            if failure_category == "at_invalid":
                where.append(ext.plan_at_invalid_sql("error"))
            elif failure_category == "other":
                where.append(f"NOT {ext.plan_at_invalid_sql('error')}")
        elif mode in ("live", "inspection"):
            if stage == "plan":
                where.append("status IN ('plan_failed','plan_check_failed')")
            else:
                where.append("status IN ('failed','error','rejected','live_failed','at_refresh_failed')")
        elif mode == "registration_resume":
            where.append("status = 'registration_resume_failed'")
        elif mode == "password_setup":
            where.append("status = 'password_setup_failed'")
        elif mode == "totp_setup":
            where.append("status = 'totp_setup_failed'")

    rows = conn.execute(
        f"""SELECT account_id, email, status, error, failed_at
        FROM account_inspection_failures
        WHERE {' AND '.join(where)}
        ORDER BY account_id ASC""",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def _is_account_busy(account: dict) -> bool:
    for key in (
        "live_check_status",
        "plan_check_status",
        "quota_check_status",
        "email_change_status",
        "password_setup_status",
        "totp_setup_status",
    ):
        if str(account.get(key) or "").strip().lower() in {"queued", "running"}:
            return True
    return False


def _email_matches_history(account: dict, target_email: str) -> bool:
    needle = str(target_email or "").strip().lower()
    if not needle:
        return True
    if str(account.get("email") or "").strip().lower() == needle:
        return True
    if str(account.get("original_email") or "").strip().lower() == needle:
        return True
    history = account.get("email_history")
    if isinstance(history, list):
        return any(str(item or "").strip().lower() == needle for item in history)
    return False


def _classify_retry_precheck(
    account: dict | None,
    target: dict[str, Any],
    *,
    run: dict,
    action: str,
    stage: str | None,
) -> tuple[str, Any]:
    """判定失败项在重试/查 AT 继续前的最新外部状态（确认 4A 规则）。"""
    mode = str(run.get("mode") or "inspection")
    failed_at = str(target.get("failed_at") or "")
    target_email = str(target.get("email") or "").strip().lower()

    if account is None:
        return "external_skipped", "账号已删除"

    # 换绑成功会修改当前 email，必须先判断外部换绑成功，再判断邮箱是否不匹配。
    if mode == "email_change":
        ec_status = str(account.get("email_change_status") or "").strip().lower()
        ec_ts = str(account.get("email_change_completed_at") or "")
        if ec_status == "success" and ec_ts >= failed_at and _email_matches_history(account, target_email):
            return "external_success", None

    cur_email = str(account.get("email") or "").strip().lower()
    if target_email and cur_email != target_email:
        return "external_skipped", "账号已更换邮箱"

    if str(account.get("live_check_status") or "").strip().lower() == "deactivated":
        return "external_deactivated", str(account.get("live_check_error") or "账号已废")

    if _is_account_busy(account):
        return "busy", None

    from core import registration_stage_guard_ext as stage_guard
    if stage_guard.blocks_live_retry(account, mode=mode, action=action, stage=stage):
        # 与 busy 相同：本轮跳过但保留失败项，继续注册拿到 AT 后仍可在原任务重试。
        return "registration_pending", stage_guard.SKIP_REASON

    # 判断该阶段是否在失败之后已于任务外部成功
    if mode in ("plan", "plan_check") and stage != "live":
        plan_status = str(account.get("plan_check_status") or "").strip().lower()
        plan_ts = str(account.get("plan_check_completed_at") or account.get("plan_checked_at") or "")
        if plan_status == "success" and plan_ts >= failed_at:
            plan_res = {"ok": True}
            if isinstance(account.get("eligible_promo_campaigns"), dict):
                plan_res["eligible_promo_campaigns"] = account["eligible_promo_campaigns"]
            return "external_success", plan_res
    elif mode == "quota":
        quota_status = str(account.get("quota_check_status") or "").strip().lower()
        quota_ts = str(account.get("quota_check_completed_at") or account.get("quota_checked_at") or "")
        if quota_status == "success" and quota_ts >= failed_at:
            return "external_success", None
    elif mode in ("live", "inspection") or (mode in ("plan", "plan_check") and stage == "live"):
        if stage == "plan":
            plan_status = str(account.get("plan_check_status") or "").strip().lower()
            plan_ts = str(account.get("plan_check_completed_at") or account.get("plan_checked_at") or "")
            if plan_status == "success" and plan_ts >= failed_at:
                plan_res = {"ok": True}
                if isinstance(account.get("eligible_promo_campaigns"), dict):
                    plan_res["eligible_promo_campaigns"] = account["eligible_promo_campaigns"]
                return "external_success", plan_res
        else:
            live_status = str(account.get("live_check_status") or "").strip().lower()
            live_ts = str(account.get("live_check_completed_at") or account.get("live_checked_at") or "")
            if live_status == "live" and live_ts >= failed_at:
                plan_status = str(account.get("plan_check_status") or "").strip().lower()
                plan_ts = str(account.get("plan_check_completed_at") or account.get("plan_checked_at") or "")
                if plan_status == "success" and plan_ts >= failed_at:
                    plan_res = {"ok": True}
                    if isinstance(account.get("eligible_promo_campaigns"), dict):
                        plan_res["eligible_promo_campaigns"] = account["eligible_promo_campaigns"]
                    return "external_success", {"plan_ok": True, "plan_result": plan_res}
                if plan_status == "failed" and plan_ts >= failed_at:
                    return "external_live_ok_plan_failed", str(account.get("plan_check_error") or "外部查活成功后套餐查询失败")
                # 外部仅刷新了 AT 尚未查套餐，继续执行原重试链路以补齐套餐结果。
                return "run", None
    elif mode == "registration_resume":
        if str(account.get("access_token") or "").strip():
            return "external_success", None
        if not db._matches_codex_status_filter(account, "password_registered"):
            return "external_skipped", "账号注册阶段已变化"
    elif mode == "password_setup":
        from core import password_setup_service

        if password_setup_service.account_has_password(account):
            ps_status = str(account.get("password_setup_status") or "").strip().lower()
            ps_ts = str(account.get("password_setup_completed_at") or "")
            if ps_status == "success" and ps_ts >= failed_at:
                return "external_success", None
            return "external_skipped", "账号已有密码"
    elif mode == "totp_setup":
        if str(account.get("totp_secret") or "").strip():
            return "external_success", None
        if not str(account.get("access_token") or "").strip() or not cur_email:
            return "external_skipped", "账号缺少 access_token 或邮箱"

    if mode == "email_change":
        from core.email_change_options import matches_skipped_domain

        if matches_skipped_domain(account.get("email", ""), run.get("selection") or {}):
            return "external_skipped", "同域名跳过"

    return "run", None


def preview_continue_inspection(
    inspection_id: int,
    *,
    action: Any = None,
    workers: Any = None,
    stage: Any = None,
    failure_category: Any = None,
    email_source: Any = None,
    skip_same_domain: Any = None,
    email_domains: Any = None,
) -> dict[str, Any]:
    with closing(db._inspection_conn()) as conn:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT payload FROM account_inspections WHERE id=?",
            (int(inspection_id),),
        ).fetchone()
        if row is None:
            raise LookupError("任务不存在")
        task = json.loads(row[0])
        if task.get("status") in {"queued", "running"}:
            raise ValueError("该任务正在执行中，请等待结束后操作")

        opts = _validate_continue_options(
            task,
            action=action,
            workers=workers,
            stage=stage,
            failure_category=failure_category,
            email_source=email_source,
            skip_same_domain=skip_same_domain,
            email_domains=email_domains,
        )
        effective_task = dict(task)
        if opts["email_selection"] is not None:
            effective_task["selection"] = opts["email_selection"]

        targets = _select_continue_targets(
            conn,
            effective_task,
            action=opts["action"],
            stage=opts["stage"],
            failure_category=opts["failure_category"],
        )

    executable_count = 0
    external_resolved_count = 0
    deactivated_count = 0
    skipped_count = 0
    busy_count = 0

    mode = str(effective_task.get("mode") or "inspection")
    selection = effective_task.get("selection") or {}
    from core import db_perf_ext

    accounts_map = db_perf_ext.get_accounts_by_ids(db, [t["account_id"] for t in targets])
    for target in targets:
        acc = accounts_map.get(int(target["account_id"]))
        if opts["action"] == "resume_pending":
            if acc is None:
                skipped_count += 1
            elif str(acc.get("live_check_status") or "").strip().lower() == "deactivated":
                deactivated_count += 1
            elif _is_account_busy(acc):
                busy_count += 1
            elif mode == "email_change" and _is_email_change_skipped_domain(acc, selection):
                skipped_count += 1
            elif mode == "password_setup" and _account_has_password_safe(acc):
                skipped_count += 1
            elif mode == "totp_setup" and (
                str(acc.get("totp_secret") or "").strip()
                or not str(acc.get("access_token") or "").strip()
                or not str(acc.get("email") or "").strip()
            ):
                skipped_count += 1
            elif mode == "registration_resume" and (
                str(acc.get("access_token") or "").strip()
                or not db._matches_codex_status_filter(acc, "password_registered")
            ):
                skipped_count += 1
            else:
                executable_count += 1
        else:
            kind, _ = _classify_retry_precheck(
                acc,
                target,
                run=effective_task,
                action=opts["effective_action"],
                stage=opts["stage"],
            )
            if kind == "run":
                executable_count += 1
            elif kind == "external_success":
                external_resolved_count += 1
            elif kind == "external_deactivated":
                deactivated_count += 1
            elif kind == "busy":
                busy_count += 1
            elif kind == "external_live_ok_plan_failed":
                skipped_count += 1
            else:
                skipped_count += 1

    return {
        "task_id": int(task["id"]),
        "mode": str(task.get("mode") or "inspection"),
        "action": opts["action"],
        "action_label": opts["action_label"],
        "stage": opts["stage"],
        "failure_category": opts["failure_category"],
        "total_count": len(targets),
        "executable_count": executable_count,
        "external_resolved_count": external_resolved_count,
        "deactivated_count": deactivated_count,
        "skipped_count": skipped_count,
        "busy_count": busy_count,
        "default_workers": _default_workers_for(task, opts["action"]),
        "selection": effective_task.get("selection") or {},
    }


def _is_email_change_skipped_domain(account: dict, selection: dict) -> bool:
    from core.email_change_options import matches_skipped_domain

    return bool(matches_skipped_domain(account.get("email", ""), selection))


def _account_has_password_safe(account: dict) -> bool:
    from core import password_setup_service

    return bool(password_setup_service.account_has_password(account))


def _reopen_inspection_for_continue(
    inspection_id: int,
    *,
    action: Any = None,
    workers: Any = None,
    stage: Any = None,
    failure_category: Any = None,
    email_source: Any = None,
    skip_same_domain: Any = None,
    email_domains: Any = None,
) -> tuple[dict, list[dict[str, Any]], dict[str, Any], bool]:
    with closing(db._inspection_conn()) as conn:
        with conn:
            ext.ensure_ext_schema(conn, db_module=db)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT payload FROM account_inspections WHERE status IN ('queued','running')"
            ).fetchone()
            if active:
                existing = json.loads(active[0])
                return existing, [], {}, False

            row = conn.execute(
                "SELECT payload FROM account_inspections WHERE id=?",
                (int(inspection_id),),
            ).fetchone()
            if row is None:
                raise LookupError("任务不存在")
            run = json.loads(row[0])
            if run.get("status") in {"queued", "running"}:
                return run, [], {}, False

            opts = _validate_continue_options(
                run,
                action=action,
                workers=workers,
                stage=stage,
                failure_category=failure_category,
                email_source=email_source,
                skip_same_domain=skip_same_domain,
                email_domains=email_domains,
            )
            if run.get("mode") == "totp_setup":
                from config import email as _email_cfg

                if not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False)):
                    raise ValueError("启用 2FA 需要先开启 USE_EMAIL_SERVICE 自动收取邮箱验证码")

            if opts["email_selection"] is not None:
                run["selection"] = opts["email_selection"]

            targets = _select_continue_targets(
                conn,
                run,
                action=opts["action"],
                stage=opts["stage"],
                failure_category=opts["failure_category"],
            )
            if not targets:
                raise ValueError("当前没有可继续或可重试的账号")

            now_s = ext.now_iso()
            now_act = ext.now_activity_iso()
            run["status"] = "queued"
            run["workers"] = opts["workers"]
            run["finished_at"] = None
            run["error"] = ""
            run["last_activity_at"] = now_act
            run["last_continued_at"] = now_s

            if opts["action"] == "resume_round":
                cur = dict(run.get("current_round") or {})
                round_no = int(cur.get("round") or run.get("continue_rounds_count") or 1)
                cur["round"] = round_no
                cur["status"] = "queued"
                cur["finished_at"] = None
                cur["workers"] = opts["workers"]
                cur.setdefault("failure_categories", {})
                if not cur.get("round_items_tracked"):
                    conn.executemany(
                        """INSERT OR IGNORE INTO account_inspection_round_items
                        (inspection_id, round_no, account_id, seq, state)
                        VALUES (?, ?, ?, ?, 'pending')""",
                        [(int(run["id"]), round_no, int(t["account_id"]), seq) for seq, t in enumerate(targets)],
                    )
                    if not cur.get("failure_categories") and int(cur.get("failed") or 0) > 0 and cur.get("started_at"):
                        in_round_rows = conn.execute(
                            """SELECT status, error FROM account_inspection_failures
                            WHERE inspection_id=? AND failed_at >= ?""",
                            (int(run["id"]), str(cur.get("started_at"))),
                        ).fetchall()
                        rebuilt_cats: dict[str, int] = {}
                        run_mode = str(run.get("mode") or "") or None
                        for fr in in_round_rows:
                            ck, _ = ext.classify_failure(fr["status"], fr["error"], mode=run_mode)
                            if ck and ck != "deactivated":
                                rebuilt_cats[ck] = int(rebuilt_cats.get(ck) or 0) + 1
                        if rebuilt_cats:
                            cur["failure_categories"] = rebuilt_cats
                    cur["total"] = int(cur.get("processed") or 0) + len(targets)
                    cur["round_items_tracked"] = True
                run["current_round"] = cur
            else:
                round_no = int(run.get("continue_rounds_count") or 0) + 1
                run["continue_rounds_count"] = round_no
                cur_round = {
                    "round": round_no,
                    "action": opts["action"],
                    "label": opts["action_label"],
                    "stage": opts["stage"],
                    "failure_category": opts["failure_category"],
                    "workers": opts["workers"],
                    "total": len(targets),
                    "processed": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "deactivated": 0,
                    "skipped": 0,
                    "reclassified_other": 0,
                    "failure_categories": {},
                    "started_at": now_s,
                    "finished_at": None,
                    "status": "queued",
                }
                if opts["action"] in ("retry_failed", "at_refresh"):
                    conn.executemany(
                        """INSERT OR REPLACE INTO account_inspection_round_items
                        (inspection_id, round_no, account_id, seq, state)
                        VALUES (?, ?, ?, ?, 'pending')""",
                        [(int(run["id"]), round_no, int(t["account_id"]), seq) for seq, t in enumerate(targets)],
                    )
                    cur_round["round_items_tracked"] = True
                run["current_round"] = cur_round
                if opts["action"] == "resume_pending":
                    run["cancelled_count"] = len(targets)

            cursor = conn.execute(
                """UPDATE account_inspections SET status=?, payload=?
                WHERE id=? AND status NOT IN ('queued', 'running')""",
                (run["status"], db._inspection_payload(run), int(run["id"])),
            )
            if cursor.rowcount != 1:
                raise ValueError("任务状态已变化，请刷新后重试")
            return run, targets, opts, True


def _counter_spec_for_prev_status(mode: str, prev_status: str) -> tuple[str, str, bool]:
    """返回 (fail_counter_key, success_counter_key, fail_counter_includes_deactivated)。"""
    st = str(prev_status or "").strip().lower()
    if st == "email_change_failed":
        return "email_change_failed_count", "email_change_success_count", False
    if st in ("plan_failed", "plan_check_failed"):
        return "plan_failed_count", "plan_success_count", False
    if st == "quota_failed":
        return "quota_failed_count", "quota_success_count", False
    if st == "registration_resume_failed":
        return "registration_resume_failed_count", "registration_resume_success_count", False
    if st == "password_setup_failed":
        return "password_setup_failed_count", "password_setup_success_count", True
    if st == "totp_setup_failed":
        return "totp_setup_failed_count", "totp_setup_success_count", False
    if st == "at_refresh_failed":
        if mode == "quota":
            return "quota_failed_count", "quota_success_count", False
        if mode in ("plan", "plan_check"):
            return "plan_failed_count", "plan_success_count", False
        return "live_failed_count", "live_success_count", True
    return "live_failed_count", "live_success_count", True


def _ensure_account_marked_deactivated(account_id: int, error: str) -> None:
    """查 AT 返回已废时兜底确保账号库已标废（真实查活已写回，此处保证测试/异常路径不漏标）。"""
    acc = db.get_account(account_id)
    if acc is not None and str(acc.get("live_check_status") or "").strip().lower() != "deactivated":
        db.update_account_liveness(
            account_id,
            {
                "ok": False,
                "status": "deactivated",
                "checked_at": ext.now_iso(),
                "error": error or "account_deactivated",
            },
        )


def _run_retry_round(
    run: dict,
    targets: list[dict[str, Any]],
    *,
    live_progress: service._LiveInspectionProgress,
    action: str,
    stage: str | None,
) -> None:
    mode = str(run.get("mode") or "inspection")
    run.setdefault("plan_failure_details_count", 0)
    run.setdefault("promo_type_counts", {})
    run.setdefault("no_promo_count", 0)
    run.setdefault("skipped_count", 0)
    run.setdefault("deactivated_skipped_count", 0)
    run.setdefault("processed_count", 0)
    run.setdefault("failure_count", 0)
    run.setdefault("live_success_count", 0)
    run.setdefault("live_failed_count", 0)
    run.setdefault("plan_success_count", 0)
    run.setdefault("plan_failed_count", 0)
    run.setdefault("quota_success_count", 0)
    run.setdefault("quota_failed_count", 0)
    run.setdefault("email_change_success_count", 0)
    run.setdefault("email_change_failed_count", 0)
    run.setdefault("registration_resume_success_count", 0)
    run.setdefault("registration_resume_failed_count", 0)
    run.setdefault("password_setup_success_count", 0)
    run.setdefault("password_setup_failed_count", 0)
    if mode == "totp_setup":
        run.setdefault("totp_setup_success_count", 0)
        run.setdefault("totp_setup_failed_count", 0)

    pending = iter(targets)
    stats_lock = threading.Lock()
    stopped = threading.Event()

    def persist(failure=None, item_update=None):
        saved = db.save_account_inspection(run, failure=failure, item_update=item_update)
        if not saved:
            raise service.InspectionStopped("账号任务已结束或被中断")

    def apply_delta(
        *,
        deltas: dict[str, int] | None = None,
        round_deltas: dict[str, int] | None = None,
        plan_result: dict | None = None,
        failure: dict | None = None,
        item_update: dict | None = None,
    ) -> None:
        deltas = deltas or {}
        round_deltas = round_deltas or {}
        round_no = int((run.get("current_round") or {}).get("round") or 0)
        if item_update is not None and round_no > 0:
            item_update = {**item_update, "round_no": round_no}
        with stats_lock:
            previous: dict[str, Any] = {}
            for key, delta in deltas.items():
                previous[key] = run.get(key, 0)
                run[key] = max(0, int(run.get(key) or 0) + int(delta))
            if plan_result is not None and plan_result.get("ok"):
                previous["promo_type_counts"] = run["promo_type_counts"]
                updated_promos = dict(run["promo_type_counts"])
                for pt in service._promo_types(plan_result):
                    updated_promos[pt] = int(updated_promos.get(pt) or 0) + 1
                run["promo_type_counts"] = updated_promos
                if plan_result.get("eligible_promo_campaigns") == {}:
                    previous.setdefault("no_promo_count", run.get("no_promo_count", 0))
                    run["no_promo_count"] = int(run.get("no_promo_count") or 0) + 1
            if isinstance(run.get("current_round"), dict):
                previous["current_round"] = dict(run["current_round"])
                cur = dict(run["current_round"])
                for rkey, rdelta in round_deltas.items():
                    cur[rkey] = int(cur.get(rkey) or 0) + int(rdelta)
                if int(round_deltas.get("failed") or 0) > 0 and failure is not None:
                    cat_key, _ = ext.classify_failure(
                        failure.get("status"),
                        failure.get("error"),
                        mode=mode,
                    )
                    if cat_key and cat_key != "deactivated":
                        cats = dict(cur.get("failure_categories") or {})
                        cats[cat_key] = int(cats.get(cat_key) or 0) + 1
                        cur["failure_categories"] = cats
                run["current_round"] = cur
            try:
                persist(failure=failure, item_update=item_update)
            except BaseException:
                run.update(previous)
                raise

    def process_target(target: dict[str, Any], stage_executor: ThreadPoolExecutor) -> None:
        account_id = int(target["account_id"])
        prev_status = str(target.get("status") or "").strip().lower()
        fail_key, ok_key, fail_includes_deactivated = _counter_spec_for_prev_status(mode, prev_status)
        is_plan_detail = prev_status in ("plan_failed", "plan_check_failed") or (
            prev_status == "at_refresh_failed" and mode in ("plan", "plan_check")
        )
        account = db.get_account(account_id)
        email_snap = str((account or {}).get("email") or target.get("email") or "")

        pre_kind, pre_val = _classify_retry_precheck(
            account,
            target,
            run=run,
            action=action,
            stage=stage,
        )
        if pre_kind in ("busy", "registration_pending"):
            apply_delta(
                round_deltas={"processed": 1, "skipped": 1},
                item_update={"account_id": account_id, "round_only_done": True},
            )
            return
        if pre_kind == "external_skipped":
            deltas = {fail_key: -1, "skipped_count": 1, "failure_count": -1}
            if is_plan_detail:
                deltas["plan_failure_details_count"] = -1
            apply_delta(
                deltas=deltas,
                round_deltas={"processed": 1, "skipped": 1},
                item_update={
                    "account_id": account_id,
                    "state": "skipped",
                    "outcome_stage": mode,
                    "failure_status": "",
                    "delete_failure": True,
                },
            )
            return
        if pre_kind == "external_deactivated":
            deltas: dict[str, int] = {}
            if not fail_includes_deactivated:
                deltas[fail_key] = -1
                if is_plan_detail:
                    deltas["plan_failure_details_count"] = -1
            apply_delta(
                deltas=deltas,
                round_deltas={"processed": 1, "deactivated": 1},
                failure={
                    "account_id": account_id,
                    "email": email_snap,
                    "status": "deactivated",
                    "error": str(pre_val or "账号已废"),
                },
                item_update={
                    "account_id": account_id,
                    "state": "deactivated",
                    "outcome_stage": mode,
                    "failure_status": "deactivated",
                    "upsert_failure": True,
                },
            )
            return
        if pre_kind == "external_live_ok_plan_failed":
            plan_fail_st = "plan_check_failed" if mode == "plan_check" else "plan_failed"
            deltas = {"live_failed_count": -1, "live_success_count": 1, "plan_failed_count": 1}
            if mode in ("plan", "plan_check"):
                deltas["plan_failure_details_count"] = 1
            apply_delta(
                deltas=deltas,
                round_deltas={"processed": 1, "failed": 1},
                failure={
                    "account_id": account_id,
                    "email": email_snap,
                    "status": plan_fail_st,
                    "error": str(pre_val or "外部查活成功后套餐查询失败"),
                },
                item_update={
                    "account_id": account_id,
                    "state": "failed",
                    "outcome_stage": "plan",
                    "failure_status": plan_fail_st,
                    "upsert_failure": True,
                },
            )
            return
        if pre_kind == "external_success":
            deltas = {fail_key: -1, ok_key: 1, "failure_count": -1}
            if is_plan_detail:
                deltas["plan_failure_details_count"] = -1
            plan_res_for_promo = None
            if mode in ("plan", "plan_check") and isinstance(pre_val, dict):
                if fail_key == "live_failed_count":
                    if pre_val.get("plan_ok"):
                        deltas["plan_success_count"] = 1
                        plan_res_for_promo = pre_val.get("plan_result")
                    elif pre_val.get("ok"):
                        deltas["plan_success_count"] = 1
                        plan_res_for_promo = pre_val
                else:
                    plan_res_for_promo = pre_val
            elif mode in ("live", "inspection") and fail_key == "live_failed_count" and isinstance(pre_val, dict):
                if pre_val.get("plan_ok"):
                    deltas["plan_success_count"] = 1
            apply_delta(
                deltas=deltas,
                round_deltas={"processed": 1, "succeeded": 1},
                plan_result=plan_res_for_promo,
                item_update={
                    "account_id": account_id,
                    "state": "success",
                    "outcome_stage": mode,
                    "failure_status": "",
                    "promo_types": sorted(service._promo_types(plan_res_for_promo)) if plan_res_for_promo else [],
                    "no_promo": bool(plan_res_for_promo and plan_res_for_promo.get("eligible_promo_campaigns") == {}),
                    "delete_failure": True,
                },
            )
            return

        assert account is not None

        # ---------------- 路径 A：查套餐 / 查限额「以查询 AT 继续」 ----------------
        if action == "at_refresh":
            try:
                live_result = service._check_live(
                    account,
                    stage_executor,
                    trigger="one_click_live",
                    force_quota_check=(mode == "quota"),
                )
            except Exception as exc:
                logger.exception("原任务以查询 AT 继续异常 account_id=%s", account_id)
                live_result = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}

            live_status = str(live_result.get("status") or "").strip().lower()
            if live_status == "deactivated":
                err_text = str(live_result.get("error") or "account_deactivated")
                _ensure_account_marked_deactivated(account_id, err_text)
                deltas = {}
                if not fail_includes_deactivated:
                    deltas[fail_key] = -1
                    if is_plan_detail:
                        deltas["plan_failure_details_count"] = -1
                apply_delta(
                    deltas=deltas,
                    round_deltas={"processed": 1, "deactivated": 1},
                    failure={
                        "account_id": account_id,
                        "email": email_snap,
                        "status": "deactivated",
                        "error": err_text,
                    },
                    item_update={
                        "account_id": account_id,
                        "state": "deactivated",
                        "outcome_stage": "at_refresh",
                        "failure_status": "deactivated",
                        "upsert_failure": True,
                    },
                )
                return

            if not live_result.get("ok"):
                err_text = str(live_result.get("error") or "查活刷新 AT 失败，未返回具体原因")
                new_status = (
                    str(live_result.get("status") or "failed")
                    if fail_key == "live_failed_count"
                    else "at_refresh_failed"
                )
                apply_delta(
                    deltas={},
                    round_deltas={"processed": 1, "failed": 1},
                    failure={
                        "account_id": account_id,
                        "email": email_snap,
                        "status": new_status,
                        "error": err_text,
                    },
                    item_update={
                        "account_id": account_id,
                        "state": "failed",
                        "outcome_stage": "at_refresh",
                        "failure_status": new_status,
                        "upsert_failure": True,
                    },
                )
                return

            # 查 AT 成功 -> 检查顺带套餐/限额结果，缺失时用最新 AT 兜底补查一次
            if mode == "quota":
                stage_res = live_result.get("quota_result")
                if not isinstance(stage_res, dict):
                    refreshed = db.get_account(account_id) or account
                    if live_result.get("access_token"):
                        refreshed = {**refreshed, "access_token": live_result["access_token"]}
                    try:
                        stage_res = service._check_quota(refreshed, stage_executor)
                    except Exception as exc:
                        stage_res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
                if stage_res.get("ok"):
                    deltas = {fail_key: -1, "quota_success_count": 1, "failure_count": -1}
                    apply_delta(
                        deltas=deltas,
                        round_deltas={"processed": 1, "succeeded": 1},
                        item_update={
                            "account_id": account_id,
                            "state": "success",
                            "outcome_stage": "quota",
                            "failure_status": "",
                            "delete_failure": True,
                        },
                    )
                    return
                err_text = str(stage_res.get("error") or "查AT成功后限额查询失败，未返回具体原因")
                round_deltas = {"processed": 1, "failed": 1}
                if not ext.is_plan_at_invalid(err_text):
                    round_deltas["reclassified_other"] = 1
                apply_delta(
                    deltas={},
                    round_deltas=round_deltas,
                    failure={
                        "account_id": account_id,
                        "email": email_snap,
                        "status": "quota_failed",
                        "error": err_text,
                    },
                    item_update={
                        "account_id": account_id,
                        "state": "failed",
                        "outcome_stage": "quota",
                        "failure_status": "quota_failed",
                        "upsert_failure": True,
                    },
                )
                return

            # mode in ('plan', 'plan_check')
            plan_res = live_result.get("plan_result")
            if not isinstance(plan_res, dict):
                refreshed = db.get_account(account_id) or account
                if live_result.get("access_token"):
                    refreshed = {**refreshed, "access_token": live_result["access_token"]}
                try:
                    plan_res = service._check_plan(refreshed, stage_executor)
                except Exception as exc:
                    plan_res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if plan_res.get("ok"):
                deltas = {fail_key: -1, "plan_success_count": 1, "failure_count": -1}
                if fail_key == "live_failed_count":
                    deltas["live_success_count"] = 1
                elif is_plan_detail:
                    deltas["plan_failure_details_count"] = -1
                apply_delta(
                    deltas=deltas,
                    round_deltas={"processed": 1, "succeeded": 1},
                    plan_result=plan_res,
                    item_update={
                        "account_id": account_id,
                        "state": "success",
                        "outcome_stage": "plan",
                        "failure_status": "",
                        "promo_types": sorted(service._promo_types(plan_res)),
                        "no_promo": bool(plan_res.get("eligible_promo_campaigns") == {}),
                        "delete_failure": True,
                    },
                )
                return

            plan_fail_status = "plan_check_failed" if mode == "plan_check" else "plan_failed"
            err_text = str(plan_res.get("error") or "查AT成功后套餐查询失败，未返回具体原因")
            deltas = {}
            if fail_key == "live_failed_count":
                deltas = {
                    "live_failed_count": -1,
                    "live_success_count": 1,
                    "plan_failed_count": 1,
                    "plan_failure_details_count": 1,
                }
            round_deltas = {"processed": 1, "failed": 1}
            if not ext.is_plan_at_invalid(err_text):
                round_deltas["reclassified_other"] = 1
            apply_delta(
                deltas=deltas,
                round_deltas=round_deltas,
                failure={
                    "account_id": account_id,
                    "email": email_snap,
                    "status": plan_fail_status,
                    "error": err_text,
                },
                item_update={
                    "account_id": account_id,
                    "state": "failed",
                    "outcome_stage": "plan",
                    "failure_status": plan_fail_status,
                    "upsert_failure": True,
                },
            )
            return

        # ---------------- 路径 B：原任务内重试失败项 (retry_failed) ----------------
        if mode == "email_change":
            try:
                res = service._change_email(account, run.get("selection") or {}, stage_executor)
            except Exception as exc:
                logger.exception("原任务重试换绑异常 account_id=%s", account_id)
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if res.get("ok"):
                apply_delta(
                    deltas={"email_change_failed_count": -1, "email_change_success_count": 1, "failure_count": -1},
                    round_deltas={"processed": 1, "succeeded": 1},
                    item_update={"account_id": account_id, "state": "success", "outcome_stage": "email_change", "failure_status": "", "delete_failure": True},
                )
            else:
                apply_delta(
                    round_deltas={"processed": 1, "failed": 1},
                    failure={"account_id": account_id, "email": email_snap, "status": "email_change_failed", "error": res.get("error") or "邮箱换绑失败"},
                    item_update={"account_id": account_id, "state": "failed", "outcome_stage": "email_change", "failure_status": "email_change_failed", "upsert_failure": True},
                )
            return

        if mode in ("plan", "plan_check") and stage != "live":
            try:
                res = service._check_plan(account, stage_executor)
            except Exception as exc:
                logger.exception("原任务重试查套餐异常 account_id=%s", account_id)
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if res.get("ok"):
                deltas = {"plan_failed_count": -1, "plan_success_count": 1, "failure_count": -1}
                if is_plan_detail:
                    deltas["plan_failure_details_count"] = -1
                apply_delta(
                    deltas=deltas,
                    round_deltas={"processed": 1, "succeeded": 1},
                    plan_result=res,
                    item_update={
                        "account_id": account_id,
                        "state": "success",
                        "outcome_stage": "plan",
                        "failure_status": "",
                        "promo_types": sorted(service._promo_types(res)),
                        "no_promo": bool(res.get("eligible_promo_campaigns") == {}),
                        "delete_failure": True,
                    },
                )
            else:
                fail_st = "plan_check_failed" if mode == "plan_check" else "plan_failed"
                apply_delta(
                    round_deltas={"processed": 1, "failed": 1},
                    failure={"account_id": account_id, "email": email_snap, "status": fail_st, "error": res.get("error") or "套餐查询失败"},
                    item_update={"account_id": account_id, "state": "failed", "outcome_stage": "plan", "failure_status": fail_st, "upsert_failure": True},
                )
            return

        if mode == "quota":
            try:
                res = service._check_quota(account, stage_executor)
            except Exception as exc:
                logger.exception("原任务重试查限额异常 account_id=%s", account_id)
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if res.get("ok"):
                apply_delta(
                    deltas={"quota_failed_count": -1, "quota_success_count": 1, "failure_count": -1},
                    round_deltas={"processed": 1, "succeeded": 1},
                    item_update={"account_id": account_id, "state": "success", "outcome_stage": "quota", "failure_status": "", "delete_failure": True},
                )
            else:
                apply_delta(
                    round_deltas={"processed": 1, "failed": 1},
                    failure={"account_id": account_id, "email": email_snap, "status": "quota_failed", "error": res.get("error") or "限额查询失败"},
                    item_update={"account_id": account_id, "state": "failed", "outcome_stage": "quota", "failure_status": "quota_failed", "upsert_failure": True},
                )
            return

        if mode == "registration_resume":
            try:
                res = service._resume_registration(account, stage_executor)
            except Exception as exc:
                logger.exception("原任务重试继续注册异常 account_id=%s", account_id)
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if res.get("skipped"):
                apply_delta(
                    deltas={"registration_resume_failed_count": -1, "skipped_count": 1, "failure_count": -1},
                    round_deltas={"processed": 1, "skipped": 1},
                    item_update={"account_id": account_id, "state": "skipped", "outcome_stage": "registration_resume", "failure_status": "", "delete_failure": True},
                )
            elif res.get("ok"):
                apply_delta(
                    deltas={"registration_resume_failed_count": -1, "registration_resume_success_count": 1, "failure_count": -1},
                    round_deltas={"processed": 1, "succeeded": 1},
                    item_update={"account_id": account_id, "state": "success", "outcome_stage": "registration_resume", "failure_status": "", "delete_failure": True},
                )
            else:
                apply_delta(
                    round_deltas={"processed": 1, "failed": 1},
                    failure={"account_id": account_id, "email": email_snap, "status": "registration_resume_failed", "error": res.get("error") or "继续注册失败"},
                    item_update={"account_id": account_id, "state": "failed", "outcome_stage": "registration_resume", "failure_status": "registration_resume_failed", "upsert_failure": True},
                )
            return

        if mode == "password_setup":
            try:
                res = service._setup_password(account, run.get("selection") or {}, stage_executor)
            except Exception as exc:
                logger.exception("原任务重试设置密码异常 account_id=%s", account_id)
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if res.get("skipped"):
                if res.get("already_has_password"):
                    apply_delta(
                        deltas={"password_setup_failed_count": -1, "skipped_count": 1},
                        round_deltas={"processed": 1, "skipped": 1},
                        failure={"account_id": account_id, "email": email_snap, "status": "password_already_set", "error": res.get("error") or "服务端已存在密码，已安全跳过"},
                        item_update={"account_id": account_id, "state": "skipped", "outcome_stage": "password_setup", "failure_status": "password_already_set", "upsert_failure": True},
                    )
                else:
                    apply_delta(
                        deltas={"password_setup_failed_count": -1, "skipped_count": 1, "failure_count": -1},
                        round_deltas={"processed": 1, "skipped": 1},
                        item_update={"account_id": account_id, "state": "skipped", "outcome_stage": "password_setup", "failure_status": "", "delete_failure": True},
                    )
            elif res.get("ok"):
                apply_delta(
                    deltas={"password_setup_failed_count": -1, "password_setup_success_count": 1, "failure_count": -1},
                    round_deltas={"processed": 1, "succeeded": 1},
                    item_update={"account_id": account_id, "state": "success", "outcome_stage": "password_setup", "failure_status": "", "delete_failure": True},
                )
            elif res.get("deactivated"):
                err_text = str(res.get("error") or "account_deactivated")
                _ensure_account_marked_deactivated(account_id, err_text)
                apply_delta(
                    deltas={},
                    round_deltas={"processed": 1, "deactivated": 1},
                    failure={"account_id": account_id, "email": email_snap, "status": "deactivated", "error": err_text},
                    item_update={"account_id": account_id, "state": "deactivated", "outcome_stage": "password_setup", "failure_status": "deactivated", "upsert_failure": True},
                )
            else:
                apply_delta(
                    round_deltas={"processed": 1, "failed": 1},
                    failure={"account_id": account_id, "email": email_snap, "status": "password_setup_failed", "error": res.get("error") or "设置密码失败"},
                    item_update={"account_id": account_id, "state": "failed", "outcome_stage": "password_setup", "failure_status": "password_setup_failed", "upsert_failure": True},
                )
            return

        if mode == "totp_setup":
            try:
                res = service._setup_totp(account, stage_executor)
            except Exception as exc:
                logger.exception("原任务重试开启 2FA 异常 account_id=%s", account_id)
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if res.get("ok"):
                apply_delta(
                    deltas={"totp_setup_failed_count": -1, "totp_setup_success_count": 1, "failure_count": -1},
                    round_deltas={"processed": 1, "succeeded": 1},
                    item_update={"account_id": account_id, "state": "success", "outcome_stage": "totp_setup", "failure_status": "", "delete_failure": True},
                )
            else:
                apply_delta(
                    round_deltas={"processed": 1, "failed": 1},
                    failure={"account_id": account_id, "email": email_snap, "status": "totp_setup_failed", "error": res.get("error") or "开启 2FA 失败"},
                    item_update={"account_id": account_id, "state": "failed", "outcome_stage": "totp_setup", "failure_status": "totp_setup_failed", "upsert_failure": True},
                )
            return

        # mode in ('live', 'inspection') 或 plan(stage='live')
        if stage == "plan":
            try:
                res = service._check_plan(account, stage_executor)
            except Exception as exc:
                logger.exception("原任务重试套餐阶段异常 account_id=%s", account_id)
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
            if res.get("ok"):
                deltas = {"plan_failed_count": -1, "plan_success_count": 1, "failure_count": -1}
                if is_plan_detail:
                    deltas["plan_failure_details_count"] = -1
                apply_delta(
                    deltas=deltas,
                    round_deltas={"processed": 1, "succeeded": 1},
                    item_update={"account_id": account_id, "state": "success", "outcome_stage": "plan", "failure_status": "", "delete_failure": True},
                )
            else:
                apply_delta(
                    round_deltas={"processed": 1, "failed": 1},
                    failure={"account_id": account_id, "email": email_snap, "status": "plan_failed", "error": res.get("error") or "套餐查询失败"},
                    item_update={"account_id": account_id, "state": "failed", "outcome_stage": "plan", "failure_status": "plan_failed", "upsert_failure": True},
                )
            return

        try:
            live_result = service._check_live(
                account,
                stage_executor,
                trigger="one_click_live" if mode == "live" else "inspection",
            )
        except Exception as exc:
            logger.exception("原任务重试查活异常 account_id=%s", account_id)
            live_result = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:1500]}"}
        live_status = str(live_result.get("status") or "").strip().lower()
        if live_status == "deactivated":
            err_text = str(live_result.get("error") or "account_deactivated")
            _ensure_account_marked_deactivated(account_id, err_text)
            apply_delta(
                deltas={},
                round_deltas={"processed": 1, "deactivated": 1},
                failure={"account_id": account_id, "email": email_snap, "status": "deactivated", "error": err_text},
                item_update={"account_id": account_id, "state": "deactivated", "outcome_stage": "live", "failure_status": "deactivated", "upsert_failure": True},
            )
            return
        if not live_result.get("ok"):
            apply_delta(
                round_deltas={"processed": 1, "failed": 1},
                failure={
                    "account_id": account_id,
                    "email": email_snap,
                    "status": live_result.get("status") or "failed",
                    "error": live_result.get("error") or "查活失败，未返回具体原因",
                },
                item_update={"account_id": account_id, "state": "failed", "outcome_stage": "live", "failure_status": live_result.get("status") or "failed", "upsert_failure": True},
            )
            return

        plan_res = live_result.get("plan_result") or {}
        plan_ok = bool(plan_res.get("ok"))
        deltas = {"live_failed_count": -1, "live_success_count": 1}
        if isinstance(live_result.get("quota_result"), dict):
            q_ok = bool(live_result["quota_result"].get("ok"))
            deltas["quota_success_count" if q_ok else "quota_failed_count"] = 1
        if plan_ok:
            deltas["plan_success_count"] = 1
            deltas["failure_count"] = -1
            apply_delta(
                deltas=deltas,
                round_deltas={"processed": 1, "succeeded": 1},
                plan_result=plan_res if mode in ("plan", "plan_check") else None,
                item_update={"account_id": account_id, "state": "success", "outcome_stage": "live", "failure_status": "", "delete_failure": True},
            )
        else:
            deltas["plan_failed_count"] = 1
            plan_fail_st = "plan_check_failed" if mode == "plan_check" else "plan_failed"
            if mode in ("plan", "plan_check"):
                deltas["plan_failure_details_count"] = 1
            apply_delta(
                deltas=deltas,
                round_deltas={"processed": 1, "failed": 1},
                failure={
                    "account_id": account_id,
                    "email": email_snap,
                    "status": plan_fail_st,
                    "error": plan_res.get("error") or "查活成功后套餐查询失败，未返回具体原因",
                },
                item_update={"account_id": account_id, "state": "failed", "outcome_stage": "plan", "failure_status": plan_fail_st, "upsert_failure": True},
            )

    def worker(stage_executor: ThreadPoolExecutor) -> None:
        while True:
            with service._CLAIM_LOCK:
                if stopped.is_set() or live_progress.stop_requested:
                    return
                target = next(pending, None)
                if target is None:
                    return
                live_progress.running_count += 1
            try:
                process_target(target, stage_executor)
            except BaseException:
                stopped.set()
                raise
            finally:
                with service._CLAIM_LOCK:
                    live_progress.running_count -= 1

    try:
        workers = service.validate_workers(run.get("workers", service.DEFAULT_WORKERS))
        run["status"] = "running"
        if isinstance(run.get("current_round"), dict):
            run["current_round"] = {**run["current_round"], "status": "running"}
        persist()
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="inspection-continue-stage") as stages:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="inspection-continue-worker") as pool:
                futures = [pool.submit(worker, stages) for _ in range(min(workers, len(targets)))]
                for future in futures:
                    future.result()
        run["status"] = "completed"
    except service.InspectionStopped as exc:
        run.update(status="interrupted", error=str(exc))
    except Exception as exc:
        logger.exception("账号原任务继续/重试异常")
        run.update(status="failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")
    finally:
        with service._CLAIM_LOCK:
            live_progress.finishing = True
            stop_requested = live_progress.stop_requested
        remaining_pending = 0
        cur = dict(run.get("current_round") or {})
        round_no = int(cur.get("round") or 0)
        round_total = int(cur.get("total") or 0)
        round_processed = int(cur.get("processed") or 0)
        remaining_round = max(0, round_total - round_processed)
        if run.get("items_tracked") or (cur.get("round_items_tracked") and round_no > 0):
            with closing(db._inspection_conn()) as conn:
                if run.get("items_tracked"):
                    remaining_pending = ext.count_pending_items(conn, int(run["id"]))
                if cur.get("round_items_tracked") and round_no > 0:
                    remaining_round = ext.count_round_pending_items(conn, int(run["id"]), round_no)
        round_stopped = bool(stop_requested and run["status"] == "completed" and remaining_round > 0)

        if run["status"] == "completed":
            if round_stopped or remaining_pending > 0:
                run["status"] = "stopped"
            run["cancelled_count"] = remaining_pending
        if cur:
            if run["status"] == "failed":
                cur["status"] = "failed"
            elif run["status"] == "interrupted":
                cur["status"] = "interrupted"
            elif round_stopped:
                cur["status"] = "stopped"
            else:
                cur["status"] = "completed"
            cur["finished_at"] = ext.now_iso()
            run["current_round"] = cur
        run["finished_at"] = ext.now_iso()
        run["last_activity_at"] = ext.now_activity_iso()
        db.save_account_inspection(run)


def _run_continue_with_lease(
    run: dict,
    targets: list[dict[str, Any]],
    lease,
    *,
    live_progress: service._LiveInspectionProgress,
    action: str,
    stage: str | None,
) -> None:
    try:
        if action == "resume_pending":
            service._run(run, live_progress, resume_ids=[int(t["account_id"]) for t in targets])
        else:
            _run_retry_round(run, targets, live_progress=live_progress, action=action, stage=stage)
    finally:
        with service._CLAIM_LOCK:
            service._LIVE_PROGRESS.pop(run["id"], None)
        lease.close()


def _release_cancelled_continue(future, run: dict, lease) -> None:
    if not future.cancelled():
        return
    with service._CLAIM_LOCK:
        service._LIVE_PROGRESS.pop(run["id"], None)
    try:
        cur = dict(run.get("current_round") or {})
        if cur:
            cur["status"] = "interrupted"
            cur["finished_at"] = ext.now_iso()
        cancelled = dict(
            run,
            status="interrupted",
            finished_at=ext.now_iso(),
            last_activity_at=ext.now_activity_iso(),
            error="继续任务在开始执行前被取消",
            **({"current_round": cur} if cur else {}),
        )
        db.save_account_inspection(cancelled)
    except Exception:
        logger.exception("写入继续任务取消状态失败")
    finally:
        lease.close()


def start_continue_inspection(
    inspection_id: int,
    *,
    action: Any = None,
    workers: Any = None,
    stage: Any = None,
    failure_category: Any = None,
    email_source: Any = None,
    skip_same_domain: Any = None,
    email_domains: Any = None,
) -> tuple[dict, bool]:
    lease = service.acquire_inspection_lease()
    if lease is None:
        active = db.list_account_inspections()["active"]
        return active or {"status": "queued", "error": "账号任务正在启动或收尾，请稍后重试"}, False
    submitted = False
    try:
        service._recover_orphaned_inspections()
        run, targets, opts, started = _reopen_inspection_for_continue(
            inspection_id,
            action=action,
            workers=workers,
            stage=stage,
            failure_category=failure_category,
            email_source=email_source,
            skip_same_domain=skip_same_domain,
            email_domains=email_domains,
        )
        if started:
            cur_db = service._current_db_key()
            live_progress = service._LiveInspectionProgress(db_path=cur_db)
            with service._CLAIM_LOCK:
                for old_id, old_prog in list(service._LIVE_PROGRESS.items()):
                    if old_prog.db_path == cur_db:
                        service._LIVE_PROGRESS.pop(old_id, None)
                service._LIVE_PROGRESS[run["id"]] = live_progress
            try:
                future = service._EXECUTOR.submit(
                    _run_continue_with_lease,
                    run.copy(),
                    targets,
                    lease,
                    live_progress=live_progress,
                    action=opts["effective_action"],
                    stage=opts["stage"],
                )
                submitted = True
                future.add_done_callback(lambda done: _release_cancelled_continue(done, run, lease))
            except Exception as exc:
                with service._CLAIM_LOCK:
                    service._LIVE_PROGRESS.pop(run["id"], None)
                cur = dict(run.get("current_round") or {})
                if cur:
                    cur["status"] = "failed"
                    cur["finished_at"] = ext.now_iso()
                    run["current_round"] = cur
                run.update(
                    status="failed",
                    error=str(exc)[:200],
                    finished_at=ext.now_iso(),
                    last_activity_at=ext.now_activity_iso(),
                )
                db.save_account_inspection(run)
                raise
        return {k: v for k, v in run.items() if k != "account_ids"}, started
    finally:
        if not submitted:
            lease.close()
