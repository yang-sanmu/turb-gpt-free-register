# -*- coding: utf-8 -*-
"""
OpenAI / ChatGPT 纯协议「无密码账户添加密码」模块（独立模块，最小化上游改动）。

基于实测与官方前端认证链路实现，**严格仅针对本地库无密码记录的账户**：
1. 远程资格前置核验（若已有 AT）：
   - GET https://chatgpt.com/backend-api/accounts/change_password/eligibility
   - GET https://chatgpt.com/backend-api/accounts/add_password/eligibility
   默认（`reset_if_exists=False`）若服务端显示已有密码则立即中止、绝不覆盖；
   仅当调用方显式勾选「若存在密码则重设密码」（`reset_if_exists=True`）且服务端确认已有密码时，
   改走官方 `post_login_password_reset=true` + `/api/accounts/password/reset` 纯协议重设密码。
2. 发起 NextAuth 重认证：
   - 无密码链路：`post_login_add_password=true`
   - 已有密码重设链路（仅 `reset_if_exists=True`）：`post_login_password_reset=true`
3. 跟随 authorize 重定向并按落点分流：
   - 落到 `/log-in/password` → 默认立即安全跳过；`reset_if_exists=True` 时切换重设链路；
   - 落到 `/email-verification` → 显式触发 `/api/accounts/email-otp/send` → 自动收码 → `email-otp/validate`；
   - 若随后进入 `/mfa-challenge/<factor_id>` → 使用账号已存 TOTP 密钥完成 MFA 验证；
   - 最终进入 `/reset-password/new-password`。
4. 提交新密码：
   - 默认仅调用 `POST https://auth.openai.com/api/accounts/password/add`；
   - 仅在 `reset_if_exists=True` 且服务端确认已有密码时调用 `POST https://auth.openai.com/api/accounts/password/reset`；
   - 使用 Sentinel flow `password_reset` 签发 `openai-sentinel-token`（及可选 `openai-sentinel-so-token`）；
   - 提交前先通过 `on_pending_password` 预写候选密码，防止网络断连丢密码；
   - 收到 HTTP 200 后立刻触发 `on_password_set` 落库，再 best-effort 跟随 OAuth 回调刷新 AT。
"""
from __future__ import annotations

import json
import logging
import random
import re
import secrets
import time
from typing import Any, Callable
from urllib.parse import urlencode, urlparse

from core.account_export import (
    _follow_reauth_with_retry,
    fetch_session,
    follow_oauth_callback,
)
from core.account_liveness import (
    _extract_continue_url,
    _extract_factor_id,
    _mfa_issue_challenge,
    _mfa_verify,
    _warm_login_fingerprint_context,
)
from core.chatgpt_bootstrap import authenticated_bootstrap
from core.codex_oauth import _account_totp_code, _account_totp_secret
from core.email_provider import wait_for_otp
from core.http_diagnostics import response_summary
from core.humanize import delay as human_delay
from core.openai_auth import (
    AccountUnusableError,
    EmailOtpInvalidError,
    _auth_page_url,
    _check_stop_requested,
    _extract_error_code,
    _interruptible_sleep,
    build_sentinel_header,
    detect_account_unusable_text,
    generate_registration_password,
    parse_auth_step_response,
    request_sentinel_token,
    send_email_otp,
    validate_email_otp,
)
from core.session import BrowserSession

logger = logging.getLogger(__name__)

_MIN_PASSWORD_LENGTH = 12
_RETRYABLE_STATUSES = (403, 408, 425, 429, 500, 502, 503, 504)
_RETRYABLE_TEXT_HINTS = (
    "403", "429", "500", "502", "503", "504",
    "proxy", "socks", "timeout", "timed out",
    "connection", "closed", "reset", "ssl", "curl: (", "熔断冷却",
)
_PASSWORD_ERROR_MESSAGES = {
    "password_too_weak": "服务端判定密码强度不足（password_too_weak）",
    "password_contains_user_info": "服务端判定密码包含邮箱/个人信息（password_contains_user_info）",
    "password_already_used": "服务端判定密码曾被使用（password_already_used）",
    "string_above_max_length": "密码长度超过服务端限制",
    "add_password_ineligible": "OpenAI 服务端返回该账号不支持添加密码（add_password_ineligible）",
    "invalid_state": "认证会话状态已过期或失效（invalid_state）",
    "preauth_cookie_invalid": "认证会话 Cookie 已失效（preauth_cookie_invalid）",
    "rate_limit_exceeded": "触发服务端限流（rate_limit_exceeded），请稍后重试",
    "sensitive_action_cooldown": "OpenAI 安全冷却中（sensitive_action_cooldown），需等待 24 小时冷却结束后重试",
    "incorrect_code": "MFA / 验证码校验失败（incorrect_code）",
}


