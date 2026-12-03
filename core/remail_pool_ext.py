# -*- coding: utf-8 -*-
"""Remail 长效订单（purchase）本地复用池扩展模块（独立扩展，最小化上游改动）。

仅对 `REMAIL_SERVICE_MODE == "purchase"` 启用本地 SQLite 复用池：
1. 新购入的 purchase 订单登记到 `remail_email_pool`（状态 `used`）；
2. 未消耗前失败或手动停止时回收为 `available`，后续同网关/同项目/同后缀优先原子复用；
3. 已落库账号、已判废（`failed`）或已停用（`disabled`）绝不回收或重领；
4. 用领取归属令牌隔离并发/迟到回收，避免旧任务覆盖新任务的领取状态与取件上下文。
`REMAIL_SERVICE_MODE == "code"` 保持上游原有一次性逻辑，不入池。
"""
from __future__ import annotations

import logging
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import datetime
from functools import wraps

from core import db

logger = logging.getLogger(__name__)

_TABLE = "remail_email_pool"
_CLAIMS: dict[str, object] = {}
_CLAIM_CONTEXT = threading.local()


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _cache_key(email: str) -> str:
    return str(email or "").strip().lower()


def _normalize_api_base(value: str | None) -> str:
    return str(value or "").strip().rstrip("/").lower()


def _table_exists(conn, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table_name,),
        ).fetchone()
        is not None
    )


def _ensure_pool_table(conn) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            email TEXT PRIMARY KEY COLLATE NOCASE,
            service_token TEXT NOT NULL,
            order_no TEXT NOT NULL DEFAULT '',
            project_id INTEGER NOT NULL DEFAULT 0,
            email_suffix TEXT NOT NULL DEFAULT '',
            api_base TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'used',
            note TEXT,
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{_TABLE}_pick "
        f"ON {_TABLE}(status, api_base, project_id, email_suffix COLLATE NOCASE, updated_at)"
    )


def _account_exists(conn, email: str) -> bool:
    return (
        _table_exists(conn, "accounts")
        and conn.execute(
            "SELECT 1 FROM accounts WHERE account_email_lower(email)=? LIMIT 1",
            (_cache_key(email),),
        ).fetchone()
        is not None
    )


def _thread_claims() -> dict[str, object]:
    # 按任务 ID 隔离线程池复用线程的领取记录；CLI 未加载任务服务时 job_id 为 None。
    service = sys.modules.get("core.registration_service")
    job_id = getattr(getattr(service, "_THREAD_CTX", None), "job_id", None)
    if not hasattr(_CLAIM_CONTEXT, "claims") or getattr(_CLAIM_CONTEXT, "job_id", None) != job_id:
        _CLAIM_CONTEXT.job_id = job_id
        _CLAIM_CONTEXT.claims = {}
    return _CLAIM_CONTEXT.claims


def _remember_claim(email: str) -> None:
    key = _cache_key(email)
    _thread_claims()[key] = _CLAIMS[key] = object()


def _can_release_claim(email: str) -> bool:
    # 回收后保留标识以允许同一任务追加停用；重新领取会换标识，拒绝旧任务回写。
    key = _cache_key(email)
    current = _CLAIMS.get(key)
    claimed = _thread_claims().get(key)
    if current is None or claimed is None or claimed is current:
        return True
    logger.info("[Remail] 忽略旧领取的状态回写: %s", email)
    return False


def _claim_available_from_pool(remail_mod, *, api_base: str, project_id: int, email_suffix: str):
    """原子领取一条匹配的已回收 purchase 邮箱；跳过已落库账号。"""
    with db._LOCK:
        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn, conn:
            if not _table_exists(conn, _TABLE):
                return None
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"""
                SELECT email, service_token, order_no, project_id, email_suffix
                FROM {_TABLE}
                WHERE status = 'available'
                  AND api_base = ?
                  AND project_id = ?
                  AND email_suffix = ? COLLATE NOCASE
                  AND service_token != ''
                ORDER BY updated_at ASC, rowid ASC
                """,
                (api_base, int(project_id), email_suffix),
            ).fetchall()

            now = _now()
            for row in rows:
                email = str(row["email"]).strip()
                if _account_exists(conn, email):
                    conn.execute(
                        f"UPDATE {_TABLE} SET status='used', note=?, updated_at=? "
                        f"WHERE email=? AND status='available'",
                        ("已存在本地账号，跳过复用", now, email),
                    )
                    continue
                claimed = conn.execute(
                    f"UPDATE {_TABLE} SET status='used', note=NULL, updated_at=? "
                    f"WHERE email=? AND status='available'",
                    (now, email),
                )
                if claimed.rowcount <= 0:
                    continue
                account = remail_mod.RemailAccount(
                    email=email,
                    service_token=str(row["service_token"]).strip(),
                    order_no=str(row["order_no"] or "").strip(),
                    project_id=int(row["project_id"] or project_id),
                    email_suffix=str(row["email_suffix"] or email_suffix).strip(),
                )
                _remember_claim(account.email)
                remail_mod._cache_context(account)
                logger.info(
                    "[Remail] 复用已回收邮箱: %s order=%s project=%s",
                    account.email,
                    account.order_no or "-",
                    account.project_id,
                )
                return account
    return None


