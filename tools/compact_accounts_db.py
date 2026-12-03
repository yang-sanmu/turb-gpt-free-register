# -*- coding: utf-8 -*-
"""将主库 turb.sqlite3 中内联的 GptAccount browser_session 迁移到独立分库并 VACUUM 瘦身。

用法：
    python tools/compact_accounts_db.py --dry-run
    python tools/compact_accounts_db.py
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.gptaccount_session_store import (
    SESSION_DB_FILENAME,
    ensure_session_db,
    has_inline_storage_state,
    prune_browser_session,
    save_browser_session,
    summarize_browser_session,
)


def _file_mb(path: Path) -> float:
    return path.stat().st_size / (1024 * 1024) if path.exists() else 0.0


def _backup_sqlite(src_path: Path, backup_path: Path) -> None:
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(src_path), timeout=30)) as src_conn, \
         closing(sqlite3.connect(str(backup_path))) as dst_conn:
        src_conn.backup(dst_conn)


def _check_no_active_tasks(conn: sqlite3.Connection) -> list[str]:
    issues: list[str] = []
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "registration_jobs" in tables:
        active_jobs = int(
            conn.execute(
                "SELECT COUNT(*) FROM registration_jobs WHERE status IN ('pending','running','stopping')"
            ).fetchone()[0]
        )
        if active_jobs:
            issues.append(f"存在 {active_jobs} 个进行中的注册任务")
    if "account_inspections" in tables:
        active_insp = int(
            conn.execute(
                "SELECT COUNT(*) FROM account_inspections WHERE status IN ('queued','running')"
            ).fetchone()[0]
        )
        if active_insp:
            issues.append(f"存在 {active_insp} 个进行中的账号巡检/批量任务")
    return issues


def compact_accounts_db(
    db_path: Path,
    *,
    sessions_db_path: Path | None = None,
    backup_dir: Path | None = None,
    create_backup: bool = True,
    drop_statsig_cache: bool = True,
    dry_run: bool = False,
    force: bool = False,
) -> dict:
    """迁移内联 browser_session 到分库并对主库执行 VACUUM/ANALYZE。"""
    t0 = time.perf_counter()
    db_path = Path(db_path).resolve()
    if not db_path.exists():
        raise FileNotFoundError(f"数据库不存在: {db_path}")
    sessions_path = (
        Path(sessions_db_path).resolve()
        if sessions_db_path is not None
        else db_path.parent / SESSION_DB_FILENAME
    )

    before_mb = _file_mb(db_path)
    wal_before_mb = _file_mb(db_path.with_name(db_path.name + "-wal"))

    # 先只读扫描识别需要迁移的行 ID（避免一次性把 GB 级 payload 读入内存）
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)) as ro_conn:
        ro_conn.row_factory = sqlite3.Row
        active_issues = _check_no_active_tasks(ro_conn)
        if active_issues and not dry_run and not force:
            raise RuntimeError("；".join(active_issues) + "。请先等待或停止任务后再压缩，或传 --force。")
        total_accounts = int(ro_conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])
        candidate_ids = [
            int(r[0])
            for r in ro_conn.execute(
                "SELECT id FROM accounts WHERE instr(payload, 'storage_state') > 0 ORDER BY id ASC"
            )
        ]

    if dry_run:
        migrated_count = 0
        raw_bytes = 0
        after_bytes = 0
        session_bytes = 0
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)) as ro_conn:
            for acc_id in candidate_ids:
                row_rec = ro_conn.execute("SELECT payload FROM accounts WHERE id=?", (acc_id,)).fetchone()
                if not row_rec:
                    continue
                payload_text = row_rec[0]
                row = json.loads(payload_text)
                extra_raw = row.get("extra_json")
                extra_is_str = isinstance(extra_raw, str)
                try:
                    extra = json.loads(extra_raw) if extra_is_str else extra_raw
                except (TypeError, ValueError):
                    continue
                if not isinstance(extra, dict) or not has_inline_storage_state(extra.get("browser_session")):
                    continue
                migrated_count += 1
                raw_bytes += len(payload_text.encode("utf-8"))
                pruned = prune_browser_session(extra["browser_session"], drop_statsig_cache=drop_statsig_cache)
                session_bytes += len(json.dumps(pruned, ensure_ascii=False).encode("utf-8"))
                extra["browser_session"] = summarize_browser_session(pruned, store_name=sessions_path.name)
                row["extra_json"] = json.dumps(extra, ensure_ascii=False) if extra_is_str else extra
                after_bytes += len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        return {
            "dry_run": True,
            "db_path": str(db_path),
            "sessions_db_path": str(sessions_path),
            "total_accounts": total_accounts,
            "candidates": len(candidate_ids),
            "migrated_count": migrated_count,
            "db_before_mb": round(before_mb, 2),
            "wal_before_mb": round(wal_before_mb, 2),
            "migrated_payload_before_mb": round(raw_bytes / 1024 / 1024, 2),
            "migrated_payload_after_mb": round(after_bytes / 1024 / 1024, 2),
            "estimated_sessions_db_mb": round(session_bytes / 1024 / 1024, 2),
            "elapsed_seconds": round(time.perf_counter() - t0, 2),
        }

    backup_file: Path | None = None
    if create_backup:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target_dir = (
            Path(backup_dir).resolve()
            if backup_dir is not None
            else db_path.parent / "data" / "backups" / f"{stamp}_compact_browser_sessions"
        )
        backup_file = target_dir / db_path.name
        _backup_sqlite(db_path, backup_file)

    ensure_session_db(sessions_path)
    migrated_count = 0
    failed_checks: list[str] = []

    with closing(sqlite3.connect(str(db_path), timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.create_function("account_email_lower", 1, lambda value: str(value or "").lower(), deterministic=True)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")

        # 分批读写，避免长事务占用过高内存
        batch_updates: list[tuple[str, int]] = []
        for acc_id in candidate_ids:
            rec = conn.execute("SELECT id, email, payload FROM accounts WHERE id=?", (acc_id,)).fetchone()
            if rec is None:
                continue
            row = json.loads(rec["payload"])
            extra_raw = row.get("extra_json")
            extra_is_str = isinstance(extra_raw, str)
            try:
                extra = json.loads(extra_raw) if extra_is_str else extra_raw
            except (TypeError, ValueError):
                continue
            if not isinstance(extra, dict) or not has_inline_storage_state(extra.get("browser_session")):
                continue
            summary = save_browser_session(
                int(rec["id"]),
                str(rec["email"] or row.get("email") or ""),
                extra["browser_session"],
                drop_statsig_cache=drop_statsig_cache,
                db_path=sessions_path,
            )
            extra["browser_session"] = summary
            row["extra_json"] = json.dumps(extra, ensure_ascii=False) if extra_is_str else extra
            batch_updates.append((json.dumps(row, ensure_ascii=False), int(rec["id"])))
            migrated_count += 1
            if len(batch_updates) >= 50:
                with conn:
                    conn.executemany("UPDATE accounts SET payload=? WHERE id=?", batch_updates)
                batch_updates.clear()
        if batch_updates:
            with conn:
                conn.executemany("UPDATE accounts SET payload=? WHERE id=?", batch_updates)
            batch_updates.clear()

        # 执行 VACUUM + WAL 截断 + ANALYZE 释放磁盘空间并更新统计信息
        conn.isolation_level = None
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("ANALYZE")
        except sqlite3.OperationalError as exc:
            raise RuntimeError(
                f"内联会话已迁移到分库（{migrated_count} 条），但主库 VACUUM 失败（可能 WebUI 正在占用连接）：{exc}"
            ) from exc

        main_integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        if str(main_integrity).lower() != "ok":
            failed_checks.append(f"main quick_check={main_integrity}")
        remaining_accounts = int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])
        if remaining_accounts != total_accounts:
            failed_checks.append(f"account count mismatch: before={total_accounts} after={remaining_accounts}")

    with closing(sqlite3.connect(str(sessions_path), timeout=30)) as sconn:
        s_integrity = sconn.execute("PRAGMA quick_check").fetchone()[0]
        if str(s_integrity).lower() != "ok":
            failed_checks.append(f"sessions quick_check={s_integrity}")
        sessions_total = int(sconn.execute("SELECT COUNT(*) FROM gptaccount_browser_sessions").fetchone()[0])

    if failed_checks:
        raise RuntimeError("压缩后一致性校验失败: " + "; ".join(failed_checks))

    after_mb = _file_mb(db_path)
    sessions_mb = _file_mb(sessions_path)
    return {
        "dry_run": False,
        "db_path": str(db_path),
        "sessions_db_path": str(sessions_path),
        "backup_path": str(backup_file) if backup_file else None,
        "total_accounts": total_accounts,
        "migrated_count": migrated_count,
        "sessions_total": sessions_total,
        "db_before_mb": round(before_mb, 2),
        "db_after_mb": round(after_mb, 2),
        "sessions_db_mb": round(sessions_mb, 2),
        "saved_mb": round(before_mb - after_mb, 2),
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="将 GptAccount 浏览器快照分库并压缩主库 turb.sqlite3")
    parser.add_argument("--db", default=str(_PROJECT_ROOT / "turb.sqlite3"), help="主 SQLite 数据库路径")
    parser.add_argument("--sessions-db", default=None, help="GptAccount 会话分库路径（默认与主库同目录）")
    parser.add_argument("--backup-dir", default=None, help="备份目录（默认 data/backups/<timestamp>_compact_browser_sessions）")
    parser.add_argument("--no-backup", action="store_true", help="跳过迁移前备份（不推荐）")
    parser.add_argument("--keep-statsig", action="store_true", help="保留 localStorage 中的 statsig.cached.*")
    parser.add_argument("--dry-run", action="store_true", help="仅只读统计预计收益，不修改数据库")
    parser.add_argument("--force", action="store_true", help="即使存在活跃任务仍强制执行")
    args = parser.parse_args()

    result = compact_accounts_db(
        Path(args.db),
        sessions_db_path=Path(args.sessions_db) if args.sessions_db else None,
        backup_dir=Path(args.backup_dir) if args.backup_dir else None,
        create_backup=not args.no_backup,
        drop_statsig_cache=not args.keep_statsig,
        dry_run=args.dry_run,
        force=args.force,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
