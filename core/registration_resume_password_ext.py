# -*- coding: utf-8 -*-
"""继续注册（registration_resume）防无密码/防假密码源头保护扩展（独立模块，最小化上游改动）。

双层防护：
1. 前置分流修正（`should_keep_resume_password_signup`）：
   当继续注册落到 `/email-verification` 且服务端 `oai-client-auth-session` 明确显示
   `email_verification_mode == "passwordless_signup"`（服务端无待验证密码会话）时，
   保持 `signup_kind="new"` 走 `/create-account/password` + `user/register` 并复用已保存密码，
   避免直接进入无密码建号路径。
2. 后置远端核验与自动补设（`ensure_resumed_account_password`）：
   当本次注册未经过 `user/register`（如落到 `passwordless_login` → `about_you` → `create_account`）时，
   拿到 `access_token` 后立刻只读核验 `change_password/eligibility` 与 `add_password/eligibility`：
   - 服务端确认已有密码（`change_eligible=True`）：直接放行；
   - 服务端确认无密码（`change_eligible=False`，或 `change_eligible is None and add_eligible=True`，
     或回退命中 `passwordless_signup` 建号）：
     优先在当前会话内复用原 14 位已保存密码调用 `setup_account_password(..., reset_if_exists=False)` 原地补设；
   - 若自动补设失败或服务端不支持添加：严格禁止把本地残留“假密码”写回 `registration_password`，
     原子清空本地 `registration_password` 并将原候选密码保留至 `pending_set_password`，
     便于后续通过「设密码 / 一键设密码」按原密码一键补设。
"""
from __future__ import annotations

import base64
import json
import logging
from datetime import datetime
from typing import Any
from urllib.parse import unquote, urlparse

from config import email as _email_cfg
from core import db
from core.cookie_scope import cookies_for_url
from core.email_provider import resolve_email_source
from core.openai_auth import AccountUnusableError, _check_stop_requested
from core.password_setup import (
    AlreadyHasPasswordError,
    _clear_circuit,
    check_password_eligibility,
    setup_account_password,
)
from core.protocol_registration import email_verification_mode, saved_registration_password, step_info

logger = logging.getLogger(__name__)
_AUTH_DEFAULT_SCOPE_URL = "https://auth.openai.com/email-verification"


def _iter_json_segments(raw: Any) -> list[dict[str, Any]]:
    """从单段 base64 JSON 或 JWT（header.payload.sig）提取所有有效 JSON 对象段。"""
    if not isinstance(raw, str):
        return []
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return []
    if "%" in cleaned:
        cleaned = unquote(cleaned).strip().strip('"').strip("'")

    dicts: list[dict[str, Any]] = []
    for segment in cleaned.split(".")[:2]:
        if not segment:
            continue
        try:
            padded = segment + "=" * (-len(segment) % 4)
            parsed = json.loads(base64.urlsafe_b64decode(padded))
        except (ValueError, UnicodeError):
            continue
        if isinstance(parsed, dict) and parsed:
            dicts.append(parsed)
    return dicts


def _cookie_scope_url(step_data: dict[str, Any] | None) -> str:
    """选择能同时匹配 `/` 与 `/email-verification` 路径的 auth.openai.com 作用域 URL。"""
    if isinstance(step_data, dict):
        try:
            _, url = step_info(step_data)
            if url and urlparse(url).hostname == "auth.openai.com":
                return url
        except Exception:
            pass
    return _AUTH_DEFAULT_SCOPE_URL


def _decode_auth_session_cookie_payloads(session, *, scope_url: str = _AUTH_DEFAULT_SCOPE_URL) -> list[dict[str, Any]]:
    """安全解码 auth.openai.com 域下 `oai-client-auth-session` Cookie 中的全部 JSON 段。"""
    jar = getattr(getattr(session, "session", None), "cookies", None)
    if jar is None:
        return []
    try:
        source = cookies_for_url(jar, scope_url)
        raw_values = [c.value for c in source if getattr(c, "name", None) == "oai-client-auth-session"]
    except (AttributeError, TypeError):
        return []

    payloads: list[dict[str, Any]] = []
    for raw in raw_values:
        payloads.extend(_iter_json_segments(raw))
    return payloads