def _record_purchased_account(account, *, api_base: str) -> None:
    """将新下单的 purchase 邮箱持久化到本地复用池并标记为 used。"""
    now = _now()
    with db._LOCK:
        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn, conn:
            _ensure_pool_table(conn)
            conn.execute(
                f"""
                INSERT INTO {_TABLE} (
                    email, service_token, order_no, project_id, email_suffix,
                    api_base, status, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'used', NULL, ?)
                ON CONFLICT(email) DO UPDATE SET
                    service_token = excluded.service_token,
                    order_no = excluded.order_no,
                    project_id = excluded.project_id,
                    email_suffix = excluded.email_suffix,
                    api_base = excluded.api_base,
                    status = 'used',
                    note = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    account.email.strip(),
                    account.service_token.strip(),
                    str(account.order_no or "").strip(),
                    int(account.project_id or 0),
                    str(account.email_suffix or "").strip(),
                    api_base,
                    now,
                ),
            )
            _remember_claim(account.email)


def is_known_email(email: str) -> bool:
    """判断邮箱是否登记在 Remail 本地复用池中（纯读，不建表、不持写锁）。"""
    target = str(email or "").strip()
    if not target or not db._active_sqlite_path().exists():
        return False
    try:
        with closing(db._sqlite_conn()) as conn:
            return (
                conn.execute(
                    f"SELECT 1 FROM {_TABLE} WHERE email=? LIMIT 1",
                    (target,),
                ).fetchone()
                is not None
            )
    except sqlite3.OperationalError:
        return False


def release_email_if_unconsumed(email: str, note: str | None = None) -> bool:
    """任务兜底只回收未落库且仍为 used 的领取，绝不覆盖 failed/disabled 或已注册账号。"""
    target = str(email or "").strip()
    if not target:
        return False

    from core import remail_client

    with db._LOCK:
        if not _can_release_claim(target):
            return False

        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn, conn:
            if _account_exists(conn, target):
                return False

            if _table_exists(conn, _TABLE):
                row = conn.execute(
                    f"SELECT order_no, status FROM {_TABLE} WHERE email=? LIMIT 1",
                    (target,),
                ).fetchone()
                if row is not None:
                    if str(row["status"] or "").lower() != "used":
                        return False
                    res = conn.execute(
                        f"UPDATE {_TABLE} SET status='available', note=?, updated_at=? "
                        f"WHERE email=? AND status='used'",
                        (note, _now(), target),
                    )
                    if res.rowcount <= 0:
                        return False
                    remail_client._orig_release_account(target, status="available", note=note)
                    logger.info(
                        "[Remail] 邮箱已回收到本地复用池: %s order=%s",
                        target,
                        str(row["order_no"] or "").strip() or "-",
                    )
                    return True

        # 非复用池记录（如 code 模式）：保持上游行为，仅清理未释放的内存上下文。
        if remail_client.get_account_context(target) is not None:
            remail_client._orig_release_account(target, status="available", note=note)
            return True
        return False


def install_remail_client(remail_mod) -> None:
    """为 `core.remail_client` 挂载长效订单本地复用池包装器（幂等，支持 reload）。"""
    if getattr(remail_mod.pick_account, "_remail_pool_ext_wrapped", False):
        return

    orig_pick_account = remail_mod.pick_account
    orig_release_account = remail_mod.release_account
    remail_mod._orig_release_account = orig_release_account

    @wraps(orig_pick_account)
    def pick_account_with_pool():
        remail_mod._check_task_stop()
        project_id = remail_mod._project_id()
        email_suffix = remail_mod._email_suffix()
        service_mode = remail_mod._service_mode()
        api_base = _normalize_api_base(remail_mod._base_url())

        if service_mode == "purchase":
            reused = _claim_available_from_pool(
                remail_mod,
                api_base=api_base,
                project_id=project_id,
                email_suffix=email_suffix,
            )
            if reused is not None:
                return reused

        account = orig_pick_account()
        if service_mode == "purchase":
            try:
                _record_purchased_account(account, api_base=api_base)
            except sqlite3.Error as exc:
                logger.warning(
                    "[Remail] 写入本地复用池失败，继续本次注册: %s (%s)",
                    account.email,
                    type(exc).__name__,
                )
        return account

    @wraps(orig_release_account)
    def release_account_with_pool(
        email: str,
        status: str = "available",
        note: str | None = None,
    ) -> None:
        target = str(email or "").strip()
        if not target:
            orig_release_account(email, status=status, note=note)
            return

        normalized_status = str(status or "available").strip().lower() or "available"
        updated_pool = False
        order_no = ""

        with db._LOCK:
            if not _can_release_claim(target):
                return
            if db._active_sqlite_path().exists():
                with closing(db._sqlite_conn()) as conn, conn:
                    if _table_exists(conn, _TABLE):
                        row = conn.execute(
                            f"SELECT order_no FROM {_TABLE} WHERE email=? LIMIT 1",
                            (target,),
                        ).fetchone()
                        if row is not None:
                            if normalized_status == "available" and _account_exists(conn, target):
                                logger.info("[Remail] 邮箱已生成本地账号，跳过回收为 available: %s", target)
                                return
                            conn.execute(
                                f"UPDATE {_TABLE} SET status=?, note=?, updated_at=? WHERE email=?",
                                (normalized_status, note, _now(), target),
                            )
                            updated_pool = True
                            order_no = str(row["order_no"] or "").strip()

            orig_release_account(target, status=normalized_status, note=note)

        if updated_pool and normalized_status == "available":
            logger.info("[Remail] 邮箱已回收到本地复用池: %s order=%s", target, order_no or "-")

    pick_account_with_pool._remail_pool_ext_wrapped = True
    release_account_with_pool._remail_pool_ext_wrapped = True

    remail_mod.pick_account = pick_account_with_pool
    remail_mod.release_account = release_account_with_pool
