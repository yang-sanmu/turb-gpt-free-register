# -*- coding: utf-8 -*-
"""GptAccount 浏览器会话分库存储（独立模块，不污染主库 accounts.payload）。

设计目的：
- GptAccount 模式注册完成后捕获的 Playwright `storage_state`（含 Cookies 与
  localStorage）只供 GptAccount 场景使用，上游与其他注册驱动不读写该数据。
- 原先将完整 `storage_state` 内嵌在 `turb.sqlite3` 的 `accounts.payload.extra_json`
  中，其中 `auth.openai.com` 的 `statsig.cached.*` 单条可达 ~1.2 MB（经双重 JSON
  转义后 ~1.64 MB/行），导致主库膨胀到 GB 级并严重拖慢查询、复制与后台任务。
- 本模块将 GptAccount 会话快照独立保存到主库同目录的 `gptaccount_sessions.sqlite3`，
  并默认剔除 `statsig.cached.*` 临时特性缓存，完整保留所有 Cookies 和有效 localStorage；
  主库 `accounts.payload.extra_json.browser_session` 仅保留轻量的外置索引摘要。
"""
from __future__ import annotations

import copy
import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SESSION_DB_FILENAME = "gptaccount_sessions.sqlite3"
_STATSIG_CACHE_PREFIX = "statsig.cached."
_INIT_LOCK = threading.RLock()
_READY_PATHS: set[Path] = set()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def session_db_path(main_db_path: Path | None = None) -> Path:
    """返回与当前生效主库同目录的 GptAccount 会话分库路径（兼容测试临时库隔离）。"""
    if main_db_path is not None:
        return Path(main_db_path).resolve().parent / SESSION_DB_FILENAME
    from core import db

    return db._active_sqlite_path().parent / SESSION_DB_FILENAME


def _open_conn(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        if path not in _READY_PATHS:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        raise
    return conn


def ensure_session_db(db_path: Path | None = None) -> Path:
    """初始化分库表结构；幂等且按路径缓存就绪状态。"""
    path = (Path(db_path) if db_path is not None else session_db_path()).resolve()
    if path in _READY_PATHS and path.exists():
        return path
    with _INIT_LOCK:
        if path in _READY_PATHS and path.exists():
            return path
        with closing(_open_conn(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS gptaccount_browser_sessions (
                    account_id INTEGER PRIMARY KEY,
                    email TEXT NOT NULL DEFAULT '',
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    captured_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_gptaccount_browser_sessions_email
                    ON gptaccount_browser_sessions(email COLLATE NOCASE);
            """)
        _READY_PATHS.add(path)
    return path


def prune_browser_session(
    snapshot: dict[str, Any],
    *,
    drop_statsig_cache: bool = True,
) -> dict[str, Any]:
    """清理浏览器快照中的临时 A/B 测试缓存（statsig.cached.*），保留 Cookies 与其他状态。"""
    if not isinstance(snapshot, dict):
        return snapshot
    cleaned = copy.deepcopy(snapshot)
    if not drop_statsig_cache:
        return cleaned
    state = cleaned.get("storage_state")
    if not isinstance(state, dict):
        return cleaned
    origins = state.get("origins")
    if not isinstance(origins, list):
        return cleaned
    for origin in origins:
        if not isinstance(origin, dict):
            continue
        ls = origin.get("localStorage")
        if not isinstance(ls, list):
            continue
        origin["localStorage"] = [
            item
            for item in ls
            if not (
                isinstance(item, dict)
                and str(item.get("name") or "").startswith(_STATSIG_CACHE_PREFIX)
            )
        ]
    return cleaned


def summarize_browser_session(
    snapshot: dict[str, Any],
    *,
    store_name: str = SESSION_DB_FILENAME,
) -> dict[str, Any]:
    """生成写入主库 `accounts.payload.extra_json.browser_session` 的轻量外置索引摘要。"""
    state = snapshot.get("storage_state") if isinstance(snapshot, dict) else None
    cookies = state.get("cookies") if isinstance(state, dict) and isinstance(state.get("cookies"), list) else []
    origins = state.get("origins") if isinstance(state, dict) and isinstance(state.get("origins"), list) else []
    return {
        "schema_version": int((snapshot or {}).get("schema_version") or 1),
        "captured_at": str((snapshot or {}).get("captured_at") or ""),
        "format": str((snapshot or {}).get("format") or "playwright-storage-state"),
        "storage": "external",
        "store": store_name,
        "cookies_count": len(cookies),
        "origins_count": len(origins),
    }


def has_inline_storage_state(browser_session: Any) -> bool:
    """判断 `extra_json.browser_session` 是否仍是旧版内联的大体积 `storage_state`。"""
    return isinstance(browser_session, dict) and isinstance(browser_session.get("storage_state"), dict)


def save_browser_session(
    account_id: int,
    email: str,
    snapshot: dict[str, Any],
    *,
    drop_statsig_cache: bool = True,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """将浏览器会话快照写入独立分库，返回供主库保存的轻量摘要。"""
    if account_id is None:
        raise ValueError("account_id 不能为空")
    pruned = prune_browser_session(snapshot, drop_statsig_cache=drop_statsig_cache)
    path = ensure_session_db(db_path)
    now = _utc_now()
    schema_version = int(pruned.get("schema_version") or 1)
    captured_at = str(pruned.get("captured_at") or now)
    payload_text = json.dumps(pruned, ensure_ascii=False)
    with closing(_open_conn(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO gptaccount_browser_sessions
                (account_id, email, schema_version, captured_at, updated_at, payload)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                email=excluded.email,
                schema_version=excluded.schema_version,
                captured_at=excluded.captured_at,
                updated_at=excluded.updated_at,
                payload=excluded.payload
            """,
            (int(account_id), str(email or "").strip(), schema_version, captured_at, now, payload_text),
        )
    return summarize_browser_session(pruned, store_name=path.name)


def get_browser_session(
    *,
    account_id: int | None = None,
    email: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """按 account_id 或 email 从独立分库读取完整浏览器会话快照。"""
    path = (Path(db_path) if db_path is not None else session_db_path()).resolve()
    if not path.exists():
        return None
    ensure_session_db(path)
    with closing(_open_conn(path)) as conn:
        row = None
        if account_id is not None:
            row = conn.execute(
                "SELECT payload FROM gptaccount_browser_sessions WHERE account_id=?",
                (int(account_id),),
            ).fetchone()
        elif email:
            row = conn.execute(
                "SELECT payload FROM gptaccount_browser_sessions WHERE email=? COLLATE NOCASE ORDER BY account_id DESC LIMIT 1",
                (str(email).strip(),),
            ).fetchone()
    if row is None:
        return None
    return json.loads(row["payload"])


def delete_browser_sessions(
    account_ids: list[int] | tuple[int, ...] | set[int],
    *,
    db_path: Path | None = None,
) -> int:
    """清理指定账号在分库中的会话快照；分库不存在时静默返回 0。"""
    ids = [int(x) for x in account_ids if x is not None]
    if not ids:
        return 0
    path = (Path(db_path) if db_path is not None else session_db_path()).resolve()
    if not path.exists():
        return 0
    ensure_session_db(path)
    deleted = 0
    with closing(_open_conn(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            marks = ",".join("?" for _ in chunk)
            deleted += conn.execute(
                f"DELETE FROM gptaccount_browser_sessions WHERE account_id IN ({marks})",
                chunk,
            ).rowcount
    return deleted