def extract_email_verification_mode(session=None, step_data: dict[str, Any] | None = None) -> str:
    """从响应体或 `oai-client-auth-session` Cookie 提取 `email_verification_mode`。"""
    if isinstance(step_data, dict):
        mode = email_verification_mode(step_data)
        if mode:
            return mode
        client_sess = step_data.get("oai-client-auth-session")
        if isinstance(client_sess, dict):
            raw_mode = client_sess.get("email_verification_mode")
            if isinstance(raw_mode, str) and raw_mode.strip():
                return raw_mode.strip()
        elif isinstance(client_sess, str) and client_sess.strip():
            for parsed in _iter_json_segments(client_sess):
                raw_mode = parsed.get("email_verification_mode")
                if isinstance(raw_mode, str) and raw_mode.strip():
                    return raw_mode.strip()

    if session is not None:
        scope_url = _cookie_scope_url(step_data)
        for payload in _decode_auth_session_cookie_payloads(session, scope_url=scope_url):
            raw_mode = payload.get("email_verification_mode")
            if isinstance(raw_mode, str) and raw_mode.strip():
                return raw_mode.strip()
    return ""


def should_keep_resume_password_signup(session, initial_step: dict[str, Any] | None) -> bool:
    """
    判断继续注册落到 `/email-verification` 时是否应保持密码注册分支（`signup_kind="new"`）。

    仅当服务端明确处于 `passwordless_signup` 时返回 True：说明远端不存在待验证的密码注册会话，
    继续沿 `existing_otp` 走会建出纯无密码账号；此时切回 `/create-account/password` 并复用已保存密码即可一次建成带密码账号。
    """
    mode = extract_email_verification_mode(session, initial_step)
    if mode == "passwordless_signup":
        logger.info(
            "[注册分流] 继续注册检测到服务端 email_verification_mode=passwordless_signup，"
            "保持密码注册分支并复用已保存密码"
        )
        return True
    return False


def _is_real_http_status(value: Any) -> bool:
    return type(value) is int and 100 <= value <= 599


def _check_eligibility_with_retry(session, access_token: str) -> dict[str, Any]:
    """调用只读资格接口；仅在真实 5xx/传输异常时重试一次，避免对 Mock 会话产生额外噪音。"""
    token = str(access_token or "").strip()
    if not token:
        return {
            "checked": False,
            "change_eligible": None,
            "add_eligible": None,
            "change_status": None,
            "add_status": None,
        }
    _check_stop_requested()
    result = check_password_eligibility(session, token)
    if result.get("checked"):
        return result
    change_status = result.get("change_status")
    # 401/403 明确拒绝或非真实 HTTP 状态（如单测 MagicMock 返回值 1）不重试。
    if change_status in (401, 403) or (change_status is not None and not _is_real_http_status(change_status)):
        return result
    if change_status is None or change_status >= 500:
        _check_stop_requested()
        return check_password_eligibility(session, token)
    return result


def _parse_extra_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return {}


def _mark_repaired_checkpoint_password(email: str, password: str) -> bool:
    """
    原地补设密码在 OpenAI 服务端确认生效后，立即把真实密码持久化到账号检查点，
    并清理残留的 `pending_set_password` / `password_setup_status=failed`，
    避免后续阶段中断（如手动停止）导致已生效密码未落库。
    """
    addr = str(email or "").strip()
    clean_pw = str(password or "").strip()
    if not addr or not clean_pw:
        return False
    try:
        acc = db.get_account_by_email(addr)
    except Exception:
        return False
    if not isinstance(acc, dict) or not acc.get("id"):
        return False
    acc_id = int(acc["id"])
    now = datetime.now().isoformat(timespec="seconds")
    try:
        with db._LOCK, db._account_for_update(acc_id) as row:
            if row is None:
                return False
            extra = _parse_extra_dict(row.get("extra_json"))
            extra["registration_password"] = clean_pw
            extra.pop("pending_set_password", None)
            row["extra_json"] = json.dumps(extra, ensure_ascii=False)
            if "registration_password" in row:
                row["registration_password"] = clean_pw
            row["password_setup_status"] = "success"
            row["password_setup_ok"] = True
            row["password_setup_error"] = ""
            row["password_setup_message"] = "继续注册已自动补设密码"
            row["password_setup_completed_at"] = now
            row["copy_line"] = db._account_line(row)
            row["updated_at"] = now
            return True
    except Exception as exc:
        logger.warning("[继续注册][补设密码] 写入补设密码检查点失败（将由阶段8最终保存）：%s", exc)
        return False


