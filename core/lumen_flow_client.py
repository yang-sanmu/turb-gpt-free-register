# -*- coding: utf-8 -*-
"""Lumen Flow Checkout API 客户端（https://int31.space/public/checkout-api）。

核心职责：
  - 校验 CDK 与余额（POST /public/api/checkout/cdk/validate）
  - 查询服务状态、严格模式、PayPal 市场与受限域名（GET /public/api/checkout/flow/status）
  - 批量提交任务（POST /public/api/checkout/flow/submit-batch，单批最多 1000 项）
  - 批量轮询任务快照（POST /public/api/checkout/flow/batch，单批最多 500 项）
  - 取消单个/批量排队任务（POST /public/api/checkout/flow/{taskId}/cancel & /cancel-queued）
  - 将终态结果映射为上游账号表已有 extract_link_* 字段，不向日志或错误文本泄露 Token / CDK / 代理凭据。
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    from curl_cffi import requests as curl_requests
except Exception:  # WebUI 极简环境兜底
    curl_requests = None

from config import link_providers as cfg
from config.proxy import normalize_proxy_url
from core import db

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://api.int31.space"
SUPPORTED_PAYMENT_METHODS: tuple[str, ...] = (
    "IDEAL", "UPI", "PIX", "PAYPAL", "KAKAO_PAY",
    "MOMO", "BLIK", "TWINT", "GCASH", "GOPAY",
)
SUPPORTED_PLAN_NAMES: tuple[str, ...] = (
    "chatgptplusplan",
    "chatgptgoplan",
    "chatgptprolite",
)
SUPPORTED_PROCESSING_MODES: tuple[str, ...] = ("STANDARD", "STRICT")
NON_TERMINAL_STATUSES = frozenset({"QUEUED", "RUNNING", "AWAITING_BLIK_CODE", "RESULT_UNKNOWN"})
TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "CANCELED"})

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ISO_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")

FAILURE_CODE_LABELS: dict[str, str] = {
    "INVALID_SESSION": "访问令牌或认证凭证被拒绝（Token 失效）",
    "SESSION_CREATION_FAILED": "结账会话创建失败",
    "UNSUPPORTED_CHECKOUT_SESSION": "当前流程不支持该结账会话",
    "UNSUPPORTED_CHECKOUT": "当前请求的结账方式不受支持",
    "PROXY_REQUIRED": "流程缺少必需的代理出口",
    "PROXY_EGRESS_UNAVAILABLE": "代理不可用或认证失败",
    "PROXY_EGRESS_CHANGED": "流程期间代理出口发生变化",
    "PAYMENT_METHOD_UNAVAILABLE": "当前地区或结账会话不支持所选支付方式",
    "PROMOTION_NOT_ELIGIBLE": "账号不具备指定优惠资格",
    "PROMOTION_NOT_APPLIED": "优惠未成功应用或与支付方式不兼容",
    "AMOUNT_POLICY_REJECTED": "结账金额超过 maxAmountCents 限制",
    "PAYMENT_METHOD_CREATION_FAILED": "支付处理方未创建可用支付方式",
    "SETUP_INTENT_FAILED": "支付方式设置失败",
    "CONFIRM_FAILED": "结账请求确认失败",
    "APPROVAL_BLOCKED": "结账授权未通过",
    "PAYMENT_ARTIFACT_MISSING": "未获取到支付链接或二维码",
    "PROVIDER_REJECTED": "上游服务拒绝当前操作",
    "CHECKOUT_RISK_BLOCKED": "上游返回结账风控拦截",
    "UPSTREAM_CHALLENGE": "请求被上游安全验证拦截",
    "REQUEST_REJECTED": "请求条件不满足（如已有活动任务或旧支付未结束）",
    "RATE_LIMITED": "账号提交次数/冷却限制或上游频率限制",
    "TRANSPORT_FAILURE": "网络连接或读写失败",
    "RETRY_EXHAUSTED": "任务已达到重试限制",
    "PROVIDER_ERROR": "上游服务响应异常",
    "CANCELED": "任务已取消",
    "TIMEOUT": "排队超时或流程执行超时",
    "UNEXPECTED": "未归类异常",
}

RESULT_UNKNOWN_REASON_LABELS: dict[str, str] = {
    "PREPARATION_UNCONFIRMED": "任务准备或额度预占尚未确认",
    "EXECUTION_UNCONFIRMED": "任务执行状态或最终结果尚未确认",
    "SETTLEMENT_UNCONFIRMED": "任务结果或费用结算尚待确认",
    "COMPENSATION_UNCONFIRMED": "费用释放等后续处理尚待确认",
}


class LumenFlowApiError(RuntimeError):
    """Lumen Flow 外层 HTTP 错误（兼容 application/problem+json）。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        detail: str = "",
        title: str = "",
        payload: dict | None = None,
    ):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.detail = str(detail or "")
        self.title = str(title or "")
        self.payload = payload if isinstance(payload, dict) else {}


