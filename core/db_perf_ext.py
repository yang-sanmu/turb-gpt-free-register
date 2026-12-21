# -*- coding: utf-8 -*-
"""SQLite 读写并发、单行更新与批量查询性能扩展模块（独立模块，最小化上游改动）。

解决以下性能瓶颈（上游 `core/db.py` 与 `webui/app.py` 仅保留极薄的启动挂载钩子）：
1. 读路径移出进程级全局 `db._LOCK`，真正释放 SQLite WAL 读写并发：
   后台 32 线程查活/换绑/注册写入时，前台查询、轮询和复制可直接并发读取 WAL 快照。
2. 消除剩余热路径的全表读/删表重写（2FA 队列、提链、Codex 补跑/Agent、备注、归档、
   删除、重启恢复以及 Outlook/Generic API/IMAP 邮箱池领取与回收）。
3. 合并分页查询的 `COUNT(*)` 与 `MAX(updated_at)` 为单次聚合查询，并创建纯 SQLite
   表达式索引加速套餐、Codex、查活、2FA 状态筛选；避免每次新建连接重复执行
   `PRAGMA journal_mode=WAL`，并将连接页缓存从 2 MB 提升至 16 MB。
4. 消除 `POST /api/accounts/secret-bulk` 批量复制的 N+1 单行查询，以及 `full_export`
   场景下按账号循环全表重读 `email_pool` 的 O(N*M) 开销。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any

_EXT_LOCK = threading.RLock()
_INDEXED_PATH: Path | None = None
_INSTALLED_DB = False


class _ReadBypassLock:
    """写路径正常加进程锁；纯读上下文直接放行，依赖 SQLite WAL 并发读快照。"""

    def __init__(self, real_lock) -> None:
        self._real = real_lock
        self._local = threading.local()

    @contextmanager
    def bypass(self):
        depth = getattr(self._local, "depth", 0)
        self._local.depth = depth + 1
        try:
            yield
        finally:
            self._local.depth = depth

    def acquire(self, *args, **kwargs):
        return self._real.acquire(*args, **kwargs)

    def release(self):
        return self._real.release()

    def __enter__(self):
        stack = getattr(self._local, "acquired", None)
        if stack is None:
            stack = []
            self._local.acquired = stack
        if getattr(self._local, "depth", 0) > 0:
            stack.append(False)
            return self
        self._real.acquire()
        stack.append(True)
        return self

    def __exit__(self, exc_type, exc, tb):
        stack = getattr(self._local, "acquired", None)
        if stack and stack.pop():
            self._real.release()
        return False


def _ensure_perf_indexes(db) -> None:
    """在当前活跃数据库上幂等创建筛选与邮箱池表达式索引（不影响上游表结构）。"""
    global _INDEXED_PATH
    active_path = db._active_sqlite_path()
    if _INDEXED_PATH == active_path:
        return
    with db._SQLITE_LOCK:
        active_path = db._active_sqlite_path()
        if _INDEXED_PATH == active_path:
            return
        with closing(db._sqlite_conn()) as conn, conn:
            conn.executescript("""
                CREATE INDEX IF NOT EXISTS idx_accounts_archived_updated
                    ON accounts(archived, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_accounts_plan_expr
                    ON accounts(
                        archived,
                        lower(COALESCE(
                            NULLIF(CAST(json_extract(payload, '$.current_plan_type') AS TEXT), ''),
                            CAST(json_extract(payload, '$.plan_type') AS TEXT),
                            ''
                        )),
                        id DESC
                    );
                CREATE INDEX IF NOT EXISTS idx_accounts_codex_expr
                    ON accounts(
                        archived,
                        lower(COALESCE(CAST(json_extract(payload, '$.codex_status') AS TEXT), '')),
                        id DESC
                    );
                CREATE INDEX IF NOT EXISTS idx_accounts_live_expr
                    ON accounts(
                        archived,
                        lower(COALESCE(CAST(json_extract(payload, '$.live_check_status') AS TEXT), '')),
                        id DESC
                    );
                CREATE INDEX IF NOT EXISTS idx_accounts_totp_len_expr
                    ON accounts(
                        archived,
                        length(trim(lower(COALESCE(CAST(json_extract(payload, '$.totp_secret') AS TEXT), '')))),
                        id DESC
                    );
                CREATE INDEX IF NOT EXISTS idx_accounts_totp_setup_expr
                    ON accounts(
                        archived,
                        lower(COALESCE(CAST(json_extract(payload, '$.totp_setup_status') AS TEXT), '')),
                        id DESC
                    );
                CREATE INDEX IF NOT EXISTS idx_email_pool_source_email_lower
                    ON email_pool(source, account_email_lower(email));
                CREATE INDEX IF NOT EXISTS idx_email_pool_source_status_id_asc
                    ON email_pool(source, status, id ASC);
            """)
        _INDEXED_PATH = active_path


def _chunked(seq: list[Any], size: int = 400):
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


def _parse_int_ids(raw_ids: list[Any] | None, *, allow_negative: bool = False) -> set[int]:
    out: set[int] = set()
    for x in (raw_ids or []):
        text = str(x).strip()
        check = text.lstrip("-") if allow_negative else text
        if check.isdigit():
            out.add(int(text))
    return out


def _cleanup_external_sessions(account_ids: list[int]) -> None:
    if not account_ids:
        return
    try:
        from core.gptaccount_session_store import delete_browser_sessions

        delete_browser_sessions(account_ids)
    except Exception:
        pass


def get_accounts_by_ids(db, acc_ids: list[int]) -> dict[int, dict]:
    """批量按主键读取账号（无全局 _LOCK，分批 IN 查询，返回 {id: decorated_row}）。"""
    unique_ids = list(dict.fromkeys(int(x) for x in acc_ids))
    if not unique_ids:
        return {}
    db._ensure_sqlite()
    found: dict[int, dict] = {}
    with closing(db._sqlite_conn()) as conn:
        for chunk in _chunked(unique_ids, 400):
            marks = ",".join("?" for _ in chunk)
            for rec in conn.execute(
                f"SELECT id, payload FROM accounts WHERE id IN ({marks})",
                chunk,
            ):
                found[int(rec["id"])] = db._decorate_account(json.loads(rec["payload"]))
    return found


def get_generic_api_code_urls_by_emails(db, emails: list[str]) -> dict[str, str]:
    """批量按邮箱读取 generic_api 邮箱池的 code_url（消除 full_export 的 O(N*M)）。"""
    lowers = list(dict.fromkeys(str(e or "").strip().lower() for e in emails if str(e or "").strip()))
    if not lowers:
        return {}
    db._ensure_sqlite()
    source = db._EMAIL_SOURCES["generic_api"]
    result: dict[str, str] = {}
    with closing(db._sqlite_conn()) as conn:
        for chunk in _chunked(lowers, 400):
            marks = ",".join("?" for _ in chunk)
            for rec in conn.execute(
                f"SELECT email, payload FROM email_pool "
                f"WHERE source=? AND account_email_lower(email) IN ({marks}) ORDER BY id ASC",
                [source, *chunk],
            ):
                key = str(rec["email"] or "").lower()
                if key in result:
                    continue
                row = json.loads(rec["payload"])
                url = db._normalize_generic_api_code_url(row.get("code_url"))
                if url:
                    result[key] = url
    return result


def install_db(db_module) -> None:
    """将并发与单行 SQL 优化安装到 `core.db` 模块上（幂等）。"""
    global _INSTALLED_DB
    with _EXT_LOCK:
        if _INSTALLED_DB:
            return
        db = db_module
        orig_ensure_sqlite = db._ensure_sqlite

        # ------------------------------------------------------------------
        # 1. 连接与初始化优化：减少重复 WAL 检查，提升页缓存，建表达式索引
        # ------------------------------------------------------------------
        def _sqlite_conn_opt() -> sqlite3.Connection:
            db._ensure_storage()
            active_path = db._active_sqlite_path()
            conn = db.sqlite3.connect(str(active_path), timeout=30)
            try:
                conn.row_factory = sqlite3.Row
                conn.create_function(
                    "account_email_lower",
                    1,
                    lambda value: str(value or "").lower(),
                    deterministic=True,
                )
                conn.execute("PRAGMA busy_timeout=30000")
                if not (db._SQLITE_READY and db._SQLITE_READY_PATH == active_path):
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA cache_size=-16384")
                conn.execute("PRAGMA temp_store=MEMORY")
            except BaseException:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            return conn

        def _ensure_sqlite_opt() -> None:
            global _INDEXED_PATH
            active_path = db._active_sqlite_path()
            if db._SQLITE_READY and db._SQLITE_READY_PATH == active_path and _INDEXED_PATH == active_path:
                return
            with db._SQLITE_LOCK:
                active_path = db._active_sqlite_path()
                was_ready = bool(db._SQLITE_READY and db._SQLITE_READY_PATH == active_path)
                if was_ready and _INDEXED_PATH == active_path:
                    return
                if not was_ready:
                    orig_ensure_sqlite()
                    _INDEXED_PATH = None
                _ensure_perf_indexes(db)

        # ------------------------------------------------------------------
        # 2. _account_for_update 优化：减少一次冗余的整行 json.dumps
        # ------------------------------------------------------------------
        @contextmanager
        def _account_for_update_opt(acc_id: int | None = None, email: str | None = None):
            db._ensure_sqlite()
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                row = db._select_account(conn, acc_id, email)
                before = json.dumps(row, ensure_ascii=False)
                yield row
                if row is None:
                    return
                after = json.dumps(row, ensure_ascii=False)
                if after == before:
                    return
                new_copy_line = db._account_line(row)
                if row.get("copy_line") != new_copy_line:
                    row["copy_line"] = new_copy_line
                    after = json.dumps(row, ensure_ascii=False)
                conn.execute(
                    "UPDATE accounts SET email=?,status=?,archived=?,created_at=?,updated_at=?,payload=? WHERE id=?",
                    (
                        str(row.get("email") or ""),
                        str(row.get("status") or ""),
                        int(bool(row.get("archived"))),
                        str(row.get("created_at") or row.get("imported_at") or ""),
                        str(row.get("updated_at") or ""),
                        after,
                        int(row["id"]),
                    ),
                )

        # ------------------------------------------------------------------
        # 3. 读路径移出全局 _LOCK + 合并 COUNT/MAX 为单次聚合查询
        # ------------------------------------------------------------------
        def _query_collection_page_opt(
            collection: str,
            *,
            status: str | None = None,
            archived: str | bool | None = None,
            q: str | None = None,
            date_from: str | None = None,
            date_to: str | None = None,
            extra_where: list[str] | None = None,
            extra_params: list[Any] | None = None,
            limit: int = 50,
            offset: int = 0,
        ) -> tuple[list[dict], int, str]:
            db._ensure_sqlite()
            table = db._TABLES[collection]
            where = ["1=1"]
            params: list[Any] = []
            if table == "email_pool":
                where.append("source=?")
                params.append(db._EMAIL_SOURCES[collection])
            if status:
                where.append("status=?")
                params.append(status)
            if archived not in (None, "all", "include"):
                where.append("archived=?")
                params.append(int(archived in (True, "1", "true", "yes", "only")))
            if q and str(q).strip():
                where.append("lower(payload) LIKE ?")
                params.append("%" + str(q).strip().lower() + "%")
            if date_from:
                value = str(date_from)
                where.append("created_at >= ?")
                params.append(value + ("T00:00:00" if len(value) == 10 else ""))
            if date_to:
                value = str(date_to)
                where.append("created_at <= ?")
                params.append(value + ("T23:59:59.999999" if len(value) == 10 else ""))
            if extra_where:
                where.extend(extra_where)
                params.extend(extra_params or [])
            clause = " AND ".join(where)
            page_limit = max(1, int(limit))
            page_offset = max(0, int(offset))
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN")
                agg = conn.execute(
                    f"SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM {table} WHERE {clause}",
                    params,
                ).fetchone()
                total = int(agg[0] or 0)
                latest = str(agg[1] or "")
                if total == 0 or page_offset >= total:
                    rows: list[dict] = []
                else:
                    rows = [
                        json.loads(row["payload"])
                        for row in conn.execute(
                            f"SELECT payload FROM {table} WHERE {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                            [*params, page_limit, page_offset],
                        )
                    ]
            return rows, total, latest

        read_bypass_lock = _ReadBypassLock(db._LOCK)

        def _unlocked_read(fn):
            @wraps(fn)
            def _wrapped(*args, **kwargs):
                with read_bypass_lock.bypass():
                    return fn(*args, **kwargs)

            return _wrapped

        # ------------------------------------------------------------------
        # 4. 邮箱池单行读/领/释放/回收（消除全表加载与删表重写）
        # ------------------------------------------------------------------
        def _select_pool_row(conn, collection: str, email: str):
            source = db._EMAIL_SOURCES[collection]
            return conn.execute(
                "SELECT id, payload FROM email_pool "
                "WHERE source=? AND account_email_lower(email)=? ORDER BY id LIMIT 1",
                (source, (email or "").lower()),
            ).fetchone()

        def _decorate_pool_row(collection: str, row: dict) -> dict:
            if collection == "outlook":
                return db._decorate_outlook(row)
            if collection == "generic_api":
                return db._decorate_generic_api_email(row)
            if collection == "imap":
                return db._decorate_imap_email(row)
            return dict(row)

        def _pool_copy_line(collection: str, row: dict) -> str:
            if collection == "outlook":
                return db._outlook_line(row)
            if collection == "generic_api":
                return db._generic_api_email_line(row)
            if collection == "imap":
                return db._imap_email_line(row)
            return str(row.get("copy_line") or row.get("email") or "")

        def _get_pool_by_email(collection: str, email: str) -> dict | None:
            db._ensure_sqlite()
            with closing(db._sqlite_conn()) as conn:
                rec = _select_pool_row(conn, collection, email)
            if rec is None:
                return None
            return _decorate_pool_row(collection, json.loads(rec["payload"]))

        def _claim_next_pool(collection: str) -> dict | None:
            db._ensure_sqlite()
            source = db._EMAIL_SOURCES[collection]
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                rec = conn.execute(
                    "SELECT id, payload FROM email_pool "
                    "WHERE source=? AND status='available' ORDER BY id ASC LIMIT 1",
                    (source,),
                ).fetchone()
                if rec is None:
                    return None
                row = json.loads(rec["payload"])
                row["status"] = "used"
                row["used_at"] = db._now()
                row["note"] = None
                if collection == "generic_api":
                    row["code_url"] = db._normalize_generic_api_code_url(row.get("code_url"))
                row["copy_line"] = _pool_copy_line(collection, row)
                conn.execute(
                    "UPDATE email_pool SET status=?, payload=? WHERE id=?",
                    ("used", json.dumps(row, ensure_ascii=False), int(rec["id"])),
                )
                return _decorate_pool_row(collection, row)

        def _release_pool(collection: str, email: str, status: str = "available", note: str | None = None) -> None:
            db._ensure_sqlite()
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                rec = _select_pool_row(conn, collection, email)
                if rec is None:
                    return
                row = json.loads(rec["payload"])
                row["status"] = status
                if status == "available":
                    row["used_at"] = None
                elif status in ("used", "failed", "disabled"):
                    row["used_at"] = row.get("used_at") or db._now()
                if note is not None:
                    row["note"] = note
                if collection == "generic_api":
                    row["code_url"] = db._normalize_generic_api_code_url(row.get("code_url"))
                row["copy_line"] = _pool_copy_line(collection, row)
                conn.execute(
                    "UPDATE email_pool SET status=?, payload=? WHERE id=?",
                    (str(row.get("status") or ""), json.dumps(row, ensure_ascii=False), int(rec["id"])),
                )

        def _release_unconsumed_pool(collection: str, email: str, note: str | None = None) -> bool:
            db._ensure_sqlite()
            target = (email or "").lower()
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                consumed = conn.execute(
                    "SELECT 1 FROM accounts WHERE account_email_lower(email)=? LIMIT 1",
                    (target,),
                ).fetchone()
                if consumed is not None:
                    return False
                rec = _select_pool_row(conn, collection, email)
                if rec is None:
                    return False
                row = json.loads(rec["payload"])
                if row.get("status") != "used":
                    return False
                row["status"] = "available"
                row["used_at"] = None
                if note is not None:
                    row["note"] = note
                if collection == "generic_api":
                    row["code_url"] = db._normalize_generic_api_code_url(row.get("code_url"))
                row["copy_line"] = _pool_copy_line(collection, row)
                conn.execute(
                    "UPDATE email_pool SET status='available', payload=? WHERE id=?",
                    (json.dumps(row, ensure_ascii=False), int(rec["id"])),
                )
                return True

        # ------------------------------------------------------------------
        # 5. 账号后台热路径 & 管理操作单行 SQL 化（彻底消灭全表重写）
        # ------------------------------------------------------------------
        def _is_stale_task(row: dict, status_key: str, queued_key: str, started_key: str) -> bool:
            current_status = row.get(status_key)
            if current_status not in {"queued", "running"}:
                return True
            try:
                stamp_key = queued_key if current_status == "queued" else started_key
                stale_after = (
                    db._PLAN_CHECK_QUEUE_STALE_SECONDS
                    if current_status == "queued"
                    else db._PLAN_CHECK_STALE_SECONDS
                )
                started_at = datetime.fromisoformat(str(row.get(stamp_key) or ""))
                return (datetime.now() - started_at).total_seconds() >= stale_after
            except (TypeError, ValueError):
                return True

        # -- 2FA / TOTP --
        def claim_account_totp_setup_opt(acc_id: int, trigger: str = "manual") -> bool:
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None:
                    return False
                if not _is_stale_task(row, "totp_setup_status", "totp_setup_queued_at", "totp_setup_started_at"):
                    return False
                now = db._now()
                row["totp_setup_status"] = "queued"
                row["totp_setup_ok"] = False
                row["totp_setup_trigger"] = str(trigger or "manual")
                row["totp_setup_queued_at"] = now
                row["totp_setup_started_at"] = None
                row["totp_setup_completed_at"] = None
                row["totp_setup_error"] = None
                row["updated_at"] = now
                return True

        def mark_account_totp_setup_running_opt(acc_id: int) -> bool:
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None or row.get("totp_setup_status") not in {"queued", "running"}:
                    return False
                now = db._now()
                row["totp_setup_status"] = "running"
                row["totp_setup_started_at"] = now
                row["totp_setup_error"] = None
                row["updated_at"] = now
                return True

        def update_account_totp_secret_opt(acc_id: int, result: dict | None = None) -> bool:
            result = result or {}
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None:
                    return False
                status = str(result.get("status") or ("success" if result.get("ok") else "failed"))
                ok = bool(result.get("ok")) and status == "success"
                row["totp_setup_status"] = status
                row["totp_setup_ok"] = ok
                row["totp_setup_checked_at"] = result.get("checked_at") or db._now()
                if status in {"success", "failed", "stopped"}:
                    row["totp_setup_completed_at"] = db._now()
                row["totp_setup_error"] = None if ok or status == "running" else result.get("error")
                secret = str(result.get("totp_secret") or "").strip()
                if ok and secret:
                    row["totp_secret"] = secret
                if result.get("message") is not None:
                    row["totp_setup_message"] = result.get("message")
                row["copy_line"] = db._account_line(row)
                row["updated_at"] = db._now()
                return True

        # -- 提链 Extract Link --
        def claim_account_extract_opt(acc_id: int, trigger: str = "manual", link_type: str = "pix") -> bool:
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None:
                    return False
                if not _is_stale_task(row, "extract_link_status", "extract_link_queued_at", "extract_link_started_at"):
                    return False
                now = db._now()
                row["extract_link_status"] = "queued"
                row["extract_link_ok"] = False
                row["extract_link_trigger"] = str(trigger or "manual")
                row["extract_link_type"] = str(link_type or "pix").lower()
                row["extract_link_queued_at"] = now
                row["extract_link_started_at"] = None
                row["extract_link_completed_at"] = None
                row["extract_link_error"] = None
                row["extract_link_message"] = "已入队"
                row["updated_at"] = now
                return True

        def mark_account_extract_running_opt(acc_id: int) -> bool:
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None or row.get("extract_link_status") not in {"queued", "running"}:
                    return False
                row["extract_link_status"] = "running"
                row["extract_link_started_at"] = db._now()
                row["extract_link_error"] = None
                row["extract_link_message"] = "任务运行中"
                row["updated_at"] = db._now()
                return True

        def update_account_extract_opt(acc_id: int, result: dict | None = None) -> bool:
            result = result or {}
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None:
                    return False
                status = str(result.get("status") or ("success" if result.get("ok") else "failed"))
                ok = bool(result.get("ok")) and status == "success"
                row["extract_link_status"] = status
                row["extract_link_ok"] = ok
                row["extract_link_checked_at"] = result.get("checked_at") or db._now()
                if status in {"success", "failed", "stopped"}:
                    completed_at = db._now()
                    row["extract_link_completed_at"] = completed_at
                    if ok:
                        row["extract_link_last_success_at"] = completed_at
                row["extract_link_error"] = None if ok or status == "running" else result.get("error")
                if result.get("message") is not None:
                    row["extract_link_message"] = result.get("message")
                if result.get("job_id") is not None:
                    row["extract_link_job_id"] = result.get("job_id")
                if result.get("link_type") is not None:
                    row["extract_link_type"] = result.get("link_type")
                if result.get("cdk_remaining") is not None:
                    row["extract_link_cdk_remaining"] = result.get("cdk_remaining")
                payload = result.get("result") if isinstance(result.get("result"), dict) else {}
                if payload:
                    row["extract_link_long_url"] = payload.get("long_url")
                    row["extract_link_copy_paste"] = payload.get("copy_paste")
                    row["extract_link_image_url_png"] = payload.get("image_url_png")
                    row["extract_link_image_url_svg"] = payload.get("image_url_svg")
                    row["extract_link_payment_method"] = payload.get("payment_method")
                    row["extract_link_payment_link_type"] = payload.get("payment_link_type")
                    row["extract_link_expires_at"] = payload.get("expires_at")
                    if payload.get("cdk_remaining") is not None:
                        row["extract_link_cdk_remaining"] = payload.get("cdk_remaining")
                    row["extract_link_result_json"] = json.dumps(payload, ensure_ascii=False)
                row["updated_at"] = db._now()
                return True

        # -- Codex 状态与 Codex Agent --
        def update_account_codex_status_opt(email: str, codex_status: str, codex_error: str | None = None) -> bool:
            with db._LOCK, db._account_for_update(email=email) as row:
                if row is None:
                    return False
                row["codex_status"] = codex_status
                row["codex_error"] = codex_error
                if str(codex_status or "").strip().lower() == "deactivated":
                    row["live_check_status"] = "deactivated"
                    row["live_check_ok"] = False
                    row["live_check_error"] = codex_error or "Codex 授权判定账号已废号"
                    row["live_checked_at"] = db._now()
                row["updated_at"] = db._now()
                return True

        def claim_account_codex_agent_opt(acc_id: int, trigger: str = "manual") -> bool:
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None:
                    return False
                if not _is_stale_task(row, "codex_agent_status", "codex_agent_queued_at", "codex_agent_started_at"):
                    return False
                now = db._now()
                row["codex_agent_status"] = "queued"
                row["codex_agent_ok"] = False
                row["codex_agent_trigger"] = str(trigger or "manual")
                row["codex_agent_queued_at"] = now
                row["codex_agent_started_at"] = None
                row["codex_agent_completed_at"] = None
                row["codex_agent_error"] = None
                row["codex_agent_message"] = "已入队"
                row["updated_at"] = now
                return True

        def mark_account_codex_agent_running_opt(acc_id: int) -> bool:
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None or row.get("codex_agent_status") not in {"queued", "running"}:
                    return False
                row["codex_agent_status"] = "running"
                row["codex_agent_started_at"] = db._now()
                row["codex_agent_error"] = None
                row["codex_agent_message"] = "正在生成 Codex Agent Token"
                row["updated_at"] = db._now()
                return True

        def update_account_codex_agent_opt(acc_id: int, result: dict | None = None) -> bool:
            result = result or {}
            db._ensure_sqlite()
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                row = db._select_account(conn, acc_id)
                if row is None:
                    return False
                status = str(result.get("status") or ("success" if result.get("ok") else "failed"))
                ok = bool(result.get("ok")) and status == "success"
                row["codex_agent_status"] = status
                row["codex_agent_ok"] = ok
                row["codex_agent_checked_at"] = result.get("checked_at") or db._now()
                if status in {"success", "failed", "stopped"}:
                    row["codex_agent_completed_at"] = db._now()
                row["codex_agent_error"] = None if ok or status == "running" else result.get("error")
                if result.get("message") is not None:
                    row["codex_agent_message"] = result.get("message")
                if result.get("agent_runtime_id") is not None:
                    row["codex_agent_runtime_id"] = result.get("agent_runtime_id")
                if result.get("auth_path") is not None:
                    row["codex_agent_auth_path"] = result.get("auth_path")
                if isinstance(result.get("auth_json"), dict):
                    auth_json = result.get("auth_json")
                    row["codex_agent_token"] = json.dumps(auth_json, ensure_ascii=False)
                    agent_filename = f"codex-agent-{str(row.get('email') or acc_id)}.json"
                    stamp = db._now()
                    conn.execute(
                        "INSERT INTO codex_agent_accounts(account_id,email,filename,created_at,updated_at,payload) VALUES(?,?,?,?,?,?) "
                        "ON CONFLICT(account_id) DO UPDATE SET email=excluded.email, filename=excluded.filename, updated_at=excluded.updated_at, payload=excluded.payload",
                        (int(acc_id), str(row.get("email") or ""), agent_filename, stamp, stamp, json.dumps(auth_json, ensure_ascii=False)),
                    )
                    row.pop("codex_agent_auth_path", None)
                for key in (
                    "codex_agent_network_route",
                    "codex_agent_proxy_mode",
                    "codex_agent_proxy_used",
                    "codex_agent_proxy_fallback_reason",
                    "codex_agent_attempt_count",
                    "codex_agent_max_attempts",
                    "codex_agent_request_timeout",
                    "codex_agent_sub2api_path",
                    "codex_agent_sub2api_url",
                    "codex_agent_sub2api_mode",
                    "codex_agent_sub2api_total",
                ):
                    src_key = key.replace("codex_agent_", "", 1)
                    if result.get(src_key) is not None:
                        row[key] = result.get(src_key)
                row["updated_at"] = db._now()
                row["copy_line"] = db._account_line(row)
                conn.execute(
                    "UPDATE accounts SET email=?,status=?,archived=?,created_at=?,updated_at=?,payload=? WHERE id=?",
                    (
                        str(row.get("email") or ""),
                        str(row.get("status") or ""),
                        int(bool(row.get("archived"))),
                        str(row.get("created_at") or row.get("imported_at") or ""),
                        str(row.get("updated_at") or ""),
                        json.dumps(row, ensure_ascii=False),
                        int(row["id"]),
                    ),
                )
                return True

        # -- 备注 / 归档 / 删除 --
        def update_account_note_opt(acc_id: int, note: str) -> bool:
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None:
                    return False
                now = db._now()
                row["note"] = str(note or "")
                row["note_updated_at"] = now
                row["updated_at"] = now
                return True

        def update_accounts_note_opt(account_ids: list[int] | None, note: str) -> tuple[list[dict], list[dict]]:
            ids = _parse_int_ids(account_ids, allow_negative=True)
            updated: list[dict] = []
            skipped: list[dict] = []
            if not ids:
                return updated, skipped
            db._ensure_sqlite()
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                seen_ids: set[int] = set()
                now = db._now()
                text = str(note or "")
                for chunk in _chunked(sorted(ids), 400):
                    marks = ",".join("?" for _ in chunk)
                    for rec in conn.execute(f"SELECT id, payload FROM accounts WHERE id IN ({marks}) ORDER BY id", chunk):
                        row = json.loads(rec["payload"])
                        row_id = int(rec["id"])
                        row["note"] = text
                        row["note_updated_at"] = now
                        row["updated_at"] = now
                        row["copy_line"] = db._account_line(row)
                        conn.execute(
                            "UPDATE accounts SET updated_at=?, payload=? WHERE id=?",
                            (now, json.dumps(row, ensure_ascii=False), row_id),
                        )
                        updated.append({"id": row_id, "email": row.get("email"), "note": text, "note_updated_at": now})
                        seen_ids.add(row_id)
                for item in ids - seen_ids:
                    skipped.append({"id": item, "reason": "账号不存在"})
            return updated, skipped

        def archive_account_opt(acc_id: int, archived: bool = True) -> bool:
            with db._LOCK, db._account_for_update(acc_id) as row:
                if row is None:
                    return False
                now = db._now()
                row["archived"] = bool(archived)
                row["archived_at"] = now if archived else None
                row["updated_at"] = now
                return True

        def archive_accounts_opt(account_ids: list[int] | None, archived: bool = True) -> tuple[list[dict], list[dict]]:
            ids = _parse_int_ids(account_ids, allow_negative=True)
            updated: list[dict] = []
            skipped: list[dict] = []
            if not ids:
                return updated, skipped
            db._ensure_sqlite()
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                seen_ids: set[int] = set()
                now = db._now()
                arch_flag = bool(archived)
                arch_int = int(arch_flag)
                for chunk in _chunked(sorted(ids), 400):
                    marks = ",".join("?" for _ in chunk)
                    for rec in conn.execute(f"SELECT id, payload FROM accounts WHERE id IN ({marks}) ORDER BY id", chunk):
                        row = json.loads(rec["payload"])
                        row_id = int(rec["id"])
                        row["archived"] = arch_flag
                        row["archived_at"] = now if arch_flag else None
                        row["updated_at"] = now
                        row["copy_line"] = db._account_line(row)
                        conn.execute(
                            "UPDATE accounts SET archived=?, updated_at=?, payload=? WHERE id=?",
                            (arch_int, now, json.dumps(row, ensure_ascii=False), row_id),
                        )
                        updated.append({
                            "id": row_id,
                            "email": row.get("email"),
                            "archived": arch_flag,
                            "archived_at": row.get("archived_at"),
                        })
                        seen_ids.add(row_id)
                for item in ids - seen_ids:
                    skipped.append({"id": item, "reason": "账号不存在"})
            return updated, skipped

        def delete_account_opt(acc_id: int | None = None, email: str | None = None) -> bool:
            target_email = (email or "").lower()
            if acc_id is None and not target_email:
                return False
            db._ensure_sqlite()
            deleted_ids: list[int] = []
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                where: list[str] = []
                params: list[Any] = []
                if acc_id is not None:
                    where.append("id=?")
                    params.append(int(acc_id))
                if target_email:
                    where.append("account_email_lower(email)=?")
                    params.append(target_email)
                rows = conn.execute(
                    f"SELECT id FROM accounts WHERE {' OR '.join(where)}",
                    params,
                ).fetchall()
                if not rows:
                    return False
                deleted_ids = [int(r["id"]) for r in rows]
                floor = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM accounts").fetchone()[0])
                db._reserve_account_id_floor(conn, max(floor, max(deleted_ids)))
                marks = ",".join("?" for _ in deleted_ids)
                conn.execute(f"DELETE FROM accounts WHERE id IN ({marks})", deleted_ids)
                conn.execute(f"DELETE FROM codex_agent_accounts WHERE account_id IN ({marks})", deleted_ids)
            _cleanup_external_sessions(deleted_ids)
            return True

        def delete_accounts_opt(
            account_ids: list[int] | None = None,
            emails: list[str] | None = None,
        ) -> tuple[list[dict], list[dict]]:
            ids = _parse_int_ids(account_ids, allow_negative=False)
            email_set = {(e or "").lower() for e in (emails or []) if e}
            deleted: list[dict] = []
            skipped: list[dict] = []
            if not ids and not email_set:
                return deleted, skipped
            db._ensure_sqlite()
            deleted_ids: list[int] = []
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                matched: dict[int, str] = {}
                for chunk in _chunked(sorted(ids), 400):
                    marks = ",".join("?" for _ in chunk)
                    for rec in conn.execute(f"SELECT id, email FROM accounts WHERE id IN ({marks})", chunk):
                        matched[int(rec["id"])] = str(rec["email"] or "")
                for chunk in _chunked(sorted(email_set), 400):
                    marks = ",".join("?" for _ in chunk)
                    for rec in conn.execute(
                        f"SELECT id, email FROM accounts WHERE account_email_lower(email) IN ({marks})",
                        chunk,
                    ):
                        matched[int(rec["id"])] = str(rec["email"] or "")
                seen_ids: set[int] = set()
                seen_emails: set[str] = set()
                for row_id in sorted(matched):
                    row_email = matched[row_id]
                    deleted.append({"id": row_id, "email": row_email})
                    deleted_ids.append(row_id)
                    seen_ids.add(row_id)
                    seen_emails.add(row_email.lower())
                for item in ids - seen_ids:
                    skipped.append({"id": item, "reason": "账号不存在"})
                for item in email_set - seen_emails:
                    skipped.append({"email": item, "reason": "账号不存在"})
                if deleted_ids:
                    floor = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM accounts").fetchone()[0])
                    db._reserve_account_id_floor(conn, max(floor, max(deleted_ids)))
                    for chunk in _chunked(deleted_ids, 400):
                        marks = ",".join("?" for _ in chunk)
                        conn.execute(f"DELETE FROM accounts WHERE id IN ({marks})", chunk)
                        conn.execute(f"DELETE FROM codex_agent_accounts WHERE account_id IN ({marks})", chunk)
            _cleanup_external_sessions(deleted_ids)
            return deleted, skipped

        # -- 启动恢复：只查并更新 queued/running 行，不再每次全表扫描 1.1 GB --
        def _recover_interrupted_account_field(status_key: str, apply_fn) -> int:
            db._ensure_sqlite()
            sql = f"SELECT id, payload FROM accounts WHERE json_extract(payload, '$.{status_key}') IN ('queued', 'running')"
            with closing(db._sqlite_conn()) as conn:
                if not conn.execute(f"{sql} LIMIT 1").fetchone():
                    return 0
            with db._LOCK, closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(sql).fetchall()
                if not rows:
                    return 0
                now = db._now()
                recovered = 0
                for rec in rows:
                    row = json.loads(rec["payload"])
                    if row.get(status_key) not in {"queued", "running"}:
                        continue
                    apply_fn(row, now)
                    row["copy_line"] = db._account_line(row)
                    conn.execute(
                        "UPDATE accounts SET updated_at=?, payload=? WHERE id=?",
                        (str(row.get("updated_at") or now), json.dumps(row, ensure_ascii=False), int(rec["id"])),
                    )
                    recovered += 1
                return recovered

        def recover_interrupted_codex_agents_opt() -> int:
            def _apply(row: dict, now: str) -> None:
                row["codex_agent_status"] = "failed"
                row["codex_agent_ok"] = False
                row["codex_agent_error"] = "WebUI 重启导致 Codex Agent Token 任务中断，请重新生成"
                row["codex_agent_completed_at"] = now
                row["updated_at"] = now

            return _recover_interrupted_account_field("codex_agent_status", _apply)

        def recover_interrupted_plan_checks_opt() -> int:
            def _apply(row: dict, now: str) -> None:
                row["plan_check_status"] = "failed"
                row["plan_check_ok"] = False
                row["plan_check_error"] = "WebUI 重启导致套餐查询中断，请重新查询"
                row["plan_check_completed_at"] = now
                row["updated_at"] = now

            return _recover_interrupted_account_field("plan_check_status", _apply)

        def recover_interrupted_extract_links_opt() -> int:
            def _apply(row: dict, now: str) -> None:
                row["extract_link_status"] = "failed"
                row["extract_link_ok"] = False
                row["extract_link_error"] = "WebUI 重启导致提链任务中断，请重新提链"
                row["extract_link_completed_at"] = now
                row["updated_at"] = now

            return _recover_interrupted_account_field("extract_link_status", _apply)

        def recover_interrupted_email_changes_opt() -> int:
            def _apply(row: dict, now: str) -> None:
                row.update({
                    "email_change_status": "failed",
                    "email_change_ok": False,
                    "email_change_error": "WebUI 重启导致邮箱换绑中断，请重新操作",
                    "email_change_completed_at": now,
                    "updated_at": now,
                })

            return _recover_interrupted_account_field("email_change_status", _apply)

        def recover_interrupted_totp_setups_opt() -> int:
            def _apply(row: dict, now: str) -> None:
                row["totp_setup_status"] = "failed"
                row["totp_setup_ok"] = False
                row["totp_setup_error"] = "WebUI 重启导致 2FA 设置中断，请重新开启"
                row["totp_setup_completed_at"] = now
                row["updated_at"] = now

            return _recover_interrupted_account_field("totp_setup_status", _apply)

        def recover_interrupted_live_checks_opt() -> int:
            def _apply(row: dict, now: str) -> None:
                row["live_check_status"] = "failed"
                row["live_check_ok"] = False
                row["live_check_error"] = "WebUI 重启或任务异常中断，请重新查活"
                row["live_checked_at"] = now
                row["updated_at"] = now

            return _recover_interrupted_account_field("live_check_status", _apply)

        # 挂载到 core.db
        db._LOCK = read_bypass_lock
        db._sqlite_conn = _sqlite_conn_opt
        db._ensure_sqlite = _ensure_sqlite_opt
        db._account_for_update = _account_for_update_opt
        db._query_collection_page = _query_collection_page_opt

        for _read_name in (
            "list_accounts_page",
            "list_account_plan_check_statuses",
            "get_account",
            "get_account_by_email",
            "count_accounts",
            "list_email_pool_page",
            "outlook_pool_summary",
            "generic_api_email_pool_summary",
            "imap_email_pool_summary",
            "domain_email_pool_summary",
            "codex_accounts_summary",
            "list_jobs",
        ):
            setattr(db, _read_name, _unlocked_read(getattr(db, _read_name)))
        db.get_accounts_by_ids = lambda acc_ids: get_accounts_by_ids(db, acc_ids)

        db.get_outlook_by_email = lambda email: _get_pool_by_email("outlook", email)
        db.claim_next_outlook = lambda: _claim_next_pool("outlook")
        db.release_outlook = lambda email, status="available", note=None: _release_pool("outlook", email, status=status, note=note)
        db.release_unconsumed_outlook = lambda email, note=None: _release_unconsumed_pool("outlook", email, note=note)

        db.get_generic_api_email_by_email = lambda email: _get_pool_by_email("generic_api", email)
        db.claim_next_generic_api_email = lambda: _claim_next_pool("generic_api")
        db.release_generic_api_email = lambda email, status="available", note=None: _release_pool("generic_api", email, status=status, note=note)
        db.release_unconsumed_generic_api_email = lambda email, note=None: _release_unconsumed_pool("generic_api", email, note=note)

        db.get_imap_email_by_email = lambda email: _get_pool_by_email("imap", email)
        db.claim_next_imap_email = lambda: _claim_next_pool("imap")
        db.release_imap_email = lambda email, status="available", note=None: _release_pool("imap", email, status=status, note=note)
        db.release_unconsumed_imap_email = lambda email, note=None: _release_unconsumed_pool("imap", email, note=note)

        db.claim_account_totp_setup = claim_account_totp_setup_opt
        db.mark_account_totp_setup_running = mark_account_totp_setup_running_opt
        db.update_account_totp_secret = update_account_totp_secret_opt

        update_account_extract_opt._persists_last_success_at = True
        db.claim_account_extract = claim_account_extract_opt
        db.mark_account_extract_running = mark_account_extract_running_opt
        db.update_account_extract = update_account_extract_opt

        db.update_account_codex_status = update_account_codex_status_opt
        db.claim_account_codex_agent = claim_account_codex_agent_opt
        db.mark_account_codex_agent_running = mark_account_codex_agent_running_opt
        db.update_account_codex_agent = update_account_codex_agent_opt

        db.update_account_note = update_account_note_opt
        db.update_accounts_note = update_accounts_note_opt
        db.archive_account = archive_account_opt
        db.archive_accounts = archive_accounts_opt
        db.delete_account = delete_account_opt
        db.delete_accounts = delete_accounts_opt

        db.recover_interrupted_codex_agents = recover_interrupted_codex_agents_opt
        db.recover_interrupted_plan_checks = recover_interrupted_plan_checks_opt
        db.recover_interrupted_extract_links = recover_interrupted_extract_links_opt
        db.recover_interrupted_email_changes = recover_interrupted_email_changes_opt
        db.recover_interrupted_totp_setups = recover_interrupted_totp_setups_opt
        db.recover_interrupted_live_checks = recover_interrupted_live_checks_opt

        from core import paid_date_filter_ext
        paid_date_filter_ext.install_db(db)
        from core import email_suffix_archive_ext
        email_suffix_archive_ext.install_db(db)
        from core import account_quick_filters_ext
        account_quick_filters_ext.install_db(db)
        from core import otp_gateway_ext
        otp_gateway_ext.install_db(db)
        from core import account_sale_status_ext
        account_sale_status_ext.install_db(db)
        from core import wzyp_shop_ext
        wzyp_shop_ext.install_db(db)
        from core import batch_auto_list_ext
        batch_auto_list_ext.install_db(db)
        from core import ban_monitor_ext
        ban_monitor_ext.install_db(db)

        _INSTALLED_DB = True


def _secret_value_fast(
    db,
    row: dict,
    field: str,
    generic_api_urls: dict[str, str] | None = None,
) -> str:
    field = (field or "").strip()
    if field == "full_export":
        email = str(row.get("email") or "").strip()
        email_source = str(row.get("email_source") or "").strip()
        if email_source == "generic_api" and email:
            link = (generic_api_urls or {}).get(email.lower(), "")
            if not link:
                link = db._build_generic_api_code_url(email)
            email_api = link or email_source
        else:
            email_api = email_source
        password = db._extract_registration_password(row)
        totp = str(row.get("totp_secret") or "").strip()
        return "---".join([email, email_api, password, db._TWOFA_EXPORT_URL]) + "----" + ("2FA:" + totp)
    from webui.app import _account_secret_value

    return _account_secret_value(row, field)


def install_webui(app) -> None:
    """将批量复制去 N+1 优化挂载到 Flask app（仅 1 行钩子，不改写上游路由体）。"""
    from flask import jsonify, request
    from core import db

    if "api_accounts_secret_bulk" not in app.view_functions:
        return

    def api_accounts_secret_bulk_opt():
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        field = str(data.get("field") or "").strip()
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多读取 5000 个账号"}), 400

        ordered_ids: list[int] = []
        skipped: list[dict] = []
        seen: set[int] = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            ordered_ids.append(acc_id)

        accounts_by_id = get_accounts_by_ids(db, ordered_ids)
        generic_urls: dict[str, str] | None = None
        if field == "full_export":
            generic_emails = [
                str(accounts_by_id[aid].get("email") or "").strip()
                for aid in ordered_ids
                if aid in accounts_by_id and str(accounts_by_id[aid].get("email_source") or "").strip() == "generic_api"
            ]
            generic_urls = get_generic_api_code_urls_by_emails(db, generic_emails)

        values: list[dict] = []
        for acc_id in ordered_ids:
            acc = accounts_by_id.get(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            try:
                value = _secret_value_fast(db, acc, field, generic_urls)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            if value:
                values.append({"id": acc_id, "email": acc.get("email"), "value": value})
            else:
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "值为空"})
        return jsonify({"ok": True, "field": field, "values": values, "count": len(values), "skipped": skipped})

    app.view_functions["api_accounts_secret_bulk"] = api_accounts_secret_bulk_opt
    from core import paid_date_filter_ext
    paid_date_filter_ext.install_webui(app)
    from core import email_suffix_archive_ext
    email_suffix_archive_ext.install_webui(app)
    from core import account_quick_filters_ext
    account_quick_filters_ext.install_webui(app)
    from core import otp_gateway_ext
    otp_gateway_ext.install_webui(app)
    from core import account_sale_status_ext
    account_sale_status_ext.install_webui(app)
    from core import wzyp_shop_ext
    wzyp_shop_ext.install_webui(app)
    from core import batch_auto_list_ext
    batch_auto_list_ext.install_webui(app)
    from core import ban_monitor_ext
    ban_monitor_ext.install_webui(app)