def clear_unconfirmed_checkpoint_password(
    email: str,
    *,
    pending_password: str | None = None,
    reason: str = "",
) -> bool:
    """
    当 OpenAI 远端已确认无密码且自动补设未完成时，清空本地 checkpoint 中残留的假密码，
    并将原候选密码转存到 `pending_set_password`，避免后续落库或交付误以为已有密码。
    """
    addr = str(email or "").strip()
    if not addr:
        return False
    try:
        acc = db.get_account_by_email(addr)
    except Exception:
        return False
    if not isinstance(acc, dict) or not acc.get("id"):
        return False
    acc_id = int(acc["id"])
    now = datetime.now().isoformat(timespec="seconds")
    err_msg = str(reason or "继续注册完成但 OpenAI 远端无密码，请点击「设密码 / 一键设密码」补设")[:1000]
    pending = str(pending_password or "").strip()
    try:
        with db._LOCK, db._account_for_update(acc_id) as row:
            if row is None:
                return False
            extra = _parse_extra_dict(row.get("extra_json"))
            extra["registration_password"] = ""
            if pending:
                extra["pending_set_password"] = pending
            row["extra_json"] = json.dumps(extra, ensure_ascii=False)
            if "registration_password" in row:
                row["registration_password"] = ""
            row["password_setup_status"] = "failed"
            row["password_setup_ok"] = False
            row["password_setup_error"] = err_msg
            row["password_setup_message"] = err_msg
            row["password_setup_completed_at"] = now
            row["copy_line"] = db._account_line(row)
            row["updated_at"] = now
            return True
    except Exception as exc:
        logger.warning("[继续注册][密码核验] 清理本地假密码检查点失败（将继续以空密码覆盖保存）：%s", exc)
        return False


def _resolve_totp_secret(session, email: str) -> str | None:
    sec = getattr(session, "_registration_totp_secret", None)
    if isinstance(sec, str) and sec.strip():
        return sec.strip()
    try:
        acc = db.get_account_by_email(email) or {}
        raw = acc.get("totp_secret")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    except Exception:
        pass
    return None


