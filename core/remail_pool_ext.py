# -*- coding: utf-8 -*-
"""Remail 长效订单（purchase）本地复用池与一次 +后缀分裂扩展模块（独立扩展，最小化上游改动）。

仅对 `REMAIL_SERVICE_MODE == "purchase"` 启用：
1. 新购入的 purchase 订单登记到 `remail_email_pool`（`delivery_email = email`，状态 `used`）；
2. 未创建账号前失败或手动停止时回收为 `available`，后续同网关/同项目/同后缀优先原子复用；已注册成功的槽位永久保持 `used`（换绑也不回收）；
3. 每个裸订单最多分裂一次固定 7 位 `+随机后缀` 别名（一个订单严格可用 2 次：裸邮箱 1 次 + 分裂 1 次）：
   - 分裂与原裸邮箱是否注册成功无关（无论主账号成功、半成品、失败、停用或已删除均可分裂）；
   - 仅当同一订单另一槽位当前无活跃在途任务（注册/查活/换绑）时放行，避免母子邮箱同秒共用 `/v1/pickup` 串码；
   - 分裂别名同样写入 `remail_email_pool`（`delivery_email` 指向原订单邮箱），未落库失败回收后沿用同一后缀，绝不二次分裂；
   - 取码（`fetch_latest_otp`）时自动用 `delivery_email` 请求 Remail `/v1/pickup`（Remail 服务端仅认原交付邮箱）；
4. 用领取归属令牌隔离并发/迟到回收，避免旧任务覆盖新任务的领取状态与取件上下文。
`REMAIL_SERVICE_MODE == "code"` 保持上游原有一次性逻辑，不入池。
"""
from __future__ import annotations

import json
import logging
import random
import sqlite3
import string
import sys
import threading
from contextlib import closing
from datetime import datetime
from functools import wraps

from core import db

logger = logging.getLogger(__name__)

_TABLE = "remail_email_pool"
_SPLIT_SUFFIX_LENGTH = 7
_CLAIMS: dict[str, object] = {}
_CLAIMED_JOBS: dict[str, int] = {}
_CLAIMED_EMAIL_CHANGES: dict[str, frozenset[int]] = {}
_ACTIVE_PICKUPS_LOCK = threading.Lock()
_ACTIVE_PICKUPS: dict[str, int] = {}
_CLAIM_CONTEXT = threading.local()
_SCHEMA_READY_PATH = None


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
    global _SCHEMA_READY_PATH
    active_path = db._active_sqlite_path()
    if _SCHEMA_READY_PATH == active_path and _table_exists(conn, _TABLE):
        return
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            email TEXT PRIMARY KEY COLLATE NOCASE,
            delivery_email TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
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
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({_TABLE})").fetchall()}
    if "delivery_email" not in cols:
        conn.execute(f"ALTER TABLE {_TABLE} ADD COLUMN delivery_email TEXT NOT NULL DEFAULT '' COLLATE NOCASE")
        conn.execute(f"UPDATE {_TABLE} SET delivery_email = email WHERE delivery_email = ''")
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{_TABLE}_pick "
        f"ON {_TABLE}(status, api_base, project_id, email_suffix COLLATE NOCASE, updated_at)"
    )
    conn.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{_TABLE}_one_split "
        f"ON {_TABLE}(delivery_email COLLATE NOCASE) "
        f"WHERE lower(email) != lower(delivery_email) AND delivery_email != ''"
    )
    conn.commit()
    _SCHEMA_READY_PATH = active_path


def _account_row(conn, email: str) -> dict | None:
    if not _table_exists(conn, "accounts"):
        return None
    rec = conn.execute(
        "SELECT payload FROM accounts WHERE account_email_lower(email)=? LIMIT 1",
        (_cache_key(email),),
    ).fetchone()
    if rec is None:
        return None
    try:
        return json.loads(rec["payload"])
    except (TypeError, ValueError):
        return {"email": email}


