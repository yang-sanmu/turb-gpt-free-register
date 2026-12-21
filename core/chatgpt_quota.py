# -*- coding: utf-8 -*-
"""ChatGPT 账号限额类型查询（GET /backend-api/wham/usage）。

独立于套餐查询（core/chatgpt_plan.py）：
- 仅走通用代理池（PROXY_POOL + 可选 PROXY_POOL_UPSTREAM_PROXY），不读取套餐/Agent 专用代理配置。
- 解析 rate_limit.primary_window / secondary_window，归类为三种常见限额方式：
  5小时+周限（5h_weekly）、周限（weekly）、5周限（5w），并保留原始窗口与用量信息。
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from core.chatgpt_plan import (
    _clear_plan_circuit,
    _mask_proxy,
    _retry_wait_seconds,
    _retryable_plan_error,
    _warm_plan_session,
    normalize_token,
    now_iso,
    token_claims,
)
from core.proxy_chain import open_proxy_pool_proxy
from core.session import BrowserSession, close_browser_session

logger = logging.getLogger(__name__)

WHAM_USAGE_PATH = "/backend-api/wham/usage"
WHAM_USAGE_URL = f"https://chatgpt.com{WHAM_USAGE_PATH}"
WHAM_USAGE_REFERER = "https://chatgpt.com/codex/settings/usage"

# 常见时间窗口容差范围（秒）：
# - 5 小时：18000s（容差 4h ~ 6h）
# - 1 周（7 天）：604800s（容差 6d ~ 8d）
# - 5 周 / 月度大周期：实测免费账号返回 2592000s（30 天），部分批次可能为 3024000s（35 天 / 5 周），
#   统一把 >= 21 天（1814400s）归类为 5周限。
_FIVE_HOUR_RANGE = (14400, 21600)
_WEEKLY_RANGE = (518400, 691200)
_FIVE_WEEK_MIN_SECONDS = 1814400


def _to_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_number_or_none(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return int(num) if num.is_integer() else round(num, 2)


def _is_5h_window(seconds: int | None) -> bool:
    return seconds is not None and _FIVE_HOUR_RANGE[0] <= seconds <= _FIVE_HOUR_RANGE[1]


def _is_weekly_window(seconds: int | None) -> bool:
    return seconds is not None and _WEEKLY_RANGE[0] <= seconds <= _WEEKLY_RANGE[1]


def _is_5w_window(seconds: int | None) -> bool:
    return seconds is not None and seconds >= _FIVE_WEEK_MIN_SECONDS


def format_window_duration(seconds: int | None) -> str:
    """将窗口秒数格式化为易读中文描述。"""
    if seconds is None or seconds <= 0:
        return "未知"
    if _is_5h_window(seconds):
        hours = round(seconds / 3600)
        return f"{hours}小时"
    if _is_weekly_window(seconds):
        return "7天(周)"
    if seconds == 2592000:
        return "30天/5周"
    if seconds == 3024000:
        return "35天/5周"
    if seconds >= _FIVE_WEEK_MIN_SECONDS:
        days = round(seconds / 86400)
        return f"{days}天/5周"
    if seconds % 86400 == 0:
        return f"{seconds // 86400}天"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}小时"
    if seconds % 60 == 0:
        return f"{seconds // 60}分钟"
    return f"{seconds}秒"


def classify_quota_type(
    primary_seconds: int | None,
    secondary_seconds: int | None,
) -> tuple[str, str]:
    """根据主/次限流窗口秒数判定限额类型。

    返回 (quota_type, quota_type_label)：
    - ("5h_weekly", "5小时+周限")
    - ("weekly", "周限")
    - ("5w", "5周限")
    - 其他非常规窗口兜底返回可读描述，避免误判。
    """
    p = primary_seconds if primary_seconds and primary_seconds > 0 else None
    s = secondary_seconds if secondary_seconds and secondary_seconds > 0 else None

    if p is not None and s is not None:
        if (_is_5h_window(p) and _is_weekly_window(s)) or (_is_weekly_window(p) and _is_5h_window(s)):
            return "5h_weekly", "5小时+周限"
        if _is_5w_window(p) and _is_5w_window(s):
            return "5w", "5周限"
        return "custom", f"{format_window_duration(p)}+{format_window_duration(s)}"

    single = p if p is not None else s
    if single is not None:
        if _is_weekly_window(single):
            return "weekly", "周限"
        if _is_5w_window(single):
            return "5w", "5周限"
        if _is_5h_window(single):
            return "5h", "仅5小时"
        return "custom", format_window_duration(single)

    return "unknown", "未知限额"


def _format_reset_ts(ts: int | None) -> str:
    if ts is None or ts <= 0:
        return ""
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _window_detail_text(prefix: str, window: dict | None) -> str:
    if not isinstance(window, dict):
        return ""
    sec = _to_int_or_none(window.get("limit_window_seconds"))
    if sec is None or sec <= 0:
        return ""
    used = _to_number_or_none(window.get("used_percent"))
    reset_at = _to_int_or_none(window.get("reset_at"))
    parts = [format_window_duration(sec)]
    if used is not None:
        parts.append(f"已用{used}%")
    reset_str = _format_reset_ts(reset_at)
    if reset_str:
        parts.append(f"重置 {reset_str}")
    return f"{prefix}: {' / '.join(parts)}"


def resolve_quota_check_route(explicit_proxy: Optional[str] = None) -> dict:
    """解析查限额网络路径：只走通用 PROXY_POOL（+ 可选 PROXY_POOL_UPSTREAM_PROXY），
    明确不读取 PLAN_CHECK_PROXY / PLAN_CHECK_PROXY_MODE / PLAN_CHECK_UPSTREAM_PROXY。
    """
    if explicit_proxy is not None:
        selected = str(explicit_proxy or "").strip()
        return {
            "proxy": selected,
            "upstream_proxy": "",
            "proxy_mode": "request",
            "network_route": "proxy" if selected else "direct",
            "proxy_used": _mask_proxy(selected) or None,
            "upstream_proxy_used": None,
        }

    from config import proxy as proxy_cfg

    selected = str(proxy_cfg.pick_proxy() or "").strip()
    if not selected:
        return {
            "proxy": "",
            "upstream_proxy": "",
            "proxy_mode": "proxy_pool",
            "network_route": "direct",
            "proxy_used": None,
            "upstream_proxy_used": None,
        }
    upstream = str(getattr(proxy_cfg, "PROXY_POOL_UPSTREAM_PROXY", "") or "").strip()
    return {
        "proxy": selected,
        "upstream_proxy": upstream,
        "proxy_mode": "proxy_pool",
        "network_route": "proxy_chain" if upstream else "proxy",
        "proxy_used": _mask_proxy(selected),
        "upstream_proxy_used": _mask_proxy(upstream) or None,
    }


def _quota_headers(env: BrowserSession, token: str, claims: dict | None = None) -> dict[str, str]:
    headers = env.get_chatgpt_headers(referer=WHAM_USAGE_REFERER)
    headers.pop("content-type", None)
    headers.update({
        "authorization": f"Bearer {normalize_token(token)}",
        "x-openai-target-path": WHAM_USAGE_PATH,
        "x-openai-target-route": WHAM_USAGE_PATH,
    })
    account_id = str((claims or {}).get("account_id") or "").strip()
    if account_id:
        headers["chatgpt-account-id"] = account_id
    return headers


def parse_wham_usage(data: dict, *, token: str = "") -> dict:
    """解析 /backend-api/wham/usage 响应，提取套餐类型与限额窗口类型。"""
    if not isinstance(data, dict):
        raise ValueError("响应不是 JSON 对象")
    claims = token_claims(token) if token else {}

    rate_limit = data.get("rate_limit")
    if rate_limit is not None and not isinstance(rate_limit, dict):
        raise ValueError("响应 rate_limit 字段格式无效")
    rate_limit = rate_limit or {}

    primary = rate_limit.get("primary_window")
    secondary = rate_limit.get("secondary_window")
    primary = primary if isinstance(primary, dict) else None
    secondary = secondary if isinstance(secondary, dict) else None

    primary_sec = _to_int_or_none(primary.get("limit_window_seconds")) if primary else None
    secondary_sec = _to_int_or_none(secondary.get("limit_window_seconds")) if secondary else None
    quota_type, quota_type_label = classify_quota_type(primary_sec, secondary_sec)

    plan_type = str(data.get("plan_type") or claims.get("claim_plan_type") or "").strip()

    summary_parts = [
        _window_detail_text("主窗口", primary),
        _window_detail_text("次窗口", secondary),
    ]
    window_summary = "；".join(p for p in summary_parts if p)

    result = {
        "ok": True,
        "checked_at": now_iso(),
        "account_id": data.get("account_id") or claims.get("account_id"),
        "quota_plan_type": plan_type,
        "quota_type": quota_type,
        "quota_type_label": quota_type_label,
        "quota_allowed": rate_limit.get("allowed") if "allowed" in rate_limit else None,
        "quota_limit_reached": bool(rate_limit.get("limit_reached")),
        "quota_primary_window_seconds": primary_sec,
        "quota_primary_used_percent": _to_number_or_none(primary.get("used_percent")) if primary else None,
        "quota_primary_reset_after_seconds": _to_int_or_none(primary.get("reset_after_seconds")) if primary else None,
        "quota_primary_reset_at": _to_int_or_none(primary.get("reset_at")) if primary else None,
        "quota_secondary_window_seconds": secondary_sec,
        "quota_secondary_used_percent": _to_number_or_none(secondary.get("used_percent")) if secondary else None,
        "quota_secondary_reset_after_seconds": _to_int_or_none(secondary.get("reset_after_seconds")) if secondary else None,
        "quota_secondary_reset_at": _to_int_or_none(secondary.get("reset_at")) if secondary else None,
        "quota_window_summary": window_summary,
    }
    result.update({k: v for k, v in claims.items() if k != "payload" and v is not None})
    return result


def check_account_quota(
    token: str,
    *,
    proxy: Optional[str] = None,
    timeout: float = 15.0,
    max_attempts: int = 3,
    retry_delay: float = 1.5,
    session: Any = None,
) -> dict:
    """查询单个账号的限额类型（独立调用时仅使用通用代理池 PROXY_POOL；传入 session 时复用查活会话）。"""
    token = normalize_token(token)
    if not token:
        return {"ok": False, "checked_at": now_iso(), "http_status": None, "error": "token 为空", "retryable": False}

    claims = token_claims(token)
    if claims.get("token_expired") is True:
        return {
            "ok": False,
            "checked_at": now_iso(),
            "http_status": None,
            "error": "AT已过期/失效，请先查活刷新 AT",
            "needs_live_check": True,
            "retryable": False,
            **{k: v for k, v in claims.items() if k != "payload"},
        }

    timeout_seconds = max(1.0, min(60.0, float(timeout or 15.0)))
    attempts = max(1, min(4, int(max_attempts or 1)))
    base_delay = max(0.0, min(30.0, float(retry_delay or 0.0)))

    try:
        if session is None:
            route = resolve_quota_check_route(proxy)
        else:
            session_proxy = str(getattr(session, "proxy", "") or "").strip()
            route = {
                "proxy": session_proxy,
                "upstream_proxy": "",
                "proxy_used": _mask_proxy(session_proxy) or None,
                "network_route": "proxy" if session_proxy else "direct",
                "proxy_mode": "live_session",
            }
    except Exception as exc:
        return {
            "ok": False,
            "checked_at": now_iso(),
            "http_status": None,
            "error": f"查限额代理配置错误: {exc}",
            "retryable": False,
            **{k: v for k, v in claims.items() if k != "payload"},
        }
    route_meta = {k: v for k, v in route.items() if k not in {"proxy", "upstream_proxy"}}

    identity = str(claims.get("email") or claims.get("account_id") or token[:32]).lower()
    task_seed = f"quota-check:{identity}:{uuid.uuid4()}"
    env: BrowserSession | None = session
    owns_session = session is None
    relay = None
    last_result: dict | None = None

    try:
        if owns_session:
            if proxy is not None:
                effective_proxy = route["proxy"]
            else:
                effective_proxy, relay = open_proxy_pool_proxy(route["proxy"], timeout=timeout_seconds)

            env = BrowserSession(
                proxy=effective_proxy,
                detect_exit_geo=True,
                fingerprint_seed=task_seed,
            )
            logger.info(
                "[Quota] 查询会话：route=%s proxy=%s device_id=%s",
                route_meta.get("network_route") or "direct",
                route_meta.get("proxy_used") or "direct",
                str(env.device_id)[:12] + "...",
            )
            _warm_plan_session(env)

        for attempt in range(1, attempts + 1):
            resp = None
            try:
                resp = env.get(
                    WHAM_USAGE_URL,
                    headers=_quota_headers(env, token, claims),
                    allow_redirects=False,
                    timeout=timeout_seconds,
                )
                response_text = resp.text or ""
                http_status = int(resp.status_code)
                if not (200 <= http_status < 300):
                    is_auth_expired = http_status == 401
                    last_result = {
                        "ok": False,
                        "checked_at": now_iso(),
                        "http_status": http_status,
                        "error": "AT已过期/失效，请先查活刷新 AT" if is_auth_expired else f"HTTP {http_status}",
                        "response_preview": response_text[:500],
                        "retryable": _retryable_plan_error(http_status),
                        "token_expired": True if is_auth_expired else claims.get("token_expired"),
                        "needs_live_check": True if is_auth_expired else False,
                    }
                else:
                    try:
                        data: Any = resp.json()
                    except Exception:
                        data = json.loads(response_text) if response_text.strip().startswith(("{", "[")) else None
                    if not isinstance(data, dict):
                        last_result = {
                            "ok": False,
                            "checked_at": now_iso(),
                            "http_status": http_status,
                            "error": "响应不是 JSON 对象",
                            "response_preview": response_text[:500],
                            "retryable": True,
                        }
                    else:
                        parsed = parse_wham_usage(data, token=token)
                        parsed["http_status"] = http_status
                        parsed["attempt_count"] = attempt
                        parsed["max_attempts"] = attempts
                        parsed["request_timeout"] = timeout_seconds
                        parsed["retryable"] = False
                        parsed.update(route_meta)
                        return parsed
            except Exception as exc:
                logger.debug("[Quota] 查询异常: %s: %s", type(exc).__name__, exc, exc_info=True)
                last_result = {
                    "ok": False,
                    "checked_at": now_iso(),
                    "http_status": int(resp.status_code) if resp is not None and getattr(resp, "status_code", None) else None,
                    "error": f"{type(exc).__name__}: {exc}",
                    "retryable": True,
                }

            last_result = last_result or {"ok": False, "checked_at": now_iso(), "error": "未知错误", "retryable": True}
            last_result.update({
                "attempt_count": attempt,
                "max_attempts": attempts,
                "request_timeout": timeout_seconds,
                **route_meta,
                **{k: v for k, v in claims.items() if k != "payload"},
            })
            if not last_result.get("retryable") or attempt >= attempts:
                return last_result

            _clear_plan_circuit(env)
            wait_seconds = _retry_wait_seconds(resp, base_delay, attempt)
            logger.warning(
                "[Quota] 查限额临时失败，第 %s/%s 次，%.1fs 后重试: %s",
                attempt,
                attempts,
                wait_seconds,
                last_result.get("error"),
            )
            if wait_seconds > 0:
                time.sleep(wait_seconds)
    except Exception as exc:
        logger.debug("[Quota] 会话初始化失败: %s: %s", type(exc).__name__, exc, exc_info=True)
        return {
            "ok": False,
            "checked_at": now_iso(),
            "http_status": None,
            "error": f"{type(exc).__name__}: {exc}",
            "retryable": True,
            "attempt_count": 0,
            "max_attempts": attempts,
            "request_timeout": timeout_seconds,
            **route_meta,
            **{k: v for k, v in claims.items() if k != "payload"},
        }
    finally:
        if owns_session and env is not None:
            try:
                close_browser_session(env)
            except Exception:
                pass
        if relay is not None:
            try:
                relay.close()
            except Exception:
                logger.warning("[Quota] 代理中继关闭失败", exc_info=True)

    return last_result or {
        "ok": False,
        "checked_at": now_iso(),
        "http_status": None,
        "error": "查限额未执行",
        "retryable": False,
        **route_meta,
        **{k: v for k, v in claims.items() if k != "payload"},
    }