def _apply_refreshed_session(
    session,
    *,
    email: str,
    session_info: dict[str, Any],
    access_token: str,
    repaired: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    new_tok = str(repaired.get("access_token") or "").strip()
    new_info = repaired.get("session")
    if not new_tok or not isinstance(new_info, dict):
        return session_info, access_token
    user = new_info.get("user")
    refreshed_email = user.get("email") if isinstance(user, dict) else None
    if refreshed_email and str(refreshed_email).strip().casefold() != email.strip().casefold():
        logger.warning("[继续注册][补设密码] 刷新会话邮箱不匹配，忽略刷新结果并保留原会话")
        return session_info, access_token
    session._latest_authenticated_session = new_info
    return new_info, new_tok


def ensure_resumed_account_password(
    session,
    *,
    email: str,
    access_token: str,
    session_info: dict[str, Any],
    registration_password: str | None,
    validate_result: dict[str, Any] | None = None,
    did_create_account: bool = False,
) -> dict[str, Any]:
    """
    未经过 `user/register` 的继续注册/补登完成后，核验 OpenAI 远端真实密码状态；
    若远端无密码则尝试原地纯协议补设原密码，失败时绝不把假密码写回数据库。
    """
    from core.registration_service import StopRequested

    _check_stop_requested()
    addr = str(email or "").strip()
    candidate_password = str(registration_password or "").strip()
    if not candidate_password and addr:
        try:
            candidate_password = str(saved_registration_password(addr) or "").strip()
        except Exception:
            candidate_password = ""

    eligibility = _check_eligibility_with_retry(session, access_token)
    checked = bool(eligibility.get("checked"))
    change_eligible = eligibility.get("change_eligible")
    add_eligible = eligibility.get("add_eligible")

    ev_mode = extract_email_verification_mode(session, validate_result)
    confirmed_passwordless_by_api = checked and (
        (change_eligible is False) or (change_eligible is None and add_eligible is True)
    )
    confirmed_passwordless_by_flow = (
        (change_eligible is None) and bool(did_create_account) and (ev_mode == "passwordless_signup")
    )

    if checked and change_eligible is True:
        logger.info("[继续注册][密码核验] OpenAI 服务端已确认该账号存在密码（change_eligible=true）：%s", addr)
        return {
            "password": registration_password,
            "password_confirmed_absent": False,
            "repaired": False,
            "session_info": session_info,
            "access_token": access_token,
            "extra_patch": {},
            "eligibility": eligibility,
        }

    if not confirmed_passwordless_by_api and not confirmed_passwordless_by_flow:
        # 资格接口未返回有效无密码信号（如网络暂不可达或离线单测），且无 passwordless_signup 建号证据，保持原行为。
        return {
            "password": registration_password,
            "password_confirmed_absent": False,
            "repaired": False,
            "session_info": session_info,
            "access_token": access_token,
            "extra_patch": {},
            "eligibility": eligibility,
        }

    # 服务端已明确该账号无密码（change_eligible=False / add_eligible=True / passwordless_signup 建号）
    can_try_add = (add_eligible is not False) and bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False))
    failure_reason = ""
    attempted_password = candidate_password
    persisted_password = ""

    def _persist_repaired(clean_pw: str) -> None:
        nonlocal persisted_password
        if not clean_pw or clean_pw == persisted_password:
            return
        try:
            session._registration_password = clean_pw
        except Exception:
            pass
        if clean_pw != candidate_password:
            try:
                from core.password_setup_service import _sync_registration_password_table
                _sync_registration_password_table(addr, clean_pw)
            except Exception:
                pass
        _mark_repaired_checkpoint_password(addr, clean_pw)
        persisted_password = clean_pw

    if add_eligible is False:
        failure_reason = "继续注册完成但 OpenAI 远端无密码且不支持添加密码（add_password/eligibility=false）"
        logger.warning("[继续注册][密码核验] %s：%s", failure_reason, addr)
    elif not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False)):
        failure_reason = "继续注册完成但 OpenAI 远端无密码，因未开启 USE_EMAIL_SERVICE 无法自动补设，请手动「设密码」"
        logger.warning("[继续注册][密码核验] %s：%s", failure_reason, addr)
    elif can_try_add:
        logger.warning(
            "[继续注册][补设密码] 检测到远端无密码（change_eligible=%s, add_eligible=%s, ev_mode=%s），"
            "尝试在当前会话内纯协议补设已保存密码：%s",
            change_eligible, add_eligible, ev_mode or "-", addr,
        )
        try:
            email_source = resolve_email_source(addr)
        except Exception:
            email_source = None
        totp_secret = _resolve_totp_secret(session, addr)

        def _on_pending(pwd: str) -> None:
            nonlocal attempted_password
            if isinstance(pwd, str) and pwd.strip():
                attempted_password = pwd.strip()

        def _on_set(pwd: str) -> None:
            clean = str(pwd or "").strip()
            if clean:
                _persist_repaired(clean)

        try:
            repaired = setup_account_password(
                session,
                addr,
                access_token=access_token,
                email_source=email_source,
                totp_secret=totp_secret,
                pending_password=candidate_password or None,
                reset_if_exists=False,
                on_pending_password=_on_pending,
                on_password_set=_on_set,
            )
            _clear_circuit(session)
            real_password = str(repaired.get("password") or "").strip()
            if real_password:
                _persist_repaired(real_password)
                new_info, new_tok = _apply_refreshed_session(
                    session,
                    email=addr,
                    session_info=session_info,
                    access_token=access_token,
                    repaired=repaired,
                )
                logger.info(
                    "[继续注册][补设密码] 已成功纯协议补设密码（refreshed_at=%s）：%s",
                    bool(repaired.get("session_refreshed")), addr,
                )
                return {
                    "password": real_password,
                    "password_confirmed_absent": False,
                    "repaired": True,
                    "session_info": new_info,
                    "access_token": new_tok,
                    "extra_patch": {"pending_set_password": None},
                    "eligibility": eligibility,
                }
            failure_reason = "继续注册自动补设密码未返回有效密码，已清空本地假密码，请用「设密码 / 一键设密码」补设"
        except (StopRequested, AccountUnusableError):
            raise
        except AlreadyHasPasswordError:
            logger.info("[继续注册][补设密码] 补设阶段服务端确认账号已存在密码，保留已保存密码：%s", addr)
            _clear_circuit(session)
            return {
                "password": registration_password,
                "password_confirmed_absent": False,
                "repaired": False,
                "session_info": session_info,
                "access_token": access_token,
                "extra_patch": {},
                "eligibility": eligibility,
            }
        except Exception as exc:
            _clear_circuit(session)
            failure_reason = (
                f"继续注册完成但 OpenAI 远端无密码，自动补设失败（{type(exc).__name__}: {str(exc)[:220]}），"
                "已清空本地假密码，请点击「设密码 / 一键设密码」补设"
            )
            logger.warning("[继续注册][补设密码] %s：%s", failure_reason, addr)

    # 明确远端无密码且补设未成功：严禁写入假密码，清空检查点残留并保留候选密码供一键设密码复用。
    try:
        session._registration_password = None
    except Exception:
        pass
    clear_unconfirmed_checkpoint_password(
        addr,
        pending_password=attempted_password or None,
        reason=failure_reason,
    )
    extra_patch: dict[str, Any] = {}
    if attempted_password:
        extra_patch["pending_set_password"] = attempted_password
    return {
        "password": "",
        "password_confirmed_absent": True,
        "repaired": False,
        "session_info": session_info,
        "access_token": access_token,
        "extra_patch": extra_patch,
        "eligibility": eligibility,
    }