class SensitiveActionCooldownError(RuntimeError):
    """OpenAI 对高敏操作施加了 24 小时安全冷却（sensitive_action_cooldown）。"""


def format_sensitive_cooldown_error(resp) -> str | None:
    """解析 403 sensitive_action_cooldown 响应中的解锁时间戳并输出可读提示。"""
    if resp is None:
        return None
    try:
        data = resp.json()
    except Exception:
        return None
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict) or str(err.get("code") or "") != "sensitive_action_cooldown":
        return None
    action = str(err.get("cooldownAction") or "password_change")
    raw_param = str(err.get("param") or "").strip()
    unlock_hint = ""
    if raw_param.isdigit():
        try:
            from datetime import datetime

            ts = int(raw_param) / (1000.0 if len(raw_param) >= 13 else 1.0)
            unlock_hint = f"，预计解冻时间：{datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')}"
        except Exception:
            unlock_hint = ""
    return f"OpenAI 安全冷却（sensitive_action_cooldown/{action}）：需等待 24 小时后重新操作{unlock_hint}"


class AlreadyHasPasswordError(RuntimeError):
    """服务端确认该账号已存在密码；仅针对无密码账户，安全跳过绝不覆盖。"""


class PasswordSetupIneligibleError(RuntimeError):
    """OpenAI 服务端明确表示该账号不具备添加密码资格。"""


class PasswordPostAmbiguousError(RuntimeError):
    """`/password/add` 已发出但响应结果不明确（如超时/断连），禁止盲目重试覆盖。"""


def extract_account_password(account: dict[str, Any] | None) -> str:
    """只读取 ChatGPT 登录密码（registration_password），绝不误读邮箱取件密码。"""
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


def extract_pending_password(account: dict[str, Any] | None) -> str:
    """读取上次中断前预写保存的候选密码。"""
    if not isinstance(account, dict):
        return ""
    extra_raw = account.get("extra_json")
    if isinstance(extra_raw, str) and extra_raw.strip():
        try:
            extra = json.loads(extra_raw)
        except Exception:
            extra = {}
    elif isinstance(extra_raw, dict):
        extra = extra_raw
    else:
        extra = {}
    if not isinstance(extra, dict):
        return ""
    return str(extra.get("pending_set_password") or "").strip()


def _clear_circuit(session: BrowserSession) -> None:
    reset = getattr(session, "reset_circuit_breaker", None)
    if callable(reset):
        reset()
        return
    if getattr(session, "blocked_until", 0.0):
        session.blocked_until = 0.0
        session.blocked_reason = ""


def is_retryable_network_error(exc: BaseException) -> bool:
    """区分可切换路由重试的临时网络/CF 故障与明确的业务错误。"""
    from core.registration_service import StopRequested

    if isinstance(
        exc,
        (
            StopRequested,
            AccountUnusableError,
            AlreadyHasPasswordError,
            PasswordSetupIneligibleError,
            PasswordPostAmbiguousError,
            SensitiveActionCooldownError,
        ),
    ):
        return False
    response = getattr(exc, "response", None)
    # 明确的结构化 OpenAI 业务错误（如 403 sensitive_action_cooldown / incorrect_code）不属于可重试网络故障。
    if response is not None and _safe_error_code(response):
        return False
    try:
        status = int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    if status:
        return status in _RETRYABLE_STATUSES
    text = str(exc or "").lower()
    return any(hint in text for hint in _RETRYABLE_TEXT_HINTS)


def _password_contains_email_info(password: str, email: str) -> bool:
    """提前规避 OpenAI `password_contains_user_info` 拒绝。"""
    low_pw = str(password or "").lower()
    addr = str(email or "").strip().lower()
    if not addr or not low_pw:
        return False
    if addr in low_pw:
        return True
    local = addr.split("@", 1)[0]
    base_local = local.split("+", 1)[0]
    for token in (local, base_local):
        if len(token) >= 4 and token in low_pw:
            return True
    return False


def _random_strong_password(length: int = 14) -> str:
    n = max(_MIN_PASSWORD_LENGTH, min(int(length), 64))
    groups = (
        "ABCDEFGHJKLMNPQRSTUVWXYZ",
        "abcdefghjkmnpqrstuvwxyz",
        "23456789",
        "!@#$%^&*?_-+=",
    )
    chars = [secrets.choice(group) for group in groups]
    alphabet = "".join(groups)
    chars.extend(secrets.choice(alphabet) for _ in range(n - len(chars)))
    random.SystemRandom().shuffle(chars)
    return "".join(chars)


