# -*- coding: utf-8 -*-
"""Rolls-bao / upi.sboai.xyz UPI 全流程一条龙子渠道（兼容 v2 积分卡 & v1 计次卡）。

协议流程（Authorization: Bearer <CDK>，无需网页登录或 Cookie）：
  1. POST /api/customer/{v1|v2}/imports        导入 AT（1–5000 条，<=32 MiB，返回 202 + job_id + status_url）
  2. GET  {status_url}                         轮询导入入库完成（import.pending == false），核对 created/requeued/duplicates/errors
  3. POST /api/customer/{v1|v2}/work/start     启动当前 CDK 待处理库存（可选 target_count）
  4. GET  /api/customer/{v1|v2}/status         按 poll_after_seconds 轮询整卡各阶段数量、余额与达标状态
  5. GET  /api/customer/{v1|v2}/success-emails 增量拉取成功邮箱列表，与本批提交邮箱求交集实时标记到账

关键防护：
  - 请求直连（trust_env=False），不占用注册代理池；
  - request_id 先落盘再发送，超时/5xx 严格保留原 request_id 与原请求体幂等重试，绝不盲目新建批次；
  - 仅在 summary.succeeded 增长、在途归零、stop_reason 变更或定期兜底时才拉 /success-emails，节省 120次/60s 限频；
  - 在途判定同时覆盖 summary（含 settling）与 at_stages 非终态阶段，避免提前误判失败；
  - 绝不向日志、数据库或接口错误写入 CDK 或 AT。
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

try:
    from curl_cffi import requests as curl_requests
except Exception:  # 极简环境兜底
    curl_requests = None

from config import one_stop as cfg
from core.one_stop_providers.base import OneStopProvider, OneStopRunContext

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://upi.sboai.xyz"
SUPPORTED_VERSIONS = ("v2", "v1")
MAX_IMPORT_TOKENS = 5000
SAFE_IMPORT_BODY_BYTES = 24 * 1024 * 1024  # 平台上限 32 MiB，留足余量
MAX_TARGET_COUNT = 1_000_000_000
MAX_BATCH_NAME_LEN = 100
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,100}$")

IN_FLIGHT_SUMMARY_KEYS: tuple[str, ...] = (
    "waiting_submission",
    "extracting",
    "ready",
    "scanning",
    "awaiting_credit",
    "confirming",
    "settling",
)
# 真正正在执行的阶段（排除排队等待提交的 waiting_submission / available）
ACTIVE_SUMMARY_KEYS: tuple[str, ...] = (
    "extracting",
    "ready",
    "scanning",
    "awaiting_credit",
    "confirming",
    "settling",
)
IN_FLIGHT_AT_STAGE_KEYS: tuple[str, ...] = (
    "available",
    "submitting",
    "pending_scan",
    "scanning",
    "verifying",
    "settling",
)
ACTIVE_AT_STAGE_KEYS: tuple[str, ...] = (
    "submitting",
    "pending_scan",
    "scanning",
    "verifying",
    "settling",
)

STAGE_LABELS: dict[str, str] = {
    "waiting_submission": "等待提交",
    "extracting": "提链中",
    "ready": "待扫码",
    "scanning": "扫码中",
    "awaiting_credit": "待到账",
    "confirming": "确认中",
    "settling": "结算中",
}


class SboaiUpiApiError(RuntimeError):
    """upi.sboai.xyz 外层 HTTP / 业务错误。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        detail: str = "",
        retry_after: int | None = None,
        payload: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.detail = str(detail or "")
        self.retry_after = retry_after
        self.payload = payload if isinstance(payload, dict) else {}


@dataclass(frozen=True)
class SboaiUpiSettings:
    api_base: str
    api_version: str
    cdk: str = field(repr=False)
    batch_size: int = 500
    poll_interval: int = 3
    request_timeout: int = 30
    import_timeout: int = 600
    track_timeout: int = 7200

    @property
    def api_prefix(self) -> str:
        return f"/api/customer/{self.api_version}"


