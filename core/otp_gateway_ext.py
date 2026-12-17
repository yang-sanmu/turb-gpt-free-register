# -*- coding: utf-8 -*-
"""CloudMail OTP Gateway 签名链接生成与范围筛选扩展服务（独立模块，零侵入上游核心逻辑）。

安全边界：
1. HMAC-SHA256 签名算法与 cloudmail-otp-gateway/src/auth.js 逐字节一致；
2. SIGNING_SECRET 只在后端读取与计算，绝不通过任何接口返回给前端；
3. 强制校验邮箱格式、域名白名单（默认继承 CLOUDMAIL_DOMAINS + iCloud）、
   并自动屏蔽 CLOUDMAIL_ADMIN_EMAIL 与 icloud-* 转发母箱，避免串码或误签非托管邮箱；
4. 支持按勾选账号 / 当前筛选范围（含归档、套餐、Codex、2FA、日期、支付日期、邮箱后缀、提链状态）/
   当前归档范围全部（未归档 / 已归档 / 全部）精准预览与一键批量签发。
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import requests

from config import email as _email_cfg
from config import otp_gateway as _gw_cfg
from core import db

_ICLOUD_DOMAINS = frozenset({"icloud.com", "me.com", "mac.com"})
_LOCAL_RE = re.compile(r"^[a-z0-9._+-]+$")
_DOMAIN_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,24}$")
_ALLOWED_FILTER_KEYS = frozenset({
    "q",
    "plan",
    "codex_status",
    "totp_status",
    "date_from",
    "date_to",
    "paid_from",
    "paid_to",
    "email_suffix",
    "extract_link_status",
})
_VALID_EXPORT_FORMATS = frozenset({"email_url", "url_only", "delivery", "login_with_otp"})
_MAX_BATCH_ACCOUNTS = 10000
_MIN_TTL_SECONDS = 60


class OtpGatewayError(ValueError):
    """OTP 接码网关配置错误或参数校验失败。"""


def normalize_email(raw: Any) -> str:
    return str(raw or "").strip().lower()


def is_valid_email_format(email: str) -> bool:
    normalized = normalize_email(email)
    if not normalized or len(normalized) > 254:
        return False
    if normalized.count("@") != 1:
        return False
    local, domain = normalized.split("@", 1)
    if not local or len(local) > 64 or not domain or len(domain) > 253:
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if local.startswith("+") or local.endswith("+"):
        return False
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        return False
    if domain.startswith("-") or domain.endswith("-"):
        return False
    return bool(_LOCAL_RE.match(local) and _DOMAIN_RE.match(domain))


def _split_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = re.split(r"[\r\n,;]+", raw)
    else:
        try:
            items = list(raw)
        except TypeError:
            items = [raw]
    out: list[str] = []
    for item in items:
        text = str(item or "").strip().lower()
        if text and text not in out:
            out.append(text)
    return out


def _normalize_domains(raw: Any) -> list[str]:
    out: list[str] = []
    for item in _split_list(raw):
        d = item.lstrip("@").strip()
        if d and ("." in d or d == "*") and " " not in d and d not in out:
            out.append(d)
    return out


def _matches_wildcard(value: str, pattern: str) -> bool:
    v = str(value or "").strip().lower()
    p = str(pattern or "").strip().lower()
    if not v or not p:
        return False
    if "*" not in p and "%" not in p:
        return v == p
    parts = [re.escape(part) for part in re.split(r"[*%]", p)]
    return re.match("^" + ".*".join(parts) + "$", v) is not None


def validate_base_url(raw: str) -> str:
    """校验并规范化接码网关根地址（仅允许 http/https，禁止空白、凭据、query 与 fragment）。"""
    text = str(raw or "").strip().rstrip("/")
    if not text:
        raise OtpGatewayError("接码网关地址不能为空")
    if any(ch.isspace() for ch in text):
        raise OtpGatewayError("接码网关地址不能包含空白字符")
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise OtpGatewayError("接码网关地址无效，请填写 http(s):// 开头的有效域名")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise OtpGatewayError("接码网关地址不能包含账号密码凭据")
    if parsed.path not in ("", "/"):
        raise OtpGatewayError("接码网关地址只需填写根地址，不要包含 /code、/view、/health 等路径")
    if parsed.query or parsed.fragment:
        raise OtpGatewayError("接码网关地址只需填写根地址，不要包含 ? 参数或 # 锚点")
    return text


def validate_proxy_url(raw: str) -> str:
    """校验可选探测代理地址（仅允许 http/https/socks5/socks5h）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if any(ch.isspace() for ch in text):
        raise OtpGatewayError("代理地址不能包含空白字符")
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https", "socks5", "socks5h") or not parsed.hostname:
        raise OtpGatewayError("代理地址格式无效，例如 http://127.0.0.1:7897 或 socks5h://127.0.0.1:7897")
    return text


