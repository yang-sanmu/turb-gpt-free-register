# -*- coding: utf-8 -*-
"""SQLite 读写并发、表达式索引、批量查询与外部会话清理扩展模块（独立模块，最小化上游改动）。

上游 `core/db.py` 已原生完成单行 SQL 化、分页单次聚合、代次 run_id 保护、
邮箱池单行领取/回收及重启恢复优化；本模块退役重复的单行写覆盖，仅保留上游未覆盖的独有增强：
1. 读路径移出进程级全局 `db._LOCK`，真正释放 SQLite WAL 读写并发：
   后台 32 线程查活/换绑/注册写入时，前台查询、轮询和复制可直接并发读取 WAL 快照。
2. 创建纯 SQLite 表达式索引加速套餐、Codex、查活、2FA 与邮箱池筛选；
   避免每次新建连接重复执行 `PRAGMA journal_mode=WAL`，并将连接页缓存从 2 MB 提升至 16 MB。
3. 为 `get_outlook_by_email` / `get_imap_email_by_email` 提供无锁单行查询（避免全池扫描）。
4. 在上游原子删除账号（`_delete_account_targets`）提交后，联动清理外部 `gptaccount_session_store`。
5. 消除 `POST /api/accounts/secret-bulk` 批量复制的 N+1 单行查询，以及 `full_export`
   场景下按账号循环全表重读 `email_pool` 的 O(N*M) 开销。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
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
                CREATE INDEX IF NOT EXISTS idx_email_pool_source_status_id_asc
                    ON email_pool(source, status, id ASC);
            """)
        _INDEXED_PATH = active_path


def _chunked(seq: list[Any], size: int = 400):
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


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
    """将并发读、表达式索引、连接调优与外部会话清理钩子安装到 `core.db`（幂等）。"""
    global _INSTALLED_DB
    with _EXT_LOCK:
        if _INSTALLED_DB:
            return
        db = db_module
        orig_ensure_sqlite = db._ensure_sqlite
        orig_delete_account_targets = db._delete_account_targets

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
        # 2. 读路径移出全局 _LOCK（释放 SQLite WAL 并发读）
        # ------------------------------------------------------------------
        read_bypass_lock = _ReadBypassLock(db._LOCK)

        def _unlocked_read(fn):
            @wraps(fn)
            def _wrapped(*args, **kwargs):
                with read_bypass_lock.bypass():
                    return fn(*args, **kwargs)

            return _wrapped

        # ------------------------------------------------------------------
        # 3. Outlook / IMAP 按邮箱单行查询（无锁，避免上游 _load_* 全池扫描）
        # ------------------------------------------------------------------
        def _get_pool_by_email(collection: str, email: str) -> dict | None:
            db._ensure_sqlite()
            source = db._EMAIL_SOURCES[collection]
            with closing(db._sqlite_conn()) as conn:
                rec = conn.execute(
                    "SELECT payload FROM email_pool "
                    "WHERE source=? AND account_email_lower(email)=? ORDER BY id LIMIT 1",
                    (source, (email or "").lower()),
                ).fetchone()
            if rec is None:
                return None
            row = json.loads(rec["payload"])
            if collection == "outlook":
                return db._decorate_outlook(row)
            if collection == "imap":
                return db._decorate_imap_email(row)
            return dict(row)

        # ------------------------------------------------------------------
        # 4. 账号删除薄包装：复用上游原子删除事务，提交后联动清理外部会话分库
        # ------------------------------------------------------------------
        @wraps(orig_delete_account_targets)
        def _delete_account_targets_with_sessions(ids, emails):
            deleted = orig_delete_account_targets(ids, emails)
            if deleted:
                _cleanup_external_sessions([int(r["id"]) for r in deleted if r.get("id") is not None])
            return deleted

        # 挂载到 core.db
        db._LOCK = read_bypass_lock
        db._sqlite_conn = _sqlite_conn_opt
        db._ensure_sqlite = _ensure_sqlite_opt
        db._delete_account_targets = _delete_account_targets_with_sessions

        for _read_name in (
            "list_accounts_page",
            "list_account_plan_check_statuses",
            "get_account",
            "get_account_by_email",
            "count_accounts",
            "list_email_pool_page",
            "get_generic_api_email_by_email",
            "outlook_pool_summary",
            "generic_api_email_pool_summary",
            "imap_email_pool_summary",
            "domain_email_pool_summary",
            "codex_accounts_summary",
            "list_jobs",
            "get_account_export_rows",
            "codex_batch_exclusions",
        ):
            if hasattr(db, _read_name):
                setattr(db, _read_name, _unlocked_read(getattr(db, _read_name)))

        db.get_accounts_by_ids = lambda acc_ids: get_accounts_by_ids(db, acc_ids)
        db.get_outlook_by_email = lambda email: _get_pool_by_email("outlook", email)
        db.get_imap_email_by_email = lambda email: _get_pool_by_email("imap", email)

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
        from core import account_inspection_ext
        account_inspection_ext.install_db(db)
        # 需在 account_inspection_ext 之后，包住失败分类选号等全部查活选号路径。
        from core import registration_stage_guard_ext
        registration_stage_guard_ext.install_db(db)
        from core import cloudmail_pool_ext
        cloudmail_pool_ext.install()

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
                if aid in accounts_by_id and str(accounts_by_id[aid].get("email") or "").strip() and str(accounts_by_id[aid].get("email_source") or "").strip() == "generic_api"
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
    from core import cloudmail_usage_ext
    cloudmail_usage_ext.install_webui(app)
    from core import account_inspection_ext
    account_inspection_ext.install_webui(app)