def _now_sec() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _clean_token(token: str) -> str:
    raw = str(token or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw


def _sanitize_text(text: Any, *secrets: str) -> str:
    out = str(text or "").strip()
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out[:300]


def _normalize_base_url(value: str | None = None) -> str:
    raw = str(value if value is not None else getattr(cfg, "ONE_STOP_SBOAI_UPI_API_BASE", DEFAULT_API_BASE) or "").strip()
    base = (raw or DEFAULT_API_BASE).rstrip("/")
    parts = urlsplit(base)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("ONE_STOP_SBOAI_UPI_API_BASE 必须为有效的服务地址（如 https://upi.sboai.xyz）")
    return base


def _normalize_version(value: str | None = None) -> str:
    raw = str(value if value is not None else getattr(cfg, "ONE_STOP_SBOAI_UPI_API_VERSION", "v2") or "v2").strip().lower()
    if raw not in SUPPORTED_VERSIONS:
        raise ValueError(f"UPI 一条龙 API 版本无效：{raw}，仅支持 v2（积分卡） / v1（计次卡）")
    return raw


def _configured_cdk(override: str | None = None) -> str:
    code = str(override if override is not None else getattr(cfg, "ONE_STOP_SBOAI_UPI_CDK", "") or "").strip()
    if not code:
        raise ValueError("请在「系统配置 → 一条龙 → Rolls-bao UPI」填写客户 CDK（ONE_STOP_SBOAI_UPI_CDK）")
    return code


def load_settings(
    *,
    base_override: str | None = None,
    cdk_override: str | None = None,
    version_override: str | None = None,
) -> SboaiUpiSettings:
    base = _normalize_base_url(base_override)
    version = _normalize_version(version_override)
    cdk = _configured_cdk(cdk_override)
    batch_size = max(1, min(MAX_IMPORT_TOKENS, int(getattr(cfg, "ONE_STOP_SBOAI_UPI_BATCH_SIZE", 500) or 500)))
    poll_interval = max(3, min(120, int(getattr(cfg, "ONE_STOP_SBOAI_UPI_POLL_INTERVAL", 3) or 3)))
    request_timeout = max(5, min(180, int(getattr(cfg, "ONE_STOP_SBOAI_UPI_REQUEST_TIMEOUT", 30) or 30)))
    import_timeout = max(30, min(3600, int(getattr(cfg, "ONE_STOP_SBOAI_UPI_IMPORT_TIMEOUT", 600) or 600)))
    track_timeout = max(60, min(86400, int(getattr(cfg, "ONE_STOP_SBOAI_UPI_TRACK_TIMEOUT", 7200) or 7200)))
    return SboaiUpiSettings(
        api_base=base,
        api_version=version,
        cdk=cdk,
        batch_size=batch_size,
        poll_interval=poll_interval,
        request_timeout=request_timeout,
        import_timeout=import_timeout,
        track_timeout=track_timeout,
    )


def make_request_id(prefix: str) -> str:
    clean_prefix = re.sub(r"[^A-Za-z0-9_.:-]", "-", str(prefix or "os")).strip("-") or "os"
    rid = f"{clean_prefix[:75]}-{uuid.uuid4().hex[:12]}"
    if not _REQUEST_ID_RE.fullmatch(rid):
        rid = f"os-{uuid.uuid4().hex[:16]}"
    return rid


def _parse_retry_after(headers: dict[str, Any] | None) -> int | None:
    if not headers:
        return None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            try:
                sec = int(float(str(v).strip()))
                return max(1, min(120, sec))
            except (TypeError, ValueError):
                return None
    return None


def _parse_json_safe(text: str) -> Any:
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def _safe_status_url(status_url: str, fallback_path: str) -> str:
    raw = str(status_url or "").strip()
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    return fallback_path


def _format_api_error(status_code: int, detail: str, api_version: str) -> str:
    low = detail.lower()
    if status_code == 409 and "cdk_points_upgrade_required" in low:
        return "当前 CDK 为积分卡（cdk_points_upgrade_required），请在「系统配置 → 一条龙」将 API 版本切换为 v2（全流程积分卡）"
    if status_code == 409 and "request_id_conflict" in low:
        return "请求 ID 冲突（request_id_conflict），请核对任务状态切勿用同一 ID 提交不同内容"
    if status_code in (401, 403):
        hint = f"（{detail}）" if detail else ""
        return f"CDK 鉴权失败 HTTP {status_code}{hint}，请检查客户 CDK 及 API 版本（当前 {api_version}）是否有效"
    if status_code == 429:
        return f"请求过于频繁 HTTP 429（{detail or '触发每 60 秒 120 次限频'}）"
    if status_code in (413, 415, 422):
        return f"请求参数或格式被拒绝 HTTP {status_code}" + (f"：{detail}" if detail else "")
    return f"UPI 一条龙 HTTP {status_code}" + (f"：{detail}" if detail else "")


def _http_request(
    settings: SboaiUpiSettings,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    expect_text: bool = False,
    secrets: tuple[str, ...] = (),
) -> tuple[int, dict[str, str], Any]:
    url = f"{settings.api_base}{path}"
    all_secrets = (settings.cdk, *secrets)
    headers: dict[str, str] = {
        "Authorization": f"Bearer {settings.cdk}",
        "Accept": "text/plain; charset=utf-8" if expect_text else "application/json",
    }
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    status_code = 0
    resp_headers: dict[str, str] = {}
    raw_text = ""

    if curl_requests is not None:
        session = curl_requests.Session(trust_env=False)
        try:
            try:
                if method.upper() == "GET":
                    resp = session.get(
                        url,
                        headers=headers,
                        timeout=settings.request_timeout,
                        allow_redirects=False,
                    )
                else:
                    resp = session.post(
                        url,
                        json=json_body,
                        headers=headers,
                        timeout=settings.request_timeout,
                        allow_redirects=False,
                    )
            except Exception as exc:
                raise SboaiUpiApiError(
                    _sanitize_text(f"UPI 一条龙网络请求失败（{type(exc).__name__}）", *all_secrets)
                ) from None
            status_code = int(resp.status_code)
            resp_headers = {str(k): str(v) for k, v in (resp.headers or {}).items()}
            raw_text = resp.text or ""
        finally:
            try:
                session.close()
            except Exception:
                pass
    else:
        data_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else None
        req = Request(url, data=data_bytes, headers=headers, method=method.upper())
        try:
            with urlopen(req, timeout=settings.request_timeout) as resp:
                status_code = int(getattr(resp, "status", 200) or 200)
                resp_headers = {str(k): str(v) for k, v in (resp.headers.items() if resp.headers else [])}
                raw_text = resp.read().decode("utf-8", "replace")
        except HTTPError as exc:
            status_code = int(exc.code)
            resp_headers = {str(k): str(v) for k, v in (exc.headers.items() if exc.headers else [])}
            try:
                raw_text = exc.read().decode("utf-8", "replace")
            except Exception:
                raw_text = str(exc)
        except URLError as exc:
            raise SboaiUpiApiError(
                _sanitize_text(f"UPI 一条龙网络请求失败：{exc.reason}", *all_secrets)
            ) from None

    if 200 <= status_code < 300:
        if expect_text:
            return status_code, resp_headers, raw_text
        parsed = _parse_json_safe(raw_text)
        if not isinstance(parsed, dict):
            raise SboaiUpiApiError("UPI 一条龙未返回有效的 JSON 对象", status_code=status_code)
        return status_code, resp_headers, parsed

    parsed_err = _parse_json_safe(raw_text)
    detail = ""
    if isinstance(parsed_err, dict):
        detail = _sanitize_text(
            parsed_err.get("detail") or parsed_err.get("error") or parsed_err.get("message") or "",
            *all_secrets,
        )
    if not detail and raw_text:
        detail = _sanitize_text(raw_text, *all_secrets)
    retry_after = _parse_retry_after(resp_headers)
    raise SboaiUpiApiError(
        _format_api_error(status_code, detail, settings.api_version),
        status_code=status_code,
        detail=detail,
        retry_after=retry_after,
        payload=parsed_err if isinstance(parsed_err, dict) else {},
    )


def _sleep_maybe_interruptible(ctx: OneStopRunContext | None, seconds: float) -> bool:
    if seconds <= 0:
        return bool(ctx and ctx.is_stop_requested())
    if ctx is not None:
        return ctx.wait_interruptible(seconds)
    time.sleep(seconds)
    return False


def _request_with_retry(
    settings: SboaiUpiSettings,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    expect_text: bool = False,
    secrets: tuple[str, ...] = (),
    max_attempts: int = 3,
    ctx: OneStopRunContext | None = None,
) -> tuple[int, dict[str, str], Any]:
    """幂等安全重试：仅对 429 / 5xx / 网络异常按原 request_id + 原请求体重试。"""
    last_exc: SboaiUpiApiError | None = None
    for attempt in range(1, max(1, max_attempts) + 1):
        try:
            return _http_request(
                settings,
                method,
                path,
                json_body=json_body,
                expect_text=expect_text,
                secrets=secrets,
            )
        except SboaiUpiApiError as exc:
            last_exc = exc
            is_retryable = exc.status_code == 0 or exc.status_code == 429 or exc.status_code >= 500
            if not is_retryable or attempt >= max_attempts:
                raise
            wait_sec = float(exc.retry_after or (2 * attempt)) if exc.status_code == 429 else float(min(10, 2 * attempt))
            if _sleep_maybe_interruptible(ctx, wait_sec):
                raise
    assert last_exc is not None
    raise last_exc


def _to_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _str_num(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    return text


def normalize_balance(status_payload: dict[str, Any] | None, *, api_version: str = "v2") -> dict[str, Any]:
    """统一解析 v2 积分卡与 v1 计次卡的 balance 结构。"""
    raw = status_payload if isinstance(status_payload, dict) else {}
    bal = raw.get("balance") if isinstance(raw.get("balance"), dict) else {}
    billing = bal.get("billing") if isinstance(bal.get("billing"), dict) else {}
    if not billing and isinstance(bal.get("primary"), dict) and isinstance(bal["primary"].get("billing"), dict):
        billing = bal["primary"]["billing"]

    groups = billing.get("groups") if isinstance(billing.get("groups"), list) else []
    first_group = groups[0] if groups and isinstance(groups[0], dict) else {}
    rate_obj = billing.get("rate") if isinstance(billing.get("rate"), dict) else {}
    primary_rate_obj = billing.get("primaryRate") if isinstance(billing.get("primaryRate"), dict) else {}

    unit = str(
        billing.get("unit")
        or bal.get("billingUnit")
        or ("points" if api_version == "v2" else "uses")
    ).strip().lower()
    status = str(bal.get("status") or "").strip().lower()
    unlimited = bool(bal.get("unlimited"))
    expires_at = _to_int(bal.get("expires_at"), 0)

    available = _str_num(
        billing.get("available")
        if billing.get("available") is not None
        else (billing.get("remaining") if billing.get("remaining") is not None else (bal.get("available") if bal.get("available") is not None else bal.get("remaining")))
    )
    remaining = _str_num(
        billing.get("remaining")
        if billing.get("remaining") is not None
        else (available or bal.get("remaining"))
    )
    reserved = _str_num(
        billing.get("reserved") if billing.get("reserved") is not None else bal.get("reserved")
    )
    used = _str_num(
        billing.get("used") if billing.get("used") is not None else bal.get("used")
    )
    total = _str_num(
        billing.get("total") if billing.get("total") is not None else bal.get("total")
    )
    points_per_order = _str_num(
        rate_obj.get("points")
        or primary_rate_obj.get("points")
        or first_group.get("pointsPerOrder")
    )
    payable_orders = billing.get("payableOrders")
    if payable_orders is None and first_group.get("payableOrders") is not None:
        payable_orders = first_group.get("payableOrders")
    if payable_orders is None and unit != "points" and available:
        payable_orders = _to_int(available, 0)
    payable_orders_int = _to_int(payable_orders, 0) if payable_orders is not None else None
    reserved_orders = _str_num(billing.get("reservedOrders"))
    charged_orders = _str_num(billing.get("chargedOrders"))

    if unlimited:
        display_text = f"无限额度（状态：{status or 'active'}）"
    elif unit == "points":
        parts = [f"可用 {available or '0'} 积分"]
        if total:
            parts[0] += f" / 总计 {total}"
        if reserved and reserved != "0":
            parts.append(f"预占 {reserved}")
        if points_per_order:
            parts.append(f"单价 {points_per_order} 积分/单")
        if payable_orders_int is not None:
            parts.append(f"预计可付 {payable_orders_int} 单")
        display_text = "，".join(parts)
    else:
        parts = [f"剩余 {available or remaining or '0'} 次"]
        if total:
            parts[0] += f" / 总计 {total}"
        if reserved and reserved != "0":
            parts.append(f"预占 {reserved}")
        if used:
            parts.append(f"已用 {used}")
        display_text = "，".join(parts)

    return {
        "api_version": api_version,
        "status": status,
        "billing_unit": unit,
        "unlimited": unlimited,
        "expires_at": expires_at,
        "available": available,
        "remaining": remaining,
        "reserved": reserved,
        "used": used,
        "total": total,
        "points_per_order": points_per_order,
        "payable_orders": payable_orders_int,
        "reserved_orders": reserved_orders,
        "charged_orders": charged_orders,
        "display_text": display_text,
    }


def normalize_summary(status_payload: dict[str, Any] | None) -> dict[str, Any]:
    """统一解析 /status 返回的各阶段计数、在途总数与工作目标。"""
    raw = status_payload if isinstance(status_payload, dict) else {}
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    at_stages = summary.get("at_stages") if isinstance(summary.get("at_stages"), dict) else {}
    work_goal = raw.get("work_goal") if isinstance(raw.get("work_goal"), dict) else {}

    stages = {k: _to_int(summary.get(k), 0) for k in IN_FLIGHT_SUMMARY_KEYS}
    main_inflight = sum(stages.values())
    at_inflight = sum(_to_int(at_stages.get(k), 0) for k in IN_FLIGHT_AT_STAGE_KEYS)
    in_flight_count = max(main_inflight, at_inflight)
    main_active = sum(_to_int(summary.get(k), 0) for k in ACTIVE_SUMMARY_KEYS)
    at_active = sum(_to_int(at_stages.get(k), 0) for k in ACTIVE_AT_STAGE_KEYS)
    active_processing_count = max(main_active, at_active)
    waiting_count = max(stages.get("waiting_submission", 0), _to_int(at_stages.get("available"), 0))

    return {
        "customer_id": str(raw.get("customer_id") or "").strip(),
        "scope": str(raw.get("scope") or "").strip(),
        "running": bool(raw.get("running")),
        "paused": bool(raw.get("paused")),
        "poll_after_seconds": max(3, _to_int(raw.get("poll_after_seconds"), 3)),
        "loop_enabled": bool(raw.get("loop_enabled")),
        "loop_round": _to_int(raw.get("loop_round"), 0),
        "stop_reason": str(raw.get("stop_reason") or "").strip(),
        "work_goal": {
            "target_count": work_goal.get("target_count"),
            "confirmed_count": work_goal.get("confirmed_count"),
        } if work_goal else {},
        "stages": stages,
        "in_flight_count": in_flight_count,
        "active_processing_count": active_processing_count,
        "waiting_count": waiting_count,
        "succeeded": _to_int(summary.get("succeeded"), 0),
        "failed": _to_int(summary.get("failed"), 0),
        "expired": _to_int(summary.get("expired"), 0),
        "extracted_at": _to_int(summary.get("extracted_at"), 0),
        "extraction_failed_at": _to_int(summary.get("extraction_failed_at"), 0),
        "total": _to_int(summary.get("total"), 0),
    }


def _detect_remote_halt_reason(balance: dict[str, Any], summary: dict[str, Any]) -> tuple[str, str] | None:
    """判断远端是否已因余额耗尽或暂停而停工（仅在真正处理中的订单 active_processing_count == 0 时触发）。"""
    if _to_int(summary.get("active_processing_count"), 0) > 0:
        return None
    waiting = _to_int(summary.get("waiting_count"), 0)
    wait_hint = f"（远端仍有 {waiting} 条待处理）" if waiting > 0 else ""

    if not bool(balance.get("unlimited")):
        bal_status = str(balance.get("status") or "").strip().lower()
        if bal_status in ("expired", "disabled", "exhausted", "inactive"):
            return (
                "balance_exhausted",
                f"远端 CDK 状态为 {bal_status}{wait_hint}，已停止本地跟踪。请先在远端确认卡状态后再点击「核对最新结果」。",
            )
        payable = balance.get("payable_orders")
        reserved_val = _to_float(balance.get("reserved"), 0.0)
        reserved_orders = _to_int(balance.get("reserved_orders"), 0)
        if payable is not None and _to_int(payable, 1) <= 0 and reserved_val <= 0.0 and reserved_orders <= 0:
            bal_text = str(balance.get("display_text") or "预计可付 0 单").strip()
            return (
                "balance_exhausted",
                f"远端余额不足（{bal_text}）{wait_hint}，已停止本地跟踪。同一 CDK 充值后可直接点击「继续本任务」，或点击「放弃并解锁待核对」后换卡重开。",
            )

    if bool(summary.get("paused")):
        return (
            "remote_paused",
            f"远端工作台已暂停（paused=true）{wait_hint}，已停止本地跟踪。恢复后可点击「核对最新结果」继续同步。",
        )
    stop_reason = str(summary.get("stop_reason") or "").strip()
    if stop_reason and waiting > 0:
        stage = stop_reason if stop_reason in ("target_reached", "manual_stop") else "remote_paused"
        return (
            stage,
            f"远端已停工（stop_reason={stop_reason}）{wait_hint}，已停止本地跟踪。恢复后可点击「核对最新结果」同步。",
        )
    return None


def fetch_status(
    settings: SboaiUpiSettings,
    *,
    job_id: str | None = None,
    request_id: str | None = None,
    status_url: str | None = None,
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    if status_url:
        fallback = f"{settings.api_prefix}/status"
        if job_id:
            qs = f"job_id={quote(job_id, safe='')}"
            if request_id:
                qs += f"&request_id={quote(request_id, safe='')}"
            fallback = f"{fallback}?{qs}"
        path = _safe_status_url(status_url, fallback)
    elif job_id:
        qs = f"job_id={quote(job_id, safe='')}"
        if request_id:
            qs += f"&request_id={quote(request_id, safe='')}"
        path = f"{settings.api_prefix}/status?{qs}"
    else:
        path = f"{settings.api_prefix}/status"
    _, _, data = _request_with_retry(settings, "GET", path, ctx=ctx)
    return data


def fetch_success_emails(
    settings: SboaiUpiSettings,
    *,
    ctx: OneStopRunContext | None = None,
) -> tuple[set[str], int]:
    _, headers, text = _request_with_retry(
        settings,
        "GET",
        f"{settings.api_prefix}/success-emails",
        expect_text=True,
        ctx=ctx,
    )
    emails = {
        line.strip().lower()
        for line in str(text or "").splitlines()
        if line.strip() and "@" in line
    }
    export_count = len(emails)
    for k, v in headers.items():
        if str(k).lower() == "x-export-count":
            parsed = _to_int(v, -1)
            if parsed >= 0:
                export_count = parsed
            break
    return emails, export_count


def submit_import_chunk(
    settings: SboaiUpiSettings,
    *,
    request_id: str,
    tokens: list[str],
    batch_name: str = "",
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "request_id": request_id,
        "tokens": tokens,
    }
    clean_name = str(batch_name or "").strip()[:MAX_BATCH_NAME_LEN]
    if clean_name:
        body["batch_name"] = clean_name
    _, _, data = _request_with_retry(
        settings,
        "POST",
        f"{settings.api_prefix}/imports",
        json_body=body,
        secrets=tuple(tokens),
        max_attempts=3,
        ctx=ctx,
    )
    return data


def start_work(
    settings: SboaiUpiSettings,
    *,
    request_id: str,
    target_count: int | None = None,
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"request_id": request_id}
    if target_count is not None:
        body["target_count"] = int(target_count)
    _, _, data = _request_with_retry(
        settings,
        "POST",
        f"{settings.api_prefix}/work/start",
        json_body=body,
        max_attempts=3,
        ctx=ctx,
    )
    return data


def _extract_import_error_map(
    errors: Any,
    chunk_entries: list[tuple[int, str, str]],
    secrets: tuple[str, ...],
) -> tuple[dict[int, str], list[str]]:
    """尽最大可能将 import.errors 逐条映射到本分片账号 ID；无法定位的保留为通用告警。"""
    by_account: dict[int, str] = {}
    unmatched: list[str] = []
    if not isinstance(errors, list):
        return by_account, unmatched

    by_email: dict[str, int] = {}
    by_token: dict[str, int] = {}
    for aid, email, tok in chunk_entries:
        em = email.strip().lower()
        if em and em not in by_email:
            by_email[em] = aid
        if tok and tok not in by_token:
            by_token[tok] = aid

    for err in errors:
        if isinstance(err, dict):
            msg = _sanitize_text(
                err.get("error")
                or err.get("detail")
                or err.get("reason")
                or err.get("message")
                or err.get("code")
                or json.dumps(err, ensure_ascii=False),
                *secrets,
            )
            matched_aid: int | None = None
            idx = err.get("index")
            if isinstance(idx, int) and 0 <= idx < len(chunk_entries):
                matched_aid = chunk_entries[idx][0]
            if matched_aid is None:
                em = str(err.get("email") or "").strip().lower()
                if em and em in by_email:
                    matched_aid = by_email[em]
            if matched_aid is None:
                tok = _clean_token(str(err.get("token") or err.get("access_token") or ""))
                if tok and tok in by_token:
                    matched_aid = by_token[tok]
            if matched_aid is not None:
                by_account[matched_aid] = msg or "导入被拒绝"
            elif msg:
                unmatched.append(msg)
        else:
            raw_msg = _sanitize_text(err, *secrets)
            if not raw_msg:
                continue
            low = raw_msg.lower()
            matched_aid = None
            for em, aid in by_email.items():
                if em in low:
                    matched_aid = aid
                    break
            if matched_aid is not None:
                by_account[matched_aid] = raw_msg
            else:
                unmatched.append(raw_msg)
    return by_account, unmatched


def _poll_import_job(
    settings: SboaiUpiSettings,
    *,
    job_id: str,
    request_id: str,
    status_url: str,
    ctx: OneStopRunContext,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """轮询单次导入任务直到 import.pending == false。返回 (import_obj, latest_status_payload)。"""
    deadline = time.monotonic() + settings.import_timeout
    consecutive_errors = 0
    while True:
        if ctx.is_stop_requested():
            raise InterruptedError("用户已停止导入等待")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"导入入库等待超过 {settings.import_timeout} 秒（job_id={job_id}）")
        try:
            snap = fetch_status(
                settings,
                job_id=job_id,
                request_id=request_id,
                status_url=status_url,
                ctx=ctx,
            )
        except SboaiUpiApiError as exc:
            consecutive_errors += 1
            if consecutive_errors >= 6 or (400 <= exc.status_code < 500 and exc.status_code not in (408, 429)):
                raise
            wait_sec = float(exc.retry_after or min(15, settings.poll_interval * consecutive_errors))
            ctx.wait_interruptible(min(wait_sec, max(0.0, deadline - time.monotonic())))
            continue
        consecutive_errors = 0
        ctx.update_remote_snapshot(
            remote_balance=normalize_balance(snap, api_version=settings.api_version),
            remote_summary=normalize_summary(snap),
        )
        imp = snap.get("import") if isinstance(snap.get("import"), dict) else None
        if imp is not None:
            imp_pending = imp.get("pending")
            imp_status = str(imp.get("status") or "").strip().lower()
            if imp_pending is False or (imp_pending is None and imp_status in ("succeeded", "failed")):
                return imp, snap
        poll_sec = max(settings.poll_interval, _to_int(snap.get("poll_after_seconds"), 3), 3)
        ctx.wait_interruptible(min(float(poll_sec), max(0.0, deadline - time.monotonic())))


def _sync_success_emails_for_tracked(
    settings: SboaiUpiSettings,
    ctx: OneStopRunContext,
    tracked_ids: set[int],
    tracked_by_email: dict[str, list[int]],
) -> set[str]:
    emails, _ = fetch_success_emails(settings, ctx=ctx)
    now_ts = _now_sec()
    for em, aids in list(tracked_by_email.items()):
        if em not in emails:
            continue
        for aid in list(aids):
            if aid in tracked_ids:
                ctx.mark_item_succeeded(
                    aid,
                    paid_at=now_ts,
                    message="一条龙已到账（待手动查套餐确认）",
                )
                tracked_ids.discard(aid)
    return emails


def _resolve_pending_import_chunks(
    settings: SboaiUpiSettings,
    ctx: OneStopRunContext,
    checkpoint: dict[str, Any],
) -> tuple[set[int], int]:
    """核对未确认导入分片的终态并回写明细，返回 (仍未确认的 account_id 集合, 新增导入失败数)。"""
    pending_import_ids: set[int] = set()
    import_failed_count = 0
    for chunk_meta in checkpoint.get("chunks") or []:
        if not isinstance(chunk_meta, dict):
            continue
        st = str(chunk_meta.get("state") or "")
        if st in ("polling_import", "import_polling_interrupted", "import_poll_failed") and (
            chunk_meta.get("job_id") or chunk_meta.get("status_url")
        ):
            c_ids = [int(x) for x in (chunk_meta.get("account_ids") or [])]
            c_emails = chunk_meta.get("emails") or []
            try:
                imp_snap = fetch_status(
                    settings,
                    job_id=str(chunk_meta.get("job_id") or ""),
                    request_id=str(chunk_meta.get("request_id") or ""),
                    status_url=str(chunk_meta.get("status_url") or ""),
                    ctx=ctx,
                )
                imp_obj = imp_snap.get("import") if isinstance(imp_snap.get("import"), dict) else None
                if imp_obj is not None:
                    imp_pending = imp_obj.get("pending")
                    imp_status = str(imp_obj.get("status") or "").strip().lower()
                    if imp_pending is False or (imp_pending is None and imp_status in ("succeeded", "failed")):
                        chunk_meta["state"] = imp_status or "succeeded"
                        errs = imp_obj.get("errors") or []
                        chunk_meta["import_result"] = {
                            "status": chunk_meta["state"],
                            "created": _to_int(imp_obj.get("created"), 0),
                            "requeued": _to_int(imp_obj.get("requeued"), 0),
                            "duplicates": _to_int(imp_obj.get("duplicates"), 0),
                            "error_count": len(errs) if isinstance(errs, list) else 0,
                        }
                        ctx.save_checkpoint(checkpoint)
                        if chunk_meta["state"] == "failed":
                            err_msg = _sanitize_text(imp_obj.get("error") or "远端导入任务失败", settings.cdk)
                            ctx.mark_items_failed(c_ids, f"导入失败：{err_msg}", stage="import_failed", failure_code="IMPORT_FAILED")
                            import_failed_count += len(c_ids)
                        else:
                            entries = [
                                (c_ids[i], str(c_emails[i]) if i < len(c_emails) else "", "")
                                for i in range(len(c_ids))
                            ]
                            err_map, _ = _extract_import_error_map(errs, entries, (settings.cdk,))
                            for aid in c_ids:
                                if aid in err_map:
                                    ctx.mark_item_failed(aid, f"导入被拒绝：{err_map[aid]}", stage="import_failed", failure_code="IMPORT_REJECTED")
                                    import_failed_count += 1
                    else:
                        pending_import_ids.update(c_ids)
                else:
                    pending_import_ids.update(c_ids)
            except Exception:
                pending_import_ids.update(c_ids)
    return pending_import_ids, import_failed_count


def _import_pending_items(
    settings: SboaiUpiSettings,
    ctx: OneStopRunContext,
    pending_items: list[dict[str, Any]],
    *,
    checkpoint: dict[str, Any],
    batch_name: str,
    skip_remote_succeeded: bool,
    baseline_emails: set[str],
    tracked_ids: set[int],
    tracked_by_email: dict[str, list[int]],
    import_stats: dict[str, int],
    unmatched_warnings: list[str],
    mark_already_imported_unknown,
) -> tuple[str | None, int]:
    """按分片边占位边导入待提交项。返回 (早退终态或 None, 本次新导入成功条数)。"""
    item_cursor = 0
    total_items = len(pending_items)
    chunk_idx = len(checkpoint.get("chunks") or [])
    newly_imported = 0

    try:
        while item_cursor < total_items:
            if ctx.is_shutting_down():
                return "interrupted", newly_imported
            if ctx.is_stop_requested():
                ctx.cancel_remaining_pending("用户已停止，后续分片未提交")
                break

            chunk: list[tuple[int, str, str]] = []
            cur_bytes = 256
            stopped_mid_claim = False
            while item_cursor < total_items and len(chunk) < settings.batch_size:
                if ctx.is_stop_requested():
                    stopped_mid_claim = True
                    break
                item = pending_items[item_cursor]
                acc_id = int(item["account_id"])
                fallback_email = str(item.get("email") or "").strip()
                claim_state, acc, reason = ctx.claim_account(acc_id)
                item_cursor += 1
                if claim_state == "skipped":
                    ctx.mark_item_skipped(acc_id, reason)
                    continue
                if claim_state == "missing_token":
                    ctx.mark_item_failed(acc_id, reason, stage="preflight", failure_code="MISSING_TOKEN", update_account=False)
                    continue
                email = str((acc or {}).get("email") or fallback_email).strip()
                token = _clean_token(str((acc or {}).get("access_token") or ""))
                if not token:
                    ctx.mark_item_failed(acc_id, "缺少 access_token", stage="preflight", failure_code="MISSING_TOKEN")
                    continue
                if skip_remote_succeeded and email.lower() in baseline_emails:
                    ctx.mark_item_skipped(
                        acc_id,
                        "远端当前 CDK 成功邮箱中已存在该账号，自动跳过（避免重复提交）",
                        stage="remote_duplicate",
                    )
                    continue
                tok_bytes = len(token.encode("utf-8")) + 4
                if chunk and cur_bytes + tok_bytes > SAFE_IMPORT_BODY_BYTES:
                    item_cursor -= 1
                    ctx.release_item_to_pending(acc_id, "等待下一分片导入")
                    break
                chunk.append((acc_id, email, token))
                cur_bytes += tok_bytes

            if stopped_mid_claim:
                if ctx.is_shutting_down():
                    return "interrupted", newly_imported
                if chunk:
                    ctx.mark_items_canceled([aid for aid, _, _ in chunk], "用户已停止排队（未提交到远端）", stage="canceled")
                ctx.cancel_remaining_pending("用户已停止排队")
                break

            if not chunk:
                continue

            chunk_idx += 1
            chunk_ids = [aid for aid, _, _ in chunk]
            chunk_tokens = [tok for _, _, tok in chunk]
            chunk_emails = [em for _, em, _ in chunk]
            req_id = make_request_id(f"os{ctx.run_id}-imp{chunk_idx}")
            chunk_meta: dict[str, Any] = {
                "index": chunk_idx - 1,
                "request_id": req_id,
                "account_ids": chunk_ids,
                "emails": chunk_emails,
                "state": "submitting",
                "job_id": "",
                "status_url": "",
            }
            checkpoint.setdefault("chunks", []).append(chunk_meta)
            ctx.save_checkpoint(checkpoint)

            ctx.mark_items_progress(chunk_ids, status="queued", stage="importing", message=f"正在导入远端（分片 #{chunk_idx}）…")

            try:
                imp_resp = submit_import_chunk(
                    settings,
                    request_id=req_id,
                    tokens=chunk_tokens,
                    batch_name=batch_name,
                    ctx=ctx,
                )
                if imp_resp.get("ok") is False or imp_resp.get("accepted") is False:
                    detail = _sanitize_text(imp_resp.get("detail") or imp_resp.get("error") or "导入请求被拒绝", settings.cdk, *chunk_tokens)
                    raise SboaiUpiApiError(f"导入被远端拒绝：{detail}", status_code=400, detail=detail)
            except SboaiUpiApiError as exc:
                is_explicit_4xx = 400 <= exc.status_code < 500 and exc.status_code not in (408, 429)
                if is_explicit_4xx:
                    chunk_meta["state"] = "rejected"
                    ctx.save_checkpoint(checkpoint)
                    ctx.mark_items_failed(chunk_ids, str(exc), stage="import_failed", failure_code=f"IMPORT_HTTP_{exc.status_code}")
                    raise
                chunk_meta["state"] = "import_unconfirmed"
                ctx.save_checkpoint(checkpoint)
                msg = f"导入提交结果未确认（已保留 request_id={req_id}，切勿盲目重提）：{exc}"
                ctx.mark_items_unknown(chunk_ids, msg, stage="import_unconfirmed")
                raise

            job_id = str(imp_resp.get("job_id") or "").strip()
            status_url = str(imp_resp.get("status_url") or "").strip()
            chunk_meta["job_id"] = job_id
            chunk_meta["status_url"] = status_url

            if imp_resp.get("pending") is False and isinstance(imp_resp.get("import"), dict):
                imp_obj = imp_resp["import"]
            else:
                if not job_id and not status_url:
                    chunk_meta["state"] = "import_unconfirmed"
                    ctx.save_checkpoint(checkpoint)
                    msg = f"导入响应缺少 job_id 与 status_url（request_id={req_id}），请核对远端工作台避免重复导入"
                    ctx.mark_items_unknown(chunk_ids, msg, stage="import_unconfirmed")
                    raise SboaiUpiApiError(msg)

                chunk_meta["state"] = "polling_import"
                ctx.save_checkpoint(checkpoint)

                ctx.mark_items_progress(
                    chunk_ids,
                    status="running",
                    stage="importing",
                    remote_task_id=job_id,
                    message=f"等待远端入库确认（job={job_id or req_id}）…",
                )

                try:
                    imp_obj, _ = _poll_import_job(
                        settings,
                        job_id=job_id,
                        request_id=req_id,
                        status_url=status_url,
                        ctx=ctx,
                    )
                except InterruptedError:
                    if ctx.is_shutting_down():
                        return "interrupted", newly_imported
                    chunk_meta["state"] = "import_polling_interrupted"
                    ctx.save_checkpoint(checkpoint)
                    ctx.mark_items_unknown(
                        chunk_ids,
                        f"已停止等待导入确认（job={job_id or req_id}），请点击「核对最新结果」查看远端入库状态",
                        stage="import_unconfirmed",
                        remote_task_id=job_id,
                    )
                    mark_already_imported_unknown("前序分片已入库，但用户在后续分片导入期间停止，请点击「核对最新结果」")
                    ctx.cancel_remaining_pending("用户已停止，后续分片未提交")
                    return "stopped", newly_imported
                except Exception as exc:
                    chunk_meta["state"] = "import_poll_failed"
                    ctx.save_checkpoint(checkpoint)
                    msg = f"查询导入进度异常（job={job_id or req_id}），请点击「核对最新结果」确认：{exc}"
                    ctx.mark_items_unknown(chunk_ids, msg, stage="import_unconfirmed", remote_task_id=job_id)
                    raise

            imp_status = str(imp_obj.get("status") or "").strip().lower()
            created_cnt = _to_int(imp_obj.get("created"), 0)
            requeued_cnt = _to_int(imp_obj.get("requeued"), 0)
            dup_cnt = _to_int(imp_obj.get("duplicates"), 0)
            errs = imp_obj.get("errors") or []
            import_stats["created"] += created_cnt
            import_stats["requeued"] += requeued_cnt
            import_stats["duplicates"] += dup_cnt
            import_stats["errors"] += len(errs) if isinstance(errs, list) else 0
            chunk_meta["state"] = imp_status or "succeeded"
            chunk_meta["import_result"] = {
                "status": imp_status,
                "created": created_cnt,
                "requeued": requeued_cnt,
                "duplicates": dup_cnt,
                "error_count": len(errs) if isinstance(errs, list) else 0,
            }
            ctx.save_checkpoint(checkpoint)

            if imp_status == "failed":
                err_msg = _sanitize_text(imp_obj.get("error") or "远端导入任务失败", settings.cdk, *chunk_tokens)
                ctx.mark_items_failed(chunk_ids, f"导入失败：{err_msg}", stage="import_failed", failure_code="IMPORT_FAILED", remote_task_id=job_id)
                continue

            err_map, unmatched = _extract_import_error_map(errs, chunk, (settings.cdk, *chunk_tokens))
            if unmatched:
                unmatched_warnings.extend(unmatched[:5])
            imported_ok_ids: list[int] = []
            for aid, email, _ in chunk:
                if aid in err_map:
                    ctx.mark_item_failed(
                        aid,
                        f"导入被拒绝：{err_map[aid]}",
                        stage="import_failed",
                        failure_code="IMPORT_REJECTED",
                        remote_task_id=job_id,
                    )
                else:
                    if aid not in tracked_ids:
                        tracked_ids.add(aid)
                        tracked_by_email.setdefault(email.strip().lower(), []).append(aid)
                    imported_ok_ids.append(aid)
            if imported_ok_ids:
                newly_imported += len(imported_ok_ids)
                ctx.mark_items_progress(
                    imported_ok_ids,
                    status="running",
                    stage="imported",
                    remote_task_id=job_id,
                    message="已入库，等待远端开工处理",
                )
    except Exception:
        if not ctx.is_shutting_down() and tracked_ids:
            mark_already_imported_unknown("前序分片已入库，但后续分片导入失败导致未自动开工，请核对远端状态")
        raise
    return None, newly_imported


def _poll_and_reconcile(
    settings: SboaiUpiSettings,
    ctx: OneStopRunContext,
    tracked_ids: set[int],
    tracked_by_email: dict[str, list[int]],
    init_summary: dict[str, Any],
) -> str:
    """轮询 /status，按需增量拉取 /success-emails 对账本批账号直至完成、停工或被用户停止。"""
    started_mono = time.monotonic()
    track_deadline = started_mono + settings.track_timeout
    last_seen_succeeded = init_summary["succeeded"]
    last_stop_reason = ""
    last_email_fetch_mono = started_mono
    zero_inflight_streak = 0
    halt_streak = 0
    last_halt_stage = ""
    consecutive_poll_errors = 0
    poll_sec = max(settings.poll_interval, init_summary["poll_after_seconds"], 3)

    def _sync_emails_now() -> set[str]:
        nonlocal last_email_fetch_mono
        emails = _sync_success_emails_for_tracked(settings, ctx, tracked_ids, tracked_by_email)
        last_email_fetch_mono = time.monotonic()
        return emails

    while tracked_ids:
        if ctx.is_shutting_down():
            return "interrupted"
        if ctx.is_stop_requested():
            try:
                _sync_emails_now()
            except Exception:
                pass
            if tracked_ids:
                ctx.mark_items_unknown(
                    list(tracked_ids),
                    "已停止本地跟踪（不会中止远端在途订单），可随时点击「核对最新结果」同步最新到账",
                    stage="tracking_stopped",
                )
            return "stopped"

        remaining = track_deadline - time.monotonic()
        if remaining <= 0:
            try:
                _sync_emails_now()
            except Exception:
                pass
            if tracked_ids:
                ctx.mark_items_unknown(
                    list(tracked_ids),
                    f"本地追踪超过 {settings.track_timeout} 秒，远端仍可能在处理，请稍后点击「核对最新结果」",
                    stage="track_timeout",
                )
            return "stopped"

        if ctx.wait_interruptible(min(float(poll_sec), remaining)):
            continue

        try:
            snap = fetch_status(settings, ctx=ctx)
        except SboaiUpiApiError as exc:
            if ctx.is_shutting_down():
                return "interrupted"
            consecutive_poll_errors += 1
            logger.warning("[一条龙][sboai_upi] 轮询 /status 异常(%s/8): %s", consecutive_poll_errors, exc)
            if consecutive_poll_errors >= 8 or (400 <= exc.status_code < 500 and exc.status_code not in (408, 429)):
                err_msg = f"轮询远端状态连续失败，已保留跟踪记录，恢复后请点击「核对最新结果」：{exc}"
                ctx.update_remote_snapshot(error=err_msg)
                ctx.mark_items_unknown(list(tracked_ids), err_msg, stage="poll_failed")
                return "stopped"
            poll_sec = max(settings.poll_interval, int(exc.retry_after or 0), min(20, 3 * consecutive_poll_errors))
            continue

        consecutive_poll_errors = 0
        balance = normalize_balance(snap, api_version=settings.api_version)
        summary = normalize_summary(snap)
        ctx.update_remote_snapshot(remote_balance=balance, remote_summary=summary)

        poll_sec = max(settings.poll_interval, summary["poll_after_seconds"], 3)
        in_flight = summary["in_flight_count"]
        cur_succeeded = summary["succeeded"]
        cur_stop_reason = summary["stop_reason"]
        halt_info = _detect_remote_halt_reason(balance, summary) if in_flight > 0 else None

        if in_flight == 0:
            zero_inflight_streak += 1
        else:
            zero_inflight_streak = 0

        if halt_info is not None:
            if halt_info[0] == last_halt_stage:
                halt_streak += 1
            else:
                last_halt_stage = halt_info[0]
                halt_streak = 1
        else:
            halt_streak = 0
            last_halt_stage = ""

        need_fetch_emails = (
            cur_succeeded > last_seen_succeeded
            or in_flight == 0
            or halt_info is not None
            or (cur_stop_reason and cur_stop_reason != last_stop_reason)
            or (time.monotonic() - last_email_fetch_mono) >= 60.0
        )
        if cur_succeeded > last_seen_succeeded:
            last_seen_succeeded = cur_succeeded
        if cur_stop_reason:
            last_stop_reason = cur_stop_reason

        fetched_this_tick = False
        if need_fetch_emails:
            try:
                _sync_emails_now()
                fetched_this_tick = True
            except SboaiUpiApiError as exc:
                logger.warning("[一条龙][sboai_upi] 拉取 /success-emails 异常: %s", exc)

        if not tracked_ids:
            ctx.update_remote_snapshot(error="")
            return "completed"

        if zero_inflight_streak >= 2:
            if not fetched_this_tick:
                try:
                    _sync_emails_now()
                except Exception:
                    pass
            if not tracked_ids:
                ctx.update_remote_snapshot(error="")
                return "completed"
            rem_ids = list(tracked_ids)
            tracked_ids.clear()
            if cur_stop_reason == "target_reached":
                ctx.mark_items_canceled(
                    rem_ids,
                    "远端已达到本轮到账目标（target_reached）停止新提链，该账号未到账",
                    stage="target_reached",
                    failure_code="TARGET_REACHED",
                )
            elif cur_stop_reason == "manual_stop":
                ctx.mark_items_canceled(
                    rem_ids,
                    "远端已手动停工（manual_stop），该账号未到账",
                    stage="manual_stop",
                    failure_code="MANUAL_STOP",
                )
            else:
                ctx.mark_items_failed(
                    rem_ids,
                    "远端所有处理阶段已结束，该账号未出现在成功邮箱列表（平台 API 未返回逐条失败原因，可在工作台查看明细或查活/查套餐排查）",
                    stage="not_credited",
                    failure_code="NOT_IN_SUCCESS_EMAILS",
                )
            ctx.update_remote_snapshot(error="")
            return "completed"

        if halt_info is not None and halt_streak >= 2:
            if not fetched_this_tick:
                try:
                    _sync_emails_now()
                except Exception:
                    pass
            if not tracked_ids:
                ctx.update_remote_snapshot(error="")
                return "completed"
            halt_stage, halt_msg = halt_info
            logger.warning("[一条龙][sboai_upi] 检测到远端停工(%s)，自动停止本地跟踪：%s", halt_stage, halt_msg)
            ctx.update_remote_snapshot(error=halt_msg)
            ctx.mark_items_unknown(list(tracked_ids), halt_msg, stage=halt_stage)
            return "stopped"

    ctx.update_remote_snapshot(error="")
    return "completed"


class SboaiUpiOneStopProvider(OneStopProvider):
    name = "sboai_upi"
    label = "Rolls-bao UPI（upi.sboai.xyz）"
    payment_method = "upi"
    supports_target_count = True
    supports_batch_name = True
    supports_remote_stop = False
    supports_sync = True
    supports_resume = True
    exclusive_per_credential = True

    def public_summary(self) -> dict[str, Any]:
        version = str(getattr(cfg, "ONE_STOP_SBOAI_UPI_API_VERSION", "v2") or "v2").strip().lower()
        if version not in SUPPORTED_VERSIONS:
            version = "v2"
        base = str(getattr(cfg, "ONE_STOP_SBOAI_UPI_API_BASE", DEFAULT_API_BASE) or DEFAULT_API_BASE).strip().rstrip("/")
        has_cdk = bool(str(getattr(cfg, "ONE_STOP_SBOAI_UPI_CDK", "") or "").strip())
        batch_size = max(1, min(MAX_IMPORT_TOKENS, int(getattr(cfg, "ONE_STOP_SBOAI_UPI_BATCH_SIZE", 500) or 500)))
        poll_interval = max(3, min(120, int(getattr(cfg, "ONE_STOP_SBOAI_UPI_POLL_INTERVAL", 3) or 3)))
        return {
            "provider": self.name,
            "provider_label": self.label,
            "payment_method": self.payment_method,
            "api_base": base,
            "api_version": version,
            "api_version_label": "v2 积分卡" if version == "v2" else "v1 计次卡",
            "has_cdk": has_cdk,
            "batch_size": batch_size,
            "poll_interval": poll_interval,
            "supports_target_count": self.supports_target_count,
            "supports_batch_name": self.supports_batch_name,
            "supports_remote_stop": self.supports_remote_stop,
            "supports_resume": self.supports_resume,
            "supports_sync": self.supports_sync,
        }

    def validate_run_options(self, provider_options: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = load_settings()
        raw = provider_options if isinstance(provider_options, dict) else {}
        allowed = {"batch_name", "target_count", "skip_remote_succeeded", "api_version"}
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"包含未知 Rolls-bao UPI 参数：{', '.join(sorted(unknown))}")

        version = _normalize_version(raw.get("api_version")) if raw.get("api_version") else opts.api_version
        batch_name = str(raw.get("batch_name") or "").strip()
        if len(batch_name) > MAX_BATCH_NAME_LEN:
            raise ValueError(f"批次备注 batch_name 最多 {MAX_BATCH_NAME_LEN} 字")

        target_raw = raw.get("target_count")
        target_count: int | None = None
        if target_raw not in (None, "", 0, "0"):
            if isinstance(target_raw, bool):
                raise ValueError("到账目标数 target_count 必须为正整数")
            try:
                target_count = int(str(target_raw).strip())
            except (TypeError, ValueError):
                raise ValueError("到账目标数 target_count 必须为正整数") from None
            if not 1 <= target_count <= MAX_TARGET_COUNT:
                raise ValueError(f"到账目标数 target_count 必须在 1–{MAX_TARGET_COUNT} 之间")

        skip_remote_succeeded = bool(raw.get("skip_remote_succeeded", True))
        return {
            "api_base": opts.api_base,
            "api_version": version,
            "batch_name": batch_name,
            "target_count": target_count,
            "skip_remote_succeeded": skip_remote_succeeded,
            "batch_size": opts.batch_size,
            "poll_interval": opts.poll_interval,
        }

    def query_remote_status(self, *, include_emails: bool = False) -> dict[str, Any]:
        settings = load_settings()
        raw = fetch_status(settings)
        balance = normalize_balance(raw, api_version=settings.api_version)
        summary = normalize_summary(raw)
        out: dict[str, Any] = {
            "remote_balance": balance,
            "remote_summary": summary,
        }
        if include_emails:
            emails, export_count = fetch_success_emails(settings)
            out["remote_succeeded_emails"] = sorted(emails)
            out["remote_succeeded_email_count"] = export_count
        return out

    def execute_run(self, ctx: OneStopRunContext) -> str:
        p_opts = ctx.provider_options or {}
        settings = load_settings(
            base_override=p_opts.get("api_base"),
            version_override=p_opts.get("api_version"),
        )
        batch_name = str(p_opts.get("batch_name") or "").strip()
        target_count = p_opts.get("target_count")
        skip_remote_succeeded = bool(p_opts.get("skip_remote_succeeded", True))

        checkpoint = ctx.load_checkpoint()
        checkpoint.setdefault("api_base", settings.api_base)
        checkpoint.setdefault("api_version", settings.api_version)
        checkpoint.setdefault("chunks", [])

        # 1. 启动前查远端状态与已有成功邮箱基线
        init_status = fetch_status(settings, ctx=ctx)
        init_balance = normalize_balance(init_status, api_version=settings.api_version)
        init_summary = normalize_summary(init_status)
        ctx.update_remote_snapshot(remote_balance=init_balance, remote_summary=init_summary)

        init_halt = _detect_remote_halt_reason(init_balance, init_summary)
        if init_halt is not None and init_halt[0] == "balance_exhausted":
            raise SboaiUpiApiError(
                f"远端 CDK 余额不足或不可用（{init_balance.get('display_text') or init_balance.get('status') or '可付 0 单'}），请先充值或更换 CDK 后再启动",
                status_code=402,
                detail="insufficient_balance",
            )

        baseline_emails: set[str] = set()
        if skip_remote_succeeded:
            baseline_emails, _ = fetch_success_emails(settings, ctx=ctx)

        checkpoint["customer_id"] = init_summary.get("customer_id") or ""
        checkpoint["baseline_succeeded_count"] = init_summary["succeeded"]
        checkpoint["baseline_failed_count"] = init_summary["failed"]
        checkpoint["baseline_expired_count"] = init_summary["expired"]
        checkpoint["had_remote_inflight_before"] = init_summary["in_flight_count"] > 0
        ctx.save_checkpoint(checkpoint)

        # 2. 按分片边占位边导入（避免前置全量占位导致后续分片失败或停止时账号卡死 queued）
        tracked_by_email: dict[str, list[int]] = {}
        tracked_ids: set[int] = set()
        import_stats = {"created": 0, "requeued": 0, "duplicates": 0, "errors": 0}
        unmatched_warnings: list[str] = []

        def _mark_already_imported_unknown(reason: str) -> None:
            if not tracked_ids:
                return
            ids = list(tracked_ids)
            tracked_ids.clear()
            ctx.mark_items_unknown(ids, reason, stage="imported_not_started")

        early_status, _ = _import_pending_items(
            settings,
            ctx,
            ctx.items,
            checkpoint=checkpoint,
            batch_name=batch_name,
            skip_remote_succeeded=skip_remote_succeeded,
            baseline_emails=baseline_emails,
            tracked_ids=tracked_ids,
            tracked_by_email=tracked_by_email,
            import_stats=import_stats,
            unmatched_warnings=unmatched_warnings,
            mark_already_imported_unknown=_mark_already_imported_unknown,
        )
        if early_status is not None:
            return early_status

        ctx.update_remote_snapshot(extra={"import_stats": import_stats, "import_warnings": unmatched_warnings[:10]})

        if not tracked_ids:
            return "stopped" if ctx.is_stop_requested() else "completed"

        if ctx.is_shutting_down():
            return "interrupted"
        if ctx.is_stop_requested():
            _mark_already_imported_unknown("AT 已导入但用户在开工前停止，可点击「核对最新结果」查看远端状态")
            return "stopped"

        # 4. 发起 /work/start（先落盘 start_request_id，确保超时重试幂等）
        start_req_id = make_request_id(f"os{ctx.run_id}-start")
        checkpoint["start_request_id"] = start_req_id
        checkpoint["start_state"] = "starting"
        ctx.save_checkpoint(checkpoint)

        try:
            start_resp = start_work(
                settings,
                request_id=start_req_id,
                target_count=target_count,
                ctx=ctx,
            )
            if start_resp.get("ok") is False:
                detail = _sanitize_text(start_resp.get("detail") or start_resp.get("error") or "远端拒绝开工", settings.cdk)
                raise SboaiUpiApiError(f"远端开工失败：{detail}", status_code=400, detail=detail)
        except Exception as exc:
            checkpoint["start_state"] = "start_failed"
            ctx.save_checkpoint(checkpoint)
            msg = f"启动远端工作异常（AT 已入库，request_id={start_req_id}）：{exc}"
            ctx.mark_items_unknown(list(tracked_ids), msg, stage="start_unconfirmed")
            raise

        checkpoint["start_state"] = "started"
        checkpoint["work_started_at"] = _now_sec()
        ctx.save_checkpoint(checkpoint)

        ctx.mark_items_progress(list(tracked_ids), status="running", stage="working", message="远端一条龙提链与扫码支付处理中…")

        # 5. 轮询 /status，按需增量拉取 /success-emails 对账本批账号
        return _poll_and_reconcile(settings, ctx, tracked_ids, tracked_by_email, init_summary)

    def resume_run(self, ctx: OneStopRunContext) -> str:
        """upi.sboai.xyz 定制原地续跑：校验同卡 customer_id 与余额，跳过已导入项不重复导入，重新开工并继续轮询。"""
        p_opts = ctx.provider_options or {}
        checkpoint = ctx.load_checkpoint()
        meta = ctx.get_run_meta()
        version = p_opts.get("api_version") or checkpoint.get("api_version")
        base_override = p_opts.get("api_base") or checkpoint.get("api_base")
        settings = load_settings(base_override=base_override, version_override=version)
        batch_name = str(p_opts.get("batch_name") or "").strip()
        target_count = p_opts.get("target_count")
        skip_remote_succeeded = bool(p_opts.get("skip_remote_succeeded", True))

        init_status = fetch_status(settings, ctx=ctx)
        if ctx.is_shutting_down():
            return "interrupted"
        init_balance = normalize_balance(init_status, api_version=settings.api_version)
        init_summary = normalize_summary(init_status)

        # 1. 强校验 CDK 所属客户 ID（必须在覆盖 remote_summary 前校验，避免旧任务的 customer_id 被新卡覆盖）
        orig_cid = str(checkpoint.get("customer_id") or (meta.get("remote_summary") or {}).get("customer_id") or "").strip()
        cur_cid = str(init_summary.get("customer_id") or "").strip()
        if orig_cid and cur_cid and orig_cid != cur_cid:
            msg = (
                f"当前 CDK 所属客户 ID（{cur_cid}）与原任务（{orig_cid}）不一致，无法原地续跑；"
                "若已换新卡，请先切回原卡「核对最新结果」后点击「放弃并解锁待核对」，再新建任务。"
            )
            ctx.update_remote_snapshot(error=msg)
            ctx.cancel_remaining_pending("CDK 不一致，已取消续跑")
            return "stopped"
        ctx.update_remote_snapshot(remote_balance=init_balance, remote_summary=init_summary)
        cp_dirty = False
        if cur_cid and not checkpoint.get("customer_id"):
            checkpoint["customer_id"] = cur_cid
            cp_dirty = True
        if checkpoint.get("baseline_succeeded_count") is None:
            checkpoint["baseline_succeeded_count"] = init_summary["succeeded"]
            checkpoint["baseline_failed_count"] = init_summary["failed"]
            checkpoint["baseline_expired_count"] = init_summary["expired"]
            checkpoint["had_remote_inflight_before"] = init_summary["in_flight_count"] > 0
            cp_dirty = True
        if cp_dirty:
            ctx.save_checkpoint(checkpoint)

        # 2. 先核对上次中断在 polling_import 的分片
        _resolve_pending_import_chunks(settings, ctx, checkpoint)

        if ctx.is_shutting_down():
            return "interrupted"
        if ctx.is_stop_requested():
            ctx.cancel_remaining_pending("用户已停止续跑")
            return "stopped"

        # 3. 校验远端余额是否仍耗尽（无活跃订单且可付 0 单时拒绝续跑，保留 result_unknown 不动）
        init_halt = _detect_remote_halt_reason(init_balance, init_summary)
        if init_halt is not None and init_halt[0] == "balance_exhausted":
            msg = (
                f"远端 CDK 余额仍不足（{init_balance.get('display_text') or '预计可付 0 单'}），"
                "请先充值后再点击「继续本任务」，或点击「放弃并解锁待核对」后换卡重开。"
            )
            ctx.update_remote_snapshot(error=msg)
            ctx.cancel_remaining_pending("余额不足，暂未继续提交")
            return "stopped"

        # 4. 划分已导入待跟踪项（绝不重导）与未导入 pending 项
        already_imported_ids: set[int] = set()
        for ch in checkpoint.get("chunks") or []:
            if isinstance(ch, dict) and str(ch.get("state") or "") != "rejected":
                for aid in ch.get("account_ids") or []:
                    try:
                        already_imported_ids.add(int(aid))
                    except (TypeError, ValueError):
                        pass

        tracked_ids: set[int] = set()
        tracked_by_email: dict[str, list[int]] = {}
        resume_track_ids: list[int] = []
        pending_import_items: list[dict[str, Any]] = []
        for item in ctx.list_run_items():
            st = str(item.get("status") or "").lower()
            stage = str(item.get("stage") or "").lower()
            aid = int(item["account_id"])
            email = str(item.get("email") or "").strip()
            if st in ("succeeded", "skipped", "failed"):
                continue
            if st == "canceled" and stage not in ("target_reached", "manual_stop"):
                continue
            if st == "pending" and aid not in already_imported_ids:
                pending_import_items.append({"account_id": aid, "email": email})
                continue
            tracked_ids.add(aid)
            tracked_by_email.setdefault(email.lower(), []).append(aid)
            resume_track_ids.append(aid)

        if resume_track_ids:
            ctx.mark_items_progress(resume_track_ids, status="running", stage="working", message="已恢复本地跟踪，等待远端继续处理…")

        def _mark_already_imported_unknown(reason: str) -> None:
            if not tracked_ids:
                return
            ids = list(tracked_ids)
            tracked_ids.clear()
            ctx.mark_items_unknown(ids, reason, stage="imported_not_started")

        # 5. 先同步一次最新成功邮箱，立即吸收暂停期间已到账的账号
        baseline_emails: set[str] = set()
        if tracked_ids or (pending_import_items and skip_remote_succeeded):
            baseline_emails = _sync_success_emails_for_tracked(settings, ctx, tracked_ids, tracked_by_email)

        # 6. 仅对确实从未导入过的 pending 项补导
        newly_imported = 0
        if pending_import_items:
            prev_stats = meta.get("import_stats") if isinstance(meta.get("import_stats"), dict) else {}
            import_stats = {
                "created": _to_int(prev_stats.get("created"), 0),
                "requeued": _to_int(prev_stats.get("requeued"), 0),
                "duplicates": _to_int(prev_stats.get("duplicates"), 0),
                "errors": _to_int(prev_stats.get("errors"), 0),
            }
            unmatched_warnings: list[str] = list(meta.get("import_warnings") or []) if isinstance(meta.get("import_warnings"), list) else []
            early_status, newly_imported = _import_pending_items(
                settings,
                ctx,
                pending_import_items,
                checkpoint=checkpoint,
                batch_name=batch_name,
                skip_remote_succeeded=skip_remote_succeeded,
                baseline_emails=baseline_emails,
                tracked_ids=tracked_ids,
                tracked_by_email=tracked_by_email,
                import_stats=import_stats,
                unmatched_warnings=unmatched_warnings,
                mark_already_imported_unknown=_mark_already_imported_unknown,
            )
            if early_status is not None:
                return early_status
            ctx.update_remote_snapshot(extra={"import_stats": import_stats, "import_warnings": unmatched_warnings[:10]})

        if not tracked_ids:
            ctx.update_remote_snapshot(error="")
            return "stopped" if ctx.is_stop_requested() else "completed"

        if ctx.is_shutting_down():
            return "interrupted"
        if ctx.is_stop_requested():
            _mark_already_imported_unknown("用户在续跑开工前停止，可随时点击「核对最新结果」")
            return "stopped"

        # 7. 若有新导入、上次尚未成功开工、远端有待处理积压或处于暂停/停工状态，则发新 request_id 的 /work/start 续跑
        need_start = (
            newly_imported > 0
            or str(checkpoint.get("start_state") or "").strip() != "started"
            or init_summary["waiting_count"] > 0
            or bool(init_summary.get("paused"))
            or bool(init_summary.get("stop_reason"))
        )
        if need_start:
            resume_ids = list(checkpoint.get("resume_request_ids") or [])
            resume_seq = _to_int(checkpoint.get("resume_seq"), len(resume_ids)) + 1
            resume_req_id = make_request_id(f"os{ctx.run_id}-res{resume_seq}")
            resume_ids.append(resume_req_id)
            checkpoint["resume_seq"] = resume_seq
            checkpoint["resume_request_ids"] = resume_ids[-20:]
            checkpoint["start_request_id"] = resume_req_id
            checkpoint["start_state"] = "starting"
            ctx.save_checkpoint(checkpoint)
            try:
                start_resp = start_work(
                    settings,
                    request_id=resume_req_id,
                    target_count=target_count,
                    ctx=ctx,
                )
                if start_resp.get("ok") is False:
                    detail = _sanitize_text(start_resp.get("detail") or start_resp.get("error") or "远端拒绝开工", settings.cdk)
                    raise SboaiUpiApiError(f"远端续跑开工失败：{detail}", status_code=400, detail=detail)
            except Exception as exc:
                if ctx.is_shutting_down():
                    return "interrupted"
                checkpoint["start_state"] = "start_failed"
                ctx.save_checkpoint(checkpoint)
                msg = f"续跑启动远端工作异常（AT 已保留在远端，request_id={resume_req_id}）：{exc}"
                ctx.update_remote_snapshot(error=msg)
                ctx.mark_items_unknown(list(tracked_ids), msg, stage="start_unconfirmed")
                return "stopped"
            checkpoint["start_state"] = "started"
            checkpoint["work_resumed_at"] = _now_sec()
            ctx.save_checkpoint(checkpoint)

        ctx.update_remote_snapshot(error="")
        return _poll_and_reconcile(settings, ctx, tracked_ids, tracked_by_email, init_summary)

    def sync_run(self, ctx: OneStopRunContext) -> dict[str, Any]:
        """核对最新结果：拉取最新 /status 与 /success-emails，找回已停止/中断/延迟到账的账号。"""
        p_opts = ctx.provider_options or {}
        checkpoint = ctx.load_checkpoint()
        meta = ctx.get_run_meta()
        version = p_opts.get("api_version") or checkpoint.get("api_version")
        base_override = p_opts.get("api_base") or checkpoint.get("api_base")
        settings = load_settings(base_override=base_override, version_override=version)

        # 1. 先查 /status 并校验同卡 customer_id（避免换新卡后误把旧任务的待核对项按新卡状态核销/覆盖）
        raw_status = fetch_status(settings)
        balance = normalize_balance(raw_status, api_version=settings.api_version)
        summary = normalize_summary(raw_status)
        orig_cid = str(checkpoint.get("customer_id") or (meta.get("remote_summary") or {}).get("customer_id") or "").strip()
        cur_cid = str(summary.get("customer_id") or "").strip()
        if orig_cid and cur_cid and orig_cid != cur_cid:
            raise ValueError(
                f"当前 CDK 所属客户 ID（{cur_cid}）与原任务（{orig_cid}）不一致，无法核对；"
                "请先切回原 CDK 再核对，或点击「放弃并解锁待核对」后用新卡新建任务。"
            )
        if cur_cid and not checkpoint.get("customer_id"):
            checkpoint["customer_id"] = cur_cid
            ctx.save_checkpoint(checkpoint)
        ctx.update_remote_snapshot(remote_balance=balance, remote_summary=summary)

        # 2. 若有未确认导入的分片且保存了 job_id / status_url，核对导入终态并回写明细
        pending_import_ids, import_failed_count = _resolve_pending_import_chunks(settings, ctx, checkpoint)

        success_emails, _ = fetch_success_emails(settings)
        in_flight = summary["in_flight_count"]
        stop_reason = summary["stop_reason"]

        stats = {
            "checked": import_failed_count,
            "newly_succeeded": 0,
            "resolved_failed": import_failed_count,
            "resolved_canceled": 0,
            "still_unknown": 0,
            "in_flight_count": in_flight,
            "remote_balance": balance,
            "remote_summary": summary,
        }
        now_ts = _now_sec()
        had_unknown = False
        to_cancel_target: list[int] = []
        to_cancel_manual: list[int] = []
        to_fail_not_credited: list[int] = []
        for item in ctx.list_run_items():
            st = str(item.get("status") or "").lower()
            if st in ("succeeded", "skipped", "pending"):
                continue
            stage = str(item.get("stage") or "").lower()
            # 跳过明确未提交或导入前即被拒绝的项，避免误把其他批次的成功邮箱算进本次未提交项
            if st == "failed" and stage in ("preflight", "import_failed"):
                continue
            if st == "canceled" and stage not in ("target_reached", "manual_stop"):
                continue
            if st in ("result_unknown", "running", "queued"):
                had_unknown = True
            stats["checked"] += 1
            aid = int(item["account_id"])
            email = str(item.get("email") or "").strip().lower()
            if email and email in success_emails:
                if ctx.mark_item_succeeded(
                    aid,
                    paid_at=now_ts,
                    message="一条龙已到账（核对同步，待手动查套餐确认）",
                ):
                    stats["newly_succeeded"] += 1
                continue
            if st in ("result_unknown", "running", "queued"):
                can_finalize = in_flight == 0 and aid not in pending_import_ids
                if can_finalize:
                    if stop_reason == "target_reached":
                        to_cancel_target.append(aid)
                    elif stop_reason == "manual_stop":
                        to_cancel_manual.append(aid)
                    else:
                        to_fail_not_credited.append(aid)
                else:
                    stats["still_unknown"] += 1

        if to_cancel_target:
            ctx.mark_items_canceled(
                to_cancel_target,
                "远端已达本轮到账目标（target_reached），该账号未到账",
                stage="target_reached",
                failure_code="TARGET_REACHED",
            )
            stats["resolved_canceled"] += len(to_cancel_target)
        if to_cancel_manual:
            ctx.mark_items_canceled(
                to_cancel_manual,
                "远端已手动停工（manual_stop），该账号未到账",
                stage="manual_stop",
                failure_code="MANUAL_STOP",
            )
            stats["resolved_canceled"] += len(to_cancel_manual)
        if to_fail_not_credited:
            ctx.mark_items_failed(
                to_fail_not_credited,
                "核对时远端在途已清零，该账号未出现在成功邮箱列表",
                stage="not_credited",
                failure_code="NOT_IN_SUCCESS_EMAILS",
            )
            stats["resolved_failed"] += len(to_fail_not_credited)

        if stats["still_unknown"] > 0:
            halt_info = _detect_remote_halt_reason(balance, summary)
            if halt_info is not None:
                stats["notice"] = halt_info[1]
                ctx.update_remote_snapshot(error=halt_info[1])
        elif in_flight == 0 and (
            had_unknown or (stats["newly_succeeded"] + stats["resolved_failed"] + stats["resolved_canceled"]) > 0
        ):
            ctx.update_remote_snapshot(error="")
        return stats