def effective_base_url(override: str | None = None) -> str:
    raw = str(
        override if override is not None else getattr(_gw_cfg, "OTP_GATEWAY_BASE_URL", "") or ""
    ).strip().rstrip("/")
    if not raw:
        return ""
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    return raw


def _signing_secret() -> str:
    return str(getattr(_gw_cfg, "OTP_GATEWAY_SIGNING_SECRET", "") or "").strip()


def effective_allowed_direct_domains() -> list[str]:
    explicit = _normalize_domains(getattr(_gw_cfg, "OTP_GATEWAY_ALLOWED_DOMAINS", []) or [])
    if explicit:
        return explicit
    return _normalize_domains(getattr(_email_cfg, "CLOUDMAIL_DOMAINS", []) or [])


def effective_blocked_patterns() -> list[str]:
    patterns = _split_list(getattr(_gw_cfg, "OTP_GATEWAY_BLOCKED_EMAILS", []) or [])
    admin_email = normalize_email(getattr(_email_cfg, "CLOUDMAIL_ADMIN_EMAIL", ""))
    if admin_email and admin_email not in patterns:
        patterns.append(admin_email)
    # 始终禁止为 iCloud 汇总转发母箱（icloud-*@* 及 ICLOUD_CLOUDMAIL_TO_PATTERN）签发直收链接，避免串码/泄露其他账号验证码
    for built_in in ("icloud-*@*",):
        if built_in not in patterns:
            patterns.append(built_in)
    try:
        from config import icloud as _icloud_cfg

        raw_icloud_patterns = getattr(_icloud_cfg, "ICLOUD_CLOUDMAIL_TO_PATTERN", "")
        for pat in _split_list(raw_icloud_patterns):
            local_part = pat.split("@", 1)[0] if "@" in pat else pat
            # 跳过纯通配前缀（如 %@example.com / *），避免误把整域名直收邮箱全部拉黑
            if local_part.strip("*%") and pat not in patterns:
                patterns.append(pat)
    except Exception:
        pass
    return patterns


def effective_require_exp() -> bool:
    return bool(getattr(_gw_cfg, "OTP_GATEWAY_REQUIRE_EXP", True))


def effective_default_ttl() -> int:
    try:
        val = int(getattr(_gw_cfg, "OTP_GATEWAY_DEFAULT_TTL_SECONDS", 604800) or 604800)
    except (TypeError, ValueError):
        val = 604800
    return max(_MIN_TTL_SECONDS, val)


def effective_max_ttl() -> int:
    raw = getattr(_gw_cfg, "OTP_GATEWAY_MAX_TTL_SECONDS", 7776000)
    if raw is None or str(raw).strip() == "":
        return 7776000
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = 7776000
    return max(0, val)


def effective_allow_icloud() -> bool:
    return bool(getattr(_gw_cfg, "OTP_GATEWAY_ALLOW_ICLOUD", True))


def effective_proxy_url(override: str | None = None) -> str:
    # 空白字符串视为未覆盖，正常回退到 OTP_GATEWAY_PROXY -> GENERIC_API_PROXY
    if override is not None and str(override).strip():
        return str(override).strip()
    gw_proxy = str(getattr(_gw_cfg, "OTP_GATEWAY_PROXY", "") or "").strip()
    if gw_proxy:
        return gw_proxy
    return str(getattr(_email_cfg, "GENERIC_API_PROXY", "") or "").strip()


