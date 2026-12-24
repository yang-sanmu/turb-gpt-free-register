# -*- coding: utf-8 -*-
"""注册阶段与查活的一致性保护（独立扩展，不修改上游 core/db.py）。

1. 查活成功写回 AT 后，若账号仍停留在 ``registration_stage=password_registered``，
   提升为 ``session_ready``；否则换绑、补跑 Codex 等入口会继续把它当成“注册未完成”。
2. 批量查活前置过滤：无 AT 且 ``password_registered`` 的账号属于“继续注册”任务，
   查活只会白跑登录（落到 about-you / create-account/password），从查活类任务中排除。
   手动单号/批量查活不受影响，仍可作为补救入口。
"""
from __future__ import annotations

import json
import logging
import threading
from functools import wraps

logger = logging.getLogger(__name__)

PENDING_STAGE = "password_registered"
PROMOTED_STAGE = "session_ready"
SKIP_REASON = "注册未完成（无 AT），请使用继续注册，不执行查活"

_INSTALL_LOCK = threading.Lock()
_INSTALLED_DB = False

_HALF_REGISTERED_SQL = (
    "length(trim(COALESCE(CAST(json_extract(payload, '$.access_token') AS TEXT), ''))) = 0 "
    "AND json_extract(CASE WHEN json_valid(json_extract(payload, '$.extra_json')) "
    "THEN json_extract(payload, '$.extra_json') ELSE '{}' END, '$.registration_stage') = ?"
)


def _extra_dict(row: dict) -> dict:
    extra = row.get("extra_json")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            return {}
    return extra if isinstance(extra, dict) else {}


def is_half_registered(account: dict | None) -> bool:
    """无 AT 且注册阶段停在 password_registered。"""
    if not isinstance(account, dict):
        return False
    if str(account.get("access_token") or "").strip():
        return False
    return _extra_dict(account).get("registration_stage") == PENDING_STAGE


def selection_triggers_live(mode: str, selection: dict | None) -> bool:
    """新建/历史重试任务是否会对无 AT 账号执行查活。"""
    if mode in ("inspection", "live", "plan_check"):
        return True
    return mode == "plan" and bool((selection or {}).get("auto_live_on_invalid"))


def continue_triggers_live(mode: str, action: str, stage: str | None) -> bool:
    """原任务内重试/以查询 AT 继续是否会执行查活。"""
    if action == "at_refresh":
        return True
    if action != "retry_failed":
        return False
    if mode in ("live", "inspection"):
        return stage != "plan"
    return mode in ("plan", "plan_check") and stage == "live"


def blocks_live_retry(account: dict | None, *, mode: str, action: str, stage: str | None) -> bool:
    return continue_triggers_live(mode, action, stage) and is_half_registered(account)


def blocks_run_live(account: dict | None, *, mode: str, selection: dict | None) -> bool:
    """执行期复核：覆盖继续剩余项、旧任务快照及选号后账号状态变化。"""
    return selection_triggers_live(mode, selection) and is_half_registered(account)


def _promote_stage_after_live(db_module, acc_id: int) -> None:
    with db_module._LOCK, db_module._account_for_update(acc_id) as row:
        if row is None or not str(row.get("access_token") or "").strip():
            return
        extra = _extra_dict(row)
        if extra.get("registration_stage") != PENDING_STAGE:
            return
        extra["registration_stage"] = PROMOTED_STAGE
        row["extra_json"] = json.dumps(extra, ensure_ascii=False)
    logger.info("[注册阶段] 查活已取得 AT，registration_stage %s -> %s: account_id=%s",
                PENDING_STAGE, PROMOTED_STAGE, acc_id)


def install_db(db_module) -> None:
    global _INSTALLED_DB
    with _INSTALL_LOCK:
        if _INSTALLED_DB:
            return
        d = db_module
        orig_update_live = d.update_account_liveness
        orig_selection_ids = d._inspection_selection_ids

        @wraps(orig_update_live)
        def _update_liveness_with_stage(acc_id, result=None, *, expected_account=None, expected_run_id=None):
            written = orig_update_live(acc_id, result, expected_account=expected_account,
                                       expected_run_id=expected_run_id)
            if written and isinstance(result, dict) and result.get("ok") \
                    and str(result.get("access_token") or "").strip():
                try:
                    _promote_stage_after_live(d, int(acc_id))
                except Exception:
                    logger.exception("[注册阶段] 查活后提升注册阶段失败: account_id=%s", acc_id)
            return written

        @wraps(orig_selection_ids)
        def _selection_ids_without_half_registered(conn, *, archived, mode, selection, only_account_id=None):
            ids = orig_selection_ids(conn, archived=archived, mode=mode, selection=selection,
                                     only_account_id=only_account_id)
            if not ids or not selection_triggers_live(mode, selection):
                return ids
            excluded = {row[0] for row in conn.execute(
                "SELECT id FROM accounts WHERE id IN (SELECT value FROM json_each(?)) AND " + _HALF_REGISTERED_SQL,
                (json.dumps(list(ids)), PENDING_STAGE),
            )}
            return [i for i in ids if i not in excluded] if excluded else ids

        d.update_account_liveness = _update_liveness_with_stage
        d._inspection_selection_ids = _selection_ids_without_half_registered
        _INSTALLED_DB = True