def is_valid_uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(_UUID_RE.fullmatch(value.strip()))


def clean_access_token(token: str) -> str:
    raw = str(token or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw


def api_base(override: str | None = None) -> str:
    base = str(override if override is not None else getattr(cfg, "LUMEN_FLOW_API_BASE", DEFAULT_API_BASE) or "").strip()
    return (base or DEFAULT_API_BASE).rstrip("/")


def configured_cdk(override: str | None = None) -> str:
    code = str(override if override is not None else getattr(cfg, "LUMEN_FLOW_CDK", "") or "").strip()
    if not code:
        raise ValueError("LUMEN_FLOW_CDK 为空，请先在「系统配置 -> 提链」中配置 Lumen Flow CDK")
    return code


def normalize_payment_method(value: str | None = None) -> str:
    raw = str(value if value is not None else getattr(cfg, "LUMEN_FLOW_PAYMENT_METHOD", "IDEAL") or "IDEAL").strip().upper()
    if raw not in SUPPORTED_PAYMENT_METHODS:
        raise ValueError(f"Lumen Flow 支付方式无效：{raw}，可选：{' / '.join(SUPPORTED_PAYMENT_METHODS)}")
    return raw


def normalize_plan_name(value: str | None = None) -> str:
    raw = str(value if value is not None else getattr(cfg, "LUMEN_FLOW_PLAN_NAME", "chatgptplusplan") or "chatgptplusplan").strip().lower()
    if raw not in SUPPORTED_PLAN_NAMES:
        raise ValueError(f"Lumen Flow 套餐无效：{raw}，可选：{' / '.join(SUPPORTED_PLAN_NAMES)}")
    return raw


def normalize_processing_mode(value: str | None = None) -> str:
    raw = str(value if value is not None else getattr(cfg, "LUMEN_FLOW_PROCESSING_MODE", "auto") or "auto").strip()
    if raw.lower() == "auto":
        return "auto"
    upper = raw.upper()
    if upper not in SUPPORTED_PROCESSING_MODES:
        raise ValueError(f"Lumen Flow 处理模式无效：{raw}，可选：auto / STANDARD / STRICT")
    return upper


def normalize_apply_promotion(value: Any = None) -> str:
    raw = getattr(cfg, "LUMEN_FLOW_APPLY_PROMOTION", "auto") if value is None else value
    if isinstance(raw, bool):
        return "true" if raw else "false"
    text = str(raw or "auto").strip().lower()
    if text in ("", "auto", "default"):
        return "auto"
    if text in ("true", "1", "yes", "on"):
        return "true"
    if text in ("false", "0", "no", "off"):
        return "false"
    raise ValueError(f"Lumen Flow applyPromotion 无效：{raw}，可选：auto / true / false")


def normalize_checkout_country(value: str | None = None) -> str:
    raw = str(value if value is not None else getattr(cfg, "LUMEN_FLOW_CHECKOUT_COUNTRY", "") or "").strip().upper()
    if not raw:
        return ""
    if not _ISO_COUNTRY_RE.fullmatch(raw):
        raise ValueError(f"PayPal 结账国家代码无效：{raw}，需为两位 ISO 国家代码（如 DE）或留空")
    return raw


def normalize_max_amount_cents(value: Any = None) -> int:
    raw = getattr(cfg, "LUMEN_FLOW_MAX_AMOUNT_CENTS", 0) if value is None else value
    if isinstance(raw, bool):
        raise ValueError("maxAmountCents 必须为整数")
    try:
        return int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"maxAmountCents 必须为整数：{raw}") from exc


def normalize_max_concurrent(value: Any = None) -> int | None:
    raw = getattr(cfg, "LUMEN_FLOW_MAX_CONCURRENT", 0) if value is None else value
    if raw in (None, "", 0, "0"):
        return None
    if isinstance(raw, bool):
        raise ValueError("maxConcurrent 必须为正整数")
    try:
        n = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"maxConcurrent 必须为正整数：{raw}") from exc
    if n <= 0:
        return None
    return n


def configured_proxy_pool(override: list[str] | None = None) -> list[str]:
    raw_list = getattr(cfg, "LUMEN_FLOW_PROXY_POOL", []) if override is None else override
    if isinstance(raw_list, str):
        raw_list = [ln.strip() for ln in raw_list.splitlines() if ln.strip()]
    out: list[str] = []
    for item in raw_list or []:
        norm = normalize_proxy_url(str(item or "").strip())
        if norm:
            out.append(norm)
    return out