def get_gateway_status() -> dict[str, Any]:
    """返回脱敏后的网关状态摘要（永不暴露 SIGNING_SECRET 明文）。"""
    base_url = effective_base_url()
    secret = _signing_secret()
    direct_domains = effective_allowed_direct_domains()
    explicit_domains = _normalize_domains(getattr(_gw_cfg, "OTP_GATEWAY_ALLOWED_DOMAINS", []) or [])
    return {
        "configured": bool(base_url and secret),
        "base_url": base_url,
        "has_secret": bool(secret),
        "secret_length": len(secret) if secret else 0,
        "default_ttl_seconds": effective_default_ttl(),
        "max_ttl_seconds": effective_max_ttl(),
        "require_exp": effective_require_exp(),
        "default_endpoint": _gw_cfg.normalize_endpoint(
            getattr(_gw_cfg, "OTP_GATEWAY_DEFAULT_ENDPOINT", "view")
        ),
        "allow_icloud": effective_allow_icloud(),
        "allowed_direct_domains": direct_domains,
        "allowed_direct_domains_explicit": explicit_domains,
        "blocked_emails": _split_list(getattr(_gw_cfg, "OTP_GATEWAY_BLOCKED_EMAILS", []) or []),
        "effective_blocked_patterns": effective_blocked_patterns(),
        "proxy_url": effective_proxy_url(),
        "explicit_proxy_url": str(getattr(_gw_cfg, "OTP_GATEWAY_PROXY", "") or "").strip(),
    }


def sign_email(secret: str, email: str, exp: int | str | None = None) -> str:
    """与 cloudmail-otp-gateway/src/auth.js 完全一致的 22 位 Base64URL HMAC-SHA256 签名。"""
    normalized = normalize_email(email)
    exp_part = str(exp).strip() if exp is not None and str(exp).strip() != "" else ""
    message = f"v1|{normalized}|{exp_part}" if exp_part else f"v1|{normalized}"
    digest = hmac.new(
        str(secret).encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).digest()[:16]
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def validate_email_for_gateway(email: str) -> tuple[bool, str, str]:
    """检查邮箱是否允许签发接码链接，返回 (ok, mode, reason)。"""
    normalized = normalize_email(email)
    if not is_valid_email_format(normalized):
        return False, "", "邮箱格式无效"

    for pattern in effective_blocked_patterns():
        if _matches_wildcard(normalized, pattern):
            return False, "", f"命中安全黑名单（{pattern}）"

    domain = normalized.split("@", 1)[1]
    if domain in _ICLOUD_DOMAINS:
        if not effective_allow_icloud():
            return False, "", "已关闭 iCloud 转发接码签发"
        return True, "icloud", ""

    allowed_direct = effective_allowed_direct_domains()
    if not allowed_direct:
        return False, "", "未配置允许的直收域名（请在配置填写 OTP_GATEWAY_ALLOWED_DOMAINS 或 CLOUDMAIL_DOMAINS）"
    if "*" not in allowed_direct and domain not in allowed_direct:
        return False, "", f"域名 {domain} 不在接码网关允许范围"
    return True, "direct", ""


