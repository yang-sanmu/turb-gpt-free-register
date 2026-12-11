# -*- coding: utf-8 -*-
"""按邮箱永久固定注册密码扩展模块（独立扩展，最小化上游改动）。

直接复用已有 SQLite 表 `gptaccount_registration_passwords (email, password)`，
无缝继承历史已保存密码，并对所有注册来源（iCloud、Remail 等）及全部注册驱动生效：
1. 同一具体邮箱地址（不区分大小写；裸邮箱与 +后缀子邮箱各自独立）首次生成强密码后永久固化；
2. 失败未落库重试、进程重启、跨进程并发均返回同一密码；
3. 若该邮箱在 `accounts.extra_json.registration_password` 已有历史记录，自动回填复用。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Callable

from core import db

_TABLE = "gptaccount_registration_passwords"
_SCHEMA_READY_PATH = None


def _normalize_email(email: str | None) -> str:
    return str(email or "").strip().lower()


def _table_exists(conn, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table_name,),
        ).fetchone()
        is not None
    )


def _ensure_table(conn) -> None:
    global _SCHEMA_READY_PATH
    active_path = db._active_sqlite_path()
    if _SCHEMA_READY_PATH == active_path and _table_exists(conn, _TABLE):
        return
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {_TABLE} ("
        "email TEXT PRIMARY KEY COLLATE NOCASE, password TEXT NOT NULL)"
    )
    _SCHEMA_READY_PATH = active_path


def _saved_account_password(conn, email_lower: str) -> str | None:
    """只读取 accounts 中已落库的 ChatGPT 注册密码（不误读邮箱取件密码）。"""
    if not _table_exists(conn, "accounts"):
        return None
    try:
        rec = conn.execute(
            "SELECT payload FROM accounts WHERE account_email_lower(email)=? LIMIT 1",
            (email_lower,),
        ).fetchone()
    except sqlite3.OperationalError:
        rec = conn.execute(
            "SELECT payload FROM accounts WHERE email=? COLLATE NOCASE LIMIT 1",
            (email_lower,),
        ).fetchone()
    if rec is None:
        return None
    try:
        payload = json.loads(rec[0])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    extra = payload.get("extra_json") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (TypeError, ValueError):
            extra = {}
    if isinstance(extra, dict):
        pwd = str(extra.get("registration_password") or "").strip()
        if pwd:
            return pwd
    pwd = str(payload.get("registration_password") or "").strip()
    return pwd or None


def get_saved_password(email: str | None) -> str | None:
    """纯只读查询该邮箱已固化的注册密码；不建表、不生成新密码。"""
    addr = _normalize_email(email)
    if not addr or not db._active_sqlite_path().exists():
        return None
    try:
        with closing(db._sqlite_conn()) as conn:
            row = conn.execute(
                f"SELECT password FROM {_TABLE} WHERE email=? LIMIT 1",
                (addr,),
            ).fetchone()
            if row is None:
                return None
            pwd = str(row[0] or "").strip()
            return pwd or None
    except sqlite3.OperationalError:
        return None


def get_or_create_password(email: str | None, generator: Callable[[], str]) -> str:
    """按邮箱原子获取或首次持久化固定注册密码；跨线程、跨进程永不漂移。"""
    addr = _normalize_email(email)
    if not addr:
        return str(generator())

    with db._LOCK:
        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_table(conn)
            row = conn.execute(
                f"SELECT password FROM {_TABLE} WHERE email=? LIMIT 1",
                (addr,),
            ).fetchone()
            if row is not None and str(row[0] or "").strip():
                return str(row[0]).strip()

            existing = _saved_account_password(conn, addr)
            candidate = existing or str(generator() or "").strip()
            if not candidate:
                raise RuntimeError("生成的注册密码为空")
            conn.execute(
                f"INSERT INTO {_TABLE}(email, password) VALUES(?, ?) "
                "ON CONFLICT(email) DO UPDATE SET password=excluded.password "
                "WHERE trim(password)=''",
                (addr, candidate),
            )
            stored = conn.execute(
                f"SELECT password FROM {_TABLE} WHERE email=? LIMIT 1",
                (addr,),
            ).fetchone()
            return str(stored[0]).strip() if stored is not None and str(stored[0] or "").strip() else candidate
