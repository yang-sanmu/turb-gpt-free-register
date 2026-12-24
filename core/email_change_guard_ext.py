# -*- coding: utf-8 -*-
"""邮箱换绑一致性保护扩展模块（独立模块，最小化上游改动）。

解决 `/backend-api/accounts/change_email/verify` 非幂等场景下的三类数据失步风险：
1. 服务端已提交邮箱变更，但返回 500/502/网络异常时，避免盲目切代理重试触发 403/400/401，
   先通过只读 `GET /backend-api/me` 核对服务端当前邮箱；若已变更则直接按成功落库。
2. 当 `verify` 失败且旧 AT 已被吊销（401）时，不再盲目判定失败并回收新邮箱，
   优先尝试用新邮箱+已有密码/2FA 验证归属；仍无法确认时保留新邮箱不回收并写入明确提示。
3. 保留 `email_change_attempted_emails` / `email_change_last_verify_email` 以及滚动换绑日志，
   防止后续点击重试把真正生效过的新邮箱和现场日志覆盖抹掉。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from core import db
from core.session import BrowserSession, close_browser_session

logger = logging.getLogger(__name__)

_DEFAULT_MAX_LOG_BYTES = 65536
_MAX_ATTEMPTED_EMAILS = 20
_VERIFY_SETTLE_DELAY_SECONDS = 4.0
_MAX_RECOVERY_CANDIDATES = 3
_LOG_LOCK = threading.Lock()


class VerifyReconciliationError(RuntimeError):
    """封装 verify 阶段异常及其预探测结果，避免重复探测或误回收新邮箱。"""

    def __init__(self, original: Exception, *, probe: dict[str, Any] | None = None, settled: bool = False):
        super().__init__(str(original))
        self.original = original
        self.probe = probe
        self.settled = bool(settled)


def append_log_preserving_history(
    path: Path,
    message: str,
    *,
    clear: bool = False,
    max_bytes: int = _DEFAULT_MAX_LOG_BYTES,
) -> None:
    """线程安全地写入换绑日志；新任务入队时保留最近历史并插入分隔线，避免重试抹掉前次 verify 线索。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    line = f"{now.strftime('%H:%M:%S')} [INFO] {message}\n"
    with _LOG_LOCK:
        if not clear or not path.exists():
            mode = "w" if clear else "a"
            with path.open(mode, encoding="utf-8") as fh:
                fh.write(line)
            return

        try:
            existing = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            existing = ""
        if not existing.strip():
            with path.open("w", encoding="utf-8") as fh:
                fh.write(line)
            return

        limit = max(256, int(max_bytes))
        keep_limit = min(limit // 2, max(0, limit - 256)) if limit > 512 else max(0, limit // 2)
        encoded = existing.encode("utf-8", errors="replace")
        if len(encoded) > keep_limit:
            trimmed = encoded[-keep_limit:].decode("utf-8", errors="ignore") if keep_limit > 0 else ""
            nl = trimmed.find("\n")
            existing = trimmed[nl + 1:] if nl >= 0 else trimmed
        divider = f"\n--- {now.strftime('%Y-%m-%d %H:%M:%S')} 新一轮换绑任务 ---\n"
        prefix = (existing.rstrip("\n") + "\n") if existing.strip() else ""
        with path.open("w", encoding="utf-8") as fh:
            fh.write(prefix + divider + line)


def record_attempted_email(
    account_id: int,
    new_email: str,
    source: str,
    *,
    stage: str = "verify",
    max_entries: int = _MAX_ATTEMPTED_EMAILS,
) -> bool:
    """持久化记录提交过 verify 的候选新邮箱，后续重试不覆盖历史记录。"""
    clean_email = str(new_email or "").strip()
    if not clean_email:
        return False
    clean_source = str(source or "").strip().lower()
    clean_stage = str(stage or "verify").strip().lower()
    try:
        with db._LOCK, db._account_for_update(int(account_id)) as row:
            if row is None:
                return False
            now = db._now()
            history = row.get("email_change_attempted_emails")
            entries = list(history) if isinstance(history, list) else []
            last = entries[-1] if entries and isinstance(entries[-1], dict) else None
            if not (
                last
                and str(last.get("email") or "").strip().lower() == clean_email.lower()
                and str(last.get("stage") or "").strip().lower() == clean_stage
            ):
                entries.append({
                    "email": clean_email,
                    "source": clean_source,
                    "stage": clean_stage,
                    "at": now,
                })
            if len(entries) > max_entries:
                entries = entries[-max_entries:]
            row["email_change_attempted_emails"] = entries
            if clean_stage == "verify":
                row["email_change_last_verify_email"] = clean_email
            row["updated_at"] = now
            return True
    except Exception:
        logger.warning("[邮箱换绑] 记录候选新邮箱历史失败 account_id=%s", account_id, exc_info=True)
        return False


def _response_error_text(resp) -> str:
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or data)
        return str(err or data)
    except Exception:
        return str(getattr(resp, "text", "") or f"HTTP {getattr(resp, 'status_code', '?')}")[:300]