def _account_exists(conn, email: str) -> bool:
    return (
        _table_exists(conn, "accounts")
        and conn.execute(
            "SELECT 1 FROM accounts WHERE account_email_lower(email)=? LIMIT 1",
            (_cache_key(email),),
        ).fetchone()
        is not None
    )


def _has_active_registration_job(conn, email: str) -> bool:
    if not _table_exists(conn, "registration_jobs"):
        return False
    target = str(email or "").strip()
    if (
        conn.execute(
            "SELECT 1 FROM registration_jobs "
            "WHERE status IN ('pending', 'running', 'stopping') "
            "  AND email = ? COLLATE NOCASE LIMIT 1",
            (target,),
        ).fetchone()
        is not None
    ):
        return True
    key = _cache_key(target)
    job_id = _CLAIMED_JOBS.get(key)
    if job_id is not None:
        active = conn.execute(
            "SELECT 1 FROM registration_jobs "
            "WHERE id = ? AND status IN ('pending', 'running', 'stopping') LIMIT 1",
            (int(job_id),),
        ).fetchone()
        if active is not None:
            return True
        _CLAIMED_JOBS.pop(key, None)
    return False


def _running_email_change_ids() -> frozenset[int]:
    svc = sys.modules.get("core.email_change_service")
    running = getattr(svc, "_RUNNING", None)
    if not running:
        return frozenset()
    lock = getattr(svc, "_LOCK", None)
    if lock is not None:
        with lock:
            return frozenset(int(x) for x in running)
    return frozenset(int(x) for x in list(running))


def _has_active_email_change_target(conn, email: str) -> bool:
    """检查该邮箱是否正作为活跃换绑任务的目标新邮箱（零上游改动，仅按主键查当前在跑 ID）。"""
    running_ids = _running_email_change_ids()
    key = _cache_key(email)
    if not running_ids:
        _CLAIMED_EMAIL_CHANGES.pop(key, None)
        return False

    snapshot = _CLAIMED_EMAIL_CHANGES.get(key)
    active_snapshot = (snapshot & running_ids) if snapshot else frozenset()
    if snapshot and not active_snapshot:
        _CLAIMED_EMAIL_CHANGES.pop(key, None)

    if _table_exists(conn, "accounts"):
        placeholders = ",".join("?" for _ in running_ids)
        rows = conn.execute(
            f"SELECT id, payload FROM accounts WHERE id IN ({placeholders})",
            tuple(running_ids),
        ).fetchall()
        matched_running_without_target = False
        for rec in rows:
            try:
                payload = json.loads(rec["payload"])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            status = str(payload.get("email_change_status") or "").strip().lower()
            new_email = _cache_key(payload.get("email_change_new_email") or "")
            # claim_account_email_change 重试时 status='queued' 但可能残留上次失败的 email_change_new_email；
            # 只有 mark_account_email_change_running 写入后 status 才变为 'running' 且对应本次目标邮箱。
            if status == "running" and new_email == key:
                return True
            if int(rec["id"]) in active_snapshot and status == "queued":
                matched_running_without_target = True
        if matched_running_without_target:
            return True
        if active_snapshot:
            _CLAIMED_EMAIL_CHANGES.pop(key, None)
    elif active_snapshot:
        return True
    return False


def _has_active_pickup(delivery_email: str) -> bool:
    key = _cache_key(delivery_email)
    with _ACTIVE_PICKUPS_LOCK:
        return _ACTIVE_PICKUPS.get(key, 0) > 0


def _base_ready_for_split(conn, base_email: str, base_status: str = "", *, delivery_email: str = "") -> bool:
    """判断同订单另一槽位当前无活跃在途任务（分裂不要求主账号注册成功，仅避免同秒共用 /v1/pickup 串码）。"""
    if _has_active_pickup(delivery_email or base_email):
        return False
    if _has_active_registration_job(conn, base_email):
        return False
    if _has_active_email_change_target(conn, base_email):
        return False
    account = _account_row(conn, base_email)
    if account is not None:
        if str(account.get("live_check_status") or "").strip().lower() in {"queued", "running"}:
            return False
        if str(account.get("email_change_status") or "").strip().lower() in {"queued", "running"}:
            return False
    return True


