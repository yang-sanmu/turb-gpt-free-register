# -*- coding: utf-8 -*-
"""Cloud Mail / OTP Gateway（Cloudflare 免费额度）实时用量查询扩展模块。

遵循 AGENTS.md：独立模块，零侵入上游业务逻辑；通过 `core/db_perf_ext.install_webui(app)` 挂载路由。

特点：
1. 直接调用 Cloudflare GraphQL Analytics API（`https://api.cloudflare.com/client/v4/graphql`），
   0 消耗 Cloud Mail / OTP Gateway 自身的 Worker、D1 或 KV 额度；即使主站已被打穿也能查到真实用量。
2. 支持双 Cloudflare 账号同屏监控：
   - `cloudmail`（CF 账号 #1：D1 写/读/存储、Workers 请求、KV 读/写/删/列、Durable Objects）
   - `otp_gateway`（CF 账号 #2：Workers 请求/子请求/错误，以及按需展示 D1/KV）
3. 只读 API Token（仅需 `Account Analytics: Read`）只保存在 `.env`，绝不回显给前端、绝不打入日志、
   请求禁用重定向防止凭据泄露。
4. 内置按 `(slot, account_id, token_fingerprint, utc_date)` 隔离的内存缓存与并发单飞锁，
   跨 UTC 00:00（北京时间 08:00）自动切日清缓存。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests

from config import cloudmail_usage as _cfg

logger = logging.getLogger(__name__)

CLOUDFLARE_GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql"
_BEIJING_TZ = timezone(timedelta(hours=8))
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_VALID_SLOTS = ("cloudmail", "otp_gateway")

# Cloudflare Free Plan 每日/总计免费上限（每日额度均按 UTC 00:00 / 北京时间 08:00 重置）
FREE_TIER_LIMITS: dict[str, int] = {
    "d1_rows_written": 100_000,
    "d1_rows_read": 5_000_000,
    "d1_storage_bytes": 5_000_000_000,  # 5 GB (SI)
    "workers_requests": 100_000,
    "kv_reads": 100_000,
    "kv_writes": 1_000,
    "kv_deletes": 1_000,
    "kv_lists": 1_000,
    "do_requests": 100_000,
    "do_rows_read": 5_000_000,
    "do_rows_written": 100_000,
    "do_storage_bytes": 5_000_000_000,  # 5 GB (SI)
}

_FULL_USAGE_QUERY = """query AccountUsage($account: string!, $date: Date!, $start: Time!, $end: Time!) {
  viewer {
    accounts(filter: {accountTag: $account}) {
      d1AnalyticsAdaptiveGroups(limit: 100, filter: {date: $date}) {
        sum { rowsRead rowsWritten readQueries writeQueries }
        dimensions { databaseId }
      }
      d1StorageAdaptiveGroups(limit: 100, filter: {date: $date}) {
        max { databaseSizeBytes }
        dimensions { databaseId }
      }
      workersInvocationsAdaptive(limit: 100, filter: {datetime_geq: $start, datetime_leq: $end}) {
        sum { requests subrequests errors }
        dimensions { scriptName }
      }
      kvOperationsAdaptiveGroups(limit: 100, filter: {date: $date}) {
        sum { requests }
        dimensions { actionType }
      }
      durableObjectsInvocationsAdaptiveGroups(limit: 100, filter: {date: $date}) {
        sum { requests errors }
      }
      durableObjectsPeriodicGroups(limit: 100, filter: {date: $date}) {
        sum { rowsRead rowsWritten }
      }
      durableObjectsSqlStorageGroups(limit: 100, filter: {date: $date}) {
        max { storedBytes }
      }
    }
  }
}"""

_CORE_USAGE_QUERY = """query AccountUsageCore($account: string!, $date: Date!, $start: Time!, $end: Time!) {
  viewer {
    accounts(filter: {accountTag: $account}) {
      d1AnalyticsAdaptiveGroups(limit: 100, filter: {date: $date}) {
        sum { rowsRead rowsWritten readQueries writeQueries }
      }
      workersInvocationsAdaptive(limit: 100, filter: {datetime_geq: $start, datetime_leq: $end}) {
        sum { requests subrequests errors }
        dimensions { scriptName }
      }
      kvOperationsAdaptiveGroups(limit: 100, filter: {date: $date}) {
        sum { requests }
        dimensions { actionType }
      }
    }
  }
}"""

_STATUS_SEVERITY: dict[str, int] = {
    "unconfigured": 0,
    "ok": 1,
    "warn": 2,
    "critical": 3,
    "exhausted": 4,
    "error": 2,
}
_ERROR_BACKOFF_SECONDS = 30

_CACHE_LOCK = threading.Lock()
_SLOT_FETCH_LOCKS: dict[str, threading.Lock] = {slot: threading.Lock() for slot in _VALID_SLOTS}
_USAGE_CACHE: dict[str, dict[str, Any]] = {}
_ERROR_BACKOFF: dict[str, dict[str, Any]] = {}


class CloudMailUsageError(ValueError):
    """配置校验失败或 Cloudflare Analytics 查询异常。"""


def validate_account_id(raw: Any, *, allow_empty: bool = True) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        if allow_empty:
            return ""
        raise CloudMailUsageError("Account ID 不能为空")
    if not _ACCOUNT_ID_RE.match(text):
        raise CloudMailUsageError("Account ID 格式无效，应为 32 位十六进制字符串（如 01234567...）")
    return text


def validate_api_token(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if any(ch.isspace() for ch in text):
        raise CloudMailUsageError("API Token 不能包含空格或换行符")
    if len(text) < 16:
        raise CloudMailUsageError("API Token 长度过短，请粘贴完整的 Cloudflare API Token")
    return text


def validate_proxy_url(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if any(ch.isspace() for ch in text):
        raise CloudMailUsageError("代理地址不能包含空白字符")
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https", "socks5", "socks5h") or not parsed.hostname:
        raise CloudMailUsageError("代理地址格式无效，例如 http://127.0.0.1:7897 或 socks5h://127.0.0.1:7897")
    return text


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        if isinstance(raw, bool):
            return default
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _effective_thresholds() -> tuple[int, int]:
    warn = _clamp_int(getattr(_cfg, "CLOUDMAIL_USAGE_WARN_PERCENT", 80), 80, 10, 99)
    crit = _clamp_int(getattr(_cfg, "CLOUDMAIL_USAGE_CRITICAL_PERCENT", 90), 90, 10, 100)
    if crit < warn:
        crit = warn
    return warn, crit


def _effective_cache_seconds() -> int:
    return _clamp_int(getattr(_cfg, "CLOUDMAIL_USAGE_CACHE_SECONDS", 180), 180, 30, 1800)


def _effective_timeout() -> int:
    return _clamp_int(getattr(_cfg, "CLOUDMAIL_USAGE_TIMEOUT", 15), 15, 5, 60)


def _effective_proxy(override: str | None = None) -> str:
    if override is not None:
        return str(override).strip()
    return str(getattr(_cfg, "CLOUDMAIL_USAGE_PROXY", "") or "").strip()


def _slot_config(slot: str) -> dict[str, Any]:
    if slot == "cloudmail":
        account_id = str(getattr(_cfg, "CLOUDMAIL_CF_ACCOUNT_ID", "") or "").strip().lower()
        token = str(getattr(_cfg, "CLOUDMAIL_CF_API_TOKEN", "") or "").strip()
        label = str(getattr(_cfg, "CLOUDMAIL_CF_LABEL", "") or "Cloud Mail").strip() or "Cloud Mail"
    elif slot == "otp_gateway":
        account_id = str(getattr(_cfg, "OTP_GATEWAY_CF_ACCOUNT_ID", "") or "").strip().lower()
        token = str(getattr(_cfg, "OTP_GATEWAY_CF_API_TOKEN", "") or "").strip()
        label = str(getattr(_cfg, "OTP_GATEWAY_CF_LABEL", "") or "OTP Gateway").strip() or "OTP Gateway"
    else:
        raise CloudMailUsageError(f"不支持的监控槽位：{slot}")
    return {
        "slot": slot,
        "label": label,
        "account_id": account_id,
        "api_token": token,
        "configured": bool(account_id and token),
        "has_token": bool(token),
        "token_length": len(token) if token else 0,
    }


def _token_fingerprint(token: str) -> str:
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _reset_clock_info(now_utc: datetime | None = None) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    utc_date = now.strftime("%Y-%m-%d")
    next_reset_utc = (now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
    reset_in_seconds = max(0, int((next_reset_utc - now).total_seconds()))
    next_reset_bj = next_reset_utc.astimezone(_BEIJING_TZ)
    return {
        "utc_date": utc_date,
        "reset_at_utc": next_reset_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reset_at_beijing": next_reset_bj.strftime("%Y-%m-%d %H:%M"),
        "reset_in_seconds": reset_in_seconds,
    }


def _safe_nonneg_int(value: Any) -> int:
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _parse_strict_int(raw: Any, label: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or raw is None:
        raise CloudMailUsageError(f"{label}必须是整数")
    if isinstance(raw, float):
        if not raw.is_integer():
            raise CloudMailUsageError(f"{label}必须是整数")
        val = int(raw)
    else:
        text = str(raw).strip()
        if not text:
            raise CloudMailUsageError(f"{label}必须是整数")
        try:
            val = int(text)
        except ValueError as exc:
            raise CloudMailUsageError(f"{label}必须是整数") from exc
    if val < lo or val > hi:
        raise CloudMailUsageError(f"{label}范围为 {lo} ~ {hi}")
    return val


def _classify_usage(used: int, limit: int, warn_percent: int, critical_percent: int) -> tuple[float, str]:
    if limit <= 0:
        return 0.0, "ok"
    raw_percent = (used / limit) * 100.0
    display_percent = round(raw_percent, 1)
    if used >= limit:
        return max(100.0, display_percent), "exhausted"
    # 尚未达到上限时避免四舍五入显示 100.0% 误报已打穿
    if display_percent >= 100.0:
        display_percent = 99.9
    if raw_percent >= float(critical_percent):
        return display_percent, "critical"
    if raw_percent >= float(warn_percent):
        return display_percent, "warn"
    return display_percent, "ok"


def _status_label(status: str) -> str:
    return {
        "ok": "正常",
        "warn": "预警",
        "critical": "紧急",
        "exhausted": "已打穿",
        "error": "查询失败",
        "unconfigured": "未配置",
    }.get(status, status)


def _build_metric(
    key: str,
    label: str,
    short_label: str,
    group: str,
    used: int,
    limit: int,
    unit: str,
    warn_percent: int,
    critical_percent: int,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    percent, status = _classify_usage(int(used), int(limit), warn_percent, critical_percent)
    item: dict[str, Any] = {
        "key": key,
        "label": label,
        "short_label": short_label,
        "group": group,
        "used": int(used),
        "limit": int(limit),
        "remaining": max(0, int(limit) - int(used)),
        "unit": unit,
        "percent": percent,
        "status": status,
        "status_label": _status_label(status),
    }
    if extra:
        item.update(extra)
    return item


def _parse_account_graphql_node(
    node: dict[str, Any],
    *,
    slot: str,
    warn_percent: int,
    critical_percent: int,
) -> dict[str, Any]:
    # 1. D1 analytics (sum across all D1 databases in account)
    d1_rows_read = 0
    d1_rows_written = 0
    d1_read_queries = 0
    d1_write_queries = 0
    for row in node.get("d1AnalyticsAdaptiveGroups") or []:
        if not isinstance(row, dict):
            continue
        s = row.get("sum") or {}
        d1_rows_read += _safe_nonneg_int(s.get("rowsRead"))
        d1_rows_written += _safe_nonneg_int(s.get("rowsWritten"))
        d1_read_queries += _safe_nonneg_int(s.get("readQueries"))
        d1_write_queries += _safe_nonneg_int(s.get("writeQueries"))

    # 2. D1 storage (max per databaseId, then sum across account databases)
    d1_db_sizes: dict[str, int] = {}
    for idx, row in enumerate(node.get("d1StorageAdaptiveGroups") or []):
        if not isinstance(row, dict):
            continue
        m = row.get("max") or {}
        dim = row.get("dimensions") or {}
        db_id = str(dim.get("databaseId") or f"db_{idx}")
        sz = _safe_nonneg_int(m.get("databaseSizeBytes"))
        if sz > d1_db_sizes.get(db_id, 0):
            d1_db_sizes[db_id] = sz
    d1_storage_bytes = sum(d1_db_sizes.values())

    # 3. Workers invocations (aggregate by scriptName + total)
    script_map: dict[str, dict[str, int]] = {}
    workers_requests = 0
    workers_subrequests = 0
    workers_errors = 0
    for row in node.get("workersInvocationsAdaptive") or []:
        if not isinstance(row, dict):
            continue
        s = row.get("sum") or {}
        dim = row.get("dimensions") or {}
        name = str(dim.get("scriptName") or "(unknown)")
        reqs = _safe_nonneg_int(s.get("requests"))
        subreqs = _safe_nonneg_int(s.get("subrequests"))
        errs = _safe_nonneg_int(s.get("errors"))
        workers_requests += reqs
        workers_subrequests += subreqs
        workers_errors += errs
        bucket = script_map.setdefault(name, {"requests": 0, "subrequests": 0, "errors": 0})
        bucket["requests"] += reqs
        bucket["subrequests"] += subreqs
        bucket["errors"] += errs
    scripts = [
        {"script_name": name, **vals}
        for name, vals in sorted(script_map.items(), key=lambda kv: kv[1]["requests"], reverse=True)
    ]

    # 4. KV operations by actionType
    kv_counts = {"read": 0, "write": 0, "delete": 0, "list": 0}
    for row in node.get("kvOperationsAdaptiveGroups") or []:
        if not isinstance(row, dict):
            continue
        s = row.get("sum") or {}
        dim = row.get("dimensions") or {}
        action = str(dim.get("actionType") or "").strip().lower()
        if action in kv_counts:
            kv_counts[action] += _safe_nonneg_int(s.get("requests"))

    # 5. Durable Objects
    do_requests = 0
    do_errors = 0
    for row in node.get("durableObjectsInvocationsAdaptiveGroups") or []:
        if not isinstance(row, dict):
            continue
        s = row.get("sum") or {}
        do_requests += _safe_nonneg_int(s.get("requests"))
        do_errors += _safe_nonneg_int(s.get("errors"))

    do_rows_read = 0
    do_rows_written = 0
    for row in node.get("durableObjectsPeriodicGroups") or []:
        if not isinstance(row, dict):
            continue
        s = row.get("sum") or {}
        do_rows_read += _safe_nonneg_int(s.get("rowsRead"))
        do_rows_written += _safe_nonneg_int(s.get("rowsWritten"))

    do_storage_bytes = 0
    for row in node.get("durableObjectsSqlStorageGroups") or []:
        if not isinstance(row, dict):
            continue
        m = row.get("max") or {}
        sz = _safe_nonneg_int(m.get("storedBytes"))
        if sz > do_storage_bytes:
            do_storage_bytes = sz

    metrics: dict[str, dict[str, Any]] = {
        "d1_rows_written": _build_metric(
            "d1_rows_written", "D1 写入行数", "D1写", "d1",
            d1_rows_written, FREE_TIER_LIMITS["d1_rows_written"], "行",
            warn_percent, critical_percent,
            extra={"queries": d1_write_queries},
        ),
        "d1_rows_read": _build_metric(
            "d1_rows_read", "D1 读取行数", "D1读", "d1",
            d1_rows_read, FREE_TIER_LIMITS["d1_rows_read"], "行",
            warn_percent, critical_percent,
            extra={"queries": d1_read_queries},
        ),
        "d1_storage_bytes": _build_metric(
            "d1_storage_bytes", "D1 存储空间", "D1存储", "d1",
            d1_storage_bytes, FREE_TIER_LIMITS["d1_storage_bytes"], "bytes",
            warn_percent, critical_percent,
        ),
        "workers_requests": _build_metric(
            "workers_requests", "Workers 请求数", "Worker", "workers",
            workers_requests, FREE_TIER_LIMITS["workers_requests"], "次",
            warn_percent, critical_percent,
            extra={"subrequests": workers_subrequests, "errors": workers_errors},
        ),
        "kv_reads": _build_metric(
            "kv_reads", "KV 读取次数", "KV读", "kv",
            kv_counts["read"], FREE_TIER_LIMITS["kv_reads"], "次",
            warn_percent, critical_percent,
        ),
        "kv_writes": _build_metric(
            "kv_writes", "KV 写入次数", "KV写", "kv",
            kv_counts["write"], FREE_TIER_LIMITS["kv_writes"], "次",
            warn_percent, critical_percent,
        ),
        "kv_deletes": _build_metric(
            "kv_deletes", "KV 删除次数", "KV删", "kv",
            kv_counts["delete"], FREE_TIER_LIMITS["kv_deletes"], "次",
            warn_percent, critical_percent,
        ),
        "kv_lists": _build_metric(
            "kv_lists", "KV 列表次数", "KV列", "kv",
            kv_counts["list"], FREE_TIER_LIMITS["kv_lists"], "次",
            warn_percent, critical_percent,
        ),
        "do_requests": _build_metric(
            "do_requests", "DO 请求数", "DO请求", "durable_objects",
            do_requests, FREE_TIER_LIMITS["do_requests"], "次",
            warn_percent, critical_percent,
            extra={"errors": do_errors},
        ),
        "do_rows_read": _build_metric(
            "do_rows_read", "DO SQLite 读取", "DO读", "durable_objects",
            do_rows_read, FREE_TIER_LIMITS["do_rows_read"], "行",
            warn_percent, critical_percent,
        ),
        "do_rows_written": _build_metric(
            "do_rows_written", "DO SQLite 写入", "DO写", "durable_objects",
            do_rows_written, FREE_TIER_LIMITS["do_rows_written"], "行",
            warn_percent, critical_percent,
        ),
        "do_storage_bytes": _build_metric(
            "do_storage_bytes", "DO SQLite 存储", "DO存储", "durable_objects",
            do_storage_bytes, FREE_TIER_LIMITS["do_storage_bytes"], "bytes",
            warn_percent, critical_percent,
        ),
    }

    # 侧边栏摘要指标（Cloud Mail 优先盯 D1写 / D1读 / Worker / KV写；OTP Gateway 优先盯 Worker）
    if slot == "cloudmail":
        highlight_keys = ["d1_rows_written", "d1_rows_read", "workers_requests", "kv_writes"]
    else:
        highlight_keys = ["workers_requests"]
        for extra_key in ("d1_rows_written", "kv_writes"):
            if metrics[extra_key]["used"] > 0:
                highlight_keys.append(extra_key)

    # 账户峰值状态按告警级别与真实比例最大值决定（任何一项接近打穿都会触发预警）
    peak_metric = max(
        metrics.values(),
        key=lambda m: (
            _STATUS_SEVERITY.get(str(m["status"]), 0),
            (m["used"] / m["limit"]) if m["limit"] > 0 else 0.0,
            m["used"],
        ),
    )
    has_do_activity = any(
        metrics[k]["used"] > 0 for k in ("do_requests", "do_rows_read", "do_rows_written", "do_storage_bytes")
    )
    has_d1_activity = any(
        metrics[k]["used"] > 0 for k in ("d1_rows_written", "d1_rows_read", "d1_storage_bytes")
    )
    has_kv_activity = any(
        metrics[k]["used"] > 0 for k in ("kv_reads", "kv_writes", "kv_deletes", "kv_lists")
    )

    return {
        "metrics": metrics,
        "highlights": [metrics[k] for k in highlight_keys],
        "scripts": scripts,
        "peak_percent": peak_metric["percent"],
        "peak_metric_key": peak_metric["key"],
        "peak_metric_label": peak_metric["label"],
        "status": peak_metric["status"],
        "status_label": _status_label(peak_metric["status"]),
        "has_d1_activity": has_d1_activity,
        "has_kv_activity": has_kv_activity,
        "has_do_activity": has_do_activity,
    }


def _execute_graphql(
    *,
    account_id: str,
    api_token: str,
    query: str,
    variables: dict[str, Any],
    proxy_url: str,
    timeout: int,
) -> dict[str, Any]:
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        resp = requests.post(
            CLOUDFLARE_GRAPHQL_URL,
            json={"query": query, "variables": variables},
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.exceptions.Timeout as exc:
        raise CloudMailUsageError(f"连接 Cloudflare Analytics 超时（>{timeout}s），请检查网络或代理设置") from exc
    except requests.exceptions.ProxyError as exc:
        raise CloudMailUsageError("代理连接失败，请检查代理地址是否可用") from exc
    except requests.exceptions.RequestException as exc:
        raise CloudMailUsageError(f"网络请求失败：{type(exc).__name__}") from exc

    if resp.status_code in (301, 302, 303, 307, 308):
        raise CloudMailUsageError("Cloudflare 接口返回异常重定向，已中止请求")
    if resp.status_code == 401:
        raise CloudMailUsageError("API Token 无效或已过期（HTTP 401）")
    if resp.status_code == 403:
        raise CloudMailUsageError("API Token 缺少 Account Analytics: Read 权限或与 Account ID 不匹配（HTTP 403）")
    if resp.status_code == 429:
        raise CloudMailUsageError("Cloudflare Analytics 接口限流（HTTP 429），请稍后重试")
    if resp.status_code != 200:
        raise CloudMailUsageError(f"Cloudflare 接口返回异常状态（HTTP {resp.status_code}）")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise CloudMailUsageError("Cloudflare 返回内容不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise CloudMailUsageError("Cloudflare 返回结构异常")
    return payload


def _extract_error_messages(errors: Any) -> str:
    if not isinstance(errors, list) or not errors:
        return ""
    msgs: list[str] = []
    for err in errors[:3]:
        if isinstance(err, dict):
            msg = str(err.get("message") or "").strip()
            if msg:
                msgs.append(msg)
        elif err:
            msgs.append(str(err).strip())
    return "；".join(msgs)


def query_cloudflare_account_usage(
    *,
    slot: str,
    account_id: str,
    api_token: str,
    label: str = "",
    proxy_url: str | None = None,
    timeout: int | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """实时查询单个 Cloudflare 账号当日（自 UTC 00:00 起）的免费额度用量。"""
    acc_id = validate_account_id(account_id, allow_empty=False)
    token = validate_api_token(api_token)
    if not token:
        raise CloudMailUsageError("API Token 不能为空")
    eff_proxy = validate_proxy_url(_effective_proxy(proxy_url))
    eff_timeout = _clamp_int(timeout if timeout is not None else _effective_timeout(), 15, 5, 60)
    warn_pct, crit_pct = _effective_thresholds()

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    clock = _reset_clock_info(now)
    variables = {
        "account": acc_id,
        "date": clock["utc_date"],
        "start": f"{clock['utc_date']}T00:00:00Z",
        "end": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    t0 = time.monotonic()
    partial_warning = ""
    payload = _execute_graphql(
        account_id=acc_id,
        api_token=token,
        query=_FULL_USAGE_QUERY,
        variables=variables,
        proxy_url=eff_proxy,
        timeout=eff_timeout,
    )
    errors = payload.get("errors")
    accounts = ((payload.get("data") or {}).get("viewer") or {}).get("accounts")

    # 若完整查询因次要数据集（如 DO/Storage）报错导致 accounts 为空，则自动降级为核心数据集重试一次
    if errors and not (isinstance(accounts, list) and accounts):
        err_text = _extract_error_messages(errors)
        # 明显的鉴权/权限错误直接抛出，不盲目降级
        lower_err = err_text.lower()
        if any(k in lower_err for k in ("unauthorized", "not authorized", "permission", "authentication", "forbidden")):
            raise CloudMailUsageError(f"Cloudflare 鉴权失败：{err_text}")
        payload = _execute_graphql(
            account_id=acc_id,
            api_token=token,
            query=_CORE_USAGE_QUERY,
            variables=variables,
            proxy_url=eff_proxy,
            timeout=eff_timeout,
        )
        errors = payload.get("errors")
        accounts = ((payload.get("data") or {}).get("viewer") or {}).get("accounts")
        if errors and not (isinstance(accounts, list) and accounts):
            raise CloudMailUsageError(f"Cloudflare Analytics 查询失败：{_extract_error_messages(errors) or '未知错误'}")
        partial_warning = "部分扩展数据集（D1存储/DO）暂不可用，已降级为核心用量指标"
    elif errors and isinstance(accounts, list) and accounts:
        partial_warning = f"部分字段返回告警：{_extract_error_messages(errors)}"

    if not isinstance(accounts, list) or not accounts or not isinstance(accounts[0], dict):
        raise CloudMailUsageError("未查到对应 Account ID 的分析数据，请确认 Account ID 与 Token 属于同一 Cloudflare 账号且已授予 Account Analytics: Read 权限")

    parsed = _parse_account_graphql_node(
        accounts[0],
        slot=slot,
        warn_percent=warn_pct,
        critical_percent=crit_pct,
    )
    latency_ms = int((time.monotonic() - t0) * 1000)
    fetched_bj = now.astimezone(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "slot": slot,
        "label": label or ("Cloud Mail" if slot == "cloudmail" else "OTP Gateway"),
        "configured": True,
        "ok": True,
        "account_id": acc_id,
        "utc_date": clock["utc_date"],
        "fetched_at": fetched_bj,
        "fetched_ts": int(now.timestamp()),
        "latency_ms": latency_ms,
        "cached": False,
        "stale": False,
        "warning": partial_warning,
        "error": "",
        **parsed,
    }


def clear_cache(slot: str | None = None) -> None:
    with _CACHE_LOCK:
        if slot:
            _USAGE_CACHE.pop(slot, None)
            _ERROR_BACKOFF.pop(slot, None)
        else:
            _USAGE_CACHE.clear()
            _ERROR_BACKOFF.clear()


def _build_slot_error_reply(
    slot: str,
    cfg: dict[str, Any],
    cache_key: tuple[Any, ...],
    err_msg: str,
) -> dict[str, Any]:
    with _CACHE_LOCK:
        entry = _USAGE_CACHE.get(slot)
        if entry and entry.get("cache_key") == cache_key:
            stale_snap = dict(entry["data"])
            stale_snap["cached"] = True
            stale_snap["stale"] = True
            stale_snap["ok"] = False
            stale_snap["error"] = err_msg
            stale_snap["cache_age_seconds"] = int(time.monotonic() - float(entry["stored_mono"]))
            return stale_snap
    return {
        "slot": slot,
        "label": cfg["label"],
        "configured": True,
        "ok": False,
        "account_id": cfg["account_id"],
        "status": "error",
        "status_label": _status_label("error"),
        "peak_percent": 0.0,
        "highlights": [],
        "metrics": {},
        "scripts": [],
        "cached": False,
        "stale": False,
        "error": err_msg,
        "warning": "",
    }


def _get_slot_usage(slot: str, *, force: bool = False) -> dict[str, Any]:
    cfg = _slot_config(slot)
    if not cfg["configured"]:
        return {
            "slot": slot,
            "label": cfg["label"],
            "configured": False,
            "ok": False,
            "account_id": cfg["account_id"],
            "status": "unconfigured",
            "status_label": _status_label("unconfigured"),
            "peak_percent": 0.0,
            "highlights": [],
            "metrics": {},
            "scripts": [],
            "cached": False,
            "stale": False,
            "error": "",
            "warning": "",
        }

    cache_ttl = _effective_cache_seconds()
    clock = _reset_clock_info()
    fp = _token_fingerprint(cfg["api_token"])
    cache_key = (
        cfg["account_id"],
        fp,
        clock["utc_date"],
        _effective_thresholds(),
        cfg["label"],
        _effective_proxy(),
    )
    now_mono = time.monotonic()

    if not force:
        with _CACHE_LOCK:
            entry = _USAGE_CACHE.get(slot)
            if (
                entry
                and entry.get("cache_key") == cache_key
                and (now_mono - float(entry.get("stored_mono", 0.0))) < cache_ttl
            ):
                snap = dict(entry["data"])
                snap["cached"] = True
                snap["stale"] = False
                snap["cache_age_seconds"] = int(now_mono - float(entry["stored_mono"]))
                return snap
            backoff = _ERROR_BACKOFF.get(slot)
            if (
                backoff
                and backoff.get("cache_key") == cache_key
                and (now_mono - float(backoff.get("error_mono", 0.0))) < _ERROR_BACKOFF_SECONDS
            ):
                backoff_err = str(backoff.get("error") or "查询失败")
            else:
                backoff_err = ""
        if backoff_err:
            return _build_slot_error_reply(slot, cfg, cache_key, backoff_err)

    # 同槽位并发单飞，防止页面多标签同时拉取重复请求 Cloudflare
    lock = _SLOT_FETCH_LOCKS[slot]
    with lock:
        now_mono = time.monotonic()
        if not force:
            with _CACHE_LOCK:
                entry = _USAGE_CACHE.get(slot)
                if (
                    entry
                    and entry.get("cache_key") == cache_key
                    and (now_mono - float(entry.get("stored_mono", 0.0))) < cache_ttl
                ):
                    snap = dict(entry["data"])
                    snap["cached"] = True
                    snap["stale"] = False
                    snap["cache_age_seconds"] = int(now_mono - float(entry["stored_mono"]))
                    return snap
                backoff = _ERROR_BACKOFF.get(slot)
                if (
                    backoff
                    and backoff.get("cache_key") == cache_key
                    and (now_mono - float(backoff.get("error_mono", 0.0))) < _ERROR_BACKOFF_SECONDS
                ):
                    backoff_err = str(backoff.get("error") or "查询失败")
                else:
                    backoff_err = ""
            if backoff_err:
                return _build_slot_error_reply(slot, cfg, cache_key, backoff_err)

        try:
            fresh = query_cloudflare_account_usage(
                slot=slot,
                account_id=cfg["account_id"],
                api_token=cfg["api_token"],
                label=cfg["label"],
            )
            with _CACHE_LOCK:
                _USAGE_CACHE[slot] = {
                    "cache_key": cache_key,
                    "stored_mono": time.monotonic(),
                    "data": fresh,
                }
                _ERROR_BACKOFF.pop(slot, None)
            return dict(fresh)
        except Exception as exc:
            err_msg = str(exc) if isinstance(exc, CloudMailUsageError) else f"查询失败：{type(exc).__name__}"
            logger.warning("Cloudflare 用量查询失败 [slot=%s]: %s", slot, err_msg)
            with _CACHE_LOCK:
                _ERROR_BACKOFF[slot] = {
                    "cache_key": cache_key,
                    "error_mono": time.monotonic(),
                    "error": err_msg,
                }
            # 若当日已有旧快照，保留展示并显式标注 stale + 错误原因，不掩盖异常
            return _build_slot_error_reply(slot, cfg, cache_key, err_msg)


def get_config_summary() -> dict[str, Any]:
    """返回脱敏后的配置摘要（绝不返回 API Token 明文）。"""
    cm = _slot_config("cloudmail")
    gw = _slot_config("otp_gateway")
    warn_pct, crit_pct = _effective_thresholds()
    return {
        "cloudmail": {
            "label": cm["label"],
            "account_id": cm["account_id"],
            "configured": cm["configured"],
            "has_token": cm["has_token"],
            "token_length": cm["token_length"],
        },
        "otp_gateway": {
            "label": gw["label"],
            "account_id": gw["account_id"],
            "configured": gw["configured"],
            "has_token": gw["has_token"],
            "token_length": gw["token_length"],
        },
        "proxy_url": _effective_proxy(),
        "cache_seconds": _effective_cache_seconds(),
        "timeout": _effective_timeout(),
        "warn_percent": warn_pct,
        "critical_percent": crit_pct,
    }


def get_usage_status(*, force: bool = False) -> dict[str, Any]:
    """返回双账号（Cloud Mail + OTP Gateway）综合用量状态与配置摘要。"""
    cfg_summary = get_config_summary()
    clock = _reset_clock_info()

    cm_configured = cfg_summary["cloudmail"]["configured"]
    gw_configured = cfg_summary["otp_gateway"]["configured"]

    if cm_configured and gw_configured:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cm = pool.submit(_get_slot_usage, "cloudmail", force=force)
            f_gw = pool.submit(_get_slot_usage, "otp_gateway", force=force)
            accounts = {
                "cloudmail": f_cm.result(),
                "otp_gateway": f_gw.result(),
            }
    else:
        accounts = {
            "cloudmail": _get_slot_usage("cloudmail", force=force),
            "otp_gateway": _get_slot_usage("otp_gateway", force=force),
        }

    configured_slots = [a for a in accounts.values() if a.get("configured")]
    has_any_error = any(not a.get("ok") for a in configured_slots)
    if not configured_slots:
        overall_status = "unconfigured"
        overall_peak = 0.0
        alert_slot = ""
        alert_metric = ""
    else:
        # 优先按真实百分比最高项决定告警等级；若任一已配置账号查询报错且当前无更高水位告警，则显式标为 error 防止静默漏报
        data_slots = [a for a in configured_slots if a.get("metrics")]
        if data_slots:
            worst = max(
                data_slots,
                key=lambda a: (
                    _STATUS_SEVERITY.get(str(a.get("status") or "ok"), 0),
                    float(a.get("peak_percent") or 0.0),
                ),
            )
            overall_status = str(worst.get("status") or "ok")
            overall_peak = float(worst.get("peak_percent") or 0.0)
            alert_slot = str(worst.get("label") or worst.get("slot") or "")
            alert_metric = str(worst.get("peak_metric_label") or "")
            if has_any_error and overall_status == "ok":
                failed_slot = next((a for a in configured_slots if not a.get("ok")), worst)
                overall_status = "error"
                alert_slot = str(failed_slot.get("label") or failed_slot.get("slot") or "")
                alert_metric = ""
        else:
            overall_status = "error"
            overall_peak = 0.0
            alert_slot = str(configured_slots[0].get("label") or "")
            alert_metric = ""

    return {
        "configured_any": bool(configured_slots),
        "has_any_error": has_any_error,
        "overall_status": overall_status,
        "overall_status_label": _status_label(overall_status),
        "overall_peak_percent": overall_peak,
        "alert_slot": alert_slot,
        "alert_metric": alert_metric,
        "clock": clock,
        "config": cfg_summary,
        "accounts": accounts,
    }


def save_usage_config(payload: dict[str, Any]) -> dict[str, Any]:
    """校验并保存配置到 `.env`，Token 留空则保持原值，显式 clear_*_token=true 时清空。"""
    if not isinstance(payload, dict):
        raise CloudMailUsageError("请求体必须是 JSON 对象")

    env_updates: dict[str, str] = {}

    # ---- CF #1 Cloud Mail ----
    if "cloudmail_account_id" in payload:
        env_updates["CLOUDMAIL_CF_ACCOUNT_ID"] = validate_account_id(payload.get("cloudmail_account_id"), allow_empty=True)
    if "cloudmail_label" in payload:
        lbl = re.sub(r"\s+", " ", str(payload.get("cloudmail_label") or "")).strip()[:32]
        env_updates["CLOUDMAIL_CF_LABEL"] = lbl or "Cloud Mail"
    raw_cm_token = str(payload.get("cloudmail_api_token") or "").strip()
    if raw_cm_token:
        env_updates["CLOUDMAIL_CF_API_TOKEN"] = validate_api_token(raw_cm_token)
    elif bool(payload.get("clear_cloudmail_token")):
        env_updates["CLOUDMAIL_CF_API_TOKEN"] = ""

    # ---- CF #2 OTP Gateway ----
    if "otp_gateway_account_id" in payload:
        env_updates["OTP_GATEWAY_CF_ACCOUNT_ID"] = validate_account_id(payload.get("otp_gateway_account_id"), allow_empty=True)
    if "otp_gateway_label" in payload:
        lbl = re.sub(r"\s+", " ", str(payload.get("otp_gateway_label") or "")).strip()[:32]
        env_updates["OTP_GATEWAY_CF_LABEL"] = lbl or "OTP Gateway"
    raw_gw_token = str(payload.get("otp_gateway_api_token") or "").strip()
    if raw_gw_token:
        env_updates["OTP_GATEWAY_CF_API_TOKEN"] = validate_api_token(raw_gw_token)
    elif bool(payload.get("clear_otp_gateway_token")):
        env_updates["OTP_GATEWAY_CF_API_TOKEN"] = ""

    # ---- 通用设置 ----
    if "proxy_url" in payload:
        env_updates["CLOUDMAIL_USAGE_PROXY"] = validate_proxy_url(payload.get("proxy_url"))

    if "cache_seconds" in payload:
        cache_val = _parse_strict_int(payload.get("cache_seconds"), "缓存秒数", 30, 1800)
        env_updates["CLOUDMAIL_USAGE_CACHE_SECONDS"] = str(cache_val)

    if "timeout" in payload:
        to_val = _parse_strict_int(payload.get("timeout"), "超时时间", 5, 60)
        env_updates["CLOUDMAIL_USAGE_TIMEOUT"] = str(to_val)

    cur_warn, cur_crit = _effective_thresholds()
    next_warn = cur_warn
    next_crit = cur_crit
    if "warn_percent" in payload:
        next_warn = _parse_strict_int(payload.get("warn_percent"), "预警阈值", 10, 99)
        env_updates["CLOUDMAIL_USAGE_WARN_PERCENT"] = str(next_warn)

    if "critical_percent" in payload:
        next_crit = _parse_strict_int(payload.get("critical_percent"), "紧急阈值", 10, 100)
        env_updates["CLOUDMAIL_USAGE_CRITICAL_PERCENT"] = str(next_crit)

    if next_crit < next_warn:
        raise CloudMailUsageError("紧急告警阈值不能小于预警阈值")

    if not env_updates:
        raise CloudMailUsageError("没有需要保存的配置项")

    from config.env_loader import write_env_values

    updated = write_env_values(env_updates)
    _cfg.reload()
    clear_cache()
    return {
        "updated": updated,
        "config": get_config_summary(),
    }


def test_slot_connection(payload: dict[str, Any]) -> dict[str, Any]:
    """使用表单输入（或已保存凭据）实测一次 Cloudflare Analytics 查询。"""
    if not isinstance(payload, dict):
        raise CloudMailUsageError("请求体必须是 JSON 对象")
    slot = str(payload.get("slot") or "cloudmail").strip().lower()
    if slot not in _VALID_SLOTS:
        raise CloudMailUsageError("slot 仅支持 cloudmail 或 otp_gateway")

    saved = _slot_config(slot)
    raw_acc = payload.get("account_id") if "account_id" in payload else saved["account_id"]
    account_id = str(raw_acc or "").strip()
    raw_token = str(payload.get("api_token") or "").strip()
    api_token = raw_token if raw_token else saved["api_token"]
    if "proxy_url" in payload and payload.get("proxy_url") is not None:
        proxy_url: str | None = str(payload.get("proxy_url")).strip()
    else:
        proxy_url = None
    timeout: int | None = None
    if "timeout" in payload and payload.get("timeout") is not None and str(payload.get("timeout")).strip() != "":
        timeout = _parse_strict_int(payload.get("timeout"), "超时时间", 5, 60)
    label = re.sub(r"\s+", " ", str(payload.get("label") or saved["label"] or "")).strip()[:32] or saved["label"]

    if not account_id:
        raise CloudMailUsageError("请先填写 Account ID")
    if not api_token:
        raise CloudMailUsageError("请先填写只读 API Token（或先保存后再测试）")

    return query_cloudflare_account_usage(
        slot=slot,
        account_id=account_id,
        api_token=api_token,
        label=label,
        proxy_url=proxy_url,
        timeout=timeout,
    )


def install_webui(app) -> None:
    """挂载 Cloud Mail / OTP Gateway 用量监控 WebUI 路由（幂等）。"""
    from webui import cloudmail_usage_routes

    cloudmail_usage_routes.register_routes(app)
