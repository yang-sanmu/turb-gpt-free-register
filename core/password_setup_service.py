# -*- coding: utf-8 -*-
"""无密码账号纯协议设置密码后台队列与持久化服务（独立扩展模块）。"""
from __future__ import annotations

import json
import logging
import os
import random
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from config import email as _email_cfg
from core import db
from core.openai_auth import AccountUnusableError
from core.password_setup import (
    AlreadyHasPasswordError,
    PasswordPostAmbiguousError,
    PasswordSetupIneligibleError,
    SensitiveActionCooldownError,
    extract_account_password,
    extract_pending_password,
    is_retryable_network_error,
    setup_account_password,
)
from core.proxy_utils import mask_proxy_url
from core.session import BrowserSession, close_browser_session

logger = logging.getLogger(__name__)

_LOG_DIR = Path(__file__).resolve().parent.parent / "注册日志"
_QUEUE_STALE_SECONDS = 600
_RUN_STALE_SECONDS = 600


def _env_int(name: str, default: int, lower: int, upper: int) -> int:
    try:
        raw = os.environ.get(name, "")
        value = int(raw) if str(raw).strip() else default
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


def _env_float(name: str, default: float, lower: float, upper: float) -> float:
    try:
        raw = os.environ.get(name, "")
        value = float(raw) if str(raw).strip() else default
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


_MAX_WORKERS = 16
_WORKERS = _env_int("PASSWORD_SETUP_WORKERS", 3, 1, _MAX_WORKERS)
_QUEUE_LIMIT = _env_int("PASSWORD_SETUP_QUEUE_LIMIT", 500, _WORKERS, 5000)
_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="password-setup")
_QUEUE_SLOTS = threading.BoundedSemaphore(_QUEUE_LIMIT)
_LOCK = threading.Lock()
_RUNNING: set[int] = set()
_OUTSTANDING = 0
_RATE_LOCK = threading.Lock()
_NEXT_REQUEST_AT = 0.0


def _wait_for_rate_slot() -> None:
    """为并发设密线程错开微小启动间隔，避免同秒突刺触发邮箱或边缘限流。"""
    global _NEXT_REQUEST_AT
    min_interval = _env_float("PASSWORD_SETUP_MIN_INTERVAL", 0.4, 0.0, 30.0)
    jitter = _env_float("PASSWORD_SETUP_JITTER", 0.25, 0.0, 30.0)
    with _RATE_LOCK:
        now = time.monotonic()
        scheduled = max(now, _NEXT_REQUEST_AT) + (random.uniform(0.0, jitter) if jitter else 0.0)
        _NEXT_REQUEST_AT = scheduled + min_interval
    wait_seconds = scheduled - now
    if wait_seconds > 0:
        time.sleep(wait_seconds)


def log_path(account_id: int) -> Path:
    return _LOG_DIR / f"password-setup-{int(account_id)}.log"