def current_options(overrides: dict | None = None) -> dict[str, Any]:
    """合并系统配置与本次覆盖项，并校验参数合法性与互斥规则。"""
    ov = overrides if isinstance(overrides, dict) else {}
    payment_method = normalize_payment_method(ov.get("payment_method") if "payment_method" in ov else None)
    plan_name = normalize_plan_name(ov.get("plan_name") if "plan_name" in ov else None)
    processing_mode = normalize_processing_mode(ov.get("processing_mode") if "processing_mode" in ov else None)
    checkout_country = normalize_checkout_country(ov.get("checkout_country") if "checkout_country" in ov else None)
    # 仅 PAYPAL 允许携带 checkoutCountry；若系统配置残留国家但当前非 PAYPAL，自动忽略；若本次显式传入则报错提醒。
    if payment_method != "PAYPAL":
        if ov.get("checkout_country"):
            raise ValueError("checkoutCountry 仅适用于 PAYPAL 支付方式")
        checkout_country = ""
    apply_promotion = normalize_apply_promotion(ov.get("apply_promotion") if "apply_promotion" in ov else None)
    promotion_campaign_id = str(
        ov.get("promotion_campaign_id")
        if "promotion_campaign_id" in ov
        else getattr(cfg, "LUMEN_FLOW_PROMOTION_CAMPAIGN_ID", "") or ""
    ).strip()
    promo_code = str(
        ov.get("promo_code")
        if "promo_code" in ov
        else getattr(cfg, "LUMEN_FLOW_PROMO_CODE", "") or ""
    ).strip()
    if len(promo_code) > 255:
        raise ValueError("promoCode 最多 255 字符")
    if promo_code and (apply_promotion == "true" or promotion_campaign_id):
        raise ValueError("promoCode 不能同时设置 applyPromotion=true 或 promotionCampaignId")
    max_amount_cents = normalize_max_amount_cents(ov.get("max_amount_cents") if "max_amount_cents" in ov else None)
    max_concurrent = normalize_max_concurrent(ov.get("max_concurrent") if "max_concurrent" in ov else None)
    poll_interval = max(2, min(60, int(getattr(cfg, "LUMEN_FLOW_POLL_INTERVAL", 5) or 5)))
    timeout_seconds = max(60, min(3600, int(getattr(cfg, "LUMEN_FLOW_TIMEOUT", 1800) or 1800)))
    return {
        "api_base": api_base(ov.get("api_base") if "api_base" in ov else None),
        "payment_method": payment_method,
        "plan_name": plan_name,
        "processing_mode": processing_mode,
        "checkout_country": checkout_country,
        "apply_promotion": apply_promotion,
        "promotion_campaign_id": promotion_campaign_id,
        "promo_code": promo_code,
        "max_amount_cents": max_amount_cents,
        "max_concurrent": max_concurrent,
        "poll_interval": poll_interval,
        "timeout": timeout_seconds,
        "has_custom_proxy_pool": bool(configured_proxy_pool()),
    }


def resolve_processing_mode(configured_mode: str, payment_method: str, service_status: dict | None = None) -> str:
    mode = normalize_processing_mode(configured_mode)
    strict_methods = {
        str(m or "").strip().upper()
        for m in ((service_status or {}).get("strictModePaymentMethods") or [])
        if str(m or "").strip()
    }
    if payment_method.upper() in strict_methods:
        return "STRICT"
    if mode in SUPPORTED_PROCESSING_MODES:
        return mode
    return "STANDARD"


def check_blocked_email_domain(email: str, payment_method: str, service_status: dict | None) -> str | None:
    """按文档第 10 节：去除首尾空白并小写精确匹配，父域名不自动匹配子域名。"""
    if not email or "@" not in email or not isinstance(service_status, dict):
        return None
    blocked_map = service_status.get("blockedEmailDomains")
    if not isinstance(blocked_map, dict):
        return None
    pm = str(payment_method or "").strip().upper()
    domains = blocked_map.get(pm) or blocked_map.get(pm.lower()) or []
    if not isinstance(domains, list):
        return None
    normalized_blocked = {str(d or "").strip().lower() for d in domains if str(d or "").strip()}
    email_domain = str(email).strip().lower().rsplit("@", 1)[1].strip()
    if email_domain in normalized_blocked:
        return email_domain
    return None