def resolve_candidate_password(email: str, *, pending_password: str | None = None) -> str:
    """按项目既有注册密码规则生成候选强密码（>=12 位，规避邮箱个人信息）。"""
    pending = str(pending_password or "").strip()
    if len(pending) >= _MIN_PASSWORD_LENGTH and not _password_contains_email_info(pending, email):
        return pending

    candidate = str(generate_registration_password(length=14, email=email) or "").strip()
    if len(candidate) < _MIN_PASSWORD_LENGTH:
        raise RuntimeError(
            f"配置的 REGISTER_PASSWORD 长度不足 {_MIN_PASSWORD_LENGTH} 位，OpenAI 添加密码要求至少 {_MIN_PASSWORD_LENGTH} 位"
        )
    if not _password_contains_email_info(candidate, email):
        return candidate

    # 极小概率随机密码碰撞邮箱前缀：若非固定 REGISTER_PASSWORD 则重生成。
    try:
        from config import register as register_cfg

        configured = str(getattr(register_cfg, "REGISTER_PASSWORD", "") or "").strip()
    except Exception:
        configured = ""
    if configured and candidate == configured:
        raise RuntimeError("配置的 REGISTER_PASSWORD 包含邮箱信息，OpenAI 会拒绝该密码")

    for _ in range(8):
        alt = _random_strong_password(14)
        if not _password_contains_email_info(alt, email):
            return alt
    return candidate


def check_password_eligibility(session: BrowserSession, access_token: str) -> dict[str, Any]:
    """
    使用现有 AT 查询 ChatGPT 官方密码资格接口。

    返回：
        {
            "checked": bool,
            "change_eligible": bool | None,
            "add_eligible": bool | None,
            "change_status": int | None,
            "add_status": int | None,
        }
    """
    token = str(access_token or "").strip()
    if not token:
        return {
            "checked": False,
            "change_eligible": None,
            "add_eligible": None,
            "change_status": None,
            "add_status": None,
        }

    result: dict[str, Any] = {
        "checked": False,
        "change_eligible": None,
        "add_eligible": None,
        "change_status": None,
        "add_status": None,
    }
    try:
        for key_prefix, path in (
            ("change", "/backend-api/accounts/change_password/eligibility"),
            ("add", "/backend-api/accounts/add_password/eligibility"),
        ):
            headers = session.get_chatgpt_headers(referer="https://chatgpt.com/")
            headers["authorization"] = f"Bearer {token}"
            headers["oai-device-id"] = session.device_id
            headers["oai-language"] = session.navigator_language()
            resp = session.get(f"https://chatgpt.com{path}", headers=headers)
            status = int(getattr(resp, "status_code", 0) or 0)
            result[f"{key_prefix}_status"] = status
            if status == 200:
                try:
                    data = resp.json()
                except Exception:
                    data = {}
                if isinstance(data, dict) and isinstance(data.get("eligible"), bool):
                    result[f"{key_prefix}_eligible"] = data["eligible"]
                    result["checked"] = True
            elif status in (401, 403):
                # AT 已过期或受限于当前边缘状态，不阻断后续 OAuth 重认证链路。
                logger.info("[设密] 资格预检 %s 返回 HTTP %s，改由重认证落地页裁决", path, status)
                break
    except Exception as exc:
        logger.warning("[设密] 资格预检异常（不阻断主链路）：%s: %s", type(exc).__name__, str(exc)[:180])
    finally:
        _clear_circuit(session)
    return result