def resolve_ttl_and_exp(
    ttl_seconds: int | None,
    *,
    now_sec: int | None = None,
) -> tuple[int | None, str | None]:
    """校验并计算链接过期时间戳（秒）与 ISO 展示时间。"""
    now = int(now_sec if now_sec is not None else time.time())
    require_exp = effective_require_exp()
    max_ttl = effective_max_ttl()

    if ttl_seconds is None:
        ttl = effective_default_ttl()
    else:
        if isinstance(ttl_seconds, bool):
            raise OtpGatewayError("有效期必须是整数秒")
        try:
            ttl = int(ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise OtpGatewayError("有效期必须是整数秒") from exc

    if ttl <= 0:
        if require_exp:
            raise OtpGatewayError("当前已开启强制有效期，禁止生成永久链接")
        return None, None

    if ttl < _MIN_TTL_SECONDS:
        raise OtpGatewayError(f"有效期不能少于 {_MIN_TTL_SECONDS} 秒")
    if max_ttl > 0 and ttl > max_ttl:
        days = round(max_ttl / 86400, 1)
        raise OtpGatewayError(f"有效期不能超过上限 {max_ttl} 秒（约 {days:g} 天）")

    exp = now + ttl
    expires_at = datetime.fromtimestamp(exp, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    return exp, expires_at


def _build_signed_url(
    base_url: str,
    secret: str,
    email: str,
    *,
    endpoint: str,
    exp: int | None,
    max_age: int | None = None,
) -> str:
    normalized = normalize_email(email)
    sig = sign_email(secret, normalized, exp)
    params: list[tuple[str, str]] = [("email", normalized), ("sig", sig)]
    if exp is not None:
        params.append(("exp", str(int(exp))))
    if max_age is not None and int(max_age) > 0:
        params.append(("max_age", str(int(max_age))))
    ep = "view" if endpoint == "view" else "code"
    return f"{base_url}/{ep}?{urlencode(params)}"


def _resolve_max_age(raw: Any) -> int | None:
    if raw is None or str(raw).strip() == "":
        return None
    if isinstance(raw, bool):
        raise OtpGatewayError("max_age 必须是正整数秒")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise OtpGatewayError("max_age 必须是正整数秒") from exc
    if val <= 0:
        raise OtpGatewayError("max_age 必须是正整数秒")
    return val


def _resolve_endpoint(raw: Any, *, default: str) -> str:
    if raw is None or str(raw).strip() == "":
        return _gw_cfg.normalize_endpoint(default)
    val = str(raw).strip().lower()
    if val not in ("view", "code", "both"):
        raise OtpGatewayError("链接类型无效，可选 view / code / both")
    return val


def _require_ready_config() -> tuple[str, str]:
    raw_base = effective_base_url()
    secret = _signing_secret()
    if not raw_base:
        raise OtpGatewayError("接码网关地址未配置（请填写 OTP_GATEWAY_BASE_URL）")
    base_url = validate_base_url(raw_base)
    if not secret:
        raise OtpGatewayError("接码网关签名密钥未配置（请填写 OTP_GATEWAY_SIGNING_SECRET）")
    return base_url, secret


def _extract_account_password(row: dict[str, Any]) -> str:
    extra_raw = row.get("extra_json")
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
    password = str(extra.get("registration_password") or row.get("registration_password") or "").strip()
    return "" if password == "未设置" else password


def _format_export_line(
    row: dict[str, Any],
    *,
    primary_url: str,
    export_format: str,
) -> str:
    email = str(row.get("email") or "").strip()
    fmt = str(export_format or "email_url").strip().lower()
    if fmt == "url_only":
        return primary_url
    if fmt == "delivery":
        password = _extract_account_password(row)
        totp = str(row.get("totp_secret") or "").strip()
        return f"{email}---{primary_url}---{password}---https://2fa.run/----2FA:{totp}"
    if fmt == "login_with_otp":
        password = _extract_account_password(row)
        totp = str(row.get("totp_secret") or "").strip()
        return f"{email}---{password}---{totp}---{primary_url}"
    # 默认 email_url（与 generic_api 邮箱池 email----code_url 完全兼容）
    return f"{email}----{primary_url}"


def _normalize_archived(raw: Any) -> str:
    val = str(raw if raw is not None else "0").strip().lower()
    if val in ("only", "1", "true", "archived"):
        return "only"
    if val in ("all", "any", "*"):
        return "all"
    return "0"


def _validate_scope_args(
    *,
    scope: Any,
    archived: Any,
    account_ids: Any = None,
    filters: Any = None,
) -> tuple[str, str, list[int] | None, dict[str, str]]:
    norm_scope = str(scope or "filtered").strip().lower()
    if norm_scope not in ("selected", "filtered", "all"):
        raise OtpGatewayError("范围参数无效，可选 selected / filtered / all")
    norm_archived = _normalize_archived(archived)

    clean_ids: list[int] | None = None
    if norm_scope == "selected":
        if not isinstance(account_ids, list) or not account_ids or len(account_ids) > _MAX_BATCH_ACCOUNTS:
            raise OtpGatewayError(f"已勾选账号必须是 1–{_MAX_BATCH_ACCOUNTS} 个有效账号 ID")
        parsed_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in account_ids:
            if isinstance(raw_id, bool):
                raise OtpGatewayError("账号 ID 必须是正整数")
            try:
                num = int(raw_id)
            except (TypeError, ValueError) as exc:
                raise OtpGatewayError("账号 ID 必须是正整数") from exc
            if num <= 0:
                raise OtpGatewayError("账号 ID 必须是正整数")
            if num not in seen:
                seen.add(num)
                parsed_ids.append(num)
        clean_ids = parsed_ids

    clean_filters: dict[str, str] = {}
    if norm_scope == "filtered":
        if filters is not None:
            if not isinstance(filters, dict):
                raise OtpGatewayError("筛选条件必须是对象")
            unknown = set(filters) - _ALLOWED_FILTER_KEYS
            if unknown:
                raise OtpGatewayError(f"筛选条件包含未知字段：{', '.join(sorted(unknown))}")
            for key, val in filters.items():
                text = str(val or "").strip()
                if len(text) > 500:
                    raise OtpGatewayError(f"筛选条件 {key} 过长")
                if text:
                    clean_filters[key] = text

    return norm_scope, norm_archived, clean_ids, clean_filters


def _ensure_filter_extensions() -> None:
    """幂等挂载账号列表扩展筛选（支付日期 / 邮箱后缀 / 提链状态），确保按筛选范围查询口径与账号列表一致。"""
    for mod_name in (
        "core.paid_date_filter_ext",
        "core.email_suffix_archive_ext",
        "core.account_quick_filters_ext",
    ):
        try:
            mod = __import__(mod_name, fromlist=["install_db"])
            install = getattr(mod, "install_db", None)
            if callable(install):
                install(db)
        except Exception:
            pass


def _list_accounts_with_filters(
    *,
    archived: str,
    filters: dict[str, str],
    limit: int = _MAX_BATCH_ACCOUNTS,
) -> list[dict[str, Any]]:
    _ensure_filter_extensions()
    kwargs: dict[str, Any] = {
        "limit": limit,
        "offset": 0,
        "archived": archived,
        "plan_filter": filters.get("plan") or None,
        "codex_filter": filters.get("codex_status") or None,
        "totp_filter": filters.get("totp_status") or None,
        "q": filters.get("q") or None,
        "date_from": filters.get("date_from") or None,
        "date_to": filters.get("date_to") or None,
    }
    if filters.get("paid_from"):
        kwargs["paid_from"] = filters["paid_from"]
    if filters.get("paid_to"):
        kwargs["paid_to"] = filters["paid_to"]
    if filters.get("email_suffix"):
        kwargs["email_suffix"] = filters["email_suffix"]
    if filters.get("extract_link_status"):
        kwargs["extract_link_status"] = filters["extract_link_status"]

    rows = db.list_accounts(**kwargs)
    return [r for r in (rows or []) if isinstance(r, dict)]


def _resolve_scope_accounts_with_meta(
    *,
    scope: str = "filtered",
    archived: str = "0",
    account_ids: list[int] | None = None,
    filters: dict[str, str] | None = None,
    skip_deactivated: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    norm_scope, norm_archived, clean_ids, clean_filters = _validate_scope_args(
        scope=scope,
        archived=archived,
        account_ids=account_ids,
        filters=filters,
    )

    truncated = False
    if norm_scope == "selected" and clean_ids:
        rows: list[dict[str, Any]] = []
        for acc_id in clean_ids:
            acc = db.get_account(acc_id)
            if isinstance(acc, dict):
                rows.append(acc)
    elif norm_scope == "filtered":
        rows = _list_accounts_with_filters(
            archived=norm_archived, filters=clean_filters, limit=_MAX_BATCH_ACCOUNTS + 1
        )
    else:
        rows = _list_accounts_with_filters(
            archived=norm_archived, filters={}, limit=_MAX_BATCH_ACCOUNTS + 1
        )

    if len(rows) > _MAX_BATCH_ACCOUNTS:
        truncated = True
        rows = rows[:_MAX_BATCH_ACCOUNTS]

    if skip_deactivated:
        rows = [
            r
            for r in rows
            if str(r.get("live_check_status") or "").strip().lower() != "deactivated"
        ]
    return rows, truncated


def resolve_scope_accounts(
    *,
    scope: str = "filtered",
    archived: str = "0",
    account_ids: list[int] | None = None,
    filters: dict[str, str] | None = None,
    skip_deactivated: bool = False,
) -> list[dict[str, Any]]:
    rows, _ = _resolve_scope_accounts_with_meta(
        scope=scope,
        archived=archived,
        account_ids=account_ids,
        filters=filters,
        skip_deactivated=skip_deactivated,
    )
    return rows


def preview_account_links(
    *,
    scope: str = "filtered",
    archived: str = "0",
    account_ids: list[int] | None = None,
    filters: dict[str, str] | None = None,
    skip_deactivated: bool = False,
) -> dict[str, Any]:
    """预览目标范围内的账号总数、可签发数与自动跳过明细（不暴露密码/Token/密钥）。"""
    rows, truncated = _resolve_scope_accounts_with_meta(
        scope=scope,
        archived=archived,
        account_ids=account_ids,
        filters=filters,
        skip_deactivated=skip_deactivated,
    )
    direct_count = 0
    icloud_count = 0
    skipped_reasons: dict[str, int] = {}
    sample_emails: list[str] = []

    for row in rows:
        email = str(row.get("email") or "").strip()
        ok, mode, reason = validate_email_for_gateway(email)
        if ok:
            if mode == "icloud":
                icloud_count += 1
            else:
                direct_count += 1
            if len(sample_emails) < 5:
                sample_emails.append(email)
        else:
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

    eligible_count = direct_count + icloud_count
    return {
        "total_count": len(rows),
        "eligible_count": eligible_count,
        "skipped_count": len(rows) - eligible_count,
        "direct_count": direct_count,
        "icloud_count": icloud_count,
        "truncated": truncated,
        "max_batch_accounts": _MAX_BATCH_ACCOUNTS,
        "skipped_reasons": skipped_reasons,
        "sample_emails": sample_emails,
    }


def generate_single_account_link(
    acc_id: int,
    *,
    ttl_seconds: int | None = None,
    endpoint: str = "both",
    max_age: int | None = None,
    now_sec: int | None = None,
) -> dict[str, Any]:
    """为单个已注册账号生成签名取码链接。"""
    base_url, secret = _require_ready_config()
    acc = db.get_account(int(acc_id))
    if not isinstance(acc, dict):
        raise OtpGatewayError("账号不存在")

    email = normalize_email(acc.get("email"))
    ok, mode, reason = validate_email_for_gateway(email)
    if not ok:
        raise OtpGatewayError(f"该账号不支持通过当前接码网关签发：{reason}")

    ep = _resolve_endpoint(endpoint, default="both")
    clean_max_age = _resolve_max_age(max_age)
    exp, expires_at = resolve_ttl_and_exp(ttl_seconds, now_sec=now_sec)
    view_url = (
        _build_signed_url(base_url, secret, email, endpoint="view", exp=exp, max_age=clean_max_age)
        if ep in ("view", "both")
        else ""
    )
    code_url = (
        _build_signed_url(base_url, secret, email, endpoint="code", exp=exp, max_age=clean_max_age)
        if ep in ("code", "both")
        else ""
    )
    primary_url = view_url or code_url
    return {
        "account_id": int(acc.get("id") or acc_id),
        "email": email,
        "mode": mode,
        "exp": exp,
        "expires_at": expires_at,
        "view_url": view_url,
        "code_url": code_url,
        "email_view_pair": f"{email}----{view_url}" if view_url else "",
        "email_code_pair": f"{email}----{code_url}" if code_url else "",
        "delivery_line": _format_export_line(acc, primary_url=primary_url, export_format="delivery"),
    }


def generate_account_links(
    *,
    scope: str = "filtered",
    archived: str = "0",
    account_ids: list[int] | None = None,
    filters: dict[str, str] | None = None,
    skip_deactivated: bool = False,
    ttl_seconds: int | None = None,
    endpoint: str | None = None,
    export_format: str = "email_url",
    max_age: int | None = None,
    now_sec: int | None = None,
) -> dict[str, Any]:
    """按所选范围（已勾选 / 当前筛选 / 当前归档全部）批量签发接码链接。"""
    base_url, secret = _require_ready_config()
    norm_format = str(export_format or "email_url").strip().lower()
    if norm_format not in _VALID_EXPORT_FORMATS:
        raise OtpGatewayError(
            f"导出格式无效，可选：{', '.join(sorted(_VALID_EXPORT_FORMATS))}"
        )
    export_format = norm_format
    ep = _resolve_endpoint(
        endpoint, default=str(getattr(_gw_cfg, "OTP_GATEWAY_DEFAULT_ENDPOINT", "view") or "view")
    )
    clean_max_age = _resolve_max_age(max_age)
    exp, expires_at = resolve_ttl_and_exp(ttl_seconds, now_sec=now_sec)

    rows, truncated = _resolve_scope_accounts_with_meta(
        scope=scope,
        archived=archived,
        account_ids=account_ids,
        filters=filters,
        skip_deactivated=skip_deactivated,
    )

    items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    skipped_reasons: dict[str, int] = {}
    lines: list[str] = []

    for row in rows:
        acc_id = int(row.get("id") or 0)
        email = normalize_email(row.get("email"))
        ok, mode, reason = validate_email_for_gateway(email)
        if not ok:
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
            if len(skipped) < 200:
                skipped.append({"account_id": acc_id, "email": email, "reason": reason})
            continue

        view_url = (
            _build_signed_url(base_url, secret, email, endpoint="view", exp=exp, max_age=clean_max_age)
            if ep in ("view", "both")
            else ""
        )
        code_url = (
            _build_signed_url(base_url, secret, email, endpoint="code", exp=exp, max_age=clean_max_age)
            if ep in ("code", "both")
            else ""
        )
        primary_url = view_url if ep in ("view", "both") else code_url
        if ep == "both" and export_format in ("email_url", "url_only"):
            lines.append(_format_export_line(row, primary_url=view_url, export_format=export_format))
            lines.append(_format_export_line(row, primary_url=code_url, export_format=export_format))
        else:
            lines.append(_format_export_line(row, primary_url=primary_url, export_format=export_format))

        items.append({
            "account_id": acc_id,
            "email": email,
            "mode": mode,
            "view_url": view_url,
            "code_url": code_url,
            "exp": exp,
            "expires_at": expires_at,
        })

    return {
        "total_count": len(rows),
        "generated_count": len(items),
        "skipped_count": len(rows) - len(items),
        "truncated": truncated,
        "max_batch_accounts": _MAX_BATCH_ACCOUNTS,
        "endpoint": ep,
        "export_format": export_format,
        "exp": exp,
        "expires_at": expires_at,
        "items": items,
        "skipped": skipped,
        "skipped_reasons": skipped_reasons,
        "text": "\n".join(lines),
    }


def check_gateway_health(
    *,
    base_url: str | None = None,
    proxy_url: str | None = None,
    timeout: int = 12,
) -> dict[str, Any]:
    """探测接码网关 GET /health 连通性与延迟。"""
    raw_base = effective_base_url(base_url if (base_url is not None and str(base_url).strip()) else None)
    if not raw_base:
        raise OtpGatewayError("请先填写接码网关地址（OTP_GATEWAY_BASE_URL）")
    target_base = validate_base_url(raw_base)
    url = f"{target_base}/health"
    proxy = validate_proxy_url(effective_proxy_url(proxy_url))

    session = requests.Session()
    session.trust_env = False
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})

    t0 = time.monotonic()
    try:
        resp = session.get(
            url,
            headers={"Accept": "application/json"},
            timeout=max(3, int(timeout)),
            allow_redirects=False,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
    except requests.RequestException as exc:
        raise OtpGatewayError(f"连接接码网关失败：{type(exc).__name__}: {exc}") from exc
    finally:
        session.close()

    if 300 <= resp.status_code < 400:
        raise OtpGatewayError(
            f"网关 /health 返回重定向（HTTP {resp.status_code}），请填写最终的 HTTPS 根地址"
        )

    try:
        payload = resp.json()
    except ValueError as exc:
        raise OtpGatewayError(f"网关 /health 响应非 JSON（HTTP {resp.status_code}）") from exc

    if resp.status_code != 200 or not isinstance(payload, dict) or not payload.get("ok"):
        raise OtpGatewayError(f"网关健康检查异常（HTTP {resp.status_code}）：{str(payload)[:160]}")

    return {
        "ok": True,
        "url": url,
        "service": str(payload.get("service") or "cloudmail-otp-gateway"),
        "latency_ms": latency_ms,
        "used_proxy": bool(proxy),
    }