def _parse_json_safe(text: str) -> Any:
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def _request_json(
    method: str,
    path: str,
    *,
    payload: dict | None = None,
    base_url: str | None = None,
    timeout: int = 30,
) -> Any:
    url = f"{api_base(base_url)}{path}"
    headers = {"Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"

    status_code = 0
    raw_text = ""

    if curl_requests is not None:
        session = curl_requests.Session(trust_env=False)
        try:
            if method.upper() == "GET":
                resp = session.get(url, headers=headers, timeout=timeout)
            else:
                resp = session.post(url, json=payload, headers=headers, timeout=timeout)
            status_code = int(resp.status_code)
            raw_text = resp.text or ""
        finally:
            try:
                session.close()
            except Exception:
                pass
    else:
        data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = Request(url, data=data_bytes, headers=headers, method=method.upper())
        try:
            with urlopen(req, timeout=timeout) as resp:
                status_code = int(getattr(resp, "status", 200) or 200)
                raw_text = resp.read().decode("utf-8", "replace")
        except HTTPError as exc:
            status_code = int(exc.code)
            try:
                raw_text = exc.read().decode("utf-8", "replace")
            except Exception:
                raw_text = str(exc)
        except URLError as exc:
            raise LumenFlowApiError(f"Lumen Flow 网络请求失败：{exc.reason}") from exc

    parsed = _parse_json_safe(raw_text)
    if 200 <= status_code < 300:
        return parsed

    detail = ""
    title = ""
    if isinstance(parsed, dict):
        detail = str(parsed.get("detail") or parsed.get("error") or parsed.get("message") or "").strip()
        title = str(parsed.get("title") or "").strip()
    if not detail and raw_text:
        detail = raw_text.strip()[:300]
    msg_parts = [f"Lumen Flow HTTP {status_code}"]
    if title and title.lower() not in detail.lower():
        msg_parts.append(title)
    if detail:
        msg_parts.append(detail)
    raise LumenFlowApiError(
        "：".join(msg_parts),
        status_code=status_code,
        detail=detail,
        title=title,
        payload=parsed if isinstance(parsed, dict) else {},
    )


def validate_cdk(cdk: str | None = None, *, base_url: str | None = None, timeout: int = 30) -> dict[str, Any]:
    """校验 CDK 及余额。注意：次数全部被预占（remainingUses=0, reservedUses>0）仍为有效 CDK。"""
    code = configured_cdk(cdk)
    data = _request_json(
        "POST",
        "/public/api/checkout/cdk/validate",
        payload={"cdk": code},
        base_url=base_url,
        timeout=timeout,
    )
    if not isinstance(data, dict):
        raise LumenFlowApiError("Lumen Flow CDK 校验返回格式无效")
    return data


def get_service_status(*, base_url: str | None = None, timeout: int = 20) -> dict[str, Any]:
    """查询服务端当前接收状态、严格模式支付方式、自定义代理开关、PayPal 市场和受限域名。"""
    data = _request_json(
        "GET",
        "/public/api/checkout/flow/status",
        base_url=base_url,
        timeout=timeout,
    )
    if not isinstance(data, dict):
        raise LumenFlowApiError("Lumen Flow 服务状态返回格式无效")
    return data


def build_submit_item(
    *,
    cdk: str,
    access_token: str,
    options: dict[str, Any],
    service_status: dict[str, Any] | None = None,
    proxy_pool: list[str] | None = None,
) -> dict[str, Any]:
    """构造单条 /submit-batch 的请求项。"""
    token = clean_access_token(access_token)
    if not token:
        raise ValueError("缺少 access_token")
    payment_method = options["payment_method"]
    plan_name = options["plan_name"]
    resolved_mode = resolve_processing_mode(options["processing_mode"], payment_method, service_status)

    item: dict[str, Any] = {
        "cdk": cdk,
        "accessToken": token,
        "paymentMethodType": payment_method,
        "planName": plan_name,
        "processingMode": resolved_mode,
        "maxAmountCents": int(options.get("max_amount_cents", 0)),
    }

    checkout_country = str(options.get("checkout_country") or "").strip().upper()
    if payment_method == "PAYPAL" and checkout_country:
        item["checkoutCountry"] = checkout_country

    promo_code = str(options.get("promo_code") or "").strip()
    promotion_campaign_id = str(options.get("promotion_campaign_id") or "").strip()
    apply_promotion = str(options.get("apply_promotion") or "auto").strip().lower()
    if promo_code:
        if apply_promotion == "true" or promotion_campaign_id:
            raise ValueError("promoCode 不能同时设置 applyPromotion=true 或 promotionCampaignId")
        item["promoCode"] = promo_code
        item["applyPromotion"] = False
    else:
        if promotion_campaign_id:
            item["promotionCampaignId"] = promotion_campaign_id
        if apply_promotion == "true":
            item["applyPromotion"] = True
        elif apply_promotion == "false":
            item["applyPromotion"] = False

    accept_user_proxy = (service_status or {}).get("acceptUserProxy") if isinstance(service_status, dict) else None
    pool = configured_proxy_pool(proxy_pool)
    # 若 PayPal 选定市场要求自定义代理，提前校验并给出明确提示。
    if payment_method == "PAYPAL" and checkout_country and isinstance(service_status, dict):
        for market in service_status.get("paypalMarkets") or []:
            if isinstance(market, dict) and str(market.get("country") or "").strip().upper() == checkout_country:
                if market.get("requiresCustomProxy"):
                    if not accept_user_proxy:
                        raise ValueError(f"PayPal 市场 {checkout_country} 要求自定义代理，但当前服务未开放自定义代理")
                    if not pool:
                        raise ValueError(f"PayPal 市场 {checkout_country} 要求自定义代理，请先配置 LUMEN_FLOW_PROXY_POOL")
                break
    # 文档第 3/10 节：仅 acceptUserProxy=true 时传 proxyUrl；为 false 时必须省略。
    if accept_user_proxy is True and pool:
        item["proxyUrl"] = random.choice(pool)

    return item


def submit_batch(
    requests_items: list[dict[str, Any]],
    *,
    max_concurrent: int | None = None,
    base_url: str | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    """批量提交任务（单次 1–1000 项）。"""
    if not requests_items:
        raise ValueError("submit_batch 请求项不能为空")
    if len(requests_items) > 1000:
        raise ValueError("Lumen Flow submit-batch 单次最多提交 1000 项")
    body: dict[str, Any] = {"requests": requests_items}
    if isinstance(max_concurrent, int) and max_concurrent > 0:
        body["maxConcurrent"] = max_concurrent
    data = _request_json(
        "POST",
        "/public/api/checkout/flow/submit-batch",
        payload=body,
        base_url=base_url,
        timeout=timeout,
    )
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise LumenFlowApiError("Lumen Flow submit-batch 返回格式无效")
    return data


def poll_batch(
    task_ids: list[str],
    *,
    base_url: str | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """批量查询任务快照，自动按 500 项分片并合并结果。"""
    unique_ids: list[str] = []
    seen: set[str] = set()
    for raw in task_ids:
        tid = str(raw or "").strip()
        if tid and tid not in seen:
            seen.add(tid)
            unique_ids.append(tid)
    if not unique_ids:
        return {"tasks": [], "missingTaskIds": []}

    all_tasks: list[dict[str, Any]] = []
    all_missing: list[str] = []
    for offset in range(0, len(unique_ids), 500):
        chunk = unique_ids[offset:offset + 500]
        data = _request_json(
            "POST",
            "/public/api/checkout/flow/batch",
            payload={"taskIds": chunk},
            base_url=base_url,
            timeout=timeout,
        )
        if not isinstance(data, dict):
            raise LumenFlowApiError("Lumen Flow batch 查询返回格式无效")
        all_tasks.extend([t for t in (data.get("tasks") or []) if isinstance(t, dict)])
        all_missing.extend([str(x) for x in (data.get("missingTaskIds") or []) if x])
    return {"tasks": all_tasks, "missingTaskIds": all_missing}


def cancel_task(task_id: str, *, base_url: str | None = None, timeout: int = 20) -> dict[str, Any]:
    """请求取消单个排队/执行中/待确认任务。"""
    tid = str(task_id or "").strip()
    if not is_valid_uuid(tid):
        raise ValueError(f"无效的任务 UUID：{tid}")
    data = _request_json(
        "POST",
        f"/public/api/checkout/flow/{quote(tid, safe='')}/cancel",
        base_url=base_url,
        timeout=timeout,
    )
    return data if isinstance(data, dict) else {}


def cancel_queued_tasks(
    task_ids: list[str],
    *,
    base_url: str | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """批量取消仍处于 QUEUED 状态的任务（自动过滤非法 UUID 并按 500 分片）。"""
    valid_ids: list[str] = []
    seen: set[str] = set()
    for raw in task_ids:
        tid = str(raw or "").strip()
        if is_valid_uuid(tid) and tid not in seen:
            seen.add(tid)
            valid_ids.append(tid)
    if not valid_ids:
        return {"tasks": [], "missingTaskIds": []}

    all_tasks: list[dict[str, Any]] = []
    all_missing: list[str] = []
    for offset in range(0, len(valid_ids), 500):
        chunk = valid_ids[offset:offset + 500]
        data = _request_json(
            "POST",
            "/public/api/checkout/flow/cancel-queued",
            payload={"taskIds": chunk},
            base_url=base_url,
            timeout=timeout,
        )
        if isinstance(data, dict):
            all_tasks.extend([t for t in (data.get("tasks") or []) if isinstance(t, dict)])
            all_missing.extend([str(x) for x in (data.get("missingTaskIds") or []) if x])
    return {"tasks": all_tasks, "missingTaskIds": all_missing}


def format_submit_rejection(item_result: dict[str, Any]) -> str:
    """格式化 /submit-batch 逐项拒绝或 UNKNOWN 原因。"""
    outcome = str(item_result.get("outcome") or "").upper()
    status = item_result.get("status")
    code = str(item_result.get("code") or "").strip()
    error = str(item_result.get("error") or "").strip()
    retry_at = str(item_result.get("retryAt") or "").strip()
    retry_after = item_result.get("retryAfterSeconds")

    if outcome == "UNKNOWN":
        return f"提交结果待确认（UNKNOWN）：{error or '服务端未确认是否受理，请核对后勿盲目重提'}"

    parts: list[str] = []
    if status:
        parts.append(f"HTTP {status}")
    if code:
        parts.append(code)
    if error:
        parts.append(error)
    elif not parts:
        parts.append("提交被拒绝")
    if retry_after is not None:
        parts.append(f"请约 {retry_after} 秒后重试")
    elif retry_at:
        parts.append(f"恢复时间 {retry_at}")
    return " · ".join(parts)


def format_progress(snapshot: dict[str, Any]) -> str:
    """格式化非终态快照进度文案（不在非终态误报最终失败）。"""
    status = str(snapshot.get("status") or "").upper()
    step = str(snapshot.get("currentStep") or "").strip()
    pct = snapshot.get("progressPercent")
    if status == "QUEUED":
        return "Lumen Flow: 排队中"
    if status == "AWAITING_BLIK_CODE":
        return "Lumen Flow: 等待提交 6 位 BLIK 验证码"
    if status == "RESULT_UNKNOWN":
        reason = str(snapshot.get("resultUnknownReason") or "").strip()
        label = RESULT_UNKNOWN_REASON_LABELS.get(reason, reason or "结果待确认")
        return f"Lumen Flow: 结果待确认（{label}）"
    if status == "RUNNING":
        suffix = f" ({pct}%)" if isinstance(pct, int) else ""
        return f"Lumen Flow: {step or '执行中'}{suffix}"
    return f"Lumen Flow: {status or '处理中'}"


def format_failure(snapshot: dict[str, Any]) -> str:
    """按文档第 13 节：先判 status，再用 failureCode 映射文案，并保留 taskId/failureCode/failureType 供排查。"""
    status = str(snapshot.get("status") or "").upper()
    task_id = str(snapshot.get("taskId") or "").strip()
    failure_code = str(snapshot.get("failureCode") or "").strip()
    failure_type = str(snapshot.get("failureType") or "").strip()
    step = str(snapshot.get("currentStep") or "").strip()

    if status == "CANCELED":
        return f"Lumen Flow 任务已取消" + (f" (taskId={task_id})" if task_id else "")

    label = FAILURE_CODE_LABELS.get(failure_code) if failure_code else ""
    headline = label or (f"提链失败（{failure_code}）" if failure_code else f"提链失败（status={status or 'FAILED'}）")
    diag: list[str] = []
    if failure_code:
        diag.append(f"code={failure_code}")
    if failure_type:
        diag.append(f"type={failure_type}")
    if step:
        diag.append(f"step={step}")
    if task_id:
        diag.append(f"taskId={task_id}")
    return f"{headline} [{', '.join(diag)}]" if diag else headline


def map_snapshot_to_extract_result(snapshot: dict[str, Any]) -> dict[str, Any]:
    """将 Lumen Flow SUCCEEDED 快照映射为上游 extract_link_* 字段结构。"""
    if not isinstance(snapshot, dict) or str(snapshot.get("status") or "").upper() != "SUCCEEDED":
        raise RuntimeError("Lumen Flow 快照不是 SUCCEEDED 状态")
    res = snapshot.get("result")
    if not isinstance(res, dict):
        res = {}
    artifact = res.get("paymentArtifact")
    if not isinstance(artifact, dict):
        artifact = {}

    # 优先使用 paymentArtifact 内的直接支付入口（跳转链接 / Stripe 二维码支付页 / 支付方链接），
    # result.hostedUrl 通常是 chatgpt.com/checkout/... 会话页，仅作最后兜底。
    long_url = (
        str(artifact.get("url") or "").strip()
        or str(artifact.get("hostedInstructionsUrl") or "").strip()
        or str(artifact.get("processorUrl") or "").strip()
        or str(res.get("hostedUrl") or "").strip()
        or None
    )
    copy_paste = str(artifact.get("data") or "").strip() or None
    image_url_png = str(artifact.get("imageUrlPng") or "").strip() or None
    image_url_svg = str(artifact.get("imageUrlSvg") or "").strip() or None
    expires_at = str(artifact.get("expiresAt") or "").strip() or None

    task_id = str(snapshot.get("taskId") or "").strip()
    if not (long_url or copy_paste or image_url_png or image_url_svg):
        raise RuntimeError(f"Lumen Flow 返回成功但未包含支付链接或二维码 [taskId={task_id}]")

    payment_method = str(snapshot.get("paymentMethodType") or "").strip().lower() or "ideal"
    is_qr = bool(copy_paste or image_url_png or image_url_svg)
    mapped_payload = {
        "provider": "lumen_flow",
        "task_id": task_id,
        "session_id": res.get("sessionId"),
        "processor_entity": res.get("processorEntity"),
        "payment_status": res.get("paymentStatus"),
        "payment_error_code": res.get("paymentErrorCode"),
        "payment_decline_code": res.get("paymentDeclineCode"),
        "payment_error_type": res.get("paymentErrorType"),
        "payment_failure_reason": res.get("paymentFailureReason"),
        "amount": res.get("amount"),
        "currency": res.get("currency"),
        "approved": res.get("approved"),
        "hosted_url": res.get("hostedUrl"),
        "processor_url": artifact.get("processorUrl"),
        "hosted_instructions_url": artifact.get("hostedInstructionsUrl"),
        "plan_name": snapshot.get("planName"),
        "processing_mode": snapshot.get("processingMode"),
        "checkout_country": snapshot.get("checkoutCountry"),
        "access_token_valid": snapshot.get("accessTokenValid"),
        "long_url": long_url,
        "copy_paste": copy_paste,
        "image_url_png": image_url_png,
        "image_url_svg": image_url_svg,
        "expires_at": expires_at,
        "payment_method": payment_method,
        "payment_link_type": "qr" if is_qr else "redirect",
    }
    return {
        "ok": True,
        "status": "success",
        "link_type": payment_method,
        "job_id": task_id,
        "message": "提链成功",
        "result": mapped_payload,
    }


def run_single(
    *,
    account_id: int,
    access_token: str,
    email: str = "",
    cdk: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """单账号提链：提交 1 项并按 5 秒间隔轮询直到终态（供 core/link_providers.py 调用）。"""
    code = configured_cdk(cdk)
    options = current_options(overrides)
    base = options["api_base"]

    # 拉取 /status 以便遵循 acceptingTasks、strictModePaymentMethods、acceptUserProxy、blockedEmailDomains
    service_status = get_service_status(base_url=base)
    if service_status.get("acceptingTasks") is False:
        raise RuntimeError("Lumen Flow 服务当前暂停接收新任务（acceptingTasks=false）")

    acct_email = str(email or "").strip()
    if not acct_email and account_id:
        try:
            row = db.get_account(int(account_id))
            acct_email = str((row or {}).get("email") or "").strip()
        except Exception:
            acct_email = ""
    blocked_domain = check_blocked_email_domain(acct_email, options["payment_method"], service_status)
    if blocked_domain:
        raise RuntimeError(f"当前支付方式 {options['payment_method']} 限制邮箱域名：{blocked_domain}")

    item = build_submit_item(
        cdk=code,
        access_token=access_token,
        options=options,
        service_status=service_status,
    )
    link_type = options["payment_method"].lower()
    try:
        submit_resp = submit_batch(
            [item],
            max_concurrent=options.get("max_concurrent"),
            base_url=base,
        )
    except Exception as exc:
        if isinstance(exc, LumenFlowApiError) and 400 <= exc.status_code < 500:
            raise
        msg = f"Lumen Flow 提交响应未确认（服务端可能已受理，切勿直接重提）：{exc}"
        return {
            "ok": False,
            "status": "result_unknown",
            "link_type": link_type,
            "message": msg,
            "error": msg,
        }
    results = submit_resp.get("results") or []
    if not results:
        raise RuntimeError("Lumen Flow submit-batch 未返回任务受理结果")
    first = results[0] if isinstance(results[0], dict) else {}
    outcome = str(first.get("outcome") or "").upper()
    if outcome == "UNKNOWN":
        msg = format_submit_rejection(first)
        return {
            "ok": False,
            "status": "result_unknown",
            "link_type": link_type,
            "message": msg,
            "error": msg,
        }
    if outcome not in ("ACCEPTED", "REUSED"):
        raise RuntimeError(format_submit_rejection(first))

    task_snap = first.get("task") if isinstance(first.get("task"), dict) else {}
    task_id = str(task_snap.get("taskId") or "").strip()
    if not task_id:
        raise RuntimeError("Lumen Flow 受理成功但未返回 taskId")

    init_status = str(task_snap.get("status") or "").upper()
    if init_status == "SUCCEEDED":
        return map_snapshot_to_extract_result(task_snap)
    if init_status in ("FAILED", "CANCELED"):
        raise RuntimeError(format_failure(task_snap))

    last_msg = format_progress(task_snap)
    db.update_account_extract(account_id, {
        "ok": False,
        "status": "running",
        "job_id": task_id,
        "link_type": link_type,
        "message": last_msg,
    })

    poll_interval = int(options["poll_interval"])
    exec_timeout = int(options["timeout"])
    queue_timeout = max(exec_timeout, 10800)  # 文档第 3 节：排队最长 3 小时，与执行时限分开计算
    submitted_at = time.monotonic()
    running_started_at = None if init_status == "QUEUED" else submitted_at
    consecutive_missing = 0
    consecutive_poll_errors = 0

    while True:
        now_mono = time.monotonic()
        if running_started_at is None:
            remaining = queue_timeout - (now_mono - submitted_at)
        else:
            remaining = exec_timeout - (now_mono - running_started_at)
        if remaining <= 0:
            msg = f"Lumen Flow 等待超时未进入终态，请保留任务 ID 核对 [taskId={task_id}]"
            return {"ok": False, "status": "result_unknown", "job_id": task_id, "link_type": link_type, "message": msg, "error": msg}
        if consecutive_missing > 0:
            wait_sec = min(remaining, 60)
        elif consecutive_poll_errors > 0:
            wait_sec = min(remaining, max(poll_interval, 15))
        else:
            wait_sec = min(remaining, poll_interval)
        time.sleep(wait_sec)

        try:
            poll_resp = poll_batch([task_id], base_url=base)
        except Exception as exc:
            if isinstance(exc, LumenFlowApiError) and exc.status_code == 400:
                raise
            consecutive_poll_errors += 1
            msg = f"Lumen Flow: 轮询暂遇异常，稍后重试 ({consecutive_poll_errors}/5) [taskId={task_id}]"
            db.update_account_extract(account_id, {
                "ok": False,
                "status": "running",
                "job_id": task_id,
                "link_type": link_type,
                "message": msg,
            })
            if consecutive_poll_errors >= 5:
                final_msg = f"Lumen Flow 连续查询失败，原任务结果待确认，请勿盲目重复提交 [taskId={task_id}]：{exc}"
                return {"ok": False, "status": "result_unknown", "job_id": task_id, "link_type": link_type, "message": final_msg, "error": final_msg}
            continue

        consecutive_poll_errors = 0
        tasks = poll_resp.get("tasks") or []
        missing = poll_resp.get("missingTaskIds") or []

        if not tasks:
            if task_id in missing:
                consecutive_missing += 1
                msg = f"Lumen Flow: 快照暂不可用，结果待确认 ({consecutive_missing}) [taskId={task_id}]"
                db.update_account_extract(account_id, {
                    "ok": False,
                    "status": "running",
                    "job_id": task_id,
                    "link_type": link_type,
                    "message": msg,
                })
                if consecutive_missing >= 5:
                    final_msg = f"Lumen Flow 任务快照连续暂缺，结果仍待确认，请勿盲目重复提交 [taskId={task_id}]"
                    return {"ok": False, "status": "result_unknown", "job_id": task_id, "link_type": link_type, "message": final_msg, "error": final_msg}
            continue

        consecutive_missing = 0
        snap = tasks[0]
        status = str(snap.get("status") or "").upper()
        if status != "QUEUED" and running_started_at is None:
            running_started_at = time.monotonic()
        if status == "SUCCEEDED":
            return map_snapshot_to_extract_result(snap)
        if status == "FAILED":
            raise RuntimeError(format_failure(snap))
        if status == "CANCELED":
            raise RuntimeError(format_failure(snap))

        msg = format_progress(snap)
        if msg != last_msg:
            last_msg = msg
            db.update_account_extract(account_id, {
                "ok": False,
                "status": "running",
                "job_id": task_id,
                "link_type": link_type,
                "message": msg,
            })

        if snap.get("pollingRequired") is False:
            raise RuntimeError(f"Lumen Flow 停止轮询但任务状态为 {status} [taskId={task_id}]")