def _trigger_add_password_reauth(session: BrowserSession, email: str, *, use_reset: bool = False) -> str:
    """发起 NextAuth `post_login_add_password=true` 或 `post_login_password_reset=true` 重认证，返回授权 URL。"""
    csrf_resp = session.get(
        "https://chatgpt.com/api/auth/csrf",
        headers=session.get_nextauth_headers(referer="https://chatgpt.com/"),
    )
    if csrf_resp.status_code >= 400:
        logger.warning("[设密] CSRF 请求被拒绝：%s", response_summary(csrf_resp))
    csrf_resp.raise_for_status()
    csrf_data = csrf_resp.json()
    csrf_token = csrf_data.get("csrfToken") if isinstance(csrf_data, dict) else None
    if csrf_resp.status_code != 200 or not isinstance(csrf_token, str) or not csrf_token.strip():
        raise RuntimeError("重认证 CSRF 响应缺少有效 csrfToken")

    flag_key = "post_login_password_reset" if use_reset else "post_login_add_password"
    query = {
        "connection": "password",
        "login_hint": email,
        "reauth": "password",
        flag_key: "true",
        "max_age": "0",
        "ext-oai-did": session.device_id,
    }
    signin_url = "https://chatgpt.com/api/auth/signin/openai?" + urlencode(query)
    headers = session.get_nextauth_headers(referer="https://chatgpt.com/")
    headers["content-type"] = "application/x-www-form-urlencoded"
    headers["origin"] = "https://chatgpt.com"
    body = urlencode({
        "callbackUrl": "https://chatgpt.com/",
        "csrfToken": csrf_token,
        "json": "true",
    })

    logger.info("[设密] 发起 %s 重认证 signin/openai...", flag_key)
    resp = session.post(signin_url, headers=headers, data=body)
    if resp.status_code >= 400:
        logger.warning("[设密] signin/openai 被拒绝：%s", response_summary(resp))
    resp.raise_for_status()
    data = resp.json()
    auth_url = data.get("url") if isinstance(data, dict) else None
    if not auth_url:
        raise RuntimeError(f"未拿到 {flag_key} authorize URL")
    return _auth_page_url(auth_url)


def _trigger_add_password_reauth_with_retry(session: BrowserSession, email: str, *, use_reset: bool = False) -> str:
    max_attempts = 3
    base_delay = 2.0
    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        _check_stop_requested()
        try:
            return _trigger_add_password_reauth(session, email, use_reset=use_reset)
        except Exception as exc:
            last_exc = exc
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            retryable = is_retryable_network_error(exc)
            # CSRF/signin 明确 403 不在当前污染会话内盲目重放，交由外层换路线兜底。
            if str(status) == "403" or (status is None and re.search(r"\b403\b", str(exc))):
                retryable = False
            if attempt >= max_attempts or not retryable:
                raise
            _clear_circuit(session)
            delay = min(30.0, base_delay * (2 ** (attempt - 1)))
            logger.warning(
                "[设密] 重认证发起临时失败 (%s/%s): %s: %s，%.1fs 后重试",
                attempt, max_attempts, type(exc).__name__, str(exc)[:180], delay,
            )
            _interruptible_sleep(delay)
    assert last_exc is not None
    raise last_exc


def _send_reset_otp_from_login_page(session: BrowserSession, login_url: str) -> float:
    """当重设密码链路落到 `/log-in/password` 时，转到 `/reset-password` 并触发 `password/send-otp`。"""
    nav_h = session.get_auth_navigate_headers(referer=login_url)
    nav_h["sec-fetch-site"] = "same-origin"
    r_page = session.get("https://auth.openai.com/reset-password", headers=nav_h, allow_redirects=True)
    dead_code = detect_account_unusable_text(str(getattr(r_page, "url", "") or ""))
    if dead_code:
        raise AccountUnusableError(f"账号已废弃（{dead_code}）", error_code=dead_code)
    r_page.raise_for_status()
    otp_after_ts = time.time()
    send_h = session.get_auth_headers(referer="https://auth.openai.com/reset-password")
    resp = session.post(
        "https://auth.openai.com/api/accounts/password/send-otp",
        headers=send_h,
        data="{}",
        allow_redirects=False,
    )
    cooldown_msg = format_sensitive_cooldown_error(resp)
    if cooldown_msg:
        raise SensitiveActionCooldownError(cooldown_msg)
    data = parse_auth_step_response(resp, "password/send-otp")
    cont = _extract_continue_url(data)
    if cont:
        nav2 = session.get_auth_navigate_headers(referer="https://auth.openai.com/reset-password")
        nav2["sec-fetch-site"] = "same-origin"
        session.get(_auth_page_url(cont), headers=nav2, allow_redirects=True)
    return otp_after_ts


