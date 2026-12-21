# -*- coding: utf-8 -*-
"""封号邮件自动监控、小铺未售删库与封号率统计独立配置模块。

遵循 AGENTS.md：独立配置模块，所有运行时配置均持久化在项目根 `.env` 中，
无需修改上游 `config/__init__.py`。
"""
from __future__ import annotations

from config.env_loader import apply_env_overrides, load_env

# 是否开启后台定时增量拉取 Cloud Mail 封号邮件
BAN_MONITOR_ENABLED = True

# 后台增量同步间隔（分钟，3–1440，默认 10 分钟）
BAN_MONITOR_INTERVAL_MINUTES = 10

# 检测到封号邮件时是否自动去链动小铺全商品匹配并删除未售库存
BAN_MONITOR_AUTO_DELETE_WZYP_STOCK = True

# 售出后多少分钟内封号触发补发提醒（默认 30 分钟；封号后售出始终触发）
BAN_MONITOR_REISSUE_WINDOW_MINUTES = 30

# 未上架且账号未填单号成本的封号 Plus 账号默认兜底成本（元；留空表示不兜底并计为缺失成本）
BAN_MONITOR_DEFAULT_PLUS_COST = ""

_ENV_SCHEMA: dict[str, str] = {
    "BAN_MONITOR_ENABLED": "bool",
    "BAN_MONITOR_INTERVAL_MINUTES": "int",
    "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK": "bool",
    "BAN_MONITOR_REISSUE_WINDOW_MINUTES": "int",
    "BAN_MONITOR_DEFAULT_PLUS_COST": "str",
}

_DEFAULTS: dict[str, object] = {
    "BAN_MONITOR_ENABLED": True,
    "BAN_MONITOR_INTERVAL_MINUTES": 10,
    "BAN_MONITOR_AUTO_DELETE_WZYP_STOCK": True,
    "BAN_MONITOR_REISSUE_WINDOW_MINUTES": 30,
    "BAN_MONITOR_DEFAULT_PLUS_COST": "",
}


def reload() -> None:
    """从 `.env` 重新加载封号监控配置（热更新，不依赖上游 config.reload_all）。"""
    load_env(override=True)
    ns = globals()
    for k, v in _DEFAULTS.items():
        ns[k] = v
    apply_env_overrides(ns, _ENV_SCHEMA)


apply_env_overrides(globals(), _ENV_SCHEMA)