def _siblings_idle(conn, *, email: str, delivery_email: str) -> bool:
    """确保同一 delivery_email 下的母/子另一槽位当前不在运行活跃任务。"""
    if _has_active_pickup(delivery_email):
        return False
    siblings = conn.execute(
        f"SELECT email, status FROM {_TABLE} "
        f"WHERE delivery_email = ? COLLATE NOCASE AND email != ? COLLATE NOCASE",
        (delivery_email, email),
    ).fetchall()
    for sib in siblings:
        if not _base_ready_for_split(
            conn,
            str(sib["email"]).strip(),
            str(sib["status"] or ""),
            delivery_email=delivery_email,
        ):
            return False
    return True


def _new_split_email(conn, base_email: str) -> str:
    local, domain = base_email.split("@", 1)
    for _ in range(20):
        tag = "".join(random.choices(string.ascii_lowercase + string.digits, k=_SPLIT_SUFFIX_LENGTH))
        candidate = f"{local}+{tag}@{domain}"
        in_pool = conn.execute(f"SELECT 1 FROM {_TABLE} WHERE email=? LIMIT 1", (candidate,)).fetchone()
        if in_pool is None and not _account_exists(conn, candidate):
            return candidate
    raise RuntimeError(f"生成 Remail +后缀别名失败：{base_email}")


def _current_job_id() -> int | None:
    service = sys.modules.get("core.registration_service")
    raw = getattr(getattr(service, "_THREAD_CTX", None), "job_id", None)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _thread_claims() -> dict[str, object]:
    # 按任务 ID 隔离线程池复用线程的领取记录；CLI 未加载任务服务时 job_id 为 None。
    job_id = _current_job_id()
    if not hasattr(_CLAIM_CONTEXT, "claims") or getattr(_CLAIM_CONTEXT, "job_id", None) != job_id:
        _CLAIM_CONTEXT.job_id = job_id
        _CLAIM_CONTEXT.claims = {}
    return _CLAIM_CONTEXT.claims


