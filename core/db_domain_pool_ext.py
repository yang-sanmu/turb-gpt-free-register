# -*- coding: utf-8 -*-
"""Domain email pool 单行 SQL 扩展（独立扩展模块）。

解决上游 `core/db.py` 中 `release_unconsumed_domain_email` / `release_domain_email` /
`claim_next_domain_email` / `get_domain_email_by_email` 在每次调用时于全局 `db._LOCK`
内全量反序列化 `accounts`（在账号扩展数据较大时可达 GB 级）并整表删除重建 `email_pool`，
导致所有换绑与数据库线程阻塞数十秒的问题。
"""
from __future__ import annotations

import json
from contextlib import closing


def _ensure_domain_index(conn) -> None:
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_email_pool_source_email_lower'"
    ).fetchone() is None:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_email_pool_source_email_lower "
            "ON email_pool(source, account_email_lower(email))"
        )
        conn.commit()


def _select_domain_row(conn, source: str, target_lower: str):
    return conn.execute(
        "SELECT id, payload FROM email_pool "
        "WHERE source=? AND account_email_lower(email)=? ORDER BY id LIMIT 1",
        (source, target_lower),
    ).fetchone()


def claim_next_domain_email(db, email: str) -> dict:
    """记录一个新的域名邮箱地址到池中（单行 SQL，不全量读写 email_pool）。"""
    with db._LOCK:
        db._ensure_sqlite()
        source = db._EMAIL_SOURCES["domain"]
        target = (email or "").lower()
        with closing(db._sqlite_conn()) as conn, conn:
            _ensure_domain_index(conn)
            conn.execute("BEGIN IMMEDIATE")
            existing = _select_domain_row(conn, source, target)
            if existing is not None:
                return json.loads(existing["payload"])
            rid = int(conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM email_pool").fetchone()[0])
            created_at = db._now()
            row = {
                "id": rid,
                "email": email,
                "status": "available",
                "used_at": None,
                "note": None,
                "created_at": created_at,
            }
            conn.execute(
                "INSERT INTO email_pool(id,email,source,status,archived,created_at,updated_at,payload) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    rid,
                    str(email or ""),
                    source,
                    "available",
                    0,
                    created_at,
                    "",
                    json.dumps(row, ensure_ascii=False),
                ),
            )
            return dict(row)


def release_domain_email(db, email: str, status: str = "available", note: str | None = None) -> None:
    """按单行更新域名邮箱状态，不整表重写 `email_pool`。"""
    with db._LOCK:
        db._ensure_sqlite()
        source = db._EMAIL_SOURCES["domain"]
        target = (email or "").lower()
        with closing(db._sqlite_conn()) as conn, conn:
            _ensure_domain_index(conn)
            conn.execute("BEGIN IMMEDIATE")
            existing = _select_domain_row(conn, source, target)
            if existing is None:
                return
            row = json.loads(existing["payload"])
            row["status"] = status
            if status == "available":
                row["used_at"] = None
            elif status in ("used", "failed", "disabled"):
                row["used_at"] = row.get("used_at") or db._now()
            if note is not None:
                row["note"] = note
            conn.execute(
                "UPDATE email_pool SET status=?, payload=? WHERE id=?",
                (str(row.get("status") or ""), json.dumps(row, ensure_ascii=False), int(existing["id"])),
            )


def release_unconsumed_domain_email(db, email: str, note: str | None = None) -> bool:
    """原子回收未生成本地账号且仍为 used 的域名邮箱（走索引单行查询，不加载 accounts 全表）。"""
    with db._LOCK:
        db._ensure_sqlite()
        source = db._EMAIL_SOURCES["domain"]
        target = (email or "").lower()
        with closing(db._sqlite_conn()) as conn, conn:
            _ensure_domain_index(conn)
            conn.execute("BEGIN IMMEDIATE")
            consumed = conn.execute(
                "SELECT 1 FROM accounts WHERE account_email_lower(email)=? LIMIT 1",
                (target,),
            ).fetchone()
            if consumed is not None:
                return False
            existing = _select_domain_row(conn, source, target)
            if existing is None:
                return False
            row = json.loads(existing["payload"])
            if row.get("status") != "used":
                return False
            row["status"] = "available"
            row["used_at"] = None
            if note is not None:
                row["note"] = note
            conn.execute(
                "UPDATE email_pool SET status='available', payload=? WHERE id=?",
                (json.dumps(row, ensure_ascii=False), int(existing["id"])),
            )
            return True


def get_domain_email_by_email(db, email: str) -> dict | None:
    """按单行索引查询域名邮箱，不加载全表。"""
    with db._LOCK:
        db._ensure_sqlite()
        source = db._EMAIL_SOURCES["domain"]
        target = (email or "").lower()
        with closing(db._sqlite_conn()) as conn:
            existing = _select_domain_row(conn, source, target)
            return dict(json.loads(existing["payload"])) if existing is not None else None