def _is_http_status_error(exc: BaseException) -> int | None:
    match = re.search(r"返回\s*(\d{3})(?::|\b)", str(exc or ""))
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    resp = getattr(exc, "response", None)
    try:
        code = int(getattr(resp, "status_code", 0) or 0)
    except (TypeError, ValueError):
        code = 0
    return code or None


def _is_business_false_error(exc: BaseException) -> bool:
    return isinstance(exc, RuntimeError) and "返回失败:" in str(exc or "")


_NON_COMMITTING_VERIFY_MARKERS: tuple[str, ...] = (
    "sensitive_action_cooldown",
    "email_change_account_too_new",
    "on hold for 24 hours",
    "not allowed within 24 hours",
    "wrong_code",
    "invalid_code",
    "expired_code",
    "wrong_email_otp",
    "invalid_email_otp",
    "expired_email_otp",
    "otp_expired",
    "invalid_otp",
    "incorrect code",
    "email_already_in_use",
    "already in use",
    "invalid_email",
    "same_email",
    "reauth_required",
    "recent login required",
    "failed to verify change email eligibility",
)

_PRE_SEND_TRANSPORT_MARKERS: tuple[str, ...] = (
    "ssl_connect",
    "curl: (35)",
    "curl: (7)",
    "could not connect to server",
    "failed to connect",
    "connect tunnel failed",
)


def _is_non_committing_verify_error(exc: BaseException) -> bool:
    low = str(exc or "").lower()
    return any(marker in low for marker in _NON_COMMITTING_VERIFY_MARKERS)


def _is_async_commit_suspect_error(exc: BaseException) -> bool:
    """判断 verify 异常是否属于服务端可能已异步提交（但 /me 仍有缓存延迟）的类型。"""
    if _is_non_committing_verify_error(exc):
        return False
    low = str(exc or "").lower()
    if any(marker in low for marker in _PRE_SEND_TRANSPORT_MARKERS):
        return False
    status = _is_http_status_error(exc)
    if status == 409:
        return True
    if status == 400 and "unknown error" in low:
        return True
    if status == 500:
        return True
    if status is None:
        # 发出请求后读取响应阶段断连或超时（如 curl 28 / curl 56）
        if any(marker in low for marker in ("timed out", "timeout", "curl: (28)", "curl: (56)", "curl: (52)", "connection closed", "connection reset")):
            return True
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return True
    return False


def _candidate_verify_emails(account: dict[str, Any], current_email: str) -> list[tuple[str, str]]:
    """收集账号历史上提交过 verify 的候选新邮箱（按时间倒序去重）。"""
    cur_low = str(current_email or "").strip().lower()
    seen: set[str] = set()
    candidates: list[tuple[str, str]] = []

    def _add(email_val: Any, source_val: Any = "") -> None:
        addr = str(email_val or "").strip()
        low = addr.lower()
        if not addr or low == cur_low or low in seen:
            return
        seen.add(low)
        candidates.append((addr, str(source_val or "").strip().lower()))

    last_v = str(account.get("email_change_last_verify_email") or "").strip()
    attempted = account.get("email_change_attempted_emails")
    entries = [e for e in attempted if isinstance(e, dict)] if isinstance(attempted, list) else []

    if last_v:
        matched_src = ""
        for entry in reversed(entries):
            if str(entry.get("email") or "").strip().lower() == last_v.lower():
                matched_src = str(entry.get("source") or "").strip().lower()
                break
        _add(last_v, matched_src)

    for entry in reversed(entries):
        if str(entry.get("stage") or "").strip().lower() == "verify":
            _add(entry.get("email"), entry.get("source"))
    for entry in reversed(entries):
        _add(entry.get("email"), entry.get("source"))

    return candidates[:_MAX_RECOVERY_CANDIDATES]