def _remember_claim(email: str) -> None:
    key = _cache_key(email)
    _thread_claims()[key] = _CLAIMS[key] = object()
    job_id = _current_job_id()
    if job_id is not None:
        _CLAIMED_JOBS[key] = job_id
        _CLAIMED_EMAIL_CHANGES.pop(key, None)
        return
    _CLAIMED_JOBS.pop(key, None)
    running_ec = _running_email_change_ids()
    if running_ec and threading.current_thread().name.startswith("email-change"):
        _CLAIMED_EMAIL_CHANGES[key] = running_ec
    else:
        _CLAIMED_EMAIL_CHANGES.pop(key, None)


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
    """优先复用已回收邮箱；其次对尚未分裂的 purchase 订单执行一次 +随机后缀分裂。"""
    with db._LOCK:
        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn, conn:
            if not _table_exists(conn, _TABLE):
                return None
            _ensure_pool_table(conn)
            conn.execute("BEGIN IMMEDIATE")
            now = _now()

            # 1) 优先领取状态为 available 的记录（裸邮箱或之前已生成并回收的 +后缀别名）
            rows = conn.execute(
                f"""
                SELECT email, delivery_email, service_token, order_no, project_id, email_suffix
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

            for row in rows:
                email = str(row["email"]).strip()
                delivery_email = str(row["delivery_email"] or email).strip() or email
                if _account_exists(conn, email):
                    conn.execute(
                        f"UPDATE {_TABLE} SET status='used', note=?, updated_at=? "
                        f"WHERE email=? AND status='available'",
                        ("已存在本地账号，跳过复用", now, email),
                    )
                    continue
                if _has_active_registration_job(conn, email) or _has_active_email_change_target(conn, email):
                    continue
                if not _siblings_idle(conn, email=email, delivery_email=delivery_email):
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

            # 2) 对尚未分裂过的裸订单执行一次 +随机后缀分裂（每单仅分裂 1 次）
            base_rows = conn.execute(
                f"""
                SELECT p.email, p.service_token, p.order_no, p.project_id, p.email_suffix, p.status
                FROM {_TABLE} p
                WHERE lower(p.email) = lower(p.delivery_email)
                  AND instr(p.email, '+') = 0
                  AND p.status != 'available'
                  AND p.api_base = ?
                  AND p.project_id = ?
                  AND p.email_suffix = ? COLLATE NOCASE
                  AND p.service_token != ''
                  AND NOT EXISTS (
                      SELECT 1 FROM {_TABLE} c
                      WHERE lower(c.delivery_email) = lower(p.email)
                        AND lower(c.email) != lower(p.email)
                  )
                ORDER BY p.updated_at ASC, p.rowid ASC
                """,
                (api_base, int(project_id), email_suffix),
            ).fetchall()

            for row in base_rows:
                base_email = str(row["email"]).strip()
                if not _base_ready_for_split(conn, base_email, str(row["status"] or "")):
                    continue
                alias_email = _new_split_email(conn, base_email)
                try:
                    conn.execute(
                        f"""
                        INSERT INTO {_TABLE} (
                            email, delivery_email, service_token, order_no, project_id, email_suffix,
                            api_base, status, note, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'used', NULL, ?)
                        """,
                        (
                            alias_email,
                            base_email,
                            str(row["service_token"]).strip(),
                            str(row["order_no"] or "").strip(),
                            int(row["project_id"] or project_id),
                            str(row["email_suffix"] or email_suffix).strip(),
                            api_base,
                            now,
                        ),
                    )
                except sqlite3.IntegrityError:
                    continue
                account = remail_mod.RemailAccount(
                    email=alias_email,
                    service_token=str(row["service_token"]).strip(),
                    order_no=str(row["order_no"] or "").strip(),
                    project_id=int(row["project_id"] or project_id),
                    email_suffix=str(row["email_suffix"] or email_suffix).strip(),
                )
                _remember_claim(account.email)
                remail_mod._cache_context(account)
                logger.info(
                    "[Remail] 订单分裂复用（+后缀）: %s -> %s order=%s project=%s",
                    base_email,
                    account.email,
                    account.order_no or "-",
                    account.project_id,
                )
                return account
    return None


def _record_purchased_account(account, *, api_base: str) -> None:
    """将新下单的 purchase 邮箱持久化到本地复用池并标记为 used。"""
    now = _now()
    email = account.email.strip()
    with db._LOCK:
        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn, conn:
            _ensure_pool_table(conn)
            conn.execute(
                f"""
                INSERT INTO {_TABLE} (
                    email, delivery_email, service_token, order_no, project_id, email_suffix,
                    api_base, status, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'used', NULL, ?)
                ON CONFLICT(email) DO UPDATE SET
                    delivery_email = excluded.delivery_email,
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
                    email,
                    email,
                    account.service_token.strip(),
                    str(account.order_no or "").strip(),
                    int(account.project_id or 0),
                    str(account.email_suffix or "").strip(),
                    api_base,
                    now,
                ),
            )
            _remember_claim(email)


