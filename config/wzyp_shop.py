# -*- coding: utf-8 -*-
"""链动小铺（wzyp.cn）独立对接配置模块。

遵循 AGENTS.md：独立配置模块，所有运行时配置均持久化在项目根 `.env` 中，
无需修改上游 `config/__init__.py`。
敏感字段（`WZYP_MERCHANT_TOKEN`、`WZYP_COOKIE`、`WZYP_PASSWORD`、`WZYP_SAFECODE`）
仅在后端内存与请求中使用，绝不通过状态接口回显给浏览器。
"""
from __future__ import annotations

from config.env_loader import apply_env_overrides, load_env

# 链动小铺商户站点根地址
WZYP_BASE_URL = "https://wzyp.cn"

# 鉴权 Token（对应请求头 Merchant-Token；只写不回显）
WZYP_MERCHANT_TOKEN = ""

# 可选浏览器 Cookie（若服务端额外校验会话 Cookie 时使用；只写不回显）
WZYP_COOKIE = ""

# 可选商户登录账号密码（用于配置页一键登录换取 Token 或失效后自动重登；密码/二级密码只写不回显）
WZYP_USERNAME = ""
WZYP_PASSWORD = ""
WZYP_SAFECODE = ""

# 可选代理地址（留空直连）
WZYP_PROXY = ""

# 单次 HTTP 请求超时（秒）
WZYP_REQUEST_TIMEOUT = 20

# 后台定时同步开关与轮询间隔（分钟，最小 3，最大 1440）
WZYP_SYNC_ENABLED = False
WZYP_SYNC_INTERVAL_MINUTES = 10

# 首次增量同步起始日期（YYYY-MM-DD；留空表示从开启/首次同步当天 00:00:00 起）
WZYP_SYNC_START_DATE = ""

# 增量订单回看缓冲秒数（默认 7200 = 2 小时，防止下单与支付跨同步边界漏单）
WZYP_ORDER_OVERLAP_SECONDS = 7200

# 退款复核滚动窗口（小时，默认 48 小时，安全覆盖 24h 冻结期及次日 0 时 D1H0 结算）
WZYP_REFUND_WINDOW_HOURS = 48

# 批量拉取订单详情时的节流间隔（毫秒，避免高频请求触发站方频率校验）
WZYP_REQUEST_DELAY_MS = 800

_ENV_SCHEMA: dict[str, str] = {
    "WZYP_BASE_URL": "str",
    "WZYP_MERCHANT_TOKEN": "str",
    "WZYP_COOKIE": "str",
    "WZYP_USERNAME": "str",
    "WZYP_PASSWORD": "str",
    "WZYP_SAFECODE": "str",
    "WZYP_PROXY": "str",
    "WZYP_REQUEST_TIMEOUT": "int",
    "WZYP_SYNC_ENABLED": "bool",
    "WZYP_SYNC_INTERVAL_MINUTES": "int",
    "WZYP_SYNC_START_DATE": "str",
    "WZYP_ORDER_OVERLAP_SECONDS": "int",
    "WZYP_REFUND_WINDOW_HOURS": "int",
    "WZYP_REQUEST_DELAY_MS": "int",
}

_DEFAULTS: dict[str, object] = {
    "WZYP_BASE_URL": "https://wzyp.cn",
    "WZYP_MERCHANT_TOKEN": "",
    "WZYP_COOKIE": "",
    "WZYP_USERNAME": "",
    "WZYP_PASSWORD": "",
    "WZYP_SAFECODE": "",
    "WZYP_PROXY": "",
    "WZYP_REQUEST_TIMEOUT": 20,
    "WZYP_SYNC_ENABLED": False,
    "WZYP_SYNC_INTERVAL_MINUTES": 10,
    "WZYP_SYNC_START_DATE": "",
    "WZYP_ORDER_OVERLAP_SECONDS": 7200,
    "WZYP_REFUND_WINDOW_HOURS": 48,
    "WZYP_REQUEST_DELAY_MS": 800,
}


def reload() -> None:
    """从 `.env` 重新加载链动小铺配置（热更新，不依赖上游 config.reload_all）。"""
    load_env(override=True)
    ns = globals()
    for k, v in _DEFAULTS.items():
        ns[k] = v
    apply_env_overrides(ns, _ENV_SCHEMA)


apply_env_overrides(globals(), _ENV_SCHEMA)
