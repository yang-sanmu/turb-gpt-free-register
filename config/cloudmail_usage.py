# -*- coding: utf-8 -*-
"""Cloud Mail / OTP Gateway（Cloudflare 免费额度）用量监控独立配置模块。

遵循 AGENTS.md：独立配置模块，所有运行时配置均持久化在项目根 `.env` 中，
无需修改上游 `config/__init__.py` 或 `config/env_loader.py`。
API Token 仅在后端用于请求 Cloudflare GraphQL Analytics API，绝不回显给浏览器。
"""
from __future__ import annotations

from config.env_loader import apply_env_overrides, load_env

# ---- CF 账号 #1：Cloud Mail 主站 ----
CLOUDMAIL_CF_ACCOUNT_ID = ""
CLOUDMAIL_CF_API_TOKEN = ""
CLOUDMAIL_CF_LABEL = "Cloud Mail"

# ---- CF 账号 #2：OTP Gateway（可选）----
OTP_GATEWAY_CF_ACCOUNT_ID = ""
OTP_GATEWAY_CF_API_TOKEN = ""
OTP_GATEWAY_CF_LABEL = "OTP Gateway"

# ---- 通用查询与告警阈值 ----
# 可选代理地址（如 http://127.0.0.1:7897 或 socks5h://127.0.0.1:7897）；留空直连 Cloudflare API
CLOUDMAIL_USAGE_PROXY = ""
# 内存缓存秒数（默认 180 秒 = 3 分钟，匹配 Cloudflare Analytics 1~5 分钟官方统计延迟）
CLOUDMAIL_USAGE_CACHE_SECONDS = 180
# 单次 GraphQL 请求超时（秒）
CLOUDMAIL_USAGE_TIMEOUT = 15
# 视觉告警阈值（百分比）
CLOUDMAIL_USAGE_WARN_PERCENT = 80
CLOUDMAIL_USAGE_CRITICAL_PERCENT = 90

_ENV_SCHEMA: dict[str, str] = {
    "CLOUDMAIL_CF_ACCOUNT_ID": "str",
    "CLOUDMAIL_CF_API_TOKEN": "str",
    "CLOUDMAIL_CF_LABEL": "str",
    "OTP_GATEWAY_CF_ACCOUNT_ID": "str",
    "OTP_GATEWAY_CF_API_TOKEN": "str",
    "OTP_GATEWAY_CF_LABEL": "str",
    "CLOUDMAIL_USAGE_PROXY": "str",
    "CLOUDMAIL_USAGE_CACHE_SECONDS": "int",
    "CLOUDMAIL_USAGE_TIMEOUT": "int",
    "CLOUDMAIL_USAGE_WARN_PERCENT": "int",
    "CLOUDMAIL_USAGE_CRITICAL_PERCENT": "int",
}

_DEFAULTS: dict[str, object] = {
    "CLOUDMAIL_CF_ACCOUNT_ID": "",
    "CLOUDMAIL_CF_API_TOKEN": "",
    "CLOUDMAIL_CF_LABEL": "Cloud Mail",
    "OTP_GATEWAY_CF_ACCOUNT_ID": "",
    "OTP_GATEWAY_CF_API_TOKEN": "",
    "OTP_GATEWAY_CF_LABEL": "OTP Gateway",
    "CLOUDMAIL_USAGE_PROXY": "",
    "CLOUDMAIL_USAGE_CACHE_SECONDS": 180,
    "CLOUDMAIL_USAGE_TIMEOUT": 15,
    "CLOUDMAIL_USAGE_WARN_PERCENT": 80,
    "CLOUDMAIL_USAGE_CRITICAL_PERCENT": 90,
}


def reload() -> None:
    """从 `.env` 重新加载配置（先重置为默认值，确保清空的项不会残留旧值）。"""
    load_env(override=True)
    ns = globals()
    for k, v in _DEFAULTS.items():
        ns[k] = v
    apply_env_overrides(ns, _ENV_SCHEMA)


apply_env_overrides(globals(), _ENV_SCHEMA)