def _validate_otp_with_retry(
    session: BrowserSession,
    email: str,
    otp_after_ts: float,
    *,
    email_source: str | None = None,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """读取邮箱 OTP 并提交验证；验证码过期/错误时自动重发再取。"""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        _check_stop_requested()
        try:
            logger.info("[设密] 等待邮箱验证码：%s（第 %s/%s 次）", email, attempt, max_attempts)
            otp = wait_for_otp(
                email,
                after_ts=otp_after_ts,
                email_source=email_source,
                force_service=True,
            )
            human_delay("otp_input")
            return validate_email_otp(session, otp, sentinel_header=None, so_header=None)
        except AccountUnusableError:
            raise
        except EmailOtpInvalidError as exc:
            last_exc = exc
            if attempt >= max_attempts:
                break
            logger.warning("[设密] 邮箱验证码无效/过期，重新发送后再取（%s/%s）", attempt, max_attempts)
            otp_after_ts = time.time()
            send_email_otp(session)
            _interruptible_sleep(1.0)
        except Exception as exc:
            last_exc = exc
            cooldown_msg = format_sensitive_cooldown_error(getattr(exc, "response", None))
            if cooldown_msg:
                raise SensitiveActionCooldownError(cooldown_msg) from exc
            if attempt >= max_attempts or not is_retryable_network_error(exc):
                raise
            logger.warning(
                "[设密] OTP 验证网络抖动，重新发送后再取（%s/%s）：%s",
                attempt, max_attempts, str(exc)[:180],
            )
            _clear_circuit(session)
            otp_after_ts = time.time()
            send_email_otp(session)
            _interruptible_sleep(1.0)
    raise last_exc if last_exc else RuntimeError("邮箱 OTP 验证失败")


def _safe_error_code(resp) -> str:
    raw = _extract_error_code(resp)
    return raw if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", raw or "") else ""


def _submit_password_mutation(session: BrowserSession, password: str, *, use_reset: bool = False) -> dict[str, Any]:
    """
    签发 Sentinel `password_reset` 并提交密码写入：
    - `use_reset=False`: `POST https://auth.openai.com/api/accounts/password/add`
    - `use_reset=True`:  `POST https://auth.openai.com/api/accounts/password/reset`（仅用户显式勾选且服务端已有密码时使用）
    """
    sentinel_resp = request_sentinel_token(session, "password_reset")
    sentinel_header, so_header = build_sentinel_header(session, sentinel_resp, "password_reset")

    headers = session.get_auth_headers(referer="https://auth.openai.com/reset-password/new-password")
    headers["openai-sentinel-token"] = sentinel_header
    if so_header:
        headers["openai-sentinel-so-token"] = so_header

    endpoint = "password/reset" if use_reset else "password/add"
    url = f"https://auth.openai.com/api/accounts/{endpoint}"
    body = json.dumps({"password": password}, separators=(",", ":"))
    logger.info("[设密] 提交 POST /api/accounts/%s（密码已隐藏）", endpoint)
    try:
        resp = session.post(url, headers=headers, data=body, allow_redirects=False)
    except Exception as exc:
        # POST 已发出但响应未收到：服务端可能已生效，标记为结果不明确，避免无条件重放覆盖。
        raise PasswordPostAmbiguousError(
            f"/api/accounts/{endpoint} 请求发出后传输中断，服务端可能已生效（候选密码已预写保存）：{type(exc).__name__}: {str(exc)[:180]}"
        ) from exc

    cooldown_msg = format_sensitive_cooldown_error(resp)
    if cooldown_msg:
        raise SensitiveActionCooldownError(cooldown_msg)

    code = _safe_error_code(resp)
    if resp.status_code != 200:
        logger.warning("[设密] /%s 失败 status=%s code=%s", endpoint, resp.status_code, code or "unknown")
        if not use_reset and code == "add_password_ineligible":
            raise PasswordSetupIneligibleError(_PASSWORD_ERROR_MESSAGES["add_password_ineligible"])
        if code in _PASSWORD_ERROR_MESSAGES:
            err = RuntimeError(_PASSWORD_ERROR_MESSAGES[code])
            err.response = resp  # type: ignore[attr-defined]
            err.error_code = code  # type: ignore[attr-defined]
            raise err
    return parse_auth_step_response(resp, endpoint)


def _submit_password_add(session: BrowserSession, password: str) -> dict[str, Any]:
    """仅提交 `POST /api/accounts/password/add`。"""
    return _submit_password_mutation(session, password, use_reset=False)


def _configured_fixed_password() -> str:
    try:
        from config import register as register_cfg

        return str(getattr(register_cfg, "REGISTER_PASSWORD", "") or "").strip()
    except Exception:
        return ""


def _regenerate_non_colliding_password(email: str, previous_password: str) -> str:
    """重设密码偶遇 password_already_used 且未配置固定 REGISTER_PASSWORD 时，重生成新强密码。"""
    for _ in range(8):
        alt = _random_strong_password(14)
        if alt != previous_password and not _password_contains_email_info(alt, email):
            return alt
    return _random_strong_password(14)


def _navigate_new_password_page(session: BrowserSession, url: str, *, referer: str) -> str:
    """导航到 `/reset-password/new-password` 建立与真实浏览器一致的页面上下文。"""
    target = _auth_page_url(url or "https://auth.openai.com/reset-password/new-password")
    headers = session.get_auth_navigate_headers(referer=referer)
    headers["sec-fetch-site"] = "same-origin"
    resp = session.get(target, headers=headers, allow_redirects=True)
    if resp.status_code >= 400:
        raise RuntimeError(f"打开新密码页面失败 status={resp.status_code}")
    final_url = str(getattr(resp, "url", "") or target)
    if urlparse(_auth_page_url(final_url)).path.rstrip("/") != "/reset-password/new-password":
        if urlparse(final_url).path.rstrip("/") == "/log-in/password":
            raise AlreadyHasPasswordError("新密码页重定向至登录密码页，说明账号已存在密码")
        raise RuntimeError(f"新密码页落点异常: {final_url}")
    return final_url


def _resolve_totp_code(email: str, totp_secret: str | None) -> str:
    secret = str(totp_secret or "").strip() or str(_account_totp_secret(email) or "").strip()
    if not secret:
        return ""
    try:
        import pyotp

        return str(pyotp.TOTP(secret).now() or "").strip()
    except Exception:
        return str(_account_totp_code(email) or "").strip()


def setup_account_password(
    session: BrowserSession,
    email: str,
    *,
    access_token: str = "",
    email_source: str | None = None,
    totp_secret: str | None = None,
    pending_password: str | None = None,
    reset_if_exists: bool = False,
    on_pending_password: Callable[[str], None] | None = None,
    on_password_set: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """
    在单个 BrowserSession 内执行纯协议「本地无密码账号设置密码」流程。

    - 默认（`reset_if_exists=False`）：若服务端已有密码则抛出 `AlreadyHasPasswordError` 安全跳过；
    - 当 `reset_if_exists=True`：若服务端检测到已存在密码，改走 `post_login_password_reset=true` + `/api/accounts/password/reset` 重设密码。

    Returns:
        {
            "ok": True,
            "password": str,
            "password_reset": bool,
            "mode": "add" | "reset",
            "access_token": str | None,
            "session": dict | None,
            "session_refreshed": bool,
            "eligibility": dict,
        }
    """
    from core.registration_service import StopRequested

    email = str(email or "").strip()
    if not email:
        raise ValueError("email 不能为空")
    token = str(access_token or "").strip()
    reset_if_exists = bool(reset_if_exists)
    use_reset_flow = False

    # 阶段 1：远程资格预检（若有 AT）
    eligibility = check_password_eligibility(session, token)
    if eligibility.get("checked"):
        logger.info(
            "[设密] 资格预检结果：change_eligible=%s add_eligible=%s reset_if_exists=%s",
            eligibility.get("change_eligible"),
            eligibility.get("add_eligible"),
            reset_if_exists,
        )
        if eligibility.get("change_eligible") is True:
            if reset_if_exists:
                use_reset_flow = True
                logger.info("[设密] 服务端显示该账号已有密码（change_eligible=true），已勾选「若存在密码则重设密码」，改走纯协议重设密码链路")
            else:
                raise AlreadyHasPasswordError(
                    "OpenAI 服务端显示该账号已设置密码（change_password/eligibility=true），已安全跳过"
                )
        elif eligibility.get("add_eligible") is False:
            raise PasswordSetupIneligibleError(
                "OpenAI 服务端显示该账号不支持添加密码（add_password/eligibility=false）"
            )

    # 阶段 2：可选登录态预热（一次会话只预热一次）
    if token:
        try:
            authenticated_bootstrap(session, token, strict=False)
            human_delay("navigate")
        except StopRequested:
            raise
        except Exception as exc:
            logger.warning("[设密] 可选登录态预热失败（继续主流程）：%s: %s", type(exc).__name__, str(exc)[:180])
        finally:
            _clear_circuit(session)
    else:
        try:
            _warm_login_fingerprint_context(session)
        except StopRequested:
            raise
        except Exception as exc:
            logger.warning("[设密] 匿名登录页预热失败（继续主流程）：%s: %s", type(exc).__name__, str(exc)[:180])
        finally:
            _clear_circuit(session)

    # 阶段 3~5：重认证 → 验证身份 → 提交密码（若 AT 缺失/过期导致阶段 1 未预检且勾选了 reset_if_exists，最多切换一次至重设链路）
    add_data: dict[str, Any] = {}
    new_password = ""
    for flow_attempt in range(2):
        _check_stop_requested()
        auth_url = _trigger_add_password_reauth_with_retry(session, email, use_reset=use_reset_flow)
        human_delay("api")

        final_url = _follow_reauth_with_retry(session, auth_url)
        dead_code = detect_account_unusable_text(final_url)
        if dead_code:
            raise AccountUnusableError(f"账号已废弃（{dead_code}）", error_code=dead_code)

        landing_path = urlparse(final_url).path.rstrip("/")
        logger.info("[设密] authorize 落点路径：%s（mode=%s）", landing_path or "/", "reset" if use_reset_flow else "add")

        if landing_path == "/error":
            raise PasswordSetupIneligibleError(f"重认证落到错误页，无法设置密码：{final_url}")

        step_data: dict[str, Any] = {}
        referer = final_url

        if landing_path == "/log-in/password":
            if not use_reset_flow:
                if reset_if_exists and flow_attempt == 0:
                    logger.info("[设密] 重认证落到 /log-in/password（服务端已有密码），已勾选「若存在密码则重设密码」，切换至纯协议重设链路")
                    use_reset_flow = True
                    continue
                raise AlreadyHasPasswordError(
                    "重认证落到 /log-in/password，说明服务端已有密码，已安全跳过"
                )
            otp_after_ts = _send_reset_otp_from_login_page(session, final_url)
            logger.info("[设密] 已通过 /password/send-otp 发送重设密码验证码，等待收码...")
            step_data = _validate_otp_with_retry(
                session,
                email,
                otp_after_ts,
                email_source=email_source,
            )
            referer = "https://auth.openai.com/email-verification"
        elif landing_path == "/email-verification":
            # 实测确认：post_login_add_password / post_login_password_reset 落到 /email-verification 不会自动发码，需显式调用 send_email_otp。
            otp_after_ts = time.time()
            send_email_otp(session)
            logger.info("[设密] 已发送邮箱验证码，等待收码...")
            step_data = _validate_otp_with_retry(
                session,
                email,
                otp_after_ts,
                email_source=email_source,
            )
            referer = "https://auth.openai.com/email-verification"
        elif landing_path == "/reset-password/new-password":
            step_data = {
                "page": {"type": "reset_password_new_password"},
                "continue_url": final_url,
            }
        elif landing_path.startswith("/mfa-challenge/"):
            step_data = {
                "page": {"type": "mfa_challenge"},
                "continue_url": final_url,
            }
        else:
            raise RuntimeError(f"重认证落到非预期页面，已中止：{final_url}")

        # 阶段 4：状态机推进（处理可选 MFA challenge → 到达 reset_password_new_password）
        new_password_url = ""
        switch_to_reset = False
        for _ in range(6):
            _check_stop_requested()
            page = step_data.get("page") if isinstance(step_data, dict) else {}
            page = page if isinstance(page, dict) else {}
            page_type = str(page.get("type") or "")
            cont_url = _extract_continue_url(step_data)

            # 无密码添加链路严格校验 auth session 标记；若服务端已存在密码，按 reset_if_exists 决定跳过或切换重设。
            client_sess = step_data.get("oai-client-auth-session") if isinstance(step_data, dict) else None
            if not use_reset_flow and isinstance(client_sess, dict) and client_sess.get("post_login_add_password") is False:
                if reset_if_exists and flow_attempt == 0:
                    logger.info("[设密] 认证会话返回 post_login_add_password=false，切换至纯协议重设密码链路")
                    switch_to_reset = True
                    break
                raise AlreadyHasPasswordError(
                    "服务端认证会话 post_login_add_password=false，拒绝执行密码写入"
                )

            if "/mfa-challenge" in cont_url or page_type == "mfa_challenge":
                factor_id = _extract_factor_id(step_data, cont_url)
                if not factor_id:
                    raise RuntimeError("认证进入 MFA，但响应缺少 factor_id")
                code = _resolve_totp_code(email, totp_secret)
                if not code:
                    raise RuntimeError("账号已开启 2FA/MFA，但本地缺少可用 totp_secret，无法完成设密重认证")
                logger.info("[设密] 检测到 MFA 验证，提交 TOTP 动态码...")
                _mfa_issue_challenge(session, factor_id)
                human_delay("otp_input")
                try:
                    step_data = _mfa_verify(session, factor_id, code)
                except Exception as exc:
                    cooldown_msg = format_sensitive_cooldown_error(getattr(exc, "response", None))
                    if cooldown_msg:
                        raise SensitiveActionCooldownError(cooldown_msg) from exc
                    raise
                referer = f"https://auth.openai.com/mfa-challenge/{factor_id}"
                continue

            if page_type == "reset_password_new_password" or "/reset-password/new-password" in cont_url:
                new_password_url = cont_url or "https://auth.openai.com/reset-password/new-password"
                break

            if "/log-in/password" in cont_url or page_type == "login_password":
                if not use_reset_flow and reset_if_exists and flow_attempt == 0:
                    logger.info("[设密] 认证跳转至 /log-in/password（服务端已有密码），切换至纯协议重设密码链路")
                    switch_to_reset = True
                    break
                raise AlreadyHasPasswordError("认证跳转至密码登录页，说明服务端已有密码，已安全跳过")

            if page_type == "error" or "/error" in cont_url:
                raise PasswordSetupIneligibleError(f"认证流程返回错误页：page_type={page_type}, url={cont_url}")

            raise RuntimeError(
                f"认证后未进入新密码设置页：page_type={page_type or 'unknown'}, continue_url={cont_url or '(empty)'}"
            )

        if switch_to_reset:
            use_reset_flow = True
            continue

        if not new_password_url:
            raise RuntimeError("认证步骤超出上限，未进入新密码设置页")

        # 导航到新密码页面（若不是刚直接落在该页）
        if landing_path != "/reset-password/new-password":
            try:
                _navigate_new_password_page(session, new_password_url, referer=referer)
            except AlreadyHasPasswordError:
                if not use_reset_flow and reset_if_exists and flow_attempt == 0:
                    logger.info("[设密] 新密码页重定向至密码登录页，切换至纯协议重设密码链路")
                    use_reset_flow = True
                    continue
                raise
            human_delay("form")

        # 阶段 5：生成并预写候选密码 → Sentinel password_reset → POST /password/add 或 /password/reset
        new_password = resolve_candidate_password(email, pending_password=pending_password)
        if callable(on_pending_password):
            on_pending_password(new_password)

        try:
            add_data = _submit_password_mutation(session, new_password, use_reset=use_reset_flow)
        except PasswordSetupIneligibleError:
            if not use_reset_flow and reset_if_exists and flow_attempt == 0:
                logger.info("[设密] /password/add 返回 add_password_ineligible，切换至纯协议重设密码链路")
                use_reset_flow = True
                continue
            raise
        except RuntimeError as exc:
            if (
                use_reset_flow
                and getattr(exc, "error_code", "") == "password_already_used"
                and not (_configured_fixed_password() and new_password == _configured_fixed_password())
            ):
                logger.warning("[设密] 重设密码命中 password_already_used，自动生成新随机强密码重试一次")
                new_password = _regenerate_non_colliding_password(email, new_password)
                if callable(on_pending_password):
                    on_pending_password(new_password)
                add_data = _submit_password_mutation(session, new_password, use_reset=True)
            else:
                raise
        break

    logger.info("[设密] /api/accounts/%s 提交成功", "password/reset" if use_reset_flow else "password/add")

    # 服务端已生效：立刻通知上层持久化密码，避免后续回调异常导致密码未落库。
    if callable(on_password_set):
        on_password_set(new_password)

    # 阶段 6：best-effort 跟随 OAuth 回调刷新 AT（失败不影响设密成功）
    fresh_token: str | None = None
    session_info: dict[str, Any] | None = None
    session_refreshed = False
    post_continue = _extract_continue_url(add_data)
    if post_continue:
        try:
            cb_final = follow_oauth_callback(
                session,
                post_continue,
                referer="https://auth.openai.com/reset-password/new-password",
            )
            if urlparse(cb_final).hostname == "chatgpt.com":
                info = fetch_session(session)
                tok = str((info or {}).get("accessToken") or "").strip()
                if tok:
                    fresh_token = tok
                    session_info = info
                    session_refreshed = True
                    logger.info("[设密] 已顺带刷新最新 accessToken")
        except StopRequested:
            raise
        except Exception as exc:
            logger.warning(
                "[设密] 密码已设置成功，但后续 OAuth 回调/刷新 AT 失败（不影响结果）：%s: %s",
                type(exc).__name__, str(exc)[:200],
            )

    return {
        "ok": True,
        "password": new_password,
        "password_reset": use_reset_flow,
        "mode": "reset" if use_reset_flow else "add",
        "access_token": fresh_token,
        "session": session_info,
        "session_refreshed": session_refreshed,
        "eligibility": eligibility,
    }
