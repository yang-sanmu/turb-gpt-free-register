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
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
import hashlib
import hmac
import json
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import requests

from config import email as _email_cfg
from config import otp_gateway as _gw_cfg

db: Any = None


def _get_db():
    """延迟获取 core.db，避免 core.db 启动期挂载 install_db 时触发循环导入。"""
    global db
    if db is not None:
        return db
    mod = sys.modules.get("core.db")
    if mod is None:
        import core.db as mod
    db = mod
    return db

_ICLOUD_DOMAINS = frozenset({"icloud.com", "me.com", "mac.com"})
_LOCAL_RE = re.compile(r"^[a-z0-9._+-]+$")
_DOMAIN_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,24}$")
_ALLOWED_FILTER_KEYS = frozenset({
    "q",
    "plan",
    "codex_status",
    "totp_status",
    "otp_link_status",
    "sold_status",
    "listed_status",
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

OTP_LINK_FIELDS = (
    "otp_link",
    "otp_link_view_url",
    "otp_link_code_url",
    "otp_link_endpoint",
    "otp_link_mode",
    "otp_link_exp",
    "otp_link_expires_at",
    "otp_link_email",
    "otp_link_updated_at",
)
_OTP_LINK_SET_ALIASES = frozenset({"set", "yes", "true", "1", "configured", "has", "enabled"})
_OTP_LINK_UNSET_ALIASES = frozenset({"unset", "none", "no", "false", "0", "empty", "missing", "disabled"})
_OTP_LINK_WILDCARD_VALUES = frozenset({"", "all", "any", "*"})
_OTP_LINK_INVALID = "__invalid__"
_OTP_LINK_SECRET_FIELDS = frozenset({"login_credentials_with_otp", "otp_link"})
_SQL_WS_CHARS = "' ' || char(9, 10, 13)"
OTP_LINK_SET_SQL_EXPR = (
    "CASE WHEN ("
    "json_type(payload, '$.otp_link') = 'text' "
    f"AND length(trim(json_extract(payload, '$.otp_link'), {_SQL_WS_CHARS})) > 0 "
    "AND ("
    "json_type(payload, '$.otp_link_email') != 'text' "
    f"OR trim(json_extract(payload, '$.otp_link_email'), {_SQL_WS_CHARS}) = '' "
    f"OR lower(trim(json_extract(payload, '$.otp_link_email'), {_SQL_WS_CHARS})) = "
    f"lower(trim(email, {_SQL_WS_CHARS}))"
    ")"
    ") THEN 1 ELSE 0 END"
)

_INSTALL_LOCK = threading.RLock()
_INSTALLED_DB = False
_INDEXED_PATH: Path | None = None
_ACTIVE_OTP_LINK_STATUS: ContextVar[str | None] = ContextVar(
    "otp_gateway_active_otp_link_status",
    default=None,
)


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


def _parse_optional_exp(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def get_saved_otp_link_info(
    row: dict[str, Any] | None,
    *,
    now_sec: int | None = None,
) -> dict[str, Any]:
    """读取账号已保存的取码链接摘要；若已换绑导致邮箱不匹配则视为未设（防串码）。"""
    empty: dict[str, Any] = {
        "is_set": False,
        "url": "",
        "view_url": "",
        "code_url": "",
        "endpoint": "",
        "mode": "",
        "exp": None,
        "expires_at": None,
        "updated_at": "",
        "email": "",
        "expired": False,
    }
    if not isinstance(row, dict):
        return empty
    raw_url = row.get("otp_link")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not url:
        return empty
    cur_email = normalize_email(row.get("email"))
    raw_saved_email = row.get("otp_link_email")
    saved_email = normalize_email(raw_saved_email) if isinstance(raw_saved_email, str) else ""
    if saved_email and cur_email != saved_email:
        return empty

    view_url = row.get("otp_link_view_url").strip() if isinstance(row.get("otp_link_view_url"), str) else ""
    code_url = row.get("otp_link_code_url").strip() if isinstance(row.get("otp_link_code_url"), str) else ""
    endpoint = str(row.get("otp_link_endpoint") or "").strip().lower()
    if endpoint not in ("view", "code", "both"):
        if view_url and code_url:
            endpoint = "both"
        elif code_url and not view_url:
            endpoint = "code"
        else:
            endpoint = "view"
    # 兼容仅写入了 otp_link 主字段的记录，避免单账号弹窗两个输入框同时为空
    if not view_url and not code_url:
        if endpoint == "code":
            code_url = url
        else:
            view_url = url
    mode = str(row.get("otp_link_mode") or "").strip().lower()
    exp = _parse_optional_exp(row.get("otp_link_exp"))
    raw_expires_at = row.get("otp_link_expires_at")
    expires_at = raw_expires_at.strip() if isinstance(raw_expires_at, str) and raw_expires_at.strip() else None
    raw_updated_at = row.get("otp_link_updated_at")
    updated_at = raw_updated_at.strip() if isinstance(raw_updated_at, str) else ""
    now = int(now_sec if now_sec is not None else time.time())
    expired = bool(exp is not None and now > exp)
    return {
        "is_set": True,
        "url": url,
        "view_url": view_url,
        "code_url": code_url,
        "endpoint": endpoint,
        "mode": mode,
        "exp": exp,
        "expires_at": expires_at,
        "updated_at": updated_at,
        "email": saved_email or cur_email,
        "expired": expired,
    }


def compact_otp_link_fields(
    row: dict[str, Any] | None,
    *,
    now_sec: int | None = None,
) -> dict[str, Any]:
    """返回账号列表/轮询使用的脱敏状态字段（绝不暴露带 sig 的原始取码链接）。"""
    info = get_saved_otp_link_info(row, now_sec=now_sec)
    if not info["is_set"]:
        return {"otp_link_set": False}
    return {
        "otp_link_set": True,
        "otp_link_expired": bool(info["expired"]),
        "otp_link_exp": info["exp"],
        "otp_link_expires_at": info["expires_at"],
        "otp_link_endpoint": info["endpoint"],
        "otp_link_updated_at": info["updated_at"],
    }


def format_login_credentials_with_otp(row: dict[str, Any] | None, *, otp_url: str | None = None) -> str:
    """生成“邮箱---密码---2FA密钥---取码链接”，空字段保留占位（与 login_credentials 一致）。"""
    if not isinstance(row, dict):
        return ""
    email = str(row.get("email") or "").strip()
    password = _extract_account_password(row)
    totp = str(row.get("totp_secret") or "").strip()
    link = str(otp_url).strip() if otp_url is not None else get_saved_otp_link_info(row)["url"]
    if not (email or password or totp or link):
        return ""
    return "---".join((email, password, totp, link))


def _apply_otp_link_payload(row: dict[str, Any], data: dict[str, Any], now_str: str) -> None:
    row["otp_link"] = str(data.get("url") or "").strip()
    row["otp_link_view_url"] = str(data.get("view_url") or "").strip()
    row["otp_link_code_url"] = str(data.get("code_url") or "").strip()
    row["otp_link_endpoint"] = str(data.get("endpoint") or "view").strip().lower()
    row["otp_link_mode"] = str(data.get("mode") or "").strip().lower()
    exp_val = _parse_optional_exp(data.get("exp"))
    row["otp_link_exp"] = exp_val
    expires_at = data.get("expires_at")
    row["otp_link_expires_at"] = str(expires_at).strip() if expires_at else None
    row["otp_link_email"] = normalize_email(data.get("email") or row.get("email"))
    row["otp_link_updated_at"] = now_str
    row["updated_at"] = now_str


def save_account_otp_link(acc_id: int, data: dict[str, Any], db_module=None) -> bool:
    """将单账号最新生成的取码链接持久化到 accounts.payload（写入前复核邮箱未被换绑）。"""
    d = db_module or _get_db()
    target_email = normalize_email(data.get("email"))
    with d._LOCK, d._account_for_update(int(acc_id)) as row:
        if row is None:
            return False
        if target_email and normalize_email(row.get("email")) != target_email:
            return False
        _apply_otp_link_payload(row, data, d._now())
        return True


def save_account_otp_links_batch(
    records: list[tuple[int, dict[str, Any]]],
    db_module=None,
) -> int:
    """单事务批量持久化取码链接，避免大批量签发时产生 N 次写事务；跳过期间已换绑的账号。"""
    if not records:
        return 0
    d = db_module or _get_db()
    by_id: dict[int, dict[str, Any]] = {}
    for acc_id, data in records:
        aid = int(acc_id)
        if aid > 0 and str(data.get("url") or "").strip():
            by_id[aid] = data
    if not by_id:
        return 0
    d._ensure_sqlite()
    saved = 0
    now_str = d._now()
    ordered_ids = sorted(by_id)
    with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for start in range(0, len(ordered_ids), 400):
            chunk = ordered_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for rec in conn.execute(
                f"SELECT id, email, payload FROM accounts WHERE id IN ({marks})",
                chunk,
            ):
                aid = int(rec["id"])
                data = by_id.get(aid)
                if not data:
                    continue
                target_email = normalize_email(data.get("email"))
                if target_email and normalize_email(rec["email"]) != target_email:
                    continue
                row = json.loads(rec["payload"])
                if not isinstance(row, dict):
                    continue
                if target_email and normalize_email(row.get("email")) != target_email:
                    continue
                _apply_otp_link_payload(row, data, now_str)
                conn.execute(
                    "UPDATE accounts SET updated_at=?, payload=? WHERE id=?",
                    (now_str, json.dumps(row, ensure_ascii=False), aid),
                )
                saved += 1
    return saved


def clear_account_otp_link(acc_id: int, db_module=None) -> bool:
    """清除单账号已保存的取码链接，使其恢复为未设状态。"""
    d = db_module or _get_db()
    with d._LOCK, d._account_for_update(int(acc_id)) as row:
        if row is None:
            return False
        changed = False
        for key in OTP_LINK_FIELDS:
            if key in row:
                row.pop(key, None)
                changed = True
        if changed:
            row["updated_at"] = d._now()
        return True


def get_account_saved_otp_link(acc_id: int, *, now_sec: int | None = None) -> dict[str, Any]:
    """读取单账号已保存的取码链接详情（供单账号弹窗查看/复制/清除）。"""
    d = _get_db()
    acc = d.get_account(int(acc_id))
    if not isinstance(acc, dict):
        raise OtpGatewayError("账号不存在")
    email = normalize_email(acc.get("email"))
    info = get_saved_otp_link_info(acc, now_sec=now_sec)
    if not info["is_set"]:
        return {
            "account_id": int(acc.get("id") or acc_id),
            "email": email,
            "is_set": False,
        }
    primary_url = info["url"]
    view_url = info["view_url"]
    code_url = info["code_url"]
    return {
        "account_id": int(acc.get("id") or acc_id),
        "email": email,
        "is_set": True,
        "saved": True,
        "url": primary_url,
        "view_url": view_url,
        "code_url": code_url,
        "endpoint": info["endpoint"],
        "mode": info["mode"],
        "exp": info["exp"],
        "expires_at": info["expires_at"],
        "updated_at": info["updated_at"],
        "expired": info["expired"],
        "email_view_pair": f"{email}----{view_url}" if view_url else "",
        "email_code_pair": f"{email}----{code_url}" if code_url else "",
        "delivery_line": _format_export_line(acc, primary_url=primary_url, export_format="delivery"),
        "login_credentials_with_otp": format_login_credentials_with_otp(acc, otp_url=primary_url),
    }


def normalize_otp_link_filter(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _OTP_LINK_WILDCARD_VALUES:
        return None
    if text in _OTP_LINK_SET_ALIASES:
        return "set"
    if text in _OTP_LINK_UNSET_ALIASES:
        return "unset"
    # 未知非空值按 fail-closed 处理，避免拼写错误把筛选范围静默放宽为全部账号
    return _OTP_LINK_INVALID


def otp_link_filter_sql(otp_link_status: Any) -> tuple[list[str], list[Any]]:
    """构造取码链接状态（已设/未设）SQLite WHERE 条件（与表达式索引完全匹配）。"""
    norm = normalize_otp_link_filter(otp_link_status)
    if norm is None:
        return [], []
    if norm == "set":
        return [f"{OTP_LINK_SET_SQL_EXPR} = ?"], [1]
    if norm == "unset":
        return [f"{OTP_LINK_SET_SQL_EXPR} = ?"], [0]
    return ["1 = 0"], []


def account_matches_otp_link_filter(row: dict[str, Any] | None, otp_link_status: Any) -> bool:
    norm = normalize_otp_link_filter(otp_link_status)
    if norm is None:
        return True
    if norm == _OTP_LINK_INVALID:
        return False
    is_set = get_saved_otp_link_info(row)["is_set"]
    return is_set if norm == "set" else (not is_set)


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
    """幂等挂载账号列表扩展筛选（支付日期 / 邮箱后缀 / 提链状态 / 取码链接），确保按筛选范围查询口径与账号列表一致。"""
    d = _get_db()
    for mod_name in (
        "core.paid_date_filter_ext",
        "core.email_suffix_archive_ext",
        "core.account_quick_filters_ext",
        "core.account_sale_status_ext",
    ):
        try:
            mod = __import__(mod_name, fromlist=["install_db"])
            install = getattr(mod, "install_db", None)
            if callable(install):
                install(d)
        except Exception:
            pass
    install_db(d)


def _list_accounts_with_filters(
    *,
    archived: str,
    filters: dict[str, str],
    limit: int = _MAX_BATCH_ACCOUNTS,
) -> list[dict[str, Any]]:
    _ensure_filter_extensions()
    d = _get_db()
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
    if filters.get("otp_link_status"):
        kwargs["otp_link_status"] = filters["otp_link_status"]
    if filters.get("sold_status"):
        kwargs["sold_status"] = filters["sold_status"]
    if filters.get("listed_status"):
        kwargs["listed_status"] = filters["listed_status"]

    rows = d.list_accounts(**kwargs)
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
    d = _get_db()
    if norm_scope == "selected" and clean_ids:
        rows: list[dict[str, Any]] = []
        for acc_id in clean_ids:
            acc = d.get_account(acc_id)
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
    persist: bool = True,
) -> dict[str, Any]:
    """为单个已注册账号生成签名取码链接，并默认持久化到账号记录（状态变为已设）。"""
    base_url, secret = _require_ready_config()
    d = _get_db()
    acc = d.get_account(int(acc_id))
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
    real_id = int(acc.get("id") or acc_id)
    saved = False
    if persist and primary_url:
        saved = save_account_otp_link(
            real_id,
            {
                "url": primary_url,
                "view_url": view_url,
                "code_url": code_url,
                "endpoint": ep,
                "mode": mode,
                "exp": exp,
                "expires_at": expires_at,
                "email": email,
            },
            db_module=d,
        )
        if not saved:
            raise OtpGatewayError("账号不存在或邮箱刚刚发生变更，请刷新后重试")
    is_set_now = True if saved else get_saved_otp_link_info(acc)["is_set"]
    return {
        "account_id": real_id,
        "email": email,
        "mode": mode,
        "endpoint": ep,
        "exp": exp,
        "expires_at": expires_at,
        "url": primary_url,
        "view_url": view_url,
        "code_url": code_url,
        "is_set": is_set_now,
        "saved": saved,
        "expired": False,
        "email_view_pair": f"{email}----{view_url}" if view_url else "",
        "email_code_pair": f"{email}----{code_url}" if code_url else "",
        "delivery_line": _format_export_line(acc, primary_url=primary_url, export_format="delivery"),
        "login_credentials_with_otp": format_login_credentials_with_otp(acc, otp_url=primary_url),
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
    persist: bool = True,
) -> dict[str, Any]:
    """按所选范围（已勾选 / 当前筛选 / 当前归档全部）批量签发接码链接，并默认持久化到账号记录。"""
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

    persist_records: list[tuple[int, dict[str, Any]]] = []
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

        if persist and acc_id > 0 and primary_url:
            persist_records.append((
                acc_id,
                {
                    "url": primary_url,
                    "view_url": view_url,
                    "code_url": code_url,
                    "endpoint": ep,
                    "mode": mode,
                    "exp": exp,
                    "expires_at": expires_at,
                    "email": email,
                },
            ))

        items.append({
            "account_id": acc_id,
            "email": email,
            "mode": mode,
            "view_url": view_url,
            "code_url": code_url,
            "exp": exp,
            "expires_at": expires_at,
        })

    saved_count = save_account_otp_links_batch(persist_records) if persist_records else 0

    return {
        "total_count": len(rows),
        "generated_count": len(items),
        "saved_count": saved_count,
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


def _ensure_otp_link_indexes_locked(db_module) -> None:
    global _INDEXED_PATH
    active_path = db_module._active_sqlite_path()
    if _INDEXED_PATH == active_path:
        return
    with closing(db_module._sqlite_conn()) as conn, conn:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_accounts_otp_link_set_expr "
            f"ON accounts(archived, {OTP_LINK_SET_SQL_EXPR}, id DESC)"
        )
    _INDEXED_PATH = active_path


def _fetch_compact_otp_link_map(db_module, acc_ids: list[int]) -> dict[int, dict[str, Any]]:
    unique_ids = list(dict.fromkeys(int(x) for x in acc_ids if int(x) > 0))
    if not unique_ids:
        return {}
    db_module._ensure_sqlite()
    now_sec = int(time.time())
    out: dict[int, dict[str, Any]] = {}
    with closing(db_module._sqlite_conn()) as conn:
        for start in range(0, len(unique_ids), 400):
            chunk = unique_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT id, email, "
                "json_extract(payload, '$.otp_link') AS otp_link, "
                "json_extract(payload, '$.otp_link_view_url') AS otp_link_view_url, "
                "json_extract(payload, '$.otp_link_code_url') AS otp_link_code_url, "
                "json_extract(payload, '$.otp_link_endpoint') AS otp_link_endpoint, "
                "json_extract(payload, '$.otp_link_mode') AS otp_link_mode, "
                "json_extract(payload, '$.otp_link_exp') AS otp_link_exp, "
                "json_extract(payload, '$.otp_link_expires_at') AS otp_link_expires_at, "
                "json_extract(payload, '$.otp_link_email') AS otp_link_email, "
                "json_extract(payload, '$.otp_link_updated_at') AS otp_link_updated_at "
                f"FROM accounts WHERE id IN ({marks})",
                chunk,
            ).fetchall()
            for rec in rows:
                aid = int(rec["id"])
                out[aid] = compact_otp_link_fields(dict(rec), now_sec=now_sec)
    return out


def install_db(db_module) -> None:
    """将取码链接状态筛选、表达式索引与换绑清理挂载到 core.db（幂等，零侵入上游 SQL 主逻辑）。"""
    global _INSTALLED_DB, db
    with _INSTALL_LOCK:
        if _INSTALLED_DB:
            return
        d = db_module
        db = d

        orig_ensure_sqlite = d._ensure_sqlite
        orig_account_filter_sql = d._account_filter_sql
        orig_list_accounts = d.list_accounts
        orig_list_accounts_page = d.list_accounts_page
        orig_list_plan_statuses = d.list_account_plan_check_statuses
        orig_inspection_selection_ids = d._inspection_selection_ids
        orig_finish_email_change = getattr(d, "finish_account_email_change", None)

        @wraps(orig_ensure_sqlite)
        def _ensure_sqlite_with_otp_link_index() -> None:
            global _INDEXED_PATH
            active_path = d._active_sqlite_path()
            if d._SQLITE_READY and d._SQLITE_READY_PATH == active_path and _INDEXED_PATH == active_path:
                return
            with d._SQLITE_LOCK:
                active_path = d._active_sqlite_path()
                was_ready = bool(d._SQLITE_READY and d._SQLITE_READY_PATH == active_path)
                if was_ready and _INDEXED_PATH == active_path:
                    return
                orig_ensure_sqlite()
                if not was_ready:
                    _INDEXED_PATH = None
                _ensure_otp_link_indexes_locked(d)

        @wraps(orig_account_filter_sql)
        def _account_filter_sql_with_otp_link(
            *args,
            otp_link_status: Any = None,
            otp_link_filter: Any = None,
            **kwargs,
        ) -> tuple[list[str], list[Any]]:
            where, params = orig_account_filter_sql(*args, **kwargs)
            explicit = otp_link_status if otp_link_status is not None else otp_link_filter
            eff = normalize_otp_link_filter(explicit) if explicit is not None else _ACTIVE_OTP_LINK_STATUS.get()
            if eff:
                o_where, o_params = otp_link_filter_sql(eff)
                where = [*where, *o_where]
                params = [*params, *o_params]
            return where, params

        def _wrap_otp_link_query(fn):
            @wraps(fn)
            def _wrapped(
                *args,
                otp_link_status: Any = None,
                otp_link_filter: Any = None,
                **kwargs,
            ):
                cur = _ACTIVE_OTP_LINK_STATUS.get()
                explicit = otp_link_status if otp_link_status is not None else otp_link_filter
                eff = normalize_otp_link_filter(explicit) if explicit is not None else cur
                if eff == cur:
                    return fn(*args, **kwargs)
                token = _ACTIVE_OTP_LINK_STATUS.set(eff)
                try:
                    return fn(*args, **kwargs)
                finally:
                    _ACTIVE_OTP_LINK_STATUS.reset(token)

            return _wrapped

        @wraps(orig_list_plan_statuses)
        def _list_plan_statuses_with_otp_link(
            *args,
            otp_link_status: Any = None,
            otp_link_filter: Any = None,
            **kwargs,
        ):
            cur = _ACTIVE_OTP_LINK_STATUS.get()
            explicit = otp_link_status if otp_link_status is not None else otp_link_filter
            eff = normalize_otp_link_filter(explicit) if explicit is not None else cur
            token = _ACTIVE_OTP_LINK_STATUS.set(eff) if eff != cur else None
            try:
                snapshot = orig_list_plan_statuses(*args, **kwargs)
            finally:
                if token is not None:
                    _ACTIVE_OTP_LINK_STATUS.reset(token)
            if isinstance(snapshot, dict):
                items = snapshot.get("items") or []
                ids = [int(it["id"]) for it in items if isinstance(it, dict) and it.get("id") is not None]
                otp_map = _fetch_compact_otp_link_map(d, ids) if ids else {}
                sig_rows = []
                for it in items:
                    if not isinstance(it, dict) or it.get("id") is None:
                        continue
                    aid = int(it["id"])
                    fields = otp_map.get(aid) or {"otp_link_set": False}
                    it.update(fields)
                    sig_rows.append((
                        aid,
                        fields.get("otp_link_set", False),
                        fields.get("otp_link_expired", False),
                        fields.get("otp_link_endpoint", ""),
                        fields.get("otp_link_exp"),
                        fields.get("otp_link_updated_at", ""),
                    ))
                otp_sig = hashlib.sha1(
                    json.dumps(sig_rows, separators=(",", ":")).encode("utf-8")
                ).hexdigest()[:8]
                snapshot["revision"] = f"{snapshot.get('revision') or ''}:{otp_sig}"
            return snapshot

        @wraps(orig_inspection_selection_ids)
        def _inspection_selection_ids_with_otp_link(conn, *, archived, mode, selection, only_account_id=None):
            flt = (selection or {}).get("filters") if (selection or {}).get("scope") == "filtered" else None
            eff = normalize_otp_link_filter((flt or {}).get("otp_link_status"))
            cur = _ACTIVE_OTP_LINK_STATUS.get()
            if eff == cur:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            token = _ACTIVE_OTP_LINK_STATUS.set(eff)
            try:
                return orig_inspection_selection_ids(
                    conn,
                    archived=archived,
                    mode=mode,
                    selection=selection,
                    only_account_id=only_account_id,
                )
            finally:
                _ACTIVE_OTP_LINK_STATUS.reset(token)

        d._ensure_sqlite = _ensure_sqlite_with_otp_link_index
        d._account_filter_sql = _account_filter_sql_with_otp_link
        d.list_accounts = _wrap_otp_link_query(orig_list_accounts)
        d.list_accounts_page = _wrap_otp_link_query(orig_list_accounts_page)
        d.list_account_plan_check_statuses = _list_plan_statuses_with_otp_link
        d._inspection_selection_ids = _inspection_selection_ids_with_otp_link

        if callable(orig_finish_email_change):
            @wraps(orig_finish_email_change)
            def _finish_email_change_clear_stale_otp(acc_id: int, *args, **kwargs):
                updated = orig_finish_email_change(acc_id, *args, **kwargs)
                ok_flag = bool(kwargs.get("ok"))
                new_email = kwargs.get("new_email")
                if updated and ok_flag and new_email:
                    with d._LOCK, d._account_for_update(int(acc_id)) as row:
                        if row is not None:
                            cur_email = normalize_email(row.get("email"))
                            saved_email = normalize_email(row.get("otp_link_email"))
                            has_any = any(k in row for k in OTP_LINK_FIELDS)
                            if has_any and (not saved_email or saved_email != cur_email):
                                for key in OTP_LINK_FIELDS:
                                    row.pop(key, None)
                                row["updated_at"] = d._now()
                return updated

            d.finish_account_email_change = _finish_email_change_clear_stale_otp

        _INSTALLED_DB = True


def _extract_request_otp_link_arg(request_obj) -> str | None:
    raw = request_obj.args.get("otp_link_status") or request_obj.args.get("otp_link_filter") or ""
    return normalize_otp_link_filter(raw)


def install_webui(app) -> None:
    """挂载取码链接列表脱敏字段、otp_link_status 筛选透传与 login_credentials_with_otp 复制字段（幂等）。"""
    from flask import make_response, request
    from webui import app as webui_app_mod

    install_db(_get_db())

    # 1) 账号精简列表仅附带布尔/过期元数据，不暴露带 sig 的原始取码链接
    orig_compact = webui_app_mod._compact_account_for_list
    if not getattr(orig_compact, "_otp_gateway_ext_wrapped", False):
        @wraps(orig_compact)
        def _compact_with_otp_link(row: dict) -> dict:
            out = orig_compact(row)
            out.update(compact_otp_link_fields(row))
            return out

        _compact_with_otp_link._otp_gateway_ext_wrapped = True
        webui_app_mod._compact_account_for_list = _compact_with_otp_link

    # 2) 按需读取/批量复制扩展：login_credentials_with_otp 与 otp_link
    orig_secret_val = webui_app_mod._account_secret_value
    if not getattr(orig_secret_val, "_otp_gateway_ext_wrapped", False):
        @wraps(orig_secret_val)
        def _secret_value_with_otp_link(row: dict, field: str) -> str:
            norm = (field or "").strip()
            if norm == "login_credentials_with_otp":
                return format_login_credentials_with_otp(row)
            if norm == "otp_link":
                return get_saved_otp_link_info(row)["url"]
            return orig_secret_val(row, field)

        _secret_value_with_otp_link._otp_gateway_ext_wrapped = True
        webui_app_mod._account_secret_value = _secret_value_with_otp_link

    # 3) /api/accounts 与 /api/accounts/plan-check-status 透传 otp_link_status
    for endpoint in ("api_accounts", "api_account_plan_check_status"):
        orig_view = app.view_functions.get(endpoint)
        if orig_view is None or getattr(orig_view, "_otp_gateway_ext_wrapped", False):
            continue

        def _make_filter_wrapped(view_fn):
            @wraps(view_fn)
            def _wrapped(*args, **kwargs):
                eff = _extract_request_otp_link_arg(request)
                if not eff:
                    return view_fn(*args, **kwargs)
                token = _ACTIVE_OTP_LINK_STATUS.set(eff)
                try:
                    return view_fn(*args, **kwargs)
                finally:
                    _ACTIVE_OTP_LINK_STATUS.reset(token)

            _wrapped._otp_gateway_ext_wrapped = True
            return _wrapped

        app.view_functions[endpoint] = _make_filter_wrapped(orig_view)

    # 4) 读取带签名取码链接时强制禁止缓存
    for endpoint in ("api_account_secret", "api_accounts_secret_bulk"):
        orig_view = app.view_functions.get(endpoint)
        if orig_view is None or getattr(orig_view, "_otp_gateway_nostore_wrapped", False):
            continue

        def _make_nostore_wrapped(view_fn, ep_name: str):
            @wraps(view_fn)
            def _wrapped(*args, **kwargs):
                if ep_name == "api_account_secret":
                    field = str(request.args.get("field") or "").strip()
                else:
                    body = request.get_json(silent=True) or {}
                    field = str(body.get("field") or "").strip() if isinstance(body, dict) else ""
                result = view_fn(*args, **kwargs)
                if field in _OTP_LINK_SECRET_FIELDS:
                    resp = make_response(result)
                    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
                    resp.headers["Pragma"] = "no-cache"
                    return resp
                return result

            _wrapped._otp_gateway_nostore_wrapped = True
            return _wrapped

        app.view_functions[endpoint] = _make_nostore_wrapped(orig_view, endpoint)