def _append_log(account_id: int, message: str, *, clear: bool = False) -> None:
    path = log_path(account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if clear else "a"
    with path.open(mode, encoding="utf-8") as fh:
        fh.write(f"{datetime.now().strftime('%H:%M:%S')} [INFO] {message}\n")


def _normalize_proxy(proxy: str | None) -> str | None:
    text = str(proxy or "").strip()
    if not text:
        return None
    low = text.lower()
    if low.startswith(("http://", "https://", "socks4://", "socks4a://", "socks5://", "socks5h://")):
        return text
    return None


def _proxy_label(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return "direct"
    try:
        masked = mask_proxy_url(text)
        if masked:
            return masked
    except Exception:
        pass
    try:
        parsed = urlparse(text)
        auth = "***:***@" if parsed.username or parsed.password else ""
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{auth}{parsed.hostname or '?'}{port}"
    except Exception:
        return "proxy://***"


def _parse_extra(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def account_has_password(row: dict[str, Any] | None) -> bool:
    return bool(extract_account_password(row))


def is_running(account_id: int) -> bool:
    with _LOCK:
        return int(account_id) in _RUNNING


def queue_settings() -> dict[str, int]:
    with _LOCK:
        return {
            "workers": _WORKERS,
            "queue_limit": _QUEUE_LIMIT,
            "running": len(_RUNNING),
            "outstanding": _OUTSTANDING,
        }


def _sync_registration_password_table(email: str, password: str) -> None:
    """将成功设置的密码同步到 `gptaccount_registration_passwords` 表，保持与注册扩展一致。"""
    addr = str(email or "").strip().lower()
    pwd = str(password or "").strip()
    if not addr or not pwd:
        return
    try:
        from core.registration_password_ext import _TABLE, _ensure_table

        with db._LOCK:
            db._ensure_sqlite()
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                _ensure_table(conn)
                conn.execute(
                    f"INSERT INTO {_TABLE}(email, password) VALUES(?, ?) "
                    "ON CONFLICT(email) DO UPDATE SET password=excluded.password",
                    (addr, pwd),
                )
    except sqlite3.Error as exc:
        logger.warning("[设密] 同步固定密码表失败（不影响主账号已落库密码）：%s", exc)


def claim_account_password_setup(
    acc_id: int,
    trigger: str = "manual",
    *,
    reset_if_exists: bool = False,
) -> tuple[bool, str]:
    """
    原子占用账号的设置密码状态。

    严格仅允许「未废、本地无密码、当前非 queued/running」的账号入队。
    返回 (claimed, reason_code_or_msg)。
    """
    with db._LOCK, db._account_for_update(int(acc_id)) as row:
        if row is None:
            return False, "not_found"
        if not str(row.get("email") or "").strip():
            return False, "missing_email"
        if str(row.get("live_check_status") or "").strip().lower() == "deactivated":
            return False, "deactivated"
        if account_has_password(row):
            return False, "already_has_password"
        current_status = str(row.get("password_setup_status") or "").strip().lower()
        if current_status in {"queued", "running"}:
            stamp_key = "password_setup_queued_at" if current_status == "queued" else "password_setup_started_at"
            stale_after = _QUEUE_STALE_SECONDS if current_status == "queued" else _RUN_STALE_SECONDS
            try:
                started_at = datetime.fromisoformat(str(row.get(stamp_key) or ""))
                if (datetime.now() - started_at).total_seconds() < stale_after:
                    return False, "busy"
            except (TypeError, ValueError):
                pass
        now = _now()
        row["password_setup_status"] = "queued"
        row["password_setup_ok"] = False
        row["password_setup_trigger"] = str(trigger or "manual")
        row["password_setup_reset_if_exists"] = bool(reset_if_exists)
        row["password_setup_queued_at"] = now
        row["password_setup_started_at"] = None
        row["password_setup_completed_at"] = None
        row["password_setup_error"] = None
        row["password_setup_message"] = (
            "已排队等待设置密码（若服务端已存在则重设）" if reset_if_exists else "已排队等待设置密码"
        )
        row["updated_at"] = now
        return True, "ok"


def mark_account_password_setup_running(acc_id: int) -> bool:
    with db._LOCK, db._account_for_update(int(acc_id)) as row:
        if row is None or row.get("password_setup_status") not in {"queued", "running"}:
            return False
        if account_has_password(row):
            row["password_setup_status"] = "skipped"
            row["password_setup_ok"] = False
            row["password_setup_error"] = "账号已存在密码，自动跳过"
            row["password_setup_message"] = "账号已存在密码，自动跳过"
            row["password_setup_completed_at"] = _now()
            row["updated_at"] = _now()
            return False
        now = _now()
        row["password_setup_status"] = "running"
        row["password_setup_started_at"] = now
        row["password_setup_error"] = None
        row["password_setup_message"] = "正在通过纯协议设置密码"
        row["updated_at"] = now
        return True


def save_pending_password(acc_id: int, password: str) -> None:
    """在发出 POST /password/add 前持久化候选密码，防止网络断连丢密码。"""
    pwd = str(password or "").strip()
    if not pwd:
        return
    with db._LOCK, db._account_for_update(int(acc_id)) as row:
        if row is None:
            return
        extra = _parse_extra(row.get("extra_json"))
        extra["pending_set_password"] = pwd
        row["extra_json"] = json.dumps(extra, ensure_ascii=False)
        row["updated_at"] = _now()


def commit_account_password(
    acc_id: int,
    password: str,
    *,
    fresh_access_token: str | None = None,
    session_info: dict[str, Any] | None = None,
    mark_completed: bool = True,
    message: str | None = None,
) -> bool:
    """将已成功设置的密码原子写回 accounts.payload，并同步重算 copy_line。"""
    pwd = str(password or "").strip()
    if not pwd:
        return False
    email_to_sync = ""
    with db._LOCK, db._account_for_update(int(acc_id)) as row:
        if row is None:
            return False
        now = _now()
        email_to_sync = str(row.get("email") or "").strip()
        extra = _parse_extra(row.get("extra_json"))
        extra["registration_password"] = pwd
        extra.pop("pending_set_password", None)
        if isinstance(session_info, dict):
            if isinstance(session_info.get("user"), dict):
                extra["user"] = session_info["user"]
                row["user_id"] = session_info["user"].get("id") or row.get("user_id")
                row["user_name"] = session_info["user"].get("name") or row.get("user_name")
            if isinstance(session_info.get("account"), dict):
                extra["account"] = session_info["account"]
            if session_info.get("expires"):
                extra["expires"] = session_info["expires"]
                row["expires_at"] = session_info["expires"]
        row["extra_json"] = json.dumps(extra, ensure_ascii=False)
        tok = str(fresh_access_token or "").strip()
        if tok:
            row["access_token"] = tok
        row["copy_line"] = db._account_line(row)
        if mark_completed:
            row["password_setup_status"] = "success"
            row["password_setup_ok"] = True
            row["password_setup_error"] = None
            row["password_setup_message"] = message or ("密码设置成功" + ("（已同步刷新 AT）" if tok else ""))
            row["password_setup_completed_at"] = now
        else:
            row["password_setup_ok"] = True
            row["password_setup_error"] = None
            row["password_setup_message"] = "密码已落库，正在完成回调并刷新 AT"
        row["updated_at"] = now
    if email_to_sync:
        _sync_registration_password_table(email_to_sync, pwd)
    return True


def finalize_account_password_success(
    acc_id: int,
    *,
    fresh_access_token: str | None = None,
    session_info: dict[str, Any] | None = None,
    message: str | None = None,
) -> bool:
    """密码已落库后的终态收尾：按需追加刷新 AT，并将任务状态标记为 success。"""
    tok = str(fresh_access_token or "").strip()
    with db._LOCK, db._account_for_update(int(acc_id)) as row:
        if row is None:
            return False
        now = _now()
        extra = _parse_extra(row.get("extra_json"))
        if isinstance(session_info, dict):
            if isinstance(session_info.get("user"), dict):
                extra["user"] = session_info["user"]
                row["user_id"] = session_info["user"].get("id") or row.get("user_id")
                row["user_name"] = session_info["user"].get("name") or row.get("user_name")
            if isinstance(session_info.get("account"), dict):
                extra["account"] = session_info["account"]
            if session_info.get("expires"):
                extra["expires"] = session_info["expires"]
                row["expires_at"] = session_info["expires"]
        row["extra_json"] = json.dumps(extra, ensure_ascii=False)
        if tok:
            row["access_token"] = tok
        row["copy_line"] = db._account_line(row)
        row["password_setup_status"] = "success"
        row["password_setup_ok"] = True
        row["password_setup_error"] = None
        row["password_setup_message"] = message or ("密码设置成功（已同步刷新 AT）" if tok else "密码设置成功")
        row["password_setup_completed_at"] = now
        row["updated_at"] = now
        return True


def finish_account_password_setup_failure(
    acc_id: int,
    *,
    error: str,
    status: str = "failed",
    deactivated: bool = False,
) -> bool:
    err_text = str(error or "设置密码失败")[:1000]
    now = _now()
    with db._LOCK, db._account_for_update(int(acc_id)) as row:
        if row is None:
            return False
        row["password_setup_status"] = status
        row["password_setup_ok"] = False
        row["password_setup_error"] = err_text
        row["password_setup_message"] = err_text
        row["password_setup_completed_at"] = now
        if deactivated:
            row["live_check_status"] = "deactivated"
            row["live_check_ok"] = False
            row["live_check_error"] = err_text
            row["live_checked_at"] = now
        row["updated_at"] = now
    if deactivated:
        try:
            from core import ban_monitor_ext
            ban_monitor_ext.on_account_deactivated(
                account_id=int(acc_id),
                source="password_setup",
                reason=err_text,
                deactivated_at=now,
                db_module=db,
            )
        except Exception:
            pass
    return True


def recover_interrupted_password_setups() -> int:
    """WebUI 启动时将上次进程遗留的 queued/running 设置密码任务恢复为 failed。"""
    db._ensure_sqlite()
    with closing(db._sqlite_conn()) as conn:
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM accounts WHERE json_extract(payload, '$.password_setup_status') IN ('queued', 'running')"
            ).fetchall()
        ]
    if not ids:
        return 0
    recovered = 0
    now = _now()
    for acc_id in ids:
        with db._LOCK, db._account_for_update(acc_id) as row:
            if row is None or row.get("password_setup_status") not in {"queued", "running"}:
                continue
            if account_has_password(row):
                row["password_setup_status"] = "success"
                row["password_setup_ok"] = True
                row["password_setup_error"] = None
                row["password_setup_message"] = "密码已落库（服务重启前已完成设置）"
            else:
                row["password_setup_status"] = "failed"
                row["password_setup_ok"] = False
                row["password_setup_error"] = "WebUI 重启导致设置密码中断，请重新操作"
                row["password_setup_message"] = "WebUI 重启导致设置密码中断，请重新操作"
            row["password_setup_completed_at"] = now
            row["updated_at"] = now
            recovered += 1
    return recovered


def _run_password_setup(
    *,
    account_id: int,
    trigger: str,
    proxy: str | None,
    reset_if_exists: bool = False,
) -> dict[str, Any]:
    global _OUTSTANDING
    started = time.monotonic()
    password_committed = False
    committed_password = ""
    fh: logging.FileHandler | None = None
    root_logger = logging.getLogger()
    thread_name = threading.current_thread().name

    with _LOCK:
        _RUNNING.add(account_id)
    try:
        _wait_for_rate_slot()
        account = db.get_account(account_id)
        if not account:
            return {"ok": False, "id": account_id, "status": "failed", "error": "账号不存在"}
        if str(account.get("live_check_status") or "").strip().lower() == "deactivated":
            err = "账号已标记为已废，跳过设置密码"
            finish_account_password_setup_failure(account_id, error=err, status="skipped")
            return {"ok": False, "id": account_id, "status": "skipped", "skipped": True, "error": err}
        if account_has_password(account):
            err = "账号已有密码，自动跳过"
            finish_account_password_setup_failure(account_id, error=err, status="skipped")
            return {
                "ok": False,
                "id": account_id,
                "status": "skipped",
                "skipped": True,
                "already_has_password": True,
                "error": err,
            }

        if not mark_account_password_setup_running(account_id):
            return {"ok": False, "id": account_id, "status": "failed", "error": "账号状态已变更或已存在密码"}

        email = str(account.get("email") or "").strip()
        access_token = str(account.get("access_token") or "").strip()
        email_source = str(account.get("email_source") or "").strip().lower() or None
        totp_secret = str(account.get("totp_secret") or "").strip() or None
        pending_password = extract_pending_password(account) or None

        log_file = log_path(account_id)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(str(log_file), encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
        fh.addFilter(lambda record: record.threadName == thread_name)
        root_logger.addHandler(fh)

        _append_log(
            account_id,
            f"开始纯协议设置密码：email={email} source={email_source or '-'} "
            f"has_at={'yes' if access_token else 'no'} has_totp={'yes' if totp_secret else 'no'} "
            f"reset_if_exists={'yes' if reset_if_exists else 'no'} trigger={trigger}",
        )

        # 路由策略与查活/换绑一致：优先显式/已存代理或全局代理池；仅在提交前遇 403/传输故障时独立直连兜底。
        preferred_proxy = _normalize_proxy(proxy) if proxy is not None else _normalize_proxy(account.get("proxy_used"))
        routes: list[tuple[str | None, str]] = [(preferred_proxy, "账号代理" if preferred_proxy else "代理池/默认网络")]
        routes.append(("", "独立直连兜底"))

        def _on_pending(pwd: str) -> None:
            save_pending_password(account_id, pwd)
            _append_log(account_id, "已预写候选密码检查点（密码已隐藏）")

        def _on_committed(pwd: str) -> None:
            nonlocal password_committed, committed_password
            commit_account_password(account_id, pwd, mark_completed=False)
            password_committed = True
            committed_password = pwd
            _append_log(account_id, "密码已确认写入 OpenAI 并落库保存（密码已隐藏）")

        result: dict[str, Any] | None = None
        last_exc: BaseException | None = None

        for route_idx, (route_proxy, route_label) in enumerate(routes):
            session: BrowserSession | None = None
            try:
                session = BrowserSession(
                    proxy=route_proxy,
                    fingerprint_seed=f"account:{email.lower()}" if email else f"password-setup:{account_id}",
                )
                _append_log(
                    account_id,
                    f"创建网络会话：route={route_label} proxy={_proxy_label(getattr(session, 'proxy', None))} "
                    f"device_id={str(getattr(session, 'device_id', '') or '')[:12]}...",
                )
                _append_log(account_id, f"指纹摘要：{session.fingerprint_summary_text()}")
                result = setup_account_password(
                    session,
                    email,
                    access_token=access_token,
                    email_source=email_source,
                    totp_secret=totp_secret,
                    pending_password=pending_password,
                    reset_if_exists=bool(reset_if_exists),
                    on_pending_password=_on_pending,
                    on_password_set=_on_committed,
                )
                break
            except Exception as exc:
                last_exc = exc
                # 密码已提交成功或已发出结果未知的 POST，绝不切换路线重试。
                if password_committed or isinstance(exc, PasswordPostAmbiguousError):
                    raise
                can_fallback = (
                    route_idx == 0
                    and bool(getattr(session, "proxy", None))
                    and is_retryable_network_error(exc)
                )
                if not can_fallback:
                    raise
                _append_log(
                    account_id,
                    f"{route_label}遇到可重试网络/403 故障，切换独立直连兜底：{type(exc).__name__}: {str(exc)[:220]}",
                )
            finally:
                if session is not None:
                    try:
                        close_browser_session(session)
                    except Exception:
                        pass

        if result is None:
            assert last_exc is not None
            raise last_exc

        was_reset = bool(result.get("password_reset"))
        refreshed = bool(result.get("session_refreshed"))
        if was_reset:
            done_msg = "密码重设成功（服务端原有密码已重设，已同步刷新 AT）" if refreshed else "密码重设成功（服务端原有密码已重设）"
        else:
            done_msg = "密码设置成功（已同步刷新 AT）" if refreshed else "密码设置成功"

        if not password_committed and result.get("password"):
            commit_account_password(
                account_id,
                str(result["password"]),
                fresh_access_token=result.get("access_token"),
                session_info=result.get("session"),
                mark_completed=True,
                message=done_msg,
            )
            password_committed = True
            committed_password = str(result["password"])
        elif password_committed:
            finalize_account_password_success(
                account_id,
                fresh_access_token=result.get("access_token"),
                session_info=result.get("session"),
                message=done_msg,
            )

        elapsed = f"{time.monotonic() - started:.2f}s"
        _append_log(
            account_id,
            f"{'重设' if was_reset else '设置'}密码完成：mode={'reset' if was_reset else 'add'} "
            f"session_refreshed={'yes' if refreshed else 'no'} cost={elapsed}",
        )
        return {
            "ok": True,
            "id": account_id,
            "email": email,
            "status": "success",
            "password_reset": was_reset,
            "session_refreshed": refreshed,
            "message": "密码重设成功" if was_reset else "密码设置成功",
        }
    except AlreadyHasPasswordError as exc:
        err = str(exc)
        finish_account_password_setup_failure(account_id, error=err, status="skipped")
        _append_log(account_id, f"已安全跳过（服务端已有密码）：{err}")
        return {
            "ok": False,
            "id": account_id,
            "status": "skipped",
            "skipped": True,
            "already_has_password": True,
            "error": err,
        }
    except PasswordSetupIneligibleError as exc:
        err = str(exc)
        finish_account_password_setup_failure(account_id, error=err, status="failed")
        _append_log(account_id, f"账号不符合添加密码资格：{err}")
        return {"ok": False, "id": account_id, "status": "failed", "ineligible": True, "error": err}
    except SensitiveActionCooldownError as exc:
        err = str(exc)
        finish_account_password_setup_failure(account_id, error=err, status="failed")
        _append_log(account_id, f"触发 OpenAI 24 小时安全冷却：{err}")
        return {"ok": False, "id": account_id, "status": "failed", "cooldown": True, "error": err}
    except AccountUnusableError as exc:
        err = str(exc)
        finish_account_password_setup_failure(account_id, error=err, status="failed", deactivated=True)
        _append_log(account_id, f"检测到账号已废弃：{err}")
        return {"ok": False, "id": account_id, "status": "deactivated", "deactivated": True, "error": err}
    except Exception as exc:
        err = f"{type(exc).__name__}: {str(exc)[:500]}"
        if password_committed and committed_password:
            # 与换绑一致：密码已确认提交并落库，后续清理/回调故障不能改判为失败。
            finalize_account_password_success(
                account_id,
                message="密码设置成功（后续刷新 AT 异常，可按需查活）",
            )
            logger.warning("[设密] 密码已成功落库，但后续收尾异常 account_id=%s: %s", account_id, err)
            _append_log(account_id, f"密码已成功落库，但后续收尾出现非致命异常：{err}")
            return {
                "ok": True,
                "id": account_id,
                "status": "success",
                "session_refreshed": False,
                "message": "密码设置成功（后续刷新 AT 异常，可按需查活）",
            }
        finish_account_password_setup_failure(account_id, error=err, status="failed")
        _append_log(account_id, f"设置密码失败：{err}")
        logger.exception("[设密] 失败 account_id=%s", account_id)
        return {"ok": False, "id": account_id, "status": "failed", "error": err}
    finally:
        if fh is not None:
            try:
                root_logger.removeHandler(fh)
                fh.close()
            except Exception:
                pass
        with _LOCK:
            _RUNNING.discard(account_id)
            _OUTSTANDING = max(0, _OUTSTANDING - 1)
        _QUEUE_SLOTS.release()


def enqueue_account_password_setup(
    *,
    account_id: int,
    trigger: str = "manual",
    proxy: str | None = None,
    reset_if_exists: bool = False,
    executor: ThreadPoolExecutor | None = None,
) -> dict[str, Any]:
    """将单个本地无密码账号的纯协议设密任务加入后台队列。"""
    global _OUTSTANDING
    account_id = int(account_id)
    reset_if_exists = bool(reset_if_exists)
    if not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False)):
        return {
            "accepted": False,
            "busy": False,
            "error": "纯协议设置密码需要先开启 USE_EMAIL_SERVICE 自动收取邮箱验证码",
        }

    claimed, reason = claim_account_password_setup(account_id, trigger=trigger, reset_if_exists=reset_if_exists)
    if not claimed:
        if reason == "busy":
            return {"accepted": False, "busy": True, "error": "该账号正在设置密码中"}
        if reason == "already_has_password":
            return {"accepted": False, "busy": False, "skipped": True, "already_has_password": True, "error": "该账号已有密码，仅针对无密码账户"}
        if reason == "deactivated":
            return {"accepted": False, "busy": False, "skipped": True, "error": "该账号已废，无法设置密码"}
        if reason == "missing_email":
            return {"accepted": False, "busy": False, "skipped": True, "error": "该账号缺少邮箱，无法设置密码"}
        return {"accepted": False, "busy": False, "error": "账号不存在"}

    if not _QUEUE_SLOTS.acquire(blocking=False):
        err = "设置密码队列已满，请稍后重试"
        finish_account_password_setup_failure(account_id, error=err, status="failed")
        return {"accepted": False, "busy": False, "queue_full": True, "error": err}

    with _LOCK:
        _OUTSTANDING += 1

    _append_log(
        account_id,
        f"设置密码任务已入队：account_id={account_id} trigger={trigger} reset_if_exists={'yes' if reset_if_exists else 'no'}",
        clear=True,
    )
    try:
        future = (executor or _EXECUTOR).submit(
            _run_password_setup,
            account_id=account_id,
            trigger=str(trigger or "manual"),
            proxy=proxy,
            reset_if_exists=reset_if_exists,
        )
        return {
            "accepted": True,
            "busy": False,
            "future": future,
            "log_path": str(log_path(account_id)),
        }
    except Exception as exc:
        with _LOCK:
            _OUTSTANDING = max(0, _OUTSTANDING - 1)
        _QUEUE_SLOTS.release()
        err = f"{type(exc).__name__}: {exc}"
        finish_account_password_setup_failure(account_id, error=err, status="failed")
        _append_log(account_id, f"设密任务提交失败：{err}")
        return {"accepted": False, "busy": False, "error": err}