def _pool_pickup_row(email: str) -> dict | None:
    """只读查询本地池中该邮箱对应的 delivery_email 与 service_token。"""
    target = str(email or "").strip()
    if not target or not db._active_sqlite_path().exists():
        return None
    try:
        with closing(db._sqlite_conn()) as conn:
            row = conn.execute(
                f"SELECT email, delivery_email, service_token, order_no, project_id, email_suffix "
                f"FROM {_TABLE} WHERE email=? LIMIT 1",
                (target,),
            ).fetchone()
            return dict(row) if row is not None else None
    except sqlite3.OperationalError:
        return None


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
                    _CLAIMED_JOBS.pop(_cache_key(target), None)
                    _CLAIMED_EMAIL_CHANGES.pop(_cache_key(target), None)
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
    """为 `core.remail_client` 挂载长效订单本地复用池与 +后缀取码包装器（幂等，支持 reload）。"""
    if getattr(remail_mod.pick_account, "_remail_pool_ext_wrapped", False):
        return

    orig_pick_account = remail_mod.pick_account
    orig_release_account = remail_mod.release_account
    orig_fetch_latest_otp = remail_mod.fetch_latest_otp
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

            _CLAIMED_JOBS.pop(_cache_key(target), None)
            _CLAIMED_EMAIL_CHANGES.pop(_cache_key(target), None)
            orig_release_account(target, status=normalized_status, note=note)

        if updated_pool and normalized_status == "available":
            logger.info("[Remail] 邮箱已回收到本地复用池: %s order=%s", target, order_no or "-")

    @wraps(orig_fetch_latest_otp)
    def fetch_latest_otp_with_pool(
        email: str,
        after_ts: float | None = None,
        max_wait: int | None = None,
        poll_interval: int | None = None,
        settle_seconds: int | None = None,
    ) -> str:
        remail_mod._check_task_stop()
        target = str(email or "").strip()
        pool_row = _pool_pickup_row(target)
        delivery_email = str((pool_row or {}).get("delivery_email") or "").strip()
        pickup_key = _cache_key(delivery_email or target)

        with _ACTIVE_PICKUPS_LOCK:
            if pickup_key:
                _ACTIVE_PICKUPS[pickup_key] = _ACTIVE_PICKUPS.get(pickup_key, 0) + 1
        try:
            if not delivery_email or delivery_email.casefold() == target.casefold():
                return orig_fetch_latest_otp(
                    email,
                    after_ts=after_ts,
                    max_wait=max_wait,
                    poll_interval=poll_interval,
                    settle_seconds=settle_seconds,
                )

            # 仅当本地池明确记录了不同的原交付邮箱（分裂别名）时，才映射到原交付邮箱取码。
            account = remail_mod.get_account_context(target)
            if account is None and str(pool_row.get("service_token") or "").strip():
                account = remail_mod.RemailAccount(
                    email=target,
                    service_token=str(pool_row["service_token"]).strip(),
                    order_no=str(pool_row.get("order_no") or "").strip(),
                    project_id=int(pool_row.get("project_id") or 0),
                    email_suffix=str(pool_row.get("email_suffix") or "").strip(),
                )
                remail_mod._cache_context(account)
            if account is None:
                account = remail_mod.restore_account_context(target)
            if account is not None:
                remail_mod._cache_context(
                    remail_mod.RemailAccount(
                        email=delivery_email,
                        service_token=account.service_token,
                        order_no=account.order_no,
                        project_id=account.project_id,
                        email_suffix=account.email_suffix,
                    )
                )
            return orig_fetch_latest_otp(
                delivery_email,
                after_ts=after_ts,
                max_wait=max_wait,
                poll_interval=poll_interval,
                settle_seconds=settle_seconds,
            )
        finally:
            if pickup_key:
                with _ACTIVE_PICKUPS_LOCK:
                    remaining = _ACTIVE_PICKUPS.get(pickup_key, 0) - 1
                    if remaining > 0:
                        _ACTIVE_PICKUPS[pickup_key] = remaining
                    else:
                        _ACTIVE_PICKUPS.pop(pickup_key, None)

    pick_account_with_pool._remail_pool_ext_wrapped = True
    release_account_with_pool._remail_pool_ext_wrapped = True
    fetch_latest_otp_with_pool._remail_pool_ext_wrapped = True

    remail_mod.pick_account = pick_account_with_pool
    remail_mod.release_account = release_account_with_pool
    remail_mod.fetch_latest_otp = fetch_latest_otp_with_pool
