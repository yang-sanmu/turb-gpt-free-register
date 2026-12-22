# -*- coding: utf-8 -*-
"""「一条龙」子渠道注册表。

新增其他一条龙渠道时，只需实现 OneStopProvider 子类并登记到 PROVIDERS。
"""
from __future__ import annotations

from config import one_stop as cfg
from core.one_stop_providers.base import OneStopProvider, OneStopRunContext
from core.one_stop_providers.sboai_upi import SboaiUpiOneStopProvider
from core.one_stop_providers.seashore_upi import SeashoreUpiOneStopProvider

PROVIDERS: dict[str, OneStopProvider] = {
    "sboai_upi": SboaiUpiOneStopProvider(),
    "seashore_upi": SeashoreUpiOneStopProvider(),
}


def list_providers() -> list[dict[str, str]]:
    return [
        {
            "name": p.name,
            "label": p.label,
            "payment_method": p.payment_method,
        }
        for p in PROVIDERS.values()
    ]


def get_provider(name: str | None = None) -> OneStopProvider:
    key = str(name if name is not None else getattr(cfg, "ONE_STOP_PROVIDER", "sboai_upi") or "sboai_upi").strip().lower()
    provider = PROVIDERS.get(key)
    if provider is None:
        raise ValueError(f"一条龙渠道无效：{key}，可选：{' / '.join(PROVIDERS)}")
    return provider


def active_provider() -> OneStopProvider:
    return get_provider(None)


__all__ = [
    "OneStopProvider",
    "OneStopRunContext",
    "PROVIDERS",
    "active_provider",
    "get_provider",
    "list_providers",
]