def enqueue_accounts_password_setup_bulk(
    ids: list[Any],
    *,
    trigger: str = "manual_bulk",
    proxy: str | None = None,
    reset_if_exists: bool = False,
) -> dict[str, Any]:
    """批量为勾选账号入队纯协议设置密码；已有密码、已废及非法项自动跳过。"""
    if not isinstance(ids, list) or not ids:
        raise ValueError("account_ids 必须是非空数组")
    if len(ids) > 500:
        raise ValueError("单次最多提交 500 个账号")

    account_ids: list[int] = []
    skipped: list[dict[str, Any]] = []
    seen: set[int] = set()
    for raw in ids:
        try:
            acc_id = int(raw)
        except (TypeError, ValueError):
            skipped.append({"id": raw, "reason": "ID 非法"})
            continue
        if acc_id <= 0:
            skipped.append({"id": raw, "reason": "ID 非法"})
            continue
        if acc_id in seen:
            continue
        seen.add(acc_id)
        account_ids.append(acc_id)

    started: list[dict[str, Any]] = []
    busy: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for acc_id in account_ids:
        acc = db.get_account(acc_id)
        if not acc:
            skipped.append({"id": acc_id, "reason": "账号不存在"})
            continue
        email = str(acc.get("email") or "").strip()
        if not email:
            skipped.append({"id": acc_id, "reason": "邮箱为空"})
            continue
        if str(acc.get("live_check_status") or "").strip().lower() == "deactivated":
            skipped.append({"id": acc_id, "email": email, "reason": "账号已废"})
            continue
        if account_has_password(acc):
            skipped.append({"id": acc_id, "email": email, "reason": "已有密码（仅针对无密码账户）"})
            continue

        queued = enqueue_account_password_setup(
            account_id=acc_id,
            trigger=trigger,
            proxy=proxy,
            reset_if_exists=bool(reset_if_exists),
        )
        public = {k: v for k, v in queued.items() if k != "future"}
        item = {"id": acc_id, "email": email, **public}
        if queued.get("accepted"):
            item["status"] = "queued"
            started.append(item)
        elif queued.get("busy"):
            busy.append(item)
        elif queued.get("skipped"):
            skipped.append({"id": acc_id, "email": email, "reason": queued.get("error") or "已跳过"})
        else:
            failed.append(item)

    return {
        "ok": True,
        "message": f"已入队 {len(started)} 个设置密码任务",
        "started": started,
        "started_count": len(started),
        "busy": busy,
        "busy_count": len(busy),
        "failed": failed,
        "failed_count": len(failed),
        "skipped": skipped,
        "skipped_count": len(skipped),
        "queue": queue_settings(),
    }