def probe_remote_email(
    session: BrowserSession | None,
    *,
    account_id: int,
    token: str,
    fingerprint_email: str = "",
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """通过只读 `GET /backend-api/me` 核对 OpenAI 服务端当前绑定的真实邮箱。

    首轮复用当前会话；若当前会话因熔断/传输故障/403/429/5xx 未拿到明确结果，
    始终新建一份干净直连会话兜底重试，并在结束后释放临时会话。
    """
    clean_token = str(token or "").strip()
    if not clean_token:
        return {"status": "unknown", "email": "", "user_id": "", "http_status": None, "error": "缺少 access_token"}

    def _emit(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
            except Exception:
                pass

    seed = f"account:{fingerprint_email.lower()}" if fingerprint_email else f"email-change:{account_id}"
    routes: list[tuple[BrowserSession | None, bool, str]] = []
    if session is not None:
        routes.append((session, False, "当前会话"))
    routes.append((None, True, "独立直连核验会话"))

    last_result: dict[str, Any] = {
        "status": "unknown", "email": "", "user_id": "", "http_status": None, "error": "未执行核验",
    }
    for cand_session, create_direct, label in routes:
        temp_session: BrowserSession | None = None
        current = cand_session
        try:
            if create_direct:
                temp_session = BrowserSession(proxy="", fingerprint_seed=seed, detect_exit_geo=False)
                current = temp_session
            assert current is not None
            headers = current.get_chatgpt_headers(referer="https://chatgpt.com/")
            headers.update({
                "authorization": f"Bearer {clean_token}",
                "oai-device-id": current.device_id,
                "oai-language": current.navigator_language(),
                "origin": "https://chatgpt.com",
            })
            resp = current.get("https://chatgpt.com/backend-api/me", headers=headers, timeout=15)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    remote_email = str(data.get("email") or "").strip()
                    remote_uid = str(data.get("id") or "").strip()
                    if remote_email:
                        _emit(f"/backend-api/me 核验成功（{label}）：remote_email={remote_email}")
                        return {
                            "status": "ok",
                            "email": remote_email,
                            "user_id": remote_uid,
                            "http_status": 200,
                        }
                last_result = {
                    "status": "unknown", "email": "", "user_id": "", "http_status": 200,
                    "error": "响应缺少 email 字段",
                }
                break
            err_text = _response_error_text(resp)
            if status_code == 401:
                _emit(f"/backend-api/me 返回 401（{label}）：旧 AT 已失效（{err_text[:160]}）")
                return {
                    "status": "revoked",
                    "email": "",
                    "user_id": "",
                    "http_status": 401,
                    "error": err_text,
                }
            last_result = {
                "status": "unknown", "email": "", "user_id": "",
                "http_status": status_code, "error": err_text,
            }
            _emit(f"/backend-api/me 返回 HTTP {status_code}（{label}）：{err_text[:160]}")
            if status_code not in (403, 429) and status_code < 500:
                break
        except Exception as exc:
            last_result = {
                "status": "unknown", "email": "", "user_id": "",
                "http_status": None, "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            }
            _emit(f"/backend-api/me 请求异常（{label}）：{type(exc).__name__}: {str(exc)[:180]}")
        finally:
            if temp_session is not None:
                try:
                    close_browser_session(temp_session)
                except Exception:
                    pass
    return last_result


def _user_id_matches(expected_user_id: str, remote_user_id: str) -> bool:
    exp = str(expected_user_id or "").strip()
    rem = str(remote_user_id or "").strip()
    return (not exp) or (not rem) or (exp == rem)


def _belongs_to_other_account(account_id: int, email: str) -> bool:
    try:
        existing = db.get_account_by_email(str(email or "").strip())
    except Exception:
        return False
    return bool(existing and int(existing.get("id") or 0) != int(account_id))


def infer_source_for_remote_email(
    remote_email: str,
    *,
    attempted_email: str = "",
    attempted_source: str = "",
    fallback_source: str = "",
) -> str:
    """推断服务端确认邮箱对应的邮箱来源，避免跨来源误写。"""
    clean_remote = str(remote_email or "").strip().lower()
    clean_attempted = str(attempted_email or "").strip().lower()
    if clean_remote and clean_attempted and clean_remote == clean_attempted:
        return str(attempted_source or fallback_source or "").strip().lower()
    domain = clean_remote.rsplit("@", 1)[-1] if "@" in clean_remote else ""
    if domain:
        try:
            from config import email as email_cfg
            cloudmail_domains = {
                str(d or "").strip().lower().lstrip("@")
                for d in (getattr(email_cfg, "CLOUDMAIL_DOMAINS", None) or [])
                if str(d or "").strip()
            }
            if domain in cloudmail_domains:
                return "cloudmail"
            cf_domain = str(getattr(email_cfg, "EMAIL_DOMAIN", "") or "").strip().lower().lstrip("@")
            if cf_domain and domain == cf_domain:
                return "cloudflare_domain"
            cf_worker_domains = {
                str(d or "").strip().lower().lstrip("@")
                for d in (getattr(email_cfg, "CLOUDFLARE_DEFAULT_DOMAINS", None) or [])
                if str(d or "").strip()
            }
            if domain in cf_worker_domains:
                return "cloudflare"
        except Exception:
            pass
    return str(fallback_source or attempted_source or "").strip().lower()


def confirm_verify_before_retry(
    session: BrowserSession,
    *,
    account_id: int,
    current_email: str,
    new_email: str,
    token: str,
    expected_user_id: str = "",
    attempt_error: Exception,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """在重试非幂等的 `change_email/verify` 之前，先核对服务端邮箱状态。

    返回值 `action`：
    - `confirmed_changed`: 服务端邮箱已经变更，直接按成功处理，不再重试 verify。
    - `stop_unchanged`: 服务端确认未变更且本次为业务级返回失败（如 HTTP 200 success=false），停止重试。
    - `retry_same_session`: 服务端确认未变更且本次是 HTTP 5xx/429，在原会话重试（不切 IP 避免触发 24h 冷却）。
    - `retry_new_session`: 服务端确认未变更且本次是传输层错误，可切会话重试。
    - `stop_revoked`: 旧 AT 已 401 失效，停止重试 verify，交由外层核验新邮箱登录。
    - `stop_uncertain`: 无法核验服务端状态，停止盲目重试，防止重复提交并保护新邮箱不被误回收。
    """
    def _emit(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
            except Exception:
                pass

    probe = probe_remote_email(
        session,
        account_id=account_id,
        token=token,
        fingerprint_email=current_email,
        log_fn=log_fn,
    )
    status = probe.get("status")
    settled = False
    if status == "ok":
        remote_email = str(probe.get("email") or "").strip()
        if remote_email and remote_email.lower() != str(current_email or "").strip().lower():
            if _user_id_matches(expected_user_id, str(probe.get("user_id") or "")) and not _belongs_to_other_account(account_id, remote_email):
                _emit(
                    f"verify 返回异常，但 /backend-api/me 核验服务端邮箱已变更为 {remote_email}，"
                    "跳过重试并按换绑成功处理"
                )
                return {
                    "action": "confirmed_changed",
                    "confirmed_email": remote_email,
                    "probe": probe,
                }
            _emit(
                f"/backend-api/me 返回的 user_id={probe.get('user_id')} 或邮箱 {remote_email} 归属冲突，"
                "停止重试 verify"
            )
            return {"action": "stop_uncertain", "probe": probe}
        if _is_async_commit_suspect_error(attempt_error):
            if _VERIFY_SETTLE_DELAY_SECONDS > 0:
                _emit(
                    f"verify 出现疑似异步提交异常，/backend-api/me 可能存在延迟，等待 {_VERIFY_SETTLE_DELAY_SECONDS:g}s 后二次核验"
                )
                time.sleep(_VERIFY_SETTLE_DELAY_SECONDS)
            settled = True
            probe = probe_remote_email(
                session,
                account_id=account_id,
                token=token,
                fingerprint_email=current_email,
                log_fn=log_fn,
            )
            status = probe.get("status")
            if status == "ok":
                remote_email = str(probe.get("email") or "").strip()
                if remote_email and remote_email.lower() != str(current_email or "").strip().lower():
                    if _user_id_matches(expected_user_id, str(probe.get("user_id") or "")) and not _belongs_to_other_account(account_id, remote_email):
                        _emit(
                            f"二次 /backend-api/me 核验确认服务端邮箱已变更为 {remote_email}，跳过重试并按换绑成功处理"
                        )
                        return {
                            "action": "confirmed_changed",
                            "confirmed_email": remote_email,
                            "probe": probe,
                        }
                    return {"action": "stop_uncertain", "probe": probe, "settled": True}
            elif status == "revoked":
                _emit("二次 /backend-api/me 返回 401（旧 AT 已失效），停止重试 verify 并转入新邮箱核验")
                return {"action": "stop_revoked", "probe": probe, "settled": True}
            else:
                _emit("二次 /backend-api/me 核验失败，停止重试 verify 以避免失步")
                return {"action": "stop_uncertain", "probe": probe, "settled": True}

    if status == "ok":
        if _is_business_false_error(attempt_error):
            _emit(f"/backend-api/me 确认邮箱仍为 {current_email}，且 verify 为业务返回失败，不重复提交")
            return {"action": "stop_unchanged", "probe": probe, "settled": settled}
        http_status = _is_http_status_error(attempt_error)
        if http_status == 500 and _is_async_commit_suspect_error(attempt_error):
            _emit(
                "verify 返回 HTTP 500 且二次 /backend-api/me 仍为旧邮箱，"
                "停止重复提交 verify，转入新邮箱登录核验以排除服务端延迟"
            )
            return {"action": "stop_suspect", "probe": probe, "settled": settled}
        if http_status is not None and (http_status == 429 or http_status >= 500):
            _emit(
                f"/backend-api/me 确认邮箱仍为 {current_email}；因本次为 HTTP {http_status}，"
                "保留当前会话/出口重试 verify（避免切换 IP 触发 24h 冷却）"
            )
            return {"action": "retry_same_session", "probe": probe, "settled": settled}
        _emit(f"/backend-api/me 确认邮箱仍为 {current_email}，允许切会话重试 verify")
        return {"action": "retry_new_session", "probe": probe, "settled": settled}

    if status == "revoked":
        _emit("verify 异常后 /backend-api/me 返回 401（旧 AT 已失效），停止重试 verify 并转入新邮箱核验")
        return {"action": "stop_revoked", "probe": probe, "settled": settled}

    _emit("verify 异常后无法核验服务端邮箱状态，停止盲目重试 verify 以避免失步")
    return {"action": "stop_uncertain", "probe": probe, "settled": settled}


def _extract_account_password(account: dict[str, Any] | None) -> str:
    if not isinstance(account, dict):
        return ""
    extra_raw = account.get("extra_json")
    extra: dict[str, Any] = {}
    if isinstance(extra_raw, str) and extra_raw.strip():
        try:
            parsed = json.loads(extra_raw)
            if isinstance(parsed, dict):
                extra = parsed
        except Exception:
            extra = {}
    elif isinstance(extra_raw, dict):
        extra = extra_raw
    return str(extra.get("registration_password") or account.get("registration_password") or "").strip()


def _send_passwordless_otp(session: BrowserSession) -> dict[str, Any]:
    from core.openai_auth import build_sentinel_header, request_sentinel_token

    sentinel_resp = request_sentinel_token(session, "authorize_continue")
    sentinel_header, so_header = build_sentinel_header(session, sentinel_resp, "authorize_continue")
    headers = session.get_auth_headers(referer="https://auth.openai.com/log-in/password")
    headers["openai-sentinel-token"] = sentinel_header
    if so_header:
        headers["openai-sentinel-so-token"] = so_header
    resp = session.post(
        "https://auth.openai.com/api/accounts/passwordless/send-otp",
        headers=headers,
        allow_redirects=False,
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


def _confirm_changed_via_new_email_login(
    session: BrowserSession | None,
    *,
    account: dict[str, Any],
    current_email: str = "",
    new_email: str,
    source: str,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """当 verify 后旧 AT 已 401 失效时，尝试用新邮箱完成登录并比对 user_id 确认换绑结果。"""
    import pyotp
    from core.account_export import fetch_session
    from core.account_liveness import (
        _PASSWORD_STEP_FALLBACK_CODES,
        _exception_response_text,
        _extract_continue_url,
        _extract_factor_id,
        _follow_continue_and_fetch,
        _mfa_issue_challenge,
        _mfa_verify,
        _password_verify,
        _validate_with_retry,
    )
    from core.chatgpt_auth import get_csrf_token, signin_openai
    from core.openai_auth import follow_authorize, send_email_otp

    def _emit(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
            except Exception:
                pass

    expected_uid = str(account.get("user_id") or "").strip()
    password = _extract_account_password(account)
    totp_secret = str(account.get("totp_secret") or "").strip()

    def _run_on_session(active_session: BrowserSession, *, owns_session: bool) -> dict[str, Any]:
        def _check_session_info(info: dict[str, Any] | None) -> dict[str, Any]:
            if not isinstance(info, dict):
                return {"outcome": "uncertain", "error": "新邮箱登录核验未返回 session 信息"}
            token = str(info.get("accessToken") or "").strip()
            user = info.get("user") if isinstance(info.get("user"), dict) else {}
            sess_email = str(user.get("email") or "").strip()
            sess_uid = str(user.get("id") or "").strip()
            if not token or not sess_email:
                return {"outcome": "uncertain", "error": "新邮箱登录核验缺少 accessToken 或 user.email"}
            if current_email and sess_email.lower() == current_email.lower():
                return {"outcome": "unchanged"}
            if sess_email.lower() != new_email.lower():
                return {"outcome": "uncertain", "error": f"新邮箱登录返回了不同邮箱: {sess_email}"}
            if expected_uid and sess_uid and sess_uid != expected_uid:
                return {"outcome": "uncertain", "error": f"新邮箱登录 user_id 不匹配: {sess_uid} != {expected_uid}"}
            return {
                "outcome": "changed",
                "confirmed_email": new_email,
                "confirmed_source": source,
                "live_session_info": info,
                "session": active_session,
                "owns_session": owns_session,
            }

        def _finish_steps(result: dict[str, Any], *, referer: str, depth: int = 0) -> dict[str, Any]:
            if depth >= 6:
                return {"outcome": "uncertain", "error": "新邮箱登录核验步骤超限"}
            page = result.get("page") if isinstance(result, dict) else {}
            page = page if isinstance(page, dict) else {}
            page_type = str(page.get("type") or "")
            continue_url = _extract_continue_url(result)
            if "about-you" in continue_url or page_type in {"about_you", "about-you"}:
                return {"outcome": "unchanged"}
            if "/mfa-challenge" in continue_url or page_type == "mfa_challenge":
                factor_id = _extract_factor_id(result, continue_url)
                if not factor_id or not totp_secret:
                    return {"outcome": "uncertain", "error": "新邮箱登录需要 MFA 但缺少 factor_id 或 totp_secret"}
                _mfa_issue_challenge(active_session, factor_id)
                code = pyotp.TOTP(totp_secret).now()
                verified = _mfa_verify(active_session, factor_id, code)
                return _finish_steps(
                    verified,
                    referer=f"https://auth.openai.com/mfa-challenge/{factor_id}",
                    depth=depth + 1,
                )
            if "email-verification" in continue_url or page_type in {"email_verification", "email_otp_verification", "email_otp_send"}:
                send_email_otp(active_session)
                otp_res = _validate_with_retry(active_session, new_email, time.time(), email_source=source or None)
                return _finish_steps(otp_res, referer="https://auth.openai.com/email-verification", depth=depth + 1)
            parsed = urlparse(continue_url)
            if (
                (parsed.hostname == "chatgpt.com" and parsed.path.startswith("/api/auth/callback/"))
                or (parsed.hostname == "auth.openai.com" and parsed.path.rstrip("/") == "/authorize/continue")
            ):
                info = _follow_continue_and_fetch(active_session, continue_url, referer=referer)
                return _check_session_info(info)
            return {"outcome": "uncertain", "error": f"新邮箱登录落点未知: page_type={page_type} path={parsed.path}"}

        csrf = get_csrf_token(active_session)
        authorize_url = signin_openai(active_session, csrf, new_email)
        final_url = follow_authorize(active_session, authorize_url)
        parsed = urlparse(final_url)
        path = parsed.path.rstrip("/")
        if parsed.hostname == "chatgpt.com":
            return _check_session_info(fetch_session(active_session))
        if path == "/create-account/password":
            _emit(f"新邮箱 {new_email} 落到注册页（/create-account/password），确认服务端尚未换绑")
            return {"outcome": "unchanged"}
        if path == "/log-in/password":
            if password:
                try:
                    pwd_res = _password_verify(active_session, password)
                    return _finish_steps(pwd_res, referer="https://auth.openai.com/log-in/password")
                except Exception as pwd_exc:
                    err_body = _exception_response_text(pwd_exc)
                    if not any(code in err_body for code in _PASSWORD_STEP_FALLBACK_CODES):
                        raise
                    _emit(f"新邮箱密码验证被拒，改走邮箱验证码继续核验：{new_email}")
                    send_email_otp(active_session)
                    otp_res = _validate_with_retry(active_session, new_email, time.time(), email_source=source or None)
                    return _finish_steps(otp_res, referer="https://auth.openai.com/email-verification")
            otp_after = time.time()
            _send_passwordless_otp(active_session)
            otp_res = _validate_with_retry(active_session, new_email, otp_after, email_source=source or None)
            return _finish_steps(otp_res, referer="https://auth.openai.com/email-verification")
        if path == "/email-verification":
            send_email_otp(active_session)
            otp_res = _validate_with_retry(active_session, new_email, time.time(), email_source=source or None)
            return _finish_steps(otp_res, referer="https://auth.openai.com/email-verification")
        return {"outcome": "uncertain", "error": f"新邮箱授权落点未知: {final_url[:200]}"}

    seed = f"account:{new_email.lower()}"
    routes: list[tuple[BrowserSession | None, bool, str]] = []
    if session is not None:
        routes.append((session, False, "当前会话"))
    routes.append((None, True, "独立直连核验会话"))

    last_uncertain: dict[str, Any] = {"outcome": "uncertain", "error": "新邮箱登录核验未完成"}
    for cand_session, create_direct, label in routes:
        temp_session: BrowserSession | None = None
        transferred = False
        try:
            active = cand_session
            if create_direct:
                temp_session = BrowserSession(proxy="", fingerprint_seed=seed)
                active = temp_session
            assert active is not None
            _emit(f"旧 AT 已 401，尝试用新邮箱 {new_email} 登录核验（{label}）")
            res = _run_on_session(active, owns_session=create_direct)
            if res.get("outcome") in ("changed", "unchanged"):
                transferred = bool(create_direct and res.get("outcome") == "changed")
                return res
            last_uncertain = res
            break
        except Exception as exc:
            msg = str(exc)
            if "about-you" in msg or "不是完整已注册账号" in msg:
                _emit(f"新邮箱 {new_email} 登录后进入资料页，确认服务端尚未换绑")
                return {"outcome": "unchanged"}
            _emit(f"新邮箱登录核验异常（{label}）：{type(exc).__name__}: {msg[:200]}")
            last_uncertain = {"outcome": "uncertain", "error": f"{type(exc).__name__}: {msg[:200]}"}
        finally:
            if temp_session is not None and not transferred:
                try:
                    close_browser_session(temp_session)
                except Exception:
                    pass
    return last_uncertain


def reconcile_after_verify_error(
    session: BrowserSession,
    *,
    account: dict[str, Any],
    current_email: str,
    new_email: str,
    source: str,
    token: str,
    error: Exception,
    pre_probe: dict[str, Any] | None = None,
    settled: bool = False,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """`change_email/verify` 失败后的最终一致性核对。

    返回值 `outcome`：
    - `changed`: 已证实服务端邮箱变更（附 `confirmed_email` / `confirmed_source`，可能附 `live_session_info`）。
    - `unchanged`: 已证实服务端仍是原邮箱（可安全回收 `new_email`）。
    - `uncertain`: 无法证实（严禁回收 `new_email`，并在错误中附加保留提示）。
    """
    def _emit(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
            except Exception:
                pass

    account_id = int(account["id"])
    expected_uid = str(account.get("user_id") or "").strip()
    probe = pre_probe or probe_remote_email(
        session,
        account_id=account_id,
        token=token,
        fingerprint_email=current_email,
        log_fn=log_fn,
    )
    status = probe.get("status")
    is_suspect = _is_async_commit_suspect_error(error)

    if status == "ok":
        remote_email = str(probe.get("email") or "").strip()
        if remote_email and remote_email.lower() == str(current_email or "").strip().lower() and is_suspect and not settled:
            if _VERIFY_SETTLE_DELAY_SECONDS > 0:
                _emit(
                    f"verify 返回疑似异步提交异常，/backend-api/me 可能存在延迟，等待 {_VERIFY_SETTLE_DELAY_SECONDS:g}s 后二次核验"
                )
                time.sleep(_VERIFY_SETTLE_DELAY_SECONDS)
            probe = probe_remote_email(
                session,
                account_id=account_id,
                token=token,
                fingerprint_email=current_email,
                log_fn=log_fn,
            )
            status = probe.get("status")

    if status == "ok":
        remote_email = str(probe.get("email") or "").strip()
        if remote_email and remote_email.lower() != str(current_email or "").strip().lower():
            if _user_id_matches(expected_uid, str(probe.get("user_id") or "")) and not _belongs_to_other_account(account_id, remote_email):
                confirmed_source = infer_source_for_remote_email(
                    remote_email,
                    attempted_email=new_email,
                    attempted_source=source,
                    fallback_source=str(account.get("email_source") or ""),
                )
                _emit(
                    f"核验确认：尽管 verify 返回异常（{type(error).__name__}），"
                    f"服务端邮箱已实际变更为 {remote_email}，将直接同步为换绑成功"
                )
                return {
                    "outcome": "changed",
                    "confirmed_email": remote_email,
                    "confirmed_source": confirmed_source,
                    "should_release_new_email": remote_email.lower() != str(new_email or "").strip().lower(),
                }
            return {
                "outcome": "uncertain",
                "should_release_new_email": False,
                "note": f"服务端 /me 返回 user_id 不匹配或目标邮箱归属冲突，已保留候选邮箱 {new_email} 未回收",
            }
        if is_suspect:
            _emit(
                f"verify 返回疑似异步提交异常且 /backend-api/me 仍返回 {current_email}，"
                f"改用干净会话尝试以新邮箱 {new_email} 登录 Auth 核验"
            )
            login_check = _confirm_changed_via_new_email_login(
                None,
                account=account,
                current_email=current_email,
                new_email=new_email,
                source=source,
                log_fn=log_fn,
            )
            if login_check.get("outcome") == "changed":
                _emit(f"新邮箱 Auth 登录核验通过：{new_email} 已确认绑定到当前账号，将同步为换绑成功")
                login_check["should_release_new_email"] = False
                return login_check
            return {
                "outcome": "uncertain",
                "should_release_new_email": False,
                "note": f"verify 返回疑似异步提交异常，已记录候选邮箱 {new_email} 且未回收（服务端可能延迟生效，下次重试将自动核验同步）",
            }
        _emit(f"核验确认：服务端邮箱仍为 {current_email}，本次换绑确实未生效，可安全回收 {new_email}")
        return {"outcome": "unchanged", "should_release_new_email": True}

    if status == "revoked":
        login_check = _confirm_changed_via_new_email_login(
            session,
            account=account,
            current_email=current_email,
            new_email=new_email,
            source=source,
            log_fn=log_fn,
        )
        if login_check.get("outcome") == "changed":
            _emit(f"新邮箱登录核验通过：{new_email} 已确认绑定到当前账号，将同步为换绑成功")
            login_check["should_release_new_email"] = False
            return login_check
        if login_check.get("outcome") == "unchanged":
            if is_suspect:
                return {
                    "outcome": "uncertain",
                    "should_release_new_email": False,
                    "note": f"verify 返回疑似异步提交异常，已记录候选邮箱 {new_email} 且未回收",
                }
            return {"outcome": "unchanged", "should_release_new_email": True}
        return {
            "outcome": "uncertain",
            "should_release_new_email": False,
            "note": f"verify 后旧 AT 已 401 且新邮箱核验未决，服务端可能已换绑为 {new_email}（已保留该邮箱未回收）",
        }

    return {
        "outcome": "uncertain",
        "should_release_new_email": False,
        "note": f"verify 失败且无法核验 /backend-api/me，服务端可能已换绑为 {new_email}（已保留该邮箱未回收）",
    }


def try_sync_already_changed_email_on_reauth_error(
    session: BrowserSession,
    *,
    account: dict[str, Any],
    current_email: str,
    original_token: str,
    source: str,
    error: Exception,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any] | None:
    """reauth 阶段若遇到 email_address_changed/400，优先用旧 AT 查 /me，再按历史 verify 候选邮箱自动登录找回。"""
    err_text = f"{type(error).__name__}: {error}".lower()
    if not (
        "email_address_changed" in err_text
        or "previously associated" in err_text
        or "http error 400" in err_text
        or "create-account/password" in err_text
    ):
        return None

    def _emit(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
            except Exception:
                pass

    account_id = int(account["id"])
    clean_token = str(original_token or "").strip()
    if clean_token:
        from core.email_change_service import _is_token_locally_expired
        if not _is_token_locally_expired(clean_token):
            probe = probe_remote_email(
                session,
                account_id=account_id,
                token=clean_token,
                fingerprint_email=current_email,
                log_fn=log_fn,
            )
            if probe.get("status") == "ok":
                remote_email = str(probe.get("email") or "").strip()
                if (
                    remote_email
                    and remote_email.lower() != str(current_email or "").strip().lower()
                    and _user_id_matches(str(account.get("user_id") or ""), str(probe.get("user_id") or ""))
                    and not _belongs_to_other_account(account_id, remote_email)
                ):
                    confirmed_source = infer_source_for_remote_email(
                        remote_email,
                        attempted_email="",
                        attempted_source=source,
                        fallback_source=str(account.get("email_source") or ""),
                    )
                    return {
                        "confirmed_email": remote_email,
                        "confirmed_source": confirmed_source,
                    }

    candidates = _candidate_verify_emails(account, current_email)
    for cand_email, cand_source in candidates:
        if _belongs_to_other_account(account_id, cand_email):
            continue
        resolved_source = cand_source or infer_source_for_remote_email(
            cand_email,
            attempted_email="",
            attempted_source=source,
            fallback_source=str(account.get("email_source") or ""),
        )
        _emit(f"reauth 遇原邮箱已变更，尝试使用历史 verify 候选邮箱 {cand_email} 登录核验并自动找回")
        login_check = _confirm_changed_via_new_email_login(
            None,
            account=account,
            current_email=current_email,
            new_email=cand_email,
            source=resolved_source,
            log_fn=log_fn,
        )
        if login_check.get("outcome") == "changed":
            _emit(f"历史候选邮箱 {cand_email} 登录核验通过且 user_id 匹配，自动同步本地记录")
            return {
                "confirmed_email": cand_email,
                "confirmed_source": resolved_source,
                "live_session_info": login_check.get("live_session_info"),
                "session": login_check.get("session"),
                "owns_session": bool(login_check.get("owns_session")),
            }
    return None


def complete_preconfirmed_live_check(
    session: BrowserSession,
    *,
    account_id: int,
    email: str,
    session_info: dict[str, Any],
) -> dict[str, Any]:
    """复核阶段已通过新邮箱登录拿到新鲜 AT 时，直接写回查活并查套餐，避免二次登录。"""
    from core.account_liveness import _safe_fingerprint_for_account, _safe_fingerprint_text_for_account
    from core.live_check_service import complete_authenticated_live_check

    expected_account = db.get_account(account_id)
    if not expected_account or str(expected_account.get("email") or "").lower() != str(email or "").lower():
        raise RuntimeError("账号已删除或邮箱已变更，取消原会话查活")
    access_token = str(session_info.get("accessToken") or "").strip()
    if not access_token:
        raise RuntimeError("新邮箱核验会话缺少 access_token")
    live_result = complete_authenticated_live_check(
        account_id=account_id,
        expected_account=expected_account,
        result={
            "ok": True,
            "status": "live",
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "access_token": access_token,
            "session": session_info,
            "proxy_used": session.proxy or None,
            "fingerprint": _safe_fingerprint_for_account(session),
            "fingerprint_text": _safe_fingerprint_text_for_account(session),
        },
        session=session,
    )
    if not live_result.get("ok"):
        raise RuntimeError(live_result.get("error") or "原会话查活结果写入失败")
    return live_result
