# -*- coding: utf-8 -*-
"""Seashore（seashore.lol）任务撮合平台「一条龙」子渠道。

支持平台两种官方提交模式（共用同一张 YTL- 一条龙 CDK，Authorization: Bearer 鉴权）：
  1. AT 池 + 批次模式（batch，官方推荐）：
     - POST /onestop/at-pool/import          分片入池（<=500/批，池上限 100,000）
     - POST /onestop/at-pool/clear           可选导入前清空未派发旧 AT
     - POST /onestop/batches                 开启批次（target_count、可选 note<=80）
     - GET  /onestop/overview                轮询 AT 池库存、活跃批次进度、CDK 剩余次数与全站 1h/24h 提链成功率
     - GET  /onestop/batches/{id}/paid-emails 按批次导出精准已支付邮箱与 paid_at Unix 时间戳
     - POST /onestop/batches/{id}/pause|resume|end 远端暂停 / 恢复 / 结束批次
     - GET  /onestop/tasks                   回填失败项的逐条中文失败原因与失败阶段
  2. 直接提交模式（direct，轻量免建批次）：
     - POST /onestop/submit                  直接提交（<=300/批，单卡等待队列上限 5,000），逐条返回 task_id 与拒绝原因
     - GET  /onestop/tasks?bucket=...        分桶分页轮询（支持 ETag/304）同步到账、在途阶段与逐条中文失败原因
     - POST /onestop/cancel                  撤回所有 waiting_chain 等待提链任务

关键防护：
  - 请求直连（trust_env=False），不占用注册代理池；
  - 绝不向日志、数据库、checkpoint 或错误消息写入明文 CDK 或 AT（仅存 CDK SHA-256 指纹用于同卡核对/续跑保护）；
  - 兼容批次暂停（manual/pool_empty/cdk_empty）、每日 04:00-07:00 暂停时段与支付失败自动二次提链重试。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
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

DEFAULT_API_BASE = "https://seashore.lol/api/publisher"
SUPPORTED_SUBMIT_MODES = ("batch", "direct")
MAX_POOL_IMPORT_TOKENS = 500
MAX_DIRECT_SUBMIT_TOKENS = 300
SAFE_BODY_BYTES = 16 * 1024 * 1024
MAX_NOTE_LEN = 80
MAX_TARGET_COUNT = 1_000_000_000
MAX_TASK_SCAN_PAGES = 25

BATCH_STATUS_LABELS: dict[str, str] = {
    "running": "运行中",
    "paused": "已暂停",
    "completed": "已达标完成",
    "ended": "已手动结束",
}

PAUSE_REASON_LABELS: dict[str, str] = {
    "manual": "手动暂停",
    "pool_empty": "AT 池已耗尽",
    "cdk_empty": "CDK 剩余次数不足",
}

TASK_STAGE_LABELS: dict[str, str] = {
    "waiting_chain": "排队待提链",
    "buying": "正在提链",
    "paying": "等待支付",
    "verifying": "核验激活中",
    "pay_ok": "已支付激活",
    "chain_failed_1": "一次提链失败",
    "chain_failed_2": "二次提链失败",
    "pay_failed": "支付失败",
    "cancelled": "已取消",
}

DIRECT_REJECT_LABELS: dict[str, str] = {
    "empty": "空行",
    "invalid_at": "AT 格式不正确",
    "duplicate": "本次提交重复",
    "live_task": "该账号远端已有在途任务",
    "email_not_supported": "该账号邮箱域名当前不支持支付",
}


class SeashoreUpiApiError(RuntimeError):
    """seashore.lol 一条龙 API HTTP / 业务错误。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        error_code: str = "",
        detail: str = "",
        retry_after: int | None = None,
        payload: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.error_code = str(error_code or "").strip().lower()
        self.detail = str(detail or "")
        self.retry_after = retry_after
        self.payload = payload if isinstance(payload, dict) else {}


@dataclass(frozen=True)
class SeashoreUpiSettings:
    api_base: str
    cdk: str = field(repr=False)
    submit_mode: str = "batch"
    batch_size: int = 500
    poll_interval: int = 5
    request_timeout: int = 30
    track_timeout: int = 7200


def _now_sec() -> str:
    return datetime.now().isoformat(timespec="seconds")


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


def _unix_to_local_iso(ts_val: Any) -> str:
    if ts_val is None or isinstance(ts_val, bool):
        return ""
    if isinstance(ts_val, str):
        raw = ts_val.strip()
        if not raw:
            return ""
        try:
            num = float(raw)
        except ValueError:
            return raw
    else:
        try:
            num = float(ts_val)
        except (TypeError, ValueError):
            return ""
    if num <= 0:
        return ""
    if num > 10_000_000_000:
        num = num / 1000.0
    try:
        return datetime.fromtimestamp(num).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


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


def _cdk_fingerprint(cdk: str) -> str:
    raw = str(cdk or "").strip()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _normalize_base_url(value: str | None = None) -> str:
    raw = str(
        value
        if value is not None
        else getattr(cfg, "ONE_STOP_SEASHORE_UPI_API_BASE", DEFAULT_API_BASE) or ""
    ).strip()
    base = (raw or DEFAULT_API_BASE).rstrip("/")
    parts = urlsplit(base)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("ONE_STOP_SEASHORE_UPI_API_BASE 必须为有效的服务地址（如 https://seashore.lol/api/publisher）")
    if parts.path in ("", "/"):
        base = f"{base}/api/publisher"
    return base


def _normalize_submit_mode(value: str | None = None) -> str:
    raw = str(
        value
        if value is not None
        else getattr(cfg, "ONE_STOP_SEASHORE_UPI_SUBMIT_MODE", "batch") or "batch"
    ).strip().lower()
    if raw not in SUPPORTED_SUBMIT_MODES:
        raise ValueError(f"Seashore 提交模式无效：{raw}，仅支持 batch（AT 池+批次）/ direct（直接提交）")
    return raw


def _configured_cdk(override: str | None = None) -> str:
    code = str(
        override
        if override is not None
        else getattr(cfg, "ONE_STOP_SEASHORE_UPI_CDK", "") or ""
    ).strip()
    if not code:
        raise ValueError("请在「系统配置 → 一条龙 → Seashore 一条龙」填写一条龙 CDK（ONE_STOP_SEASHORE_UPI_CDK）")
    if code.upper().startswith("PBK-"):
        raise ValueError("填写的是普通发布者 CDK（PBK-），一条龙接口需要使用以 YTL- 开头的一条龙 CDK")
    return code


def load_settings(
    *,
    base_override: str | None = None,
    cdk_override: str | None = None,
    submit_mode_override: str | None = None,
) -> SeashoreUpiSettings:
    base = _normalize_base_url(base_override)
    cdk = _configured_cdk(cdk_override)
    mode = _normalize_submit_mode(submit_mode_override)
    batch_size = max(
        1,
        min(
            MAX_POOL_IMPORT_TOKENS,
            int(getattr(cfg, "ONE_STOP_SEASHORE_UPI_BATCH_SIZE", 500) or 500),
        ),
    )
    poll_interval = max(
        3,
        min(120, int(getattr(cfg, "ONE_STOP_SEASHORE_UPI_POLL_INTERVAL", 5) or 5)),
    )
    request_timeout = max(
        5,
        min(180, int(getattr(cfg, "ONE_STOP_SEASHORE_UPI_REQUEST_TIMEOUT", 30) or 30)),
    )
    track_timeout = max(
        60,
        min(86400, int(getattr(cfg, "ONE_STOP_SEASHORE_UPI_TRACK_TIMEOUT", 7200) or 7200)),
    )
    return SeashoreUpiSettings(
        api_base=base,
        cdk=cdk,
        submit_mode=mode,
        batch_size=batch_size,
        poll_interval=poll_interval,
        request_timeout=request_timeout,
        track_timeout=track_timeout,
    )


def _inspect_jwt_local(token: str) -> tuple[bool, str, str, str]:
    """轻量本地 JWT 格式与过期预检，返回 (is_valid, failure_code, reason, jwt_email)。"""
    tok = _clean_token(token)
    if not tok:
        return False, "MISSING_TOKEN", "缺少 access_token", ""
    if "----" in tok or any(ch.isspace() for ch in tok):
        return False, "INVALID_AT", "AT 格式无效（含分隔符或空白字符）", ""
    parts = tok.split(".")
    if len(parts) != 3 or not all(parts):
        return False, "INVALID_AT", "AT 格式无效（非三段式 JWT）", ""
    try:
        padded = parts[1] + ("=" * ((4 - len(parts[1]) % 4) % 4))
        payload_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        return False, "INVALID_AT", "AT 载荷解析失败（非有效 JWT）", ""
    if not isinstance(payload, dict):
        return False, "INVALID_AT", "AT 载荷格式无效", ""

    exp_val = payload.get("exp")
    if isinstance(exp_val, (int, float)) and not isinstance(exp_val, bool):
        if float(exp_val) <= time.time() + 10:
            return False, "EXPIRED_AT", "AT 已过期，请先查活刷新 AT 后重试", ""

    jwt_email = ""
    profile = payload.get("https://api.openai.com/profile")
    if isinstance(profile, dict) and profile.get("email"):
        jwt_email = str(profile.get("email") or "").strip().lower()
    elif payload.get("email"):
        jwt_email = str(payload.get("email") or "").strip().lower()
    return True, "", "", jwt_email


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


def _format_api_error(status_code: int, error_code: str, detail: str) -> str:
    code = str(error_code or "").strip().lower()
    extra = f"（{detail}）" if detail and detail.lower() != code else ""
    if code == "unauthorized" or status_code == 401:
        return f"一条龙 CDK 无效、被禁用或已删除（HTTP 401）{extra}"
    if code == "cdk_kind_mismatch":
        return f"CDK 类型不匹配（cdk_kind_mismatch）：一条龙接口必须使用 YTL- 开头的一条龙 CDK，不能使用普通卡{extra}"
    if code == "cdk_disabled":
        return f"该一条龙 CDK 已被禁用（cdk_disabled）{extra}"
    if code == "cdk_submit_blocked":
        return f"该 CDK 连续失败次数过多已被暂停提交（cdk_submit_blocked）{extra}"
    if code == "outside_submit_window":
        return f"当前处于 Seashore 每日暂停时段（北京时间 04:00–07:00，outside_submit_window），暂不接受提交或开启/恢复批次{extra}"
    if code == "forbidden":
        return f"无权操作该远端批次（forbidden，批次不属于当前 CDK）{extra}"
    if code == "missing_fields":
        return f"未提交任何有效 AT（missing_fields）{extra}"
    if code == "too_many_tokens":
        return f"单次提交 AT 数量超出平台上限（too_many_tokens）{extra}"
    if code == "invalid_target_count":
        return f"批次目标支付数必须大于 0（invalid_target_count）{extra}"
    if code == "insufficient_uses":
        return f"CDK 剩余次数不足，无法开启或恢复批次（insufficient_uses）{extra}"
    if code == "target_exceeds_cdk":
        return f"批次目标支付数超过当前 CDK 剩余次数（target_exceeds_cdk）{extra}"
    if code == "pool_empty":
        return f"远端 AT 池暂无可用 AT（pool_empty），请先导入 AT 后再开启或恢复批次{extra}"
    if code == "invalid_batch_state":
        return f"远端批次当前状态不允许该操作（invalid_batch_state）{extra}"
    if code == "batch_already_active" or (status_code == 409 and "batch" in detail.lower()):
        return f"当前 CDK 已存在活跃批次（batch_already_active），请等待完成或先结束该批次后再开新批{extra}"
    if code == "queue_full":
        return f"该卡直接提交等待队列已达上限（5000 条，queue_full），请等待消化或撤回排队后再提交{extra}"
    if code == "rate_limited" or status_code == 429:
        return f"请求触发平台限频（HTTP 429）{extra}"
    if code == "submissions_paused" or status_code == 503:
        return f"Seashore 系统维护中，暂缓开启或恢复批次（HTTP {status_code or 503}）{extra}"
    if code == "unknown_reason":
        return f"失败原因过滤参数无法识别（unknown_reason）{extra}"
    code_hint = f"[{code}] " if code else ""
    return f"Seashore 一条龙 HTTP {status_code}：{code_hint}{detail or '请求失败'}"


def _http_request(
    settings: SeashoreUpiSettings,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    allow_not_modified: bool = False,
    secrets: tuple[str, ...] = (),
) -> tuple[int, dict[str, str], Any]:
    url = f"{settings.api_base}{path}"
    all_secrets = (settings.cdk, *secrets)
    headers: dict[str, str] = {
        "Authorization": f"Bearer {settings.cdk}",
        "Accept": "application/json",
    }
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)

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
                raise SeashoreUpiApiError(
                    _sanitize_text(f"Seashore 一条龙网络请求失败（{type(exc).__name__}）", *all_secrets)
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
            raise SeashoreUpiApiError(
                _sanitize_text(f"Seashore 一条龙网络请求失败：{exc.reason}", *all_secrets)
            ) from None

    if allow_not_modified and status_code == 304:
        return 304, resp_headers, None

    if 200 <= status_code < 300:
        parsed = _parse_json_safe(raw_text)
        if not isinstance(parsed, dict):
            raise SeashoreUpiApiError("Seashore 一条龙未返回有效的 JSON 对象", status_code=status_code)
        return status_code, resp_headers, parsed

    parsed_err = _parse_json_safe(raw_text)
    err_code = ""
    detail = ""
    if isinstance(parsed_err, dict):
        err_code = str(parsed_err.get("code") or parsed_err.get("error_code") or "").strip().lower()
        raw_detail = (
            parsed_err.get("message")
            or parsed_err.get("detail")
            or parsed_err.get("error")
            or parsed_err.get("reason")
            or ""
        )
        if isinstance(raw_detail, str) and not err_code and raw_detail.replace("_", "").isalnum() and raw_detail.islower():
            err_code = raw_detail
        detail = _sanitize_text(raw_detail, *all_secrets)
    if not detail and raw_text:
        detail = _sanitize_text(raw_text, *all_secrets)
    retry_after = _parse_retry_after(resp_headers)
    raise SeashoreUpiApiError(
        _format_api_error(status_code, err_code, detail),
        status_code=status_code,
        error_code=err_code,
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
    settings: SeashoreUpiSettings,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    allow_not_modified: bool = False,
    secrets: tuple[str, ...] = (),
    max_attempts: int = 3,
    ctx: OneStopRunContext | None = None,
) -> tuple[int, dict[str, str], Any]:
    last_exc: SeashoreUpiApiError | None = None
    for attempt in range(1, max(1, max_attempts) + 1):
        try:
            return _http_request(
                settings,
                method,
                path,
                json_body=json_body,
                extra_headers=extra_headers,
                allow_not_modified=allow_not_modified,
                secrets=secrets,
            )
        except SeashoreUpiApiError as exc:
            last_exc = exc
            # 429 queue_full 不做无意义盲试；仅对网络异常、rate_limited 429 与 5xx（排除 503 submissions_paused）重试
            is_retryable = (
                exc.status_code == 0
                or (exc.status_code == 429 and exc.error_code != "queue_full")
                or (exc.status_code >= 500 and exc.error_code != "submissions_paused")
            )
            if not is_retryable or attempt >= max_attempts:
                raise
            wait_sec = float(exc.retry_after or (2 * attempt)) if exc.status_code == 429 else float(min(10, 2 * attempt))
            if _sleep_maybe_interruptible(ctx, wait_sec):
                raise
    assert last_exc is not None
    raise last_exc


# ---- API 封装 ----

def fetch_me(settings: SeashoreUpiSettings, *, ctx: OneStopRunContext | None = None) -> dict[str, Any]:
    _, _, data = _request_with_retry(settings, "GET", "/me", ctx=ctx)
    kind = str(data.get("kind") or "").strip().lower()
    if kind and kind != "onestop":
        raise SeashoreUpiApiError(
            _format_api_error(403, "cdk_kind_mismatch", f"当前 CDK 类型为 {kind}"),
            status_code=403,
            error_code="cdk_kind_mismatch",
            detail=f"kind={kind}",
        )
    return data


def fetch_overview(
    settings: SeashoreUpiSettings,
    *,
    limit: int = 30,
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    lim = max(1, min(100, int(limit or 30)))
    _, _, data = _request_with_retry(settings, "GET", f"/onestop/overview?limit={lim}", ctx=ctx)
    return data


def import_at_pool(
    settings: SeashoreUpiSettings,
    tokens: list[str],
    *,
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    # 池内自动去重，网络/5xx 幂等重试安全
    _, _, data = _request_with_retry(
        settings,
        "POST",
        "/onestop/at-pool/import",
        json_body={"tokens": tokens},
        secrets=tuple(tokens),
        max_attempts=3,
        ctx=ctx,
    )
    return data


def clear_at_pool(settings: SeashoreUpiSettings, *, ctx: OneStopRunContext | None = None) -> dict[str, Any]:
    _, _, data = _request_with_retry(settings, "POST", "/onestop/at-pool/clear", max_attempts=2, ctx=ctx)
    return data


def create_batch(
    settings: SeashoreUpiSettings,
    *,
    target_count: int,
    note: str = "",
) -> dict[str, Any]:
    body: dict[str, Any] = {"target_count": int(target_count)}
    clean_note = str(note or "").strip()[:MAX_NOTE_LEN]
    if clean_note:
        body["note"] = clean_note
    # 创建批次非幂等：不做 blind retry，由上层结合 /overview 校验防重
    _, _, data = _http_request(settings, "POST", "/onestop/batches", json_body=body)
    return data


def pause_batch(
    settings: SeashoreUpiSettings,
    batch_id: int,
    *,
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    _, _, data = _request_with_retry(settings, "POST", f"/onestop/batches/{int(batch_id)}/pause", max_attempts=2, ctx=ctx)
    return data


def resume_batch(
    settings: SeashoreUpiSettings,
    batch_id: int,
    *,
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    _, _, data = _request_with_retry(settings, "POST", f"/onestop/batches/{int(batch_id)}/resume", max_attempts=2, ctx=ctx)
    return data


def end_batch(
    settings: SeashoreUpiSettings,
    batch_id: int,
    *,
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    _, _, data = _request_with_retry(settings, "POST", f"/onestop/batches/{int(batch_id)}/end", max_attempts=2, ctx=ctx)
    return data


def fetch_batch_paid_emails(
    settings: SeashoreUpiSettings,
    batch_id: int,
    *,
    ctx: OneStopRunContext | None = None,
) -> dict[str, str]:
    """返回 {email_lower: paid_at_local_iso}。"""
    _, _, data = _request_with_retry(
        settings,
        "GET",
        f"/onestop/batches/{int(batch_id)}/paid-emails",
        ctx=ctx,
    )
    out: dict[str, str] = {}
    items = data.get("items") if isinstance(data.get("items"), list) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        em = str(item.get("email") or "").strip().lower()
        if not em:
            continue
        paid_iso = _unix_to_local_iso(item.get("paid_at"))
        if em not in out or (paid_iso and not out[em]):
            out[em] = paid_iso
    emails = data.get("emails") if isinstance(data.get("emails"), list) else []
    for raw in emails:
        em = str(raw or "").strip().lower()
        if em and em not in out:
            out[em] = ""
    return out


def submit_direct_tokens(
    settings: SeashoreUpiSettings,
    tokens: list[str],
) -> dict[str, Any]:
    # 直接提交不盲目重试（避免超时后半成功导致的重复提交歧义）
    _, _, data = _http_request(
        settings,
        "POST",
        "/onestop/submit",
        json_body={"tokens": tokens},
        secrets=tuple(tokens),
    )
    return data


def cancel_waiting_tasks(
    settings: SeashoreUpiSettings,
    *,
    ctx: OneStopRunContext | None = None,
) -> dict[str, Any]:
    _, _, data = _request_with_retry(settings, "POST", "/onestop/cancel", max_attempts=2, ctx=ctx)
    return data


def fetch_tasks_page(
    settings: SeashoreUpiSettings,
    *,
    bucket: str | None = None,
    page: int = 0,
    size: int = 100,
    direction: str = "desc",
    etag: str | None = None,
    ctx: OneStopRunContext | None = None,
) -> tuple[list[dict[str, Any]] | None, str]:
    """查询任务分桶分页，支持 ETag 304。返回 (tasks 或 None 表示 304 未变更, new_etag)。"""
    if bucket:
        qs = f"bucket={quote(bucket, safe='')}&page={max(0, int(page))}&size={max(1, min(100, int(size)))}&dir={quote(direction, safe='')}"
        path = f"/onestop/tasks?{qs}"
    else:
        path = "/onestop/tasks"
    extra_headers = {"If-None-Match": etag} if etag else None
    code, resp_headers, data = _request_with_retry(
        settings,
        "GET",
        path,
        extra_headers=extra_headers,
        allow_not_modified=bool(etag),
        ctx=ctx,
    )
    new_etag = ""
    for k, v in resp_headers.items():
        if str(k).lower() == "etag":
            new_etag = str(v).strip()
            break
    if code == 304:
        return None, new_etag or (etag or "")
    tasks = data.get("tasks") if isinstance(data, dict) and isinstance(data.get("tasks"), list) else []
    return [t for t in tasks if isinstance(t, dict)], new_etag


# ---- 规范化摘要与余额 ----

def _normalize_chain_rates(raw_rates: Any) -> dict[str, Any]:
    if not isinstance(raw_rates, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("window_1h", "window_24h"):
        win = raw_rates.get(key)
        if not isinstance(win, dict):
            continue
        out[key] = {
            "success": _to_int(win.get("success"), 0),
            "total_submitted": _to_int(win.get("total_submitted"), 0),
            "effective_total": _to_int(win.get("effective_total"), 0),
            "gross_rate_pct": round(_to_float(win.get("gross_rate_pct"), 0.0), 2),
            "effective_rate_pct": round(_to_float(win.get("effective_rate_pct"), 0.0), 2),
        }
    if raw_rates.get("updated_at") is not None:
        out["updated_at"] = _to_int(raw_rates.get("updated_at"), 0)
    return out


def _normalize_batch_view(raw_batch: Any) -> dict[str, Any] | None:
    if not isinstance(raw_batch, dict) or not raw_batch.get("id"):
        return None
    status = str(raw_batch.get("status") or "").strip().lower()
    pause_reason = str(raw_batch.get("pause_reason") or "").strip().lower()
    return {
        "id": _to_int(raw_batch.get("id"), 0),
        "note": str(raw_batch.get("note") or "").strip(),
        "target_count": _to_int(raw_batch.get("target_count"), 0),
        "status": status,
        "status_label": BATCH_STATUS_LABELS.get(status, status or "未知"),
        "pause_reason": pause_reason,
        "pause_reason_label": PAUSE_REASON_LABELS.get(pause_reason, pause_reason),
        "dispatched_at_count": _to_int(raw_batch.get("dispatched_at_count"), 0),
        "paid_count": _to_int(raw_batch.get("paid_count"), 0),
        "paying_count": _to_int(raw_batch.get("paying_count"), 0),
        "pay_failed_count": _to_int(raw_batch.get("pay_failed_count"), 0),
        "chain_queued": _to_int(raw_batch.get("chain_queued"), 0),
        "chain_running": _to_int(raw_batch.get("chain_running"), 0),
        "chain_failed": _to_int(raw_batch.get("chain_failed"), 0),
        "quota_remaining": _to_int(raw_batch.get("quota_remaining"), 0),
        "created_at": _to_int(raw_batch.get("created_at"), 0),
        "updated_at": _to_int(raw_batch.get("updated_at"), 0),
        "finished_at": _to_int(raw_batch.get("finished_at"), 0),
    }


def _find_batch_in_overview(overview: dict[str, Any] | None, batch_id: int | None) -> dict[str, Any] | None:
    if not isinstance(overview, dict):
        return None
    active = _normalize_batch_view(overview.get("active_batch"))
    if batch_id is None:
        return active
    bid = int(batch_id)
    if active and active["id"] == bid:
        return active
    batches = overview.get("batches") if isinstance(overview.get("batches"), list) else []
    for raw in batches:
        norm = _normalize_batch_view(raw)
        if norm and norm["id"] == bid:
            return norm
    return None


def normalize_balance(
    me_payload: dict[str, Any] | None = None,
    overview_payload: dict[str, Any] | None = None,
    *,
    previous_balance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    me = me_payload if isinstance(me_payload, dict) else {}
    ov = overview_payload if isinstance(overview_payload, dict) else {}
    prev = previous_balance if isinstance(previous_balance, dict) else {}
    pool = ov.get("pool") if isinstance(ov.get("pool"), dict) else {}

    remaining: int | None = None
    if ov.get("cdk_remaining") is not None:
        remaining = _to_int(ov.get("cdk_remaining"), 0)
    elif me.get("remaining_uses") is not None:
        remaining = _to_int(me.get("remaining_uses"), 0)
    elif prev.get("payable_orders") is not None:
        remaining = _to_int(prev.get("payable_orders"), 0)
    remaining_int = max(0, remaining) if remaining is not None else 0

    total = str(me.get("uses_total")) if me.get("uses_total") is not None else str(prev.get("total") or "")
    held = str(me.get("uses_held")) if me.get("uses_held") is not None else str(prev.get("reserved") or "")
    consumed = str(me.get("uses_consumed")) if me.get("uses_consumed") is not None else str(prev.get("used") or "")

    pool_avail = _to_int(pool.get("available_count"), _to_int(prev.get("pool_available"), 0)) if pool else _to_int(prev.get("pool_available"), 0)
    pool_cap = _to_int(pool.get("max_cap"), _to_int(prev.get("pool_max_cap"), 100000)) if pool else _to_int(prev.get("pool_max_cap"), 100000)

    parts = [f"剩余 {remaining_int} 次"]
    if total:
        parts[0] += f" / 总计 {total}"
    if held and held != "0":
        parts.append(f"暂扣 {held}")
    if consumed:
        parts.append(f"已消耗 {consumed}")
    display_text = "，".join(parts) + f"｜AT 池 {pool_avail} / {pool_cap}"

    return {
        "status": "active" if remaining_int > 0 else "exhausted",
        "billing_unit": "uses",
        "unlimited": False,
        "available": str(remaining_int),
        "remaining": str(remaining_int),
        "reserved": held,
        "used": consumed,
        "total": total,
        "payable_orders": remaining_int,
        "pool_available": pool_avail,
        "pool_max_cap": pool_cap,
        "display_text": display_text,
    }


def normalize_batch_summary(
    overview_payload: dict[str, Any] | None,
    *,
    batch_id: int | None = None,
    batch_override: dict[str, Any] | None = None,
    submit_mode: str = "batch",
) -> dict[str, Any]:
    ov = overview_payload if isinstance(overview_payload, dict) else {}
    pool_raw = ov.get("pool") if isinstance(ov.get("pool"), dict) else {}
    pool = {
        "available_count": _to_int(pool_raw.get("available_count"), 0),
        "max_cap": _to_int(pool_raw.get("max_cap"), 100000),
    }
    chain_rates = _normalize_chain_rates(ov.get("chain_rates"))
    active_batch = _normalize_batch_view(ov.get("active_batch"))
    batch = _normalize_batch_view(batch_override) if batch_override is not None else _find_batch_in_overview(ov, batch_id)

    if batch is not None:
        st = batch["status"]
        chain_queued = batch["chain_queued"]
        chain_running = batch["chain_running"]
        paying_count = batch["paying_count"]
        paid_count = batch["paid_count"]
        chain_failed = batch["chain_failed"]
        pay_failed = batch["pay_failed_count"]
        target_count = batch["target_count"]
        dispatched = batch["dispatched_at_count"]

        active_processing_count = chain_running + paying_count
        waiting_count = chain_queued if st in ("running", "paused") else 0
        in_flight_count = waiting_count + active_processing_count
        if st == "completed":
            stop_reason = "target_reached"
        elif st == "ended":
            stop_reason = "manual_stop"
        elif st == "paused":
            stop_reason = batch["pause_reason"] or "manual"
        else:
            stop_reason = ""

        pct = min(100, int((paid_count / target_count) * 100)) if target_count > 0 else 0
        detail_parts = [
            f"已派发 {dispatched}",
            f"支付中 {paying_count}",
            f"提链中 {chain_running}",
        ]
        if waiting_count > 0:
            detail_parts.append(f"排队 {waiting_count}")
        detail_parts.append(f"提链失败 {chain_failed}")
        if pay_failed > 0:
            detail_parts.append(f"支付失败 {pay_failed}")
        progress = {
            "label": f"批次 #{batch['id']} 目标进度：{paid_count} / {target_count}（{pct}%）",
            "done": paid_count,
            "total": target_count,
            "pct": pct,
            "detail": " · ".join(detail_parts),
        }
        stage_items = [
            {"key": "pool_available", "label": "AT 池库存", "count": pool["available_count"]},
            {"key": "chain_queued", "label": "排队待提链", "count": chain_queued},
            {"key": "chain_running", "label": "提链中", "count": chain_running},
            {"key": "paying_count", "label": "支付/核验中", "count": paying_count},
            {"key": "paid_count", "label": "本批已支付", "count": paid_count},
            {"key": "chain_failed", "label": "提链失败", "count": chain_failed},
            {"key": "pay_failed_count", "label": "支付失败", "count": pay_failed},
        ]
        stages = {it["key"]: it["count"] for it in stage_items}
        return {
            "submit_mode": submit_mode,
            "running": st == "running",
            "paused": st == "paused",
            "stop_reason": stop_reason,
            "work_goal": {
                "target_count": target_count,
                "confirmed_count": paid_count,
            },
            "pool": pool,
            "batch": batch,
            "active_batch": active_batch,
            "chain_rates": chain_rates,
            "stages": stages,
            "stage_items": stage_items,
            "progress": progress,
            "in_flight_count": in_flight_count,
            "active_processing_count": active_processing_count,
            "waiting_count": waiting_count,
            "succeeded": paid_count,
            "failed": chain_failed + pay_failed,
            "expired": 0,
            "total": dispatched,
        }

    # 无目标批次（例如状态预检时当前无活跃批次）
    stage_items = [
        {"key": "pool_available", "label": "AT 池库存", "count": pool["available_count"]},
    ]
    return {
        "submit_mode": submit_mode,
        "running": False,
        "paused": False,
        "stop_reason": "",
        "work_goal": {},
        "pool": pool,
        "batch": None,
        "active_batch": active_batch,
        "chain_rates": chain_rates,
        "stages": {"pool_available": pool["available_count"]},
        "stage_items": stage_items,
        "in_flight_count": 0,
        "active_processing_count": 0,
        "waiting_count": 0,
        "succeeded": 0,
        "failed": 0,
        "expired": 0,
        "total": 0,
    }


def normalize_direct_summary(
    overview_payload: dict[str, Any] | None,
    *,
    counts: dict[str, int],
    submitted_total: int,
) -> dict[str, Any]:
    ov = overview_payload if isinstance(overview_payload, dict) else {}
    pool_raw = ov.get("pool") if isinstance(ov.get("pool"), dict) else {}
    pool = {
        "available_count": _to_int(pool_raw.get("available_count"), 0),
        "max_cap": _to_int(pool_raw.get("max_cap"), 100000),
    }
    chain_rates = _normalize_chain_rates(ov.get("chain_rates"))
    active_batch = _normalize_batch_view(ov.get("active_batch"))

    waiting = _to_int(counts.get("waiting_chain"), 0)
    buying = _to_int(counts.get("buying"), 0)
    paying = _to_int(counts.get("paying"), 0)
    verifying = _to_int(counts.get("verifying"), 0)
    pay_ok = _to_int(counts.get("pay_ok"), 0)
    chain_failed = _to_int(counts.get("chain_failed"), 0)
    pay_failed = _to_int(counts.get("pay_failed"), 0)
    cancelled = _to_int(counts.get("cancelled"), 0)

    active_processing = buying + paying + verifying
    in_flight = waiting + active_processing
    done = min(submitted_total, pay_ok + chain_failed + pay_failed + cancelled) if submitted_total > 0 else 0
    pct = min(100, int((done / submitted_total) * 100)) if submitted_total > 0 else 0
    detail_parts = [f"已到账 {pay_ok}", f"提链失败 {chain_failed}"]
    if pay_failed > 0:
        detail_parts.append(f"支付失败 {pay_failed}")
    if cancelled > 0:
        detail_parts.append(f"已取消 {cancelled}")
    if active_processing > 0:
        detail_parts.append(f"执行中 {active_processing}")
    if waiting > 0:
        detail_parts.append(f"排队 {waiting}")

    stage_items = [
        {"key": "waiting_chain", "label": "排队待提链", "count": waiting},
        {"key": "buying", "label": "正在提链", "count": buying},
        {"key": "paying", "label": "等待支付", "count": paying},
        {"key": "verifying", "label": "核验激活中", "count": verifying},
        {"key": "pay_ok", "label": "本批已支付", "count": pay_ok},
        {"key": "chain_failed", "label": "提链失败", "count": chain_failed},
        {"key": "pay_failed", "label": "支付失败", "count": pay_failed},
    ]
    return {
        "submit_mode": "direct",
        "running": in_flight > 0,
        "paused": False,
        "stop_reason": "",
        "work_goal": {},
        "pool": pool,
        "batch": None,
        "active_batch": active_batch,
        "chain_rates": chain_rates,
        "stages": {it["key"]: it["count"] for it in stage_items},
        "stage_items": stage_items,
        "progress": {
            "label": f"直提处理进度：{done} / {submitted_total}（{pct}%）",
            "done": done,
            "total": submitted_total,
            "pct": pct,
            "detail": " · ".join(detail_parts),
        } if submitted_total > 0 else None,
        "in_flight_count": in_flight,
        "active_processing_count": active_processing,
        "waiting_count": waiting,
        "succeeded": pay_ok,
        "failed": chain_failed + pay_failed,
        "expired": 0,
        "total": submitted_total,
    }


# ---- 任务明细查询与失败原因同步 ----

def _format_task_failure(task: dict[str, Any], *, secrets: tuple[str, ...] = ()) -> tuple[str, str, str]:
    """返回 (human_error, stage, failure_code)。"""
    st = str(task.get("status") or "").strip().lower()
    f_stage = str(task.get("failed_stage") or "").strip().lower()
    reason = _sanitize_text(task.get("failed_reason") or "", *secrets)
    if st == "chain_failed_2":
        prefix = "二次提链失败"
        stage = "chain_failed"
        code = "CHAIN_FAILED_2"
    elif st == "chain_failed_1" or f_stage == "chain":
        prefix = "提链失败"
        stage = "chain_failed"
        code = "CHAIN_FAILED_1"
    elif st == "pay_failed" or f_stage == "pay":
        prefix = "支付失败"
        stage = "pay_failed"
        code = "PAY_FAILED"
    else:
        prefix = TASK_STAGE_LABELS.get(st, "未到账")
        stage = "not_credited"
        code = (st or "FAILED").upper()

    if reason:
        msg = reason if reason.startswith(prefix) else f"{prefix}：{reason}"
    else:
        msg = f"{prefix}（远端未返回详细原因）"
    return msg, stage, code


def _scan_bucket_tasks(
    settings: SeashoreUpiSettings,
    bucket: str,
    *,
    min_created_ts: int = 0,
    target_task_ids: set[str] | None = None,
    target_emails: set[str] | None = None,
    bucket_cache: dict[str, tuple[str, list[dict[str, Any]]]] | None = None,
    max_pages: int = MAX_TASK_SCAN_PAGES,
    ctx: OneStopRunContext | None = None,
) -> list[dict[str, Any]]:
    """按分桶倒序分页拉取符合条件的任务。对单页分桶启用 ETag 缓存并在 304 时复用上次结果。"""
    collected: list[dict[str, Any]] = []
    remaining_tids = set(target_task_ids) if target_task_ids is not None else None
    remaining_emails = set(target_emails) if target_emails is not None else None

    def _filter_tasks(raw_tasks: list[dict[str, Any]]) -> bool:
        all_older = bool(min_created_ts > 0)
        for t in raw_tasks:
            created = _to_int(t.get("created_at"), 0)
            updated = _to_int(t.get("updated_at"), 0)
            if min_created_ts > 0 and max(created, updated) >= min_created_ts:
                all_older = False
            tid = str(t.get("id") or "").strip()
            em = str(t.get("email") or "").strip().lower()
            if remaining_tids is not None or remaining_emails is not None:
                hit_tid = bool(remaining_tids is not None and tid and tid in remaining_tids)
                hit_em = bool(
                    remaining_emails is not None
                    and em
                    and em in remaining_emails
                    and (min_created_ts <= 0 or created >= min_created_ts)
                )
                if not (hit_tid or hit_em):
                    continue
                collected.append(t)
                if hit_tid and remaining_tids is not None:
                    remaining_tids.discard(tid)
                if hit_em and remaining_emails is not None:
                    remaining_emails.discard(em)
            else:
                if min_created_ts > 0 and created < min_created_ts and updated < min_created_ts:
                    continue
                collected.append(t)
        return all_older

    for page in range(max(1, max_pages)):
        if ctx is not None and ctx.is_shutting_down():
            break
        cached_entry = bucket_cache.get(bucket) if (bucket_cache is not None and page == 0) else None
        prev_etag = cached_entry[0] if cached_entry else None
        tasks, new_etag = fetch_tasks_page(
            settings,
            bucket=bucket,
            page=page,
            size=100,
            direction="desc",
            etag=prev_etag,
            ctx=ctx,
        )
        if tasks is None:
            # 304 Not Modified：复用单页缓存的完整分桶任务，避免计数归零或误判任务消失
            if cached_entry is not None:
                _filter_tasks(cached_entry[1])
            break
        if page == 0 and bucket_cache is not None:
            if new_etag and len(tasks) < 100:
                bucket_cache[bucket] = (new_etag, tasks)
            else:
                bucket_cache.pop(bucket, None)
        if not tasks:
            break

        all_older = _filter_tasks(tasks)
        if remaining_tids is not None and not remaining_tids and (remaining_emails is None or not remaining_emails):
            break
        if remaining_tids is None and remaining_emails is not None and not remaining_emails:
            break
        if len(tasks) < 100 or all_older:
            break
    return collected


def _fetch_failed_tasks_by_email(
    settings: SeashoreUpiSettings,
    target_emails: set[str],
    *,
    min_created_ts: int,
    ctx: OneStopRunContext | None = None,
) -> dict[str, dict[str, Any]]:
    """按邮箱从 /onestop/tasks 失败分桶拉取最新失败任务（仅匹配 created_at >= min_created_ts）。"""
    if not target_emails:
        return {}
    by_email: dict[str, dict[str, Any]] = {}
    remaining = set(target_emails)
    for bucket in ("chain_failed1", "chain_failed2", "pay_failed"):
        if not remaining:
            break
        try:
            tasks = _scan_bucket_tasks(
                settings,
                bucket,
                min_created_ts=min_created_ts,
                target_emails=remaining,
                ctx=ctx,
            )
        except SeashoreUpiApiError as exc:
            logger.warning("[一条龙][seashore_upi] 查询失败分桶 %s 异常: %s", bucket, exc)
            continue
        for t in tasks:
            em = str(t.get("email") or "").strip().lower()
            if not em or em not in remaining:
                continue
            prev = by_email.get(em)
            if prev is None or _to_int(t.get("updated_at"), 0) >= _to_int(prev.get("updated_at"), 0):
                by_email[em] = t
        remaining -= set(by_email.keys())
    return by_email


# ---- 通用校验辅助 ----

def _verify_same_cdk(settings: SeashoreUpiSettings, checkpoint: dict[str, Any], *, action_label: str) -> None:
    orig_fp = str(checkpoint.get("cdk_fingerprint") or "").strip()
    cur_fp = _cdk_fingerprint(settings.cdk)
    if orig_fp and cur_fp and orig_fp != cur_fp:
        raise ValueError(
            f"当前配置的 Seashore 一条龙 CDK 与原任务不一致，无法{action_label}；"
            "请先切回原 CDK 再操作，或点击「放弃并解锁待核对」后用新卡新建任务。"
        )


def _item_emails_lookup(
    items: list[dict[str, Any]],
    checkpoint: dict[str, Any],
) -> dict[int, list[str]]:
    """为每个 account_id 返回可匹配的邮箱列表（含 DB 邮箱与导入时 JWT 内解析邮箱）。"""
    jwt_map = checkpoint.get("jwt_emails") if isinstance(checkpoint.get("jwt_emails"), dict) else {}
    out: dict[int, list[str]] = {}
    for it in items:
        aid = int(it["account_id"])
        ems: list[str] = []
        db_em = str(it.get("email") or "").strip().lower()
        if db_em:
            ems.append(db_em)
        jwt_em = str(jwt_map.get(str(aid)) or "").strip().lower()
        if jwt_em and jwt_em not in ems:
            ems.append(jwt_em)
        out[aid] = ems
    return out


# ---- 批次模式核心流程 ----

def _sync_batch_paid_emails(
    settings: SeashoreUpiSettings,
    ctx: OneStopRunContext,
    batch_id: int,
    tracked_ids: set[int],
    tracked_by_email: dict[str, list[int]],
) -> tuple[dict[str, str], int]:
    paid_map = fetch_batch_paid_emails(settings, batch_id, ctx=ctx)
    newly = 0
    now_fallback = _now_sec()
    for em, paid_iso in paid_map.items():
        aids = tracked_by_email.get(em)
        if not aids:
            continue
        eff_paid = paid_iso or now_fallback
        for aid in list(aids):
            if aid in tracked_ids:
                if ctx.mark_item_succeeded(
                    aid,
                    paid_at=eff_paid,
                    remote_task_id=f"batch-{batch_id}",
                    message="一条龙已到账（待手动查套餐确认）",
                ):
                    newly += 1
                tracked_ids.discard(aid)
    return paid_map, newly


def _apply_failed_tasks_to_tracked(
    settings: SeashoreUpiSettings,
    ctx: OneStopRunContext,
    tracked_ids: set[int],
    aid_to_emails: dict[int, list[str]],
    *,
    min_created_ts: int,
) -> int:
    """对剩余 tracked_ids 拉取失败原因并标为 failed，返回新标失败数。"""
    if not tracked_ids:
        return 0
    target_emails: set[str] = set()
    for aid in tracked_ids:
        target_emails.update(aid_to_emails.get(aid) or [])
    failed_map = _fetch_failed_tasks_by_email(
        settings,
        target_emails,
        min_created_ts=min_created_ts,
        ctx=ctx,
    )
    if not failed_map:
        return 0
    marked = 0
    for aid in list(tracked_ids):
        matched_task: dict[str, Any] | None = None
        for em in aid_to_emails.get(aid) or []:
            if em in failed_map:
                matched_task = failed_map[em]
                break
        if matched_task is None:
            continue
        err_msg, stage, code = _format_task_failure(matched_task, secrets=(settings.cdk,))
        tid = str(matched_task.get("id") or "").strip() or None
        ctx.mark_item_failed(
            aid,
            err_msg,
            stage=stage,
            failure_code=code,
            remote_task_id=tid,
        )
        tracked_ids.discard(aid)
        marked += 1
    return marked


def _finalize_batch_remaining(
    settings: SeashoreUpiSettings,
    ctx: OneStopRunContext,
    batch_id: int,
    batch_status: str,
    tracked_ids: set[int],
    aid_to_emails: dict[int, list[str]],
    *,
    min_created_ts: int,
) -> tuple[int, int]:
    """批次终态且在途归零后的收口：先回填明确失败项，其余按达标/手动结束标 canceled。返回 (failed_cnt, canceled_cnt)。"""
    failed_cnt = _apply_failed_tasks_to_tracked(
        settings,
        ctx,
        tracked_ids,
        aid_to_emails,
        min_created_ts=min_created_ts,
    )
    canceled_cnt = 0
    if tracked_ids:
        rem_ids = list(tracked_ids)
        tracked_ids.clear()
        if batch_status == "completed":
            ctx.mark_items_canceled(
                rem_ids,
                f"远端批次 #{batch_id} 已达目标支付数（completed），未派发或排队中的 AT 已退回 AT 池",
                stage="target_reached",
                failure_code="TARGET_REACHED",
                remote_task_id=f"batch-{batch_id}",
            )
        else:
            ctx.mark_items_canceled(
                rem_ids,
                f"远端批次 #{batch_id} 已手动结束（ended），未开始提链的 AT 已退回 AT 池",
                stage="manual_stop",
                failure_code="MANUAL_STOP",
                remote_task_id=f"batch-{batch_id}",
            )
        canceled_cnt = len(rem_ids)
    return failed_cnt, canceled_cnt


def _import_pool_pending_items(
    settings: SeashoreUpiSettings,
    ctx: OneStopRunContext,
    pending_items: list[dict[str, Any]],
    *,
    checkpoint: dict[str, Any],
    tracked_ids: set[int],
    tracked_by_email: dict[str, list[int]],
    aid_to_emails: dict[int, list[str]],
    import_stats: dict[str, int],
    import_warnings: list[str],
    mark_already_imported_unknown,
    clear_pool_before_first_chunk: bool = False,
) -> tuple[str | None, int, int]:
    """分片导入 AT 池。返回 (早退终态或 None, 本次新入追踪数, 最新池可用数)。"""
    item_cursor = 0
    total_items = len(pending_items)
    chunk_idx = len(checkpoint.get("chunks") or [])
    newly_imported = 0
    latest_pool_available = _to_int(checkpoint.get("last_pool_available"), 0)
    jwt_emails_map = checkpoint.setdefault("jwt_emails", {})
    chunk_limit = min(settings.batch_size, MAX_POOL_IMPORT_TOKENS)
    need_clear_pool = bool(clear_pool_before_first_chunk and not checkpoint.get("pool_cleared"))

    try:
        while item_cursor < total_items:
            if ctx.is_shutting_down():
                return "interrupted", newly_imported, latest_pool_available
            if ctx.is_stop_requested():
                ctx.cancel_remaining_pending("用户已停止，后续分片未导入")
                break

            chunk: list[tuple[int, str, str, str]] = []  # (aid, db_email, token, jwt_email)
            cur_bytes = 256
            stopped_mid_claim = False
            while item_cursor < total_items and len(chunk) < chunk_limit:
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
                ok_jwt, fail_code, fail_reason, jwt_em = _inspect_jwt_local(token)
                if not ok_jwt:
                    ctx.mark_item_failed(acc_id, fail_reason, stage="preflight", failure_code=fail_code)
                    continue
                tok_bytes = len(token.encode("utf-8")) + 4
                if chunk and cur_bytes + tok_bytes > SAFE_BODY_BYTES:
                    item_cursor -= 1
                    ctx.release_item_to_pending(acc_id, "等待下一分片导入")
                    break
                chunk.append((acc_id, email, token, jwt_em))
                cur_bytes += tok_bytes

            if stopped_mid_claim:
                if ctx.is_shutting_down():
                    return "interrupted", newly_imported, latest_pool_available
                if chunk:
                    ctx.mark_items_canceled([aid for aid, _, _, _ in chunk], "用户已停止排队（未导入远端）", stage="canceled")
                ctx.cancel_remaining_pending("用户已停止排队")
                break

            if not chunk:
                continue

            # 确认至少有一个通过本地预检的有效分片后，再按需清空远端旧 AT 池（避免全员无效时误清池子）
            if need_clear_pool:
                clear_resp = clear_at_pool(settings, ctx=ctx)
                checkpoint["cleared_pool_count"] = _to_int(clear_resp.get("cleared"), 0)
                checkpoint["pool_cleared"] = True
                need_clear_pool = False
                ctx.save_checkpoint(checkpoint)

            chunk_idx += 1
            chunk_ids = [aid for aid, _, _, _ in chunk]
            chunk_emails = [em for _, em, _, _ in chunk]
            chunk_tokens = [tok for _, _, tok, _ in chunk]
            for aid, db_em, _, jwt_em in chunk:
                if jwt_em and jwt_em != db_em.strip().lower():
                    jwt_emails_map[str(aid)] = jwt_em
            chunk_meta: dict[str, Any] = {
                "index": chunk_idx - 1,
                "account_ids": chunk_ids,
                "emails": chunk_emails,
                "state": "submitting",
            }
            checkpoint.setdefault("chunks", []).append(chunk_meta)
            ctx.save_checkpoint(checkpoint)

            ctx.mark_items_progress(chunk_ids, status="queued", stage="importing", message=f"正在导入远端 AT 池（分片 #{chunk_idx}）…")

            try:
                resp = import_at_pool(settings, chunk_tokens, ctx=ctx)
            except SeashoreUpiApiError as exc:
                is_explicit_4xx = 400 <= exc.status_code < 500 and exc.status_code not in (408, 429)
                if is_explicit_4xx:
                    chunk_meta["state"] = "rejected"
                    ctx.save_checkpoint(checkpoint)
                    ctx.mark_items_failed(chunk_ids, str(exc), stage="import_failed", failure_code=exc.error_code.upper() or f"IMPORT_HTTP_{exc.status_code}")
                    raise
                chunk_meta["state"] = "import_unconfirmed"
                ctx.save_checkpoint(checkpoint)
                ctx.mark_items_unknown(chunk_ids, f"导入 AT 池结果未确认：{exc}", stage="import_unconfirmed")
                raise

            inserted = _to_int(resp.get("inserted"), 0)
            duplicates = _to_int(resp.get("duplicates"), 0)
            invalid = _to_int(resp.get("invalid"), 0)
            expired = _to_int(resp.get("expired"), 0)
            unsupported = _to_int(resp.get("unsupported_domain"), 0)
            capped = _to_int(resp.get("capped"), 0)
            latest_pool_available = _to_int(resp.get("available_count"), latest_pool_available)
            checkpoint["last_pool_available"] = latest_pool_available

            import_stats["inserted"] = import_stats.get("inserted", 0) + inserted
            import_stats["duplicates"] = import_stats.get("duplicates", 0) + duplicates
            import_stats["invalid"] = import_stats.get("invalid", 0) + invalid
            import_stats["expired"] = import_stats.get("expired", 0) + expired
            import_stats["unsupported_domain"] = import_stats.get("unsupported_domain", 0) + unsupported
            import_stats["capped"] = import_stats.get("capped", 0) + capped
            import_stats["errors"] = import_stats.get("errors", 0) + invalid + expired + unsupported + capped

            chunk_meta["state"] = "succeeded"
            chunk_meta["import_result"] = {
                "inserted": inserted,
                "duplicates": duplicates,
                "invalid": invalid,
                "expired": expired,
                "unsupported_domain": unsupported,
                "capped": capped,
                "available_count": latest_pool_available,
            }

            rejected_total = invalid + expired + unsupported + capped
            if inserted == 0 and duplicates == 0 and rejected_total > 0:
                chunk_meta["state"] = "rejected"
                ctx.save_checkpoint(checkpoint)
                reason_parts = []
                if unsupported:
                    reason_parts.append(f"不支持域名 {unsupported}")
                if expired:
                    reason_parts.append(f"已过期 {expired}")
                if invalid:
                    reason_parts.append(f"格式无效 {invalid}")
                if capped:
                    reason_parts.append(f"超出 AT 池上限 {capped}")
                msg = f"导入 AT 池全部被拒绝（{' / '.join(reason_parts)}）"
                ctx.mark_items_failed(chunk_ids, msg, stage="import_failed", failure_code="POOL_IMPORT_REJECTED")
                continue

            ctx.save_checkpoint(checkpoint)
            if rejected_total > 0:
                import_warnings.append(
                    f"分片 #{chunk_idx}：入池 {inserted}，重复 {duplicates}，拒绝 {rejected_total}"
                    f"（无效 {invalid} / 过期 {expired} / 不支持域名 {unsupported} / 超池上限 {capped}）"
                )

            for aid, db_em, _, jwt_em in chunk:
                if aid not in tracked_ids:
                    tracked_ids.add(aid)
                ems = aid_to_emails.setdefault(aid, [])
                for em in (db_em.strip().lower(), jwt_em):
                    if em and em not in ems:
                        ems.append(em)
                    if em:
                        lst = tracked_by_email.setdefault(em, [])
                        if aid not in lst:
                            lst.append(aid)
            newly_imported += len(chunk_ids)
            ctx.mark_items_progress(
                chunk_ids,
                status="running",
                stage="pooled",
                message=f"已存入远端 AT 池（池可用 {latest_pool_available}），等待开启批次",
            )
    except Exception:
        if not ctx.is_shutting_down() and tracked_ids:
            mark_already_imported_unknown("前序分片已存入 AT 池，但后续分片失败导致未自动开启批次，可核对或点「继续本任务」")
        raise
    return None, newly_imported, latest_pool_available


def _poll_batch_and_reconcile(
    settings: SeashoreUpiSettings,
    ctx: OneStopRunContext,
    *,
    batch_id: int,
    batch_created_at: int,
    tracked_ids: set[int],
    tracked_by_email: dict[str, list[int]],
    aid_to_emails: dict[int, list[str]],
    last_balance: dict[str, Any],
) -> str:
    """轮询 /onestop/overview 与 /batches/{id}/paid-emails，处理暂停/完成/结束/停止信号。"""
    started_mono = time.monotonic()
    track_deadline = started_mono + settings.track_timeout
    last_seen_paid = -1
    last_email_fetch_mono = 0.0
    zero_active_streak = 0
    pause_halt_streak = 0
    consecutive_errors = 0
    poll_sec = max(settings.poll_interval, 3)
    min_created_ts = max(0, int(batch_created_at or 0) - 15)

    def _sync_paid_now() -> int:
        nonlocal last_email_fetch_mono
        _, newly = _sync_batch_paid_emails(settings, ctx, batch_id, tracked_ids, tracked_by_email)
        last_email_fetch_mono = time.monotonic()
        return newly

    def _handle_stop_request() -> str:
        mode = ctx.get_stop_mode()
        if mode == "pause":
            batch_resp = None
            remote_err = ""
            try:
                batch_resp = pause_batch(settings, batch_id, ctx=None)
            except SeashoreUpiApiError as exc:
                if exc.error_code != "invalid_batch_state":
                    remote_err = str(exc)
                    logger.warning("[一条龙][seashore_upi] 远端暂停批次 #%s 异常: %s", batch_id, exc)
            try:
                _sync_paid_now()
            except Exception:
                pass
            try:
                ov = fetch_overview(settings, limit=30)
                b_found = batch_resp or _find_batch_in_overview(ov, batch_id)
                if b_found is None:
                    ov = fetch_overview(settings, limit=100)
                bal = normalize_balance(None, ov, previous_balance=last_balance)
                summary = normalize_batch_summary(ov, batch_id=batch_id, batch_override=batch_resp)
                ctx.update_remote_snapshot(
                    remote_balance=bal,
                    remote_summary=summary,
                    error=f"远端暂停批次 #{batch_id} 失败（已停止本地跟踪，请核对远端状态）：{remote_err}" if remote_err else "",
                )
            except Exception:
                if remote_err:
                    ctx.update_remote_snapshot(error=f"远端暂停批次 #{batch_id} 失败（已停止本地跟踪）：{remote_err}")
            if tracked_ids:
                if remote_err:
                    ctx.mark_items_unknown(
                        list(tracked_ids),
                        f"远端暂停批次 #{batch_id} 失败（已停止本地跟踪，远端可能仍在运行）：{remote_err}",
                        stage="tracking_stopped",
                        remote_task_id=f"batch-{batch_id}",
                    )
                else:
                    ctx.mark_items_unknown(
                        list(tracked_ids),
                        f"已暂停远端批次 #{batch_id}（已在途任务会自然跑完），可点击「继续本任务」恢复运行或「核对最新结果」同步",
                        stage="remote_paused",
                        remote_task_id=f"batch-{batch_id}",
                    )
            return "stopped"

        if mode == "end":
            batch_resp = None
            remote_err = ""
            try:
                batch_resp = end_batch(settings, batch_id, ctx=None)
            except SeashoreUpiApiError as exc:
                if exc.error_code != "invalid_batch_state":
                    remote_err = str(exc)
                    logger.warning("[一条龙][seashore_upi] 远端结束批次 #%s 异常: %s", batch_id, exc)
            try:
                _sync_paid_now()
            except Exception:
                pass
            active_proc = 0
            resolved_status = "ended"
            try:
                ov = fetch_overview(settings, limit=30)
                b_found = batch_resp or _find_batch_in_overview(ov, batch_id)
                if b_found is None:
                    ov = fetch_overview(settings, limit=100)
                bal = normalize_balance(None, ov, previous_balance=last_balance)
                summary = normalize_batch_summary(ov, batch_id=batch_id, batch_override=batch_resp)
                active_proc = _to_int(summary.get("active_processing_count"), 0)
                resolved_status = str((summary.get("batch") or {}).get("status") or ("ended" if not remote_err else ""))
                ctx.update_remote_snapshot(
                    remote_balance=bal,
                    remote_summary=summary,
                    error=f"远端结束批次 #{batch_id} 失败（已停止本地跟踪，请核对远端状态）：{remote_err}" if remote_err else "",
                )
            except Exception:
                active_proc = 1
                if remote_err:
                    ctx.update_remote_snapshot(error=f"远端结束批次 #{batch_id} 失败（已停止本地跟踪）：{remote_err}")
            if tracked_ids:
                if remote_err:
                    ctx.mark_items_unknown(
                        list(tracked_ids),
                        f"远端结束批次 #{batch_id} 失败（已停止本地跟踪，远端批次可能仍在运行）：{remote_err}",
                        stage="tracking_stopped",
                        remote_task_id=f"batch-{batch_id}",
                    )
                elif active_proc == 0 and resolved_status in ("ended", "completed"):
                    _finalize_batch_remaining(
                        settings,
                        ctx,
                        batch_id,
                        resolved_status,
                        tracked_ids,
                        aid_to_emails,
                        min_created_ts=min_created_ts,
                    )
                else:
                    ctx.mark_items_unknown(
                        list(tracked_ids),
                        f"已结束远端批次 #{batch_id}（未提链 AT 已退回池子，仍有 {active_proc} 笔在途任务正在收尾），请稍后点击「核对最新结果」同步",
                        stage="remote_ending",
                        remote_task_id=f"batch-{batch_id}",
                    )
            return "stopped"

        # 默认 mode == "local"：仅停本地跟踪
        try:
            _sync_paid_now()
        except Exception:
            pass
        if tracked_ids:
            ctx.mark_items_unknown(
                list(tracked_ids),
                f"已停止本地跟踪（远端批次 #{batch_id} 未中止），可随时点击「核对最新结果」同步或「继续本任务」恢复跟踪",
                stage="tracking_stopped",
                remote_task_id=f"batch-{batch_id}",
            )
        return "stopped"

    while True:
        if ctx.is_shutting_down():
            return "interrupted"
        if ctx.is_stop_requested():
            return _handle_stop_request()

        remaining = track_deadline - time.monotonic()
        if remaining <= 0:
            try:
                _sync_paid_now()
            except Exception:
                pass
            if tracked_ids:
                ctx.mark_items_unknown(
                    list(tracked_ids),
                    f"本地追踪超过 {settings.track_timeout} 秒，远端批次 #{batch_id} 仍可能在处理，请稍后点击「核对最新结果」",
                    stage="track_timeout",
                    remote_task_id=f"batch-{batch_id}",
                )
            return "stopped"

        if ctx.wait_interruptible(min(float(poll_sec), remaining)):
            continue

        try:
            ov = fetch_overview(settings, limit=30, ctx=ctx)
            batch_view = _find_batch_in_overview(ov, batch_id)
            if batch_view is None:
                ov = fetch_overview(settings, limit=100, ctx=ctx)
                batch_view = _find_batch_in_overview(ov, batch_id)
        except SeashoreUpiApiError as exc:
            if ctx.is_shutting_down():
                return "interrupted"
            consecutive_errors += 1
            logger.warning("[一条龙][seashore_upi] 轮询 /onestop/overview 异常(%s/8): %s", consecutive_errors, exc)
            if consecutive_errors >= 8 or (400 <= exc.status_code < 500 and exc.status_code not in (408, 429)):
                err_msg = f"轮询远端状态连续失败，已保留跟踪记录，恢复后请点击「核对最新结果」：{exc}"
                ctx.update_remote_snapshot(error=err_msg)
                if tracked_ids:
                    ctx.mark_items_unknown(list(tracked_ids), err_msg, stage="poll_failed", remote_task_id=f"batch-{batch_id}")
                return "stopped"
            poll_sec = max(settings.poll_interval, int(exc.retry_after or 0), min(20, 3 * consecutive_errors))
            continue

        consecutive_errors = 0
        poll_sec = max(settings.poll_interval, 3)
        balance = normalize_balance(None, ov, previous_balance=last_balance)
        last_balance = balance
        summary = normalize_batch_summary(ov, batch_id=batch_id, batch_override=batch_view)
        ctx.update_remote_snapshot(remote_balance=balance, remote_summary=summary)

        if batch_view is None:
            # 批次已不在最近 100 条中（极罕见），兜底同步已支付邮箱后收口
            try:
                _sync_paid_now()
            except Exception:
                pass
            if tracked_ids:
                ctx.mark_items_unknown(
                    list(tracked_ids),
                    f"远端最近 100 条批次记录未找到批次 #{batch_id}，请点击「核对最新结果」确认",
                    stage="batch_missing",
                    remote_task_id=f"batch-{batch_id}",
                )
            return "stopped"

        b_status = batch_view["status"]
        cur_paid = batch_view["paid_count"]
        active_proc = _to_int(summary.get("active_processing_count"), 0)

        need_sync_paid = (
            cur_paid > last_seen_paid
            or b_status in ("completed", "ended", "paused")
            or (time.monotonic() - last_email_fetch_mono) >= 30.0
        )
        if cur_paid > last_seen_paid:
            last_seen_paid = cur_paid

        fetched_this_tick = False
        if need_sync_paid:
            try:
                _sync_paid_now()
                fetched_this_tick = True
            except SeashoreUpiApiError as exc:
                logger.warning("[一条龙][seashore_upi] 拉取 /batches/%s/paid-emails 异常: %s", batch_id, exc)

        if b_status in ("completed", "ended"):
            pause_halt_streak = 0
            if active_proc == 0:
                zero_active_streak += 1
            else:
                zero_active_streak = 0
            if zero_active_streak >= 2 or not tracked_ids:
                if not fetched_this_tick:
                    try:
                        _sync_paid_now()
                    except Exception:
                        pass
                if tracked_ids:
                    _finalize_batch_remaining(
                        settings,
                        ctx,
                        batch_id,
                        b_status,
                        tracked_ids,
                        aid_to_emails,
                        min_created_ts=min_created_ts,
                    )
                ctx.update_remote_snapshot(error="")
                return "completed" if b_status == "completed" else "stopped"
        elif b_status == "paused":
            zero_active_streak = 0
            if active_proc == 0:
                pause_halt_streak += 1
            else:
                pause_halt_streak = 0
            if pause_halt_streak >= 2:
                if not fetched_this_tick:
                    try:
                        _sync_paid_now()
                    except Exception:
                        pass
                # 暂停且在途归零时，先将本批明确失败的账号回填原因，便于用户排查
                _apply_failed_tasks_to_tracked(
                    settings,
                    ctx,
                    tracked_ids,
                    aid_to_emails,
                    min_created_ts=min_created_ts,
                )
                p_reason = batch_view.get("pause_reason") or "manual"
                if p_reason == "cdk_empty":
                    halt_msg = f"远端批次 #{batch_id} 因 CDK 剩余次数不足（cdk_empty）已自动暂停；加次后可直接点「继续本任务」恢复，或点「结束批次」收尾。"
                elif p_reason == "pool_empty":
                    halt_msg = f"远端批次 #{batch_id} 因 AT 池已耗尽（pool_empty）已自动暂停；补充 AT 后可点「继续本任务」，或点「结束批次」释放活跃批次名额。"
                else:
                    halt_msg = f"远端批次 #{batch_id} 已暂停（{PAUSE_REASON_LABELS.get(p_reason, p_reason)}）；可点「继续本任务」恢复，或点「结束批次」收尾。"
                ctx.update_remote_snapshot(error=halt_msg)
                if tracked_ids:
                    ctx.mark_items_unknown(
                        list(tracked_ids),
                        halt_msg,
                        stage=p_reason if p_reason in ("cdk_empty", "pool_empty") else "remote_paused",
                        remote_task_id=f"batch-{batch_id}",
                    )
                return "stopped"
        else:
            zero_active_streak = 0
            pause_halt_streak = 0
            if not tracked_ids:
                # 本批所有提交账号均已到账（即使远端批次仍在处理池内历史旧 AT，本地跟踪已完成）
                ctx.update_remote_snapshot(error="")
                return "completed"


# ---- 直接提交模式核心流程 ----

def _submit_direct_pending_items(
    settings: SeashoreUpiSettings,
    ctx: OneStopRunContext,
    pending_items: list[dict[str, Any]],
    *,
    checkpoint: dict[str, Any],
    tracked_by_task_id: dict[str, int],
    unconfirmed_ids: set[int],
    aid_to_emails: dict[int, list[str]],
    submit_stats: dict[str, int],
) -> tuple[str | None, int, bool]:
    """分片调用 POST /onestop/submit。返回 (早退终态或 None, 本次受理数, 是否遇到 queue_full 暂缓)。"""
    item_cursor = 0
    total_items = len(pending_items)
    chunk_idx = len(checkpoint.get("chunks") or [])
    accepted_total = 0
    deferred_by_queue_full = False
    chunk_limit = min(settings.batch_size, MAX_DIRECT_SUBMIT_TOKENS)
    task_map_cp = checkpoint.setdefault("task_id_by_account", {})
    jwt_emails_map = checkpoint.setdefault("jwt_emails", {})

    while item_cursor < total_items:
        if ctx.is_shutting_down():
            return "interrupted", accepted_total, deferred_by_queue_full
        if ctx.is_stop_requested():
            ctx.cancel_remaining_pending("用户已停止，后续分片未提交")
            break

        chunk: list[tuple[int, str, str, str]] = []
        seen_chunk_tokens: set[str] = set()
        cur_bytes = 256
        stopped_mid_claim = False
        while item_cursor < total_items and len(chunk) < chunk_limit:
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
            ok_jwt, fail_code, fail_reason, jwt_em = _inspect_jwt_local(token)
            if not ok_jwt:
                ctx.mark_item_failed(acc_id, fail_reason, stage="preflight", failure_code=fail_code)
                continue
            if token in seen_chunk_tokens:
                ctx.mark_item_skipped(acc_id, "同批次内存在相同 AT，自动跳过重复提交", stage="duplicate")
                continue
            tok_bytes = len(token.encode("utf-8")) + 4
            if chunk and cur_bytes + tok_bytes > SAFE_BODY_BYTES:
                item_cursor -= 1
                ctx.release_item_to_pending(acc_id, "等待下一分片提交")
                break
            seen_chunk_tokens.add(token)
            chunk.append((acc_id, email, token, jwt_em))
            cur_bytes += tok_bytes

        if stopped_mid_claim:
            if ctx.is_shutting_down():
                return "interrupted", accepted_total, deferred_by_queue_full
            if chunk:
                ctx.mark_items_canceled([aid for aid, _, _, _ in chunk], "用户已停止排队（未提交到远端）", stage="canceled")
            ctx.cancel_remaining_pending("用户已停止排队")
            break

        if not chunk:
            continue

        chunk_idx += 1
        chunk_ids = [aid for aid, _, _, _ in chunk]
        chunk_emails = [em for _, em, _, _ in chunk]
        chunk_tokens = [tok for _, _, tok, _ in chunk]
        for aid, db_em, _, jwt_em in chunk:
            ems = aid_to_emails.setdefault(aid, [])
            for em in (db_em.strip().lower(), jwt_em):
                if em and em not in ems:
                    ems.append(em)
            if jwt_em and jwt_em != db_em.strip().lower():
                jwt_emails_map[str(aid)] = jwt_em

        chunk_meta: dict[str, Any] = {
            "index": chunk_idx - 1,
            "account_ids": chunk_ids,
            "emails": chunk_emails,
            "state": "submitting",
        }
        checkpoint.setdefault("chunks", []).append(chunk_meta)
        ctx.save_checkpoint(checkpoint)

        ctx.mark_items_progress(chunk_ids, status="queued", stage="importing", message=f"正在直接提交到远端（分片 #{chunk_idx}）…")

        try:
            resp = submit_direct_tokens(settings, chunk_tokens)
        except SeashoreUpiApiError as exc:
            if exc.error_code == "queue_full" and (tracked_by_task_id or unconfirmed_ids):
                # 前序分片已受理，当前分片与后续未提交项全部标 canceled 以便消化后「继续本任务」补交
                chunk_meta["state"] = "rejected"
                ctx.save_checkpoint(checkpoint)
                ctx.mark_items_canceled(chunk_ids, "远端等待队列已达上限（5000 条），暂缓提交，消化后可点「继续本任务」补交", stage="queue_full", failure_code="QUEUE_FULL")
                ctx.cancel_remaining_pending("远端等待队列已达上限（5000 条），暂缓提交")
                ctx.update_remote_snapshot(error="远端等待队列已达 5000 条上限，已暂缓后续分片；已受理部分继续追踪，消化后可点「继续本任务」补交剩余账号。")
                deferred_by_queue_full = True
                break
            is_explicit_4xx = 400 <= exc.status_code < 500 and exc.status_code not in (408, 429)
            if is_explicit_4xx or exc.error_code == "queue_full":
                chunk_meta["state"] = "rejected"
                ctx.save_checkpoint(checkpoint)
                ctx.mark_items_failed(chunk_ids, str(exc), stage="import_failed", failure_code=exc.error_code.upper() or f"SUBMIT_HTTP_{exc.status_code}")
                if not tracked_by_task_id and not unconfirmed_ids:
                    raise
                ctx.cancel_remaining_pending(f"后续分片提交失败：{exc}")
                ctx.update_remote_snapshot(error=str(exc))
                break
            chunk_meta["state"] = "submit_unconfirmed"
            ctx.save_checkpoint(checkpoint)
            unconfirmed_ids.update(chunk_ids)
            ctx.mark_items_unknown(chunk_ids, f"直接提交结果未确认（网络异常，将通过任务列表核对）：{exc}", stage="submit_unconfirmed")
            if not tracked_by_task_id:
                raise
            ctx.cancel_remaining_pending(f"分片提交网络异常：{exc}")
            ctx.update_remote_snapshot(error=str(exc))
            break

        items_resp = resp.get("items") if isinstance(resp.get("items"), list) else []
        accepted_chunk_ids: list[int] = []
        handled_indices: set[int] = set()
        for entry in items_resp:
            if not isinstance(entry, dict):
                continue
            idx = entry.get("index")
            if not isinstance(idx, int) or not (0 <= idx < len(chunk)):
                continue
            handled_indices.add(idx)
            aid = chunk[idx][0]
            if bool(entry.get("accepted")):
                tid = str(entry.get("task_id") or "").strip()
                if tid:
                    tracked_by_task_id[tid] = aid
                    task_map_cp[str(aid)] = tid
                else:
                    unconfirmed_ids.add(aid)
                accepted_chunk_ids.append(aid)
                accepted_total += 1
                submit_stats["accepted"] = submit_stats.get("accepted", 0) + 1
                ctx.mark_item_progress(
                    aid,
                    status="queued",
                    stage="waiting_chain",
                    remote_task_id=tid or None,
                    message="已受理，排队等待提链",
                )
            else:
                rcode = str(entry.get("reason_code") or "").strip().lower()
                rtext = _sanitize_text(entry.get("reason") or DIRECT_REJECT_LABELS.get(rcode) or rcode or "提交被拒绝", settings.cdk, *chunk_tokens)
                submit_stats["rejected"] = submit_stats.get("rejected", 0) + 1
                if rcode == "live_task":
                    ctx.mark_item_skipped(aid, f"跳过：{rtext}", stage="remote_live_task")
                else:
                    ctx.mark_item_failed(aid, f"提交被拒绝：{rtext}", stage="import_failed", failure_code=(rcode or "SUBMIT_REJECTED").upper())

        # 防御：若服务端漏返回某些下标，标为待核对避免失踪
        for idx in range(len(chunk)):
            if idx not in handled_indices:
                aid = chunk[idx][0]
                unconfirmed_ids.add(aid)
                ctx.mark_item_unknown(aid, "提交响应未包含该项明细，请核对远端任务列表", stage="submit_unconfirmed")

        chunk_meta["state"] = "succeeded" if (accepted_chunk_ids or handled_indices) else "rejected"
        chunk_meta["accepted_count"] = len(accepted_chunk_ids)
        ctx.save_checkpoint(checkpoint)

    return None, accepted_total, deferred_by_queue_full


def _reconcile_direct_snapshot(
    settings: SeashoreUpiSettings,
    ctx: OneStopRunContext,
    *,
    tracked_by_task_id: dict[str, int],
    unconfirmed_ids: set[int],
    aid_to_emails: dict[int, list[str]],
    min_created_ts: int,
    bucket_cache: dict[str, tuple[str, list[dict[str, Any]]]] | None,
    stage_cache: dict[int, str],
    pay_failed_pending: dict[int, int],
    missing_streaks: dict[int, int],
    is_manual_sync: bool = False,
) -> dict[str, Any]:
    """扫描 8 个任务分桶并对账本批直接提交的账号。"""
    target_tids = set(tracked_by_task_id.keys())
    target_emails: set[str] = set()
    for aid in unconfirmed_ids:
        target_emails.update(aid_to_emails.get(aid) or [])

    unconfirmed_by_email: dict[str, list[int]] = {}
    for aid in unconfirmed_ids:
        for em in aid_to_emails.get(aid) or []:
            unconfirmed_by_email.setdefault(em, []).append(aid)

    buckets = (
        "pay_ok",
        "chain_waiting",
        "chain_running",
        "pay_paying",
        "chain_failed1",
        "chain_failed2",
        "pay_failed",
        "chain_cancelled",
    )

    matched_by_aid: dict[int, dict[str, Any]] = {}
    for bucket in buckets:
        tasks = _scan_bucket_tasks(
            settings,
            bucket,
            min_created_ts=min_created_ts,
            target_task_ids=target_tids if target_tids else None,
            target_emails=target_emails if target_emails else None,
            bucket_cache=bucket_cache,
            ctx=ctx,
        )
        for t in tasks:
            tid = str(t.get("id") or "").strip()
            em = str(t.get("email") or "").strip().lower()
            aid: int | None = tracked_by_task_id.get(tid) if tid else None
            if aid is None and em and em in unconfirmed_by_email:
                for cand in unconfirmed_by_email[em]:
                    if cand in unconfirmed_ids:
                        aid = cand
                        break
            if aid is None:
                continue
            prev = matched_by_aid.get(aid)
            # 若同一账号同时命中多个桶，按优先级 pay_ok > 在途 > 失败/取消，同级取 updated_at 最新
            if prev is None:
                matched_by_aid[aid] = t
            else:
                def _prio(obj: dict[str, Any]) -> tuple[int, int]:
                    st = str(obj.get("status") or "").lower()
                    if st == "pay_ok":
                        p = 3
                    elif st in ("waiting_chain", "buying", "paying", "verifying"):
                        p = 2
                    else:
                        p = 1
                    return p, _to_int(obj.get("updated_at"), 0)
                if _prio(t) >= _prio(prev):
                    matched_by_aid[aid] = t

    stats = {
        "newly_succeeded": 0,
        "resolved_failed": 0,
        "resolved_canceled": 0,
        "waiting_chain": 0,
        "buying": 0,
        "paying": 0,
        "verifying": 0,
    }
    now_fallback = _now_sec()

    # 倒查所有仍需追踪的 aid
    active_aids = set(tracked_by_task_id.values()) | set(unconfirmed_ids)
    aid_to_tid = {aid: tid for tid, aid in tracked_by_task_id.items()}

    for aid in list(active_aids):
        t = matched_by_aid.get(aid)
        if t is None:
            missing_streaks[aid] = missing_streaks.get(aid, 0) + 1
            continue
        missing_streaks.pop(aid, None)
        st = str(t.get("status") or "").strip().lower()
        tid = str(t.get("id") or aid_to_tid.get(aid) or "").strip() or None
        if aid in unconfirmed_ids and tid:
            unconfirmed_ids.discard(aid)
            tracked_by_task_id[tid] = aid

        if st == "pay_ok":
            paid_iso = _unix_to_local_iso(t.get("updated_at")) or now_fallback
            if ctx.mark_item_succeeded(
                aid,
                paid_at=paid_iso,
                remote_task_id=tid,
                message="一条龙已到账（待手动查套餐确认）",
            ):
                stats["newly_succeeded"] += 1
            if tid:
                tracked_by_task_id.pop(tid, None)
            unconfirmed_ids.discard(aid)
            pay_failed_pending.pop(aid, None)
            stage_cache.pop(aid, None)
        elif st in ("waiting_chain", "buying", "paying", "verifying"):
            stats[st] += 1
            pay_failed_pending.pop(aid, None)
            # 手动核对（非运行态）绝不把 result_unknown 反向写回 running/queued，防止已停止任务残留运行中明细
            if not is_manual_sync and stage_cache.get(aid) != st:
                stage_cache[aid] = st
                ctx.mark_item_progress(
                    aid,
                    status="queued" if st == "waiting_chain" else "running",
                    stage=st,
                    remote_task_id=tid,
                    message=TASK_STAGE_LABELS.get(st, st),
                )
        elif st == "cancelled":
            ctx.mark_item_canceled(
                aid,
                "远端等待提链任务已取消（cancelled）",
                stage="manual_stop",
                failure_code="CANCELLED",
                remote_task_id=tid,
            )
            stats["resolved_canceled"] += 1
            if tid:
                tracked_by_task_id.pop(tid, None)
            unconfirmed_ids.discard(aid)
            pay_failed_pending.pop(aid, None)
            stage_cache.pop(aid, None)
        elif st in ("chain_failed_1", "chain_failed_2", "pay_failed"):
            # 防护：首次支付失败（chain_mark < 2）平台可能会异步自动转回 waiting_chain 二次提链，轮询模式多等 1 个周期确认
            chain_mark = _to_int(t.get("chain_mark"), 0)
            if not is_manual_sync and st == "pay_failed" and chain_mark < 2:
                seen_cnt = pay_failed_pending.get(aid, 0) + 1
                pay_failed_pending[aid] = seen_cnt
                if seen_cnt < 2:
                    stats["paying"] += 1
                    continue
            err_msg, f_stage, f_code = _format_task_failure(t, secrets=(settings.cdk,))
            ctx.mark_item_failed(
                aid,
                err_msg,
                stage=f_stage,
                failure_code=f_code,
                remote_task_id=tid,
            )
            stats["resolved_failed"] += 1
            if tid:
                tracked_by_task_id.pop(tid, None)
            unconfirmed_ids.discard(aid)
            pay_failed_pending.pop(aid, None)
            stage_cache.pop(aid, None)

    return stats


def _poll_direct_and_reconcile(
    settings: SeashoreUpiSettings,
    ctx: OneStopRunContext,
    *,
    tracked_by_task_id: dict[str, int],
    unconfirmed_ids: set[int],
    aid_to_emails: dict[int, list[str]],
    min_created_ts: int,
    submitted_total: int,
    last_balance: dict[str, Any],
    deferred_by_queue_full: bool = False,
) -> str:
    started_mono = time.monotonic()
    track_deadline = started_mono + settings.track_timeout
    bucket_cache: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    stage_cache: dict[int, str] = {}
    pay_failed_pending: dict[int, int] = {}
    missing_streaks: dict[int, int] = {}
    empty_balance_streak = 0
    consecutive_errors = 0
    poll_sec = max(settings.poll_interval, 3)

    def _compute_run_counts(live_stats: dict[str, int]) -> dict[str, int]:
        # 结合当前所有明细汇总准确进度
        items = ctx.list_run_items()
        pay_ok = sum(1 for it in items if it.get("status") == "succeeded")
        chain_failed = sum(1 for it in items if it.get("status") == "failed" and it.get("stage") == "chain_failed")
        pay_failed = sum(1 for it in items if it.get("status") == "failed" and it.get("stage") == "pay_failed")
        cancelled = sum(1 for it in items if it.get("status") == "canceled")
        return {
            "waiting_chain": live_stats.get("waiting_chain", 0),
            "buying": live_stats.get("buying", 0),
            "paying": live_stats.get("paying", 0),
            "verifying": live_stats.get("verifying", 0),
            "pay_ok": pay_ok,
            "chain_failed": chain_failed,
            "pay_failed": pay_failed,
            "cancelled": cancelled,
        }

    while tracked_by_task_id or unconfirmed_ids:
        if ctx.is_shutting_down():
            return "interrupted"
        if ctx.is_stop_requested():
            mode = ctx.get_stop_mode()
            remote_err = ""
            if mode == "cancel_waiting":
                try:
                    cancel_waiting_tasks(settings)
                except SeashoreUpiApiError as exc:
                    remote_err = str(exc)
                    logger.warning("[一条龙][seashore_upi] 撤回远端等待任务异常: %s", exc)
            try:
                _reconcile_direct_snapshot(
                    settings,
                    ctx,
                    tracked_by_task_id=tracked_by_task_id,
                    unconfirmed_ids=unconfirmed_ids,
                    aid_to_emails=aid_to_emails,
                    min_created_ts=min_created_ts,
                    bucket_cache=None,
                    stage_cache=stage_cache,
                    pay_failed_pending=pay_failed_pending,
                    missing_streaks=missing_streaks,
                )
            except Exception:
                pass
            if remote_err:
                ctx.update_remote_snapshot(error=f"撤回远端等待任务失败（已停止本地跟踪，请核对远端状态）：{remote_err}")
            rem = list(set(tracked_by_task_id.values()) | unconfirmed_ids)
            if rem:
                if remote_err:
                    msg = f"撤回远端等待任务失败（已停止本地跟踪）：{remote_err}"
                elif mode == "cancel_waiting":
                    msg = "已请求撤回远端等待任务（已在提链/支付中的任务不受影响），请稍后点击「核对最新结果」同步"
                else:
                    msg = "已停止本地跟踪（远端在途任务不受影响），可随时点击「核对最新结果」或「继续本任务」"
                ctx.mark_items_unknown(rem, msg, stage="tracking_stopped")
            return "stopped"

        remaining = track_deadline - time.monotonic()
        if remaining <= 0:
            rem = list(set(tracked_by_task_id.values()) | unconfirmed_ids)
            if rem:
                ctx.mark_items_unknown(
                    rem,
                    f"本地追踪超过 {settings.track_timeout} 秒，远端任务仍可能在处理，请稍后点击「核对最新结果」",
                    stage="track_timeout",
                )
            return "stopped"

        if ctx.wait_interruptible(min(float(poll_sec), remaining)):
            continue

        try:
            ov = fetch_overview(settings, limit=5, ctx=ctx)
            # 清理每轮可能因 304 跳过导致失真的计数：当无变更时不触发 missing_streaks
            live_stats = _reconcile_direct_snapshot(
                settings,
                ctx,
                tracked_by_task_id=tracked_by_task_id,
                unconfirmed_ids=unconfirmed_ids,
                aid_to_emails=aid_to_emails,
                min_created_ts=min_created_ts,
                bucket_cache=bucket_cache,
                stage_cache=stage_cache,
                pay_failed_pending=pay_failed_pending,
                missing_streaks=missing_streaks,
            )
        except SeashoreUpiApiError as exc:
            if ctx.is_shutting_down():
                return "interrupted"
            consecutive_errors += 1
            logger.warning("[一条龙][seashore_upi] 直提轮询异常(%s/8): %s", consecutive_errors, exc)
            if consecutive_errors >= 8 or (400 <= exc.status_code < 500 and exc.status_code not in (408, 429)):
                err_msg = f"轮询远端任务列表连续失败，已保留跟踪记录，恢复后请点击「核对最新结果」：{exc}"
                ctx.update_remote_snapshot(error=err_msg)
                rem = list(set(tracked_by_task_id.values()) | unconfirmed_ids)
                if rem:
                    ctx.mark_items_unknown(rem, err_msg, stage="poll_failed")
                return "stopped"
            poll_sec = max(settings.poll_interval, int(exc.retry_after or 0), min(20, 3 * consecutive_errors))
            continue

        consecutive_errors = 0
        poll_sec = max(settings.poll_interval, 3)

        # 处理在全部 8 桶连续 3 轮全量扫描都找不到的异常任务，防死循环
        vanished_aids = [aid for aid, streak in list(missing_streaks.items()) if streak >= 3]
        if vanished_aids:
            vanished_set = set(vanished_aids)
            for tid, aid in list(tracked_by_task_id.items()):
                if aid in vanished_set:
                    tracked_by_task_id.pop(tid, None)
            unconfirmed_ids -= vanished_set
            for aid in vanished_aids:
                missing_streaks.pop(aid, None)
            ctx.mark_items_unknown(
                vanished_aids,
                "远端任务分桶未查询到该任务（可能已被清除失败记录或提交未落库），请点击「核对最新结果」或在网页端核实",
                stage="task_missing",
            )

        bal = normalize_balance(None, ov, previous_balance=last_balance)
        last_balance = bal
        summary = normalize_direct_summary(
            ov,
            counts=_compute_run_counts(live_stats),
            submitted_total=submitted_total,
        )
        ctx.update_remote_snapshot(remote_balance=bal, remote_summary=summary)

        if not tracked_by_task_id and not unconfirmed_ids:
            break

        # 余额耗尽且无正在提链/支付中任务（仅剩 waiting_chain）时自动暂停本地跟踪
        active_proc = live_stats["buying"] + live_stats["paying"] + live_stats["verifying"]
        if _to_int(bal.get("payable_orders"), 0) <= 0 and active_proc == 0 and live_stats["waiting_chain"] > 0:
            empty_balance_streak += 1
        else:
            empty_balance_streak = 0
        if empty_balance_streak >= 2:
            halt_msg = "CDK 剩余次数已耗尽，远端排队中的任务正在等待额度；加次后可点「继续本任务」恢复跟踪，或点「撤回远端等待」取消排队。"
            ctx.update_remote_snapshot(error=halt_msg)
            rem = list(set(tracked_by_task_id.values()) | unconfirmed_ids)
            if rem:
                ctx.mark_items_unknown(rem, halt_msg, stage="balance_exhausted")
            return "stopped"

    if not deferred_by_queue_full:
        ctx.update_remote_snapshot(error="")
        return "completed"
    return "stopped"


# ---- Provider 实现类 ----

class SeashoreUpiOneStopProvider(OneStopProvider):
    name = "seashore_upi"
    label = "Seashore 一条龙（seashore.lol）"
    payment_method = "upi"
    supports_target_count = True
    supports_batch_name = True
    supports_remote_stop = True
    supports_sync = True
    supports_resume = True
    exclusive_per_credential = True

    def public_summary(self) -> dict[str, Any]:
        base = str(
            getattr(cfg, "ONE_STOP_SEASHORE_UPI_API_BASE", DEFAULT_API_BASE) or DEFAULT_API_BASE
        ).strip().rstrip("/")
        mode = str(getattr(cfg, "ONE_STOP_SEASHORE_UPI_SUBMIT_MODE", "batch") or "batch").strip().lower()
        if mode not in SUPPORTED_SUBMIT_MODES:
            mode = "batch"
        has_cdk = bool(str(getattr(cfg, "ONE_STOP_SEASHORE_UPI_CDK", "") or "").strip())
        batch_size = max(
            1,
            min(
                MAX_POOL_IMPORT_TOKENS,
                int(getattr(cfg, "ONE_STOP_SEASHORE_UPI_BATCH_SIZE", 500) or 500),
            ),
        )
        poll_interval = max(
            3,
            min(120, int(getattr(cfg, "ONE_STOP_SEASHORE_UPI_POLL_INTERVAL", 5) or 5)),
        )
        return {
            "provider": self.name,
            "provider_label": self.label,
            "payment_method": self.payment_method,
            "api_base": base,
            "submit_mode": mode,
            "submit_mode_label": "AT 池 + 批次模式" if mode == "batch" else "直接提交模式",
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
        if provider_options is not None and not isinstance(provider_options, dict):
            raise ValueError("provider_options 必须是 JSON 对象")
        raw = provider_options if isinstance(provider_options, dict) else {}
        allowed = {"submit_mode", "batch_name", "note", "target_count", "clear_pool_before_import"}
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"包含未知 Seashore 一条龙参数：{', '.join(sorted(unknown))}")

        raw_mode = raw.get("submit_mode")
        if raw_mode is not None and not isinstance(raw_mode, str):
            raise ValueError("submit_mode 必须为字符串")
        submit_mode = _normalize_submit_mode(raw_mode) if raw_mode else opts.submit_mode

        note_raw = raw.get("note") if raw.get("note") is not None else raw.get("batch_name")
        if note_raw is not None and not isinstance(note_raw, str):
            raise ValueError("批次备注 note 必须为字符串")
        batch_name = str(note_raw or "").strip()
        if len(batch_name) > MAX_NOTE_LEN:
            raise ValueError(f"批次备注 note 最多 {MAX_NOTE_LEN} 字")

        target_raw = raw.get("target_count")
        target_count: int | None = None
        if submit_mode == "batch" and target_raw not in (None, "", 0, "0"):
            if isinstance(target_raw, (bool, float, list, dict)):
                raise ValueError("目标支付数 target_count 必须为正整数")
            try:
                target_count = int(str(target_raw).strip())
            except (TypeError, ValueError):
                raise ValueError("目标支付数 target_count 必须为正整数") from None
            if not 1 <= target_count <= MAX_TARGET_COUNT:
                raise ValueError(f"目标支付数 target_count 必须在 1–{MAX_TARGET_COUNT} 之间")

        raw_clear = raw.get("clear_pool_before_import", False)
        if not isinstance(raw_clear, bool):
            raise ValueError("clear_pool_before_import 必须为布尔值")
        clear_pool = raw_clear if submit_mode == "batch" else False
        return {
            "api_base": opts.api_base,
            "submit_mode": submit_mode,
            "batch_name": batch_name if submit_mode == "batch" else "",
            "target_count": target_count,
            "clear_pool_before_import": clear_pool,
            "batch_size": min(opts.batch_size, MAX_POOL_IMPORT_TOKENS if submit_mode == "batch" else MAX_DIRECT_SUBMIT_TOKENS),
            "poll_interval": opts.poll_interval,
        }

    def query_remote_status(self, *, include_emails: bool = False) -> dict[str, Any]:
        settings = load_settings()
        me = fetch_me(settings)
        ov = fetch_overview(settings, limit=10)
        balance = normalize_balance(me, ov)
        summary = normalize_batch_summary(ov, submit_mode=settings.submit_mode)
        out: dict[str, Any] = {
            "remote_balance": balance,
            "remote_summary": summary,
        }
        if include_emails and summary.get("active_batch"):
            bid = int(summary["active_batch"]["id"])
            paid_map = fetch_batch_paid_emails(settings, bid)
            out["remote_succeeded_emails"] = sorted(paid_map.keys())
            out["remote_succeeded_email_count"] = len(paid_map)
        return out

    def describe_run_capabilities(
        self,
        run: dict[str, Any],
        checkpoint: dict[str, Any],
        *,
        is_active: bool,
    ) -> dict[str, Any]:
        p_opts = run.get("provider_options") if isinstance(run.get("provider_options"), dict) else {}
        mode = str(checkpoint.get("submit_mode") or p_opts.get("submit_mode") or "batch").strip().lower()
        r_sum = run.get("remote_summary") if isinstance(run.get("remote_summary"), dict) else {}
        batch_info = r_sum.get("batch") if isinstance(r_sum.get("batch"), dict) else {}
        batch_id = checkpoint.get("batch_id") or batch_info.get("id")
        batch_status = str(batch_info.get("status") or "").strip().lower()
        can_control_active = bool(run.get("can_stop")) if is_active else True

        caps: dict[str, Any] = {
            "submit_mode": mode,
            "remote_batch_id": int(batch_id) if batch_id else None,
            "remote_batch_status": batch_status,
            "can_remote_pause": False,
            "can_remote_end": False,
            "can_remote_cancel_waiting": False,
        }
        if mode == "batch":
            has_batch = bool(batch_id)
            batch_is_live = has_batch and batch_status in ("running", "paused", "")
            caps["can_remote_pause"] = bool(is_active and can_control_active and has_batch and batch_status in ("running", ""))
            caps["can_remote_end"] = bool(batch_is_live and can_control_active)
            # 若远端批次已彻底终结（completed/ended）且无待核对项，则不再展示无效的「继续本任务」
            if has_batch and batch_status in ("completed", "ended") and int(run.get("unknown_count") or 0) == 0:
                caps["can_resume"] = False
        else:
            waiting = _to_int(r_sum.get("waiting_count"), 0)
            unknown_cnt = int(run.get("unknown_count") or 0)
            caps["can_remote_cancel_waiting"] = bool((is_active and can_control_active) or (not is_active and unknown_cnt > 0 and waiting > 0))
        return caps

    def validate_remote_action(
        self,
        run: dict[str, Any],
        checkpoint: dict[str, Any],
        action: str,
        *,
        is_active: bool,
    ) -> None:
        act = str(action or "").strip().lower()
        if act not in ("pause", "end", "cancel_waiting"):
            raise ValueError(f"不支持的 Seashore 远端动作：{act}")
        p_opts = run.get("provider_options") if isinstance(run.get("provider_options"), dict) else {}
        mode = str(checkpoint.get("submit_mode") or p_opts.get("submit_mode") or "batch").strip().lower()
        r_sum = run.get("remote_summary") if isinstance(run.get("remote_summary"), dict) else {}
        batch_info = r_sum.get("batch") if isinstance(r_sum.get("batch"), dict) else {}
        batch_id = checkpoint.get("batch_id") or batch_info.get("id")
        batch_status = str(batch_info.get("status") or "").strip().lower()

        if act in ("pause", "end"):
            if mode != "batch":
                raise ValueError("仅「AT 池 + 批次模式」支持暂停或结束远端批次")
            if not batch_id:
                raise ValueError("远端批次尚未创建完成，暂无法执行批次控制（可直接点「仅停本地跟踪」）")
            if batch_status in ("completed", "ended"):
                raise ValueError(f"远端批次 #{batch_id} 已处于终态（{BATCH_STATUS_LABELS.get(batch_status, batch_status)}），无需再次操作")
        elif act == "cancel_waiting":
            if mode != "direct":
                raise ValueError("「撤回远端等待」仅适用于直接提交模式；批次模式请使用「暂停批次」或「结束批次」")

    def execute_run(self, ctx: OneStopRunContext) -> str:
        p_opts = ctx.provider_options or {}
        submit_mode = _normalize_submit_mode(p_opts.get("submit_mode"))
        settings = load_settings(
            base_override=p_opts.get("api_base"),
            submit_mode_override=submit_mode,
        )
        checkpoint = ctx.load_checkpoint()
        checkpoint["api_base"] = settings.api_base
        checkpoint["submit_mode"] = submit_mode
        checkpoint["cdk_fingerprint"] = _cdk_fingerprint(settings.cdk)
        checkpoint.setdefault("chunks", [])
        checkpoint.setdefault("run_started_at", int(time.time()))

        # 1. 启动前查 /me 与 /onestop/overview
        me = fetch_me(settings, ctx=ctx)
        ov = fetch_overview(settings, limit=10, ctx=ctx)
        init_balance = normalize_balance(me, ov)
        init_summary = normalize_batch_summary(ov, submit_mode=submit_mode)
        ctx.update_remote_snapshot(remote_balance=init_balance, remote_summary=init_summary)

        cdk_remaining = _to_int(init_balance.get("payable_orders"), 0)
        if cdk_remaining <= 0:
            raise SeashoreUpiApiError(
                f"当前一条龙 CDK 剩余次数不足（{init_balance.get('display_text') or '剩余 0 次'}），请先加次或更换 CDK 后再启动",
                status_code=400,
                error_code="insufficient_uses",
            )

        if submit_mode == "direct":
            return self._execute_direct_run(settings, ctx, checkpoint, init_balance)
        return self._execute_batch_run(settings, ctx, checkpoint, init_balance, ov)

    def _execute_batch_run(
        self,
        settings: SeashoreUpiSettings,
        ctx: OneStopRunContext,
        checkpoint: dict[str, Any],
        init_balance: dict[str, Any],
        init_overview: dict[str, Any],
    ) -> str:
        p_opts = ctx.provider_options or {}
        batch_name = str(p_opts.get("batch_name") or "").strip()
        target_count = p_opts.get("target_count")
        clear_pool = bool(p_opts.get("clear_pool_before_import", False))
        cdk_remaining = _to_int(init_balance.get("payable_orders"), 0)

        active_batch = _normalize_batch_view(init_overview.get("active_batch"))
        if active_batch and active_batch["status"] in ("running", "paused"):
            raise SeashoreUpiApiError(
                f"当前 CDK 已存在活跃批次 #{active_batch['id']}（{active_batch['status_label']}，"
                f"已支付 {active_batch['paid_count']}/{active_batch['target_count']}），"
                "同一张 CDK 同时仅允许 1 个活跃批次，请先结束该批次后再启动新任务。",
                status_code=409,
                error_code="batch_already_active",
            )

        if target_count is not None and int(target_count) > cdk_remaining:
            raise SeashoreUpiApiError(
                f"目标支付数（{target_count}）超过当前 CDK 剩余次数（{cdk_remaining}），请调小目标数或先加次。",
                status_code=400,
                error_code="target_exceeds_cdk",
            )

        ctx.save_checkpoint(checkpoint)

        # 2. 分片导入 AT 池（若勾选清池，则在首个有效分片真正发送前清空，避免全员预检失败时误清旧池）
        tracked_ids: set[int] = set()
        tracked_by_email: dict[str, list[int]] = {}
        aid_to_emails: dict[int, list[str]] = {}
        import_stats = {
            "inserted": 0,
            "duplicates": 0,
            "invalid": 0,
            "expired": 0,
            "unsupported_domain": 0,
            "capped": 0,
            "errors": 0,
        }
        import_warnings: list[str] = []

        def _mark_already_imported_unknown(reason: str) -> None:
            if not tracked_ids:
                return
            ids = list(tracked_ids)
            tracked_ids.clear()
            ctx.mark_items_unknown(ids, reason, stage="imported_not_started")

        early_status, _, latest_pool_avail = _import_pool_pending_items(
            settings,
            ctx,
            ctx.items,
            checkpoint=checkpoint,
            tracked_ids=tracked_ids,
            tracked_by_email=tracked_by_email,
            aid_to_emails=aid_to_emails,
            import_stats=import_stats,
            import_warnings=import_warnings,
            mark_already_imported_unknown=_mark_already_imported_unknown,
            clear_pool_before_first_chunk=clear_pool,
        )
        if early_status is not None:
            return early_status

        ctx.update_remote_snapshot(extra={"import_stats": import_stats, "import_warnings": import_warnings[:10]})

        if not tracked_ids:
            return "stopped" if ctx.is_stop_requested() else "completed"

        if ctx.is_shutting_down():
            return "interrupted"
        if ctx.is_stop_requested():
            _mark_already_imported_unknown("AT 已存入远端 AT 池，但用户在开启批次前停止；可点「继续本任务」开启批次或点「放弃并解锁待核对」")
            return "stopped"

        # 4. 开启远端批次（POST /onestop/batches）
        return self._create_and_poll_batch(
            settings,
            ctx,
            checkpoint=checkpoint,
            tracked_ids=tracked_ids,
            tracked_by_email=tracked_by_email,
            aid_to_emails=aid_to_emails,
            batch_name=batch_name,
            target_count=target_count,
            cdk_remaining=cdk_remaining,
            pool_available=latest_pool_avail,
            last_balance=init_balance,
        )

    def _create_and_poll_batch(
        self,
        settings: SeashoreUpiSettings,
        ctx: OneStopRunContext,
        *,
        checkpoint: dict[str, Any],
        tracked_ids: set[int],
        tracked_by_email: dict[str, list[int]],
        aid_to_emails: dict[int, list[str]],
        batch_name: str,
        target_count: int | None,
        cdk_remaining: int,
        pool_available: int,
        last_balance: dict[str, Any],
    ) -> str:
        if pool_available <= 0:
            # 再拉一次 overview 核实真实池库存
            ov_chk = fetch_overview(settings, limit=5, ctx=ctx)
            pool_available = _to_int((ov_chk.get("pool") or {}).get("available_count"), 0)
            cdk_remaining = _to_int(ov_chk.get("cdk_remaining"), cdk_remaining)
        if pool_available <= 0:
            msg = "远端 AT 池当前可用库存为 0，无法开启批次"
            ctx.mark_items_unknown(list(tracked_ids), msg, stage="imported_not_started")
            raise SeashoreUpiApiError(msg, status_code=400, error_code="pool_empty")

        if target_count is not None:
            effective_target = int(target_count)
        else:
            effective_target = max(1, min(len(tracked_ids), cdk_remaining))

        if effective_target > cdk_remaining:
            msg = f"批次目标支付数（{effective_target}）超过当前 CDK 剩余次数（{cdk_remaining}），AT 已存入池中，请加次后点「继续本任务」"
            ctx.mark_items_unknown(list(tracked_ids), msg, stage="imported_not_started")
            raise SeashoreUpiApiError(msg, status_code=400, error_code="target_exceeds_cdk")

        note = (batch_name or f"one-stop-#{ctx.run_id}")[:MAX_NOTE_LEN]
        create_ts = int(time.time())
        checkpoint["batch_create_state"] = "creating"
        checkpoint["batch_note"] = note
        checkpoint["batch_create_ts"] = create_ts
        checkpoint["effective_target_count"] = effective_target
        ctx.save_checkpoint(checkpoint)

        batch_resp: dict[str, Any] | None = None
        try:
            batch_resp = create_batch(settings, target_count=effective_target, note=note)
        except SeashoreUpiApiError as exc:
            # 若为网络超时，先核查 /overview 确认远端是否实际已建批（防重）
            if exc.status_code == 0:
                try:
                    ov_rec = fetch_overview(settings, limit=10)
                    cand = _normalize_batch_view(ov_rec.get("active_batch"))
                    if cand and cand["note"] == note and cand["created_at"] >= create_ts - 15:
                        batch_resp = ov_rec.get("active_batch")
                except Exception:
                    pass
            if batch_resp is None:
                checkpoint["batch_create_state"] = "create_failed"
                ctx.save_checkpoint(checkpoint)
                msg = f"开启远端批次失败（AT 已存入远端 AT 池）：{exc}"
                ctx.mark_items_unknown(list(tracked_ids), msg, stage="start_unconfirmed")
                raise

        batch_norm = _normalize_batch_view(batch_resp)
        if batch_norm is None or batch_norm["id"] <= 0:
            checkpoint["batch_create_state"] = "create_failed"
            ctx.save_checkpoint(checkpoint)
            msg = "远端开启批次响应缺少有效 batch_id，请核对 Seashore 网页端避免重复建批"
            ctx.mark_items_unknown(list(tracked_ids), msg, stage="start_unconfirmed")
            raise SeashoreUpiApiError(msg)

        batch_id = batch_norm["id"]
        batch_created_at = batch_norm["created_at"] or create_ts
        checkpoint["batch_id"] = batch_id
        checkpoint["batch_created_at"] = batch_created_at
        checkpoint["batch_create_state"] = "created"
        ctx.save_checkpoint(checkpoint)

        # 刷新一次快照并更新明细状态
        try:
            ov_now = fetch_overview(settings, limit=10, ctx=ctx)
            bal_now = normalize_balance(None, ov_now, previous_balance=last_balance)
            sum_now = normalize_batch_summary(ov_now, batch_id=batch_id, batch_override=batch_resp)
        except Exception:
            bal_now = last_balance
            sum_now = normalize_batch_summary({}, batch_id=batch_id, batch_override=batch_resp)
        ctx.update_remote_snapshot(
            remote_balance=bal_now,
            remote_summary=sum_now,
            extra={"effective_target_count": effective_target},
        )
        ctx.mark_items_progress(
            list(tracked_ids),
            status="running",
            stage="working",
            remote_task_id=f"batch-{batch_id}",
            message=f"远端批次 #{batch_id} 运行中（目标 {effective_target} 笔）…",
        )

        return _poll_batch_and_reconcile(
            settings,
            ctx,
            batch_id=batch_id,
            batch_created_at=batch_created_at,
            tracked_ids=tracked_ids,
            tracked_by_email=tracked_by_email,
            aid_to_emails=aid_to_emails,
            last_balance=bal_now,
        )

    def _execute_direct_run(
        self,
        settings: SeashoreUpiSettings,
        ctx: OneStopRunContext,
        checkpoint: dict[str, Any],
        init_balance: dict[str, Any],
    ) -> str:
        ctx.save_checkpoint(checkpoint)
        tracked_by_task_id: dict[str, int] = {}
        unconfirmed_ids: set[int] = set()
        aid_to_emails: dict[int, list[str]] = {}
        submit_stats = {"accepted": 0, "rejected": 0}
        min_created_ts = max(0, int(checkpoint.get("run_started_at") or time.time()) - 15)

        early_status, accepted_total, deferred = _submit_direct_pending_items(
            settings,
            ctx,
            ctx.items,
            checkpoint=checkpoint,
            tracked_by_task_id=tracked_by_task_id,
            unconfirmed_ids=unconfirmed_ids,
            aid_to_emails=aid_to_emails,
            submit_stats=submit_stats,
        )
        ctx.update_remote_snapshot(extra={"import_stats": submit_stats})
        if early_status is not None:
            return early_status
        if not tracked_by_task_id and not unconfirmed_ids:
            return "stopped" if (ctx.is_stop_requested() or deferred) else "completed"

        return _poll_direct_and_reconcile(
            settings,
            ctx,
            tracked_by_task_id=tracked_by_task_id,
            unconfirmed_ids=unconfirmed_ids,
            aid_to_emails=aid_to_emails,
            min_created_ts=min_created_ts,
            submitted_total=accepted_total + len(unconfirmed_ids),
            last_balance=init_balance,
            deferred_by_queue_full=deferred,
        )

    def resume_run(self, ctx: OneStopRunContext) -> str:
        p_opts = ctx.provider_options or {}
        checkpoint = ctx.load_checkpoint()
        meta = ctx.get_run_meta()
        submit_mode = _normalize_submit_mode(checkpoint.get("submit_mode") or p_opts.get("submit_mode"))
        settings = load_settings(
            base_override=p_opts.get("api_base") or checkpoint.get("api_base"),
            submit_mode_override=submit_mode,
        )
        _verify_same_cdk(settings, checkpoint, action_label="原地续跑")

        me = fetch_me(settings, ctx=ctx)
        ov = fetch_overview(settings, limit=30, ctx=ctx)
        if ctx.is_shutting_down():
            return "interrupted"
        init_balance = normalize_balance(me, ov)

        if submit_mode == "direct":
            return self._resume_direct_run(settings, ctx, checkpoint, meta, init_balance, ov)
        return self._resume_batch_run(settings, ctx, checkpoint, meta, init_balance, ov)

    def _resume_batch_run(
        self,
        settings: SeashoreUpiSettings,
        ctx: OneStopRunContext,
        checkpoint: dict[str, Any],
        meta: dict[str, Any],
        init_balance: dict[str, Any],
        ov: dict[str, Any],
    ) -> str:
        p_opts = ctx.provider_options or {}
        batch_id_raw = checkpoint.get("batch_id")
        batch_id = int(batch_id_raw) if batch_id_raw else None
        batch_view = _find_batch_in_overview(ov, batch_id) if batch_id else None
        if batch_id and batch_view is None:
            ov = fetch_overview(settings, limit=100, ctx=ctx)
            batch_view = _find_batch_in_overview(ov, batch_id)

        init_summary = normalize_batch_summary(ov, batch_id=batch_id, batch_override=batch_view)
        ctx.update_remote_snapshot(remote_balance=init_balance, remote_summary=init_summary)

        already_imported_ids: set[int] = set()
        for ch in checkpoint.get("chunks") or []:
            if isinstance(ch, dict) and str(ch.get("state") or "") != "rejected":
                for aid in ch.get("account_ids") or []:
                    try:
                        already_imported_ids.add(int(aid))
                    except (TypeError, ValueError):
                        pass

        run_items = ctx.list_run_items()
        aid_to_emails = _item_emails_lookup(run_items, checkpoint)
        tracked_ids: set[int] = set()
        tracked_by_email: dict[str, list[int]] = {}
        pending_import_items: list[dict[str, Any]] = []
        resume_track_ids: list[int] = []

        for item in run_items:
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
            # 若批次已终结且该项原本就是 canceled，不再拉回追踪
            if st == "canceled" and batch_view and batch_view["status"] in ("completed", "ended"):
                continue
            tracked_ids.add(aid)
            for em in aid_to_emails.get(aid) or []:
                lst = tracked_by_email.setdefault(em, [])
                if aid not in lst:
                    lst.append(aid)
            resume_track_ids.append(aid)

        if resume_track_ids:
            ctx.mark_items_progress(
                resume_track_ids,
                status="running",
                stage="working",
                remote_task_id=f"batch-{batch_id}" if batch_id else None,
                message="已恢复本地跟踪，等待远端批次继续处理…",
            )

        # 先同步一次该批次已支付邮箱
        if batch_id and tracked_ids:
            _sync_batch_paid_emails(settings, ctx, batch_id, tracked_ids, tracked_by_email)

        # 补导从未入池的 pending 项（绝不清空旧池！）
        latest_pool_avail = _to_int(init_balance.get("pool_available"), 0)
        if pending_import_items:
            prev_stats = meta.get("import_stats") if isinstance(meta.get("import_stats"), dict) else {}
            import_stats = {
                "inserted": _to_int(prev_stats.get("inserted"), 0),
                "duplicates": _to_int(prev_stats.get("duplicates"), 0),
                "invalid": _to_int(prev_stats.get("invalid"), 0),
                "expired": _to_int(prev_stats.get("expired"), 0),
                "unsupported_domain": _to_int(prev_stats.get("unsupported_domain"), 0),
                "capped": _to_int(prev_stats.get("capped"), 0),
                "errors": _to_int(prev_stats.get("errors"), 0),
            }
            import_warnings = list(meta.get("import_warnings") or []) if isinstance(meta.get("import_warnings"), list) else []

            def _mark_imported_unknown(reason: str) -> None:
                if not tracked_ids:
                    return
                ids = list(tracked_ids)
                tracked_ids.clear()
                ctx.mark_items_unknown(ids, reason, stage="imported_not_started")

            early_status, _, latest_pool_avail = _import_pool_pending_items(
                settings,
                ctx,
                pending_import_items,
                checkpoint=checkpoint,
                tracked_ids=tracked_ids,
                tracked_by_email=tracked_by_email,
                aid_to_emails=aid_to_emails,
                import_stats=import_stats,
                import_warnings=import_warnings,
                mark_already_imported_unknown=_mark_imported_unknown,
            )
            if early_status is not None:
                return early_status
            ctx.update_remote_snapshot(extra={"import_stats": import_stats, "import_warnings": import_warnings[:10]})

        if not tracked_ids:
            ctx.update_remote_snapshot(error="")
            return "stopped" if ctx.is_stop_requested() else "completed"

        if ctx.is_shutting_down():
            return "interrupted"
        if ctx.is_stop_requested():
            if not batch_id:
                ctx.mark_items_unknown(
                    list(tracked_ids),
                    "用户在开启远端批次前已停止续跑，AT 已保留在远端池中，可随时点「继续本任务」或「放弃并解锁待核对」",
                    stage="imported_not_started",
                )
            else:
                ctx.mark_items_unknown(
                    list(tracked_ids),
                    f"用户在恢复远端批次 #{batch_id} 前已停止续跑，可随时点「核对最新结果」或「继续本任务」",
                    stage="tracking_stopped",
                    remote_task_id=f"batch-{batch_id}",
                )
            return "stopped"

        # 若尚未建批，则创建批次并进入轮询
        if not batch_id:
            cdk_remaining = _to_int(init_balance.get("payable_orders"), 0)
            if cdk_remaining <= 0:
                msg = f"远端 CDK 剩余次数仍为 0（{init_balance.get('display_text')}），请加次后再点「继续本任务」"
                ctx.update_remote_snapshot(error=msg)
                ctx.mark_items_unknown(list(tracked_ids), msg, stage="imported_not_started")
                return "stopped"
            return self._create_and_poll_batch(
                settings,
                ctx,
                checkpoint=checkpoint,
                tracked_ids=tracked_ids,
                tracked_by_email=tracked_by_email,
                aid_to_emails=aid_to_emails,
                batch_name=str(p_opts.get("batch_name") or "").strip(),
                target_count=p_opts.get("target_count"),
                cdk_remaining=cdk_remaining,
                pool_available=latest_pool_avail,
                last_balance=init_balance,
            )

        batch_created_at = _to_int(checkpoint.get("batch_created_at") or (batch_view or {}).get("created_at"), 0)
        b_status = (batch_view or {}).get("status") or ""

        if b_status == "paused":
            try:
                resumed_batch = resume_batch(settings, batch_id, ctx=ctx)
            except SeashoreUpiApiError as exc:
                msg = f"恢复远端批次 #{batch_id} 失败：{exc}"
                ctx.update_remote_snapshot(error=msg)
                ctx.mark_items_unknown(list(tracked_ids), msg, stage="remote_paused", remote_task_id=f"batch-{batch_id}")
                return "stopped"
            ov_after = fetch_overview(settings, limit=30, ctx=ctx)
            init_balance = normalize_balance(None, ov_after, previous_balance=init_balance)
            init_summary = normalize_batch_summary(ov_after, batch_id=batch_id, batch_override=resumed_batch)
            ctx.update_remote_snapshot(remote_balance=init_balance, remote_summary=init_summary, error="")
            b_status = str((init_summary.get("batch") or {}).get("status") or "").lower()
            batch_view = init_summary.get("batch")

        if b_status in ("completed", "ended") and _to_int(init_summary.get("active_processing_count"), 0) == 0:
            _sync_batch_paid_emails(settings, ctx, batch_id, tracked_ids, tracked_by_email)
            if tracked_ids:
                _finalize_batch_remaining(
                    settings,
                    ctx,
                    batch_id,
                    b_status,
                    tracked_ids,
                    aid_to_emails,
                    min_created_ts=max(0, batch_created_at - 15),
                )
            ctx.update_remote_snapshot(error="")
            return "completed" if b_status == "completed" else "stopped"

        ctx.update_remote_snapshot(error="")
        return _poll_batch_and_reconcile(
            settings,
            ctx,
            batch_id=batch_id,
            batch_created_at=batch_created_at,
            tracked_ids=tracked_ids,
            tracked_by_email=tracked_by_email,
            aid_to_emails=aid_to_emails,
            last_balance=init_balance,
        )

    def _resume_direct_run(
        self,
        settings: SeashoreUpiSettings,
        ctx: OneStopRunContext,
        checkpoint: dict[str, Any],
        meta: dict[str, Any],
        init_balance: dict[str, Any],
        ov: dict[str, Any],
    ) -> str:
        task_map_cp = checkpoint.get("task_id_by_account") if isinstance(checkpoint.get("task_id_by_account"), dict) else {}
        already_submitted_ids: set[int] = set()
        for ch in checkpoint.get("chunks") or []:
            if isinstance(ch, dict) and str(ch.get("state") or "") != "rejected":
                for aid in ch.get("account_ids") or []:
                    try:
                        already_submitted_ids.add(int(aid))
                    except (TypeError, ValueError):
                        pass

        run_items = ctx.list_run_items()
        aid_to_emails = _item_emails_lookup(run_items, checkpoint)
        tracked_by_task_id: dict[str, int] = {}
        unconfirmed_ids: set[int] = set()
        pending_items: list[dict[str, Any]] = []
        resume_ids: list[int] = []

        for item in run_items:
            st = str(item.get("status") or "").lower()
            aid = int(item["account_id"])
            email = str(item.get("email") or "").strip()
            if st in ("succeeded", "skipped", "failed", "canceled"):
                continue
            if st == "pending" and aid not in already_submitted_ids:
                pending_items.append({"account_id": aid, "email": email})
                continue
            tid = str(item.get("remote_task_id") or task_map_cp.get(str(aid)) or "").strip()
            if tid:
                tracked_by_task_id[tid] = aid
            else:
                unconfirmed_ids.add(aid)
            resume_ids.append(aid)

        if resume_ids:
            ctx.mark_items_progress(resume_ids, status="running", stage="working", message="已恢复直提任务本地跟踪…")

        prev_stats = meta.get("import_stats") if isinstance(meta.get("import_stats"), dict) else {}
        submit_stats = {
            "accepted": _to_int(prev_stats.get("accepted"), 0),
            "rejected": _to_int(prev_stats.get("rejected"), 0),
        }
        deferred = False
        if pending_items:
            early_status, _, deferred = _submit_direct_pending_items(
                settings,
                ctx,
                pending_items,
                checkpoint=checkpoint,
                tracked_by_task_id=tracked_by_task_id,
                unconfirmed_ids=unconfirmed_ids,
                aid_to_emails=aid_to_emails,
                submit_stats=submit_stats,
            )
            ctx.update_remote_snapshot(extra={"import_stats": submit_stats})
            if early_status is not None:
                return early_status

        if not tracked_by_task_id and not unconfirmed_ids:
            ctx.update_remote_snapshot(error="")
            return "stopped" if (ctx.is_stop_requested() or deferred) else "completed"

        min_created_ts = max(0, _to_int(checkpoint.get("run_started_at"), 0) - 15)
        already_terminal = sum(
            1
            for it in run_items
            if str(it.get("status") or "").lower() in ("succeeded", "failed", "canceled")
            and str(it.get("stage") or "").lower() not in ("preflight", "import_failed", "queue_full", "canceled", "interrupted")
        )
        submitted_total = max(
            submit_stats["accepted"] + len(unconfirmed_ids),
            already_terminal + len(tracked_by_task_id) + len(unconfirmed_ids),
        )
        ctx.update_remote_snapshot(remote_balance=init_balance, error="")
        return _poll_direct_and_reconcile(
            settings,
            ctx,
            tracked_by_task_id=tracked_by_task_id,
            unconfirmed_ids=unconfirmed_ids,
            aid_to_emails=aid_to_emails,
            min_created_ts=min_created_ts,
            submitted_total=submitted_total,
            last_balance=init_balance,
            deferred_by_queue_full=deferred,
        )

    def sync_run(self, ctx: OneStopRunContext, *, batch_override: dict[str, Any] | None = None) -> dict[str, Any]:
        p_opts = ctx.provider_options or {}
        checkpoint = ctx.load_checkpoint()
        submit_mode = _normalize_submit_mode(checkpoint.get("submit_mode") or p_opts.get("submit_mode"))
        settings = load_settings(
            base_override=p_opts.get("api_base") or checkpoint.get("api_base"),
            submit_mode_override=submit_mode,
        )
        _verify_same_cdk(settings, checkpoint, action_label="核对")

        me = fetch_me(settings)
        ov = fetch_overview(settings, limit=30)
        balance = normalize_balance(me, ov)

        if submit_mode == "direct":
            return self._sync_direct_run(settings, ctx, checkpoint, balance, ov)
        return self._sync_batch_run(settings, ctx, checkpoint, balance, ov, batch_override=batch_override)

    def _sync_batch_run(
        self,
        settings: SeashoreUpiSettings,
        ctx: OneStopRunContext,
        checkpoint: dict[str, Any],
        balance: dict[str, Any],
        ov: dict[str, Any],
        *,
        batch_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        batch_id_raw = checkpoint.get("batch_id")
        batch_id = int(batch_id_raw) if batch_id_raw else None
        batch_view = _normalize_batch_view(batch_override) if batch_override is not None else (_find_batch_in_overview(ov, batch_id) if batch_id else None)
        if batch_id and batch_view is None:
            ov = fetch_overview(settings, limit=100)
            batch_view = _find_batch_in_overview(ov, batch_id)

        summary = normalize_batch_summary(ov, batch_id=batch_id, batch_override=batch_view)
        ctx.update_remote_snapshot(remote_balance=balance, remote_summary=summary)

        run_items = ctx.list_run_items()
        aid_to_emails = _item_emails_lookup(run_items, checkpoint)

        stats: dict[str, Any] = {
            "checked": 0,
            "newly_succeeded": 0,
            "resolved_failed": 0,
            "resolved_canceled": 0,
            "still_unknown": 0,
            "in_flight_count": _to_int(summary.get("in_flight_count"), 0),
            "remote_balance": balance,
            "remote_summary": summary,
        }

        if not batch_id:
            still_u = sum(1 for it in run_items if str(it.get("status") or "").lower() in ("result_unknown", "running", "queued"))
            stats["still_unknown"] = still_u
            if still_u > 0:
                stats["notice"] = "尚未在远端开启批次，可点击「继续本任务」开启批次，或点击「放弃并解锁待核对」"
            return stats

        paid_map = fetch_batch_paid_emails(settings, batch_id)
        now_fallback = _now_sec()
        b_status = (batch_view or {}).get("status") or ""
        active_proc = _to_int(summary.get("active_processing_count"), 0)
        batch_terminal_settled = b_status in ("completed", "ended") and active_proc == 0
        min_created_ts = max(0, _to_int(checkpoint.get("batch_created_at") or (batch_view or {}).get("created_at"), 0) - 15)

        unknown_aids: set[int] = set()
        for item in run_items:
            st = str(item.get("status") or "").lower()
            stage = str(item.get("stage") or "").lower()
            if st in ("succeeded", "skipped", "pending"):
                continue
            if st == "failed" and stage in ("preflight", "import_failed"):
                continue
            if st == "canceled" and stage not in ("target_reached", "manual_stop"):
                continue
            stats["checked"] += 1
            aid = int(item["account_id"])
            matched_paid: str | None = None
            for em in aid_to_emails.get(aid) or []:
                if em in paid_map:
                    matched_paid = paid_map[em] or now_fallback
                    break
            if matched_paid is not None:
                if ctx.mark_item_succeeded(
                    aid,
                    paid_at=matched_paid,
                    remote_task_id=f"batch-{batch_id}",
                    message="一条龙已到账（核对同步，待手动查套餐确认）",
                ):
                    stats["newly_succeeded"] += 1
                continue
            if st in ("result_unknown", "running", "queued"):
                unknown_aids.add(aid)

        if unknown_aids:
            if batch_terminal_settled:
                f_cnt, c_cnt = _finalize_batch_remaining(
                    settings,
                    ctx,
                    batch_id,
                    b_status,
                    unknown_aids,
                    aid_to_emails,
                    min_created_ts=min_created_ts,
                )
                stats["resolved_failed"] += f_cnt
                stats["resolved_canceled"] += c_cnt
                stats["still_unknown"] = len(unknown_aids)
            else:
                # 非终态或仍有在途时，也尽量同步已明确失败项的中文原因
                if b_status == "paused" and active_proc == 0:
                    f_cnt = _apply_failed_tasks_to_tracked(
                        settings,
                        ctx,
                        unknown_aids,
                        aid_to_emails,
                        min_created_ts=min_created_ts,
                    )
                    stats["resolved_failed"] += f_cnt
                stats["still_unknown"] = len(unknown_aids)

        if b_status == "paused":
            p_reason = (batch_view or {}).get("pause_reason") or "manual"
            stats["notice"] = f"远端批次 #{batch_id} 当前已暂停（{PAUSE_REASON_LABELS.get(p_reason, p_reason)}），可点「继续本任务」恢复或点「结束批次」释放名额"
            ctx.update_remote_snapshot(error=stats["notice"])
        elif batch_terminal_settled and stats["still_unknown"] == 0:
            ctx.update_remote_snapshot(error="")
        return stats

    def _sync_direct_run(
        self,
        settings: SeashoreUpiSettings,
        ctx: OneStopRunContext,
        checkpoint: dict[str, Any],
        balance: dict[str, Any],
        ov: dict[str, Any],
    ) -> dict[str, Any]:
        task_map_cp = checkpoint.get("task_id_by_account") if isinstance(checkpoint.get("task_id_by_account"), dict) else {}
        run_items = ctx.list_run_items()
        aid_to_emails = _item_emails_lookup(run_items, checkpoint)

        tracked_by_task_id: dict[str, int] = {}
        unconfirmed_ids: set[int] = set()
        checked = 0
        for item in run_items:
            st = str(item.get("status") or "").lower()
            stage = str(item.get("stage") or "").lower()
            if st in ("succeeded", "skipped", "pending"):
                continue
            if st == "failed" and stage in ("preflight", "import_failed"):
                continue
            if st == "canceled" and stage not in ("manual_stop", "target_reached"):
                continue
            checked += 1
            aid = int(item["account_id"])
            tid = str(item.get("remote_task_id") or task_map_cp.get(str(aid)) or "").strip()
            if tid:
                tracked_by_task_id[tid] = aid
            else:
                unconfirmed_ids.add(aid)

        min_created_ts = max(0, _to_int(checkpoint.get("run_started_at"), 0) - 15)
        stage_cache: dict[int, str] = {}
        pay_failed_pending: dict[int, int] = {}
        missing_streaks: dict[int, int] = {}

        live_stats = _reconcile_direct_snapshot(
            settings,
            ctx,
            tracked_by_task_id=tracked_by_task_id,
            unconfirmed_ids=unconfirmed_ids,
            aid_to_emails=aid_to_emails,
            min_created_ts=min_created_ts,
            bucket_cache=None,
            stage_cache=stage_cache,
            pay_failed_pending=pay_failed_pending,
            missing_streaks=missing_streaks,
            is_manual_sync=True,
        )

        # 重算汇总
        after_items = ctx.list_run_items()
        still_unknown = sum(1 for it in after_items if str(it.get("status") or "").lower() in ("result_unknown", "running", "queued"))
        pay_ok = sum(1 for it in after_items if it.get("status") == "succeeded")
        chain_failed = sum(1 for it in after_items if it.get("status") == "failed" and it.get("stage") == "chain_failed")
        pay_failed = sum(1 for it in after_items if it.get("status") == "failed" and it.get("stage") == "pay_failed")
        cancelled = sum(1 for it in after_items if it.get("status") == "canceled")
        submitted_total = max(1, checked, pay_ok + chain_failed + pay_failed + cancelled + still_unknown)

        summary = normalize_direct_summary(
            ov,
            counts={
                "waiting_chain": live_stats["waiting_chain"],
                "buying": live_stats["buying"],
                "paying": live_stats["paying"],
                "verifying": live_stats["verifying"],
                "pay_ok": pay_ok,
                "chain_failed": chain_failed,
                "pay_failed": pay_failed,
                "cancelled": cancelled,
            },
            submitted_total=submitted_total,
        )
        ctx.update_remote_snapshot(remote_balance=balance, remote_summary=summary)
        if still_unknown == 0:
            ctx.update_remote_snapshot(error="")

        return {
            "checked": checked,
            "newly_succeeded": live_stats["newly_succeeded"],
            "resolved_failed": live_stats["resolved_failed"],
            "resolved_canceled": live_stats["resolved_canceled"],
            "still_unknown": still_unknown,
            "in_flight_count": _to_int(summary.get("in_flight_count"), 0),
            "remote_balance": balance,
            "remote_summary": summary,
        }

    def execute_remote_action(self, ctx: OneStopRunContext, action: str) -> dict[str, Any]:
        """对非运行态任务执行远端动作：pause / end / cancel_waiting。"""
        act = str(action or "").strip().lower()
        if act not in ("pause", "end", "cancel_waiting"):
            raise ValueError(f"不支持的 Seashore 远端动作：{act}")
        p_opts = ctx.provider_options or {}
        checkpoint = ctx.load_checkpoint()
        submit_mode = _normalize_submit_mode(checkpoint.get("submit_mode") or p_opts.get("submit_mode"))
        settings = load_settings(
            base_override=p_opts.get("api_base") or checkpoint.get("api_base"),
            submit_mode_override=submit_mode,
        )
        _verify_same_cdk(settings, checkpoint, action_label="执行远端操作")

        if act in ("pause", "end"):
            if submit_mode != "batch":
                raise ValueError("仅批次模式支持暂停/结束远端批次")
            batch_id_raw = checkpoint.get("batch_id")
            if not batch_id_raw:
                raise ValueError("该任务尚未在远端创建批次")
            batch_id = int(batch_id_raw)
            batch_resp = None
            try:
                if act == "pause":
                    batch_resp = pause_batch(settings, batch_id)
                else:
                    batch_resp = end_batch(settings, batch_id)
            except SeashoreUpiApiError as exc:
                if exc.error_code != "invalid_batch_state":
                    raise
            sync_stats = self.sync_run(ctx, batch_override=batch_resp)
            if batch_resp is not None and isinstance(sync_stats.get("remote_summary"), dict):
                sync_stats["batch"] = _normalize_batch_view(batch_resp)
            sync_stats["action"] = act
            sync_stats["message"] = (
                f"已暂停远端批次 #{batch_id}" if act == "pause" else f"已结束远端批次 #{batch_id}（未提链排队 AT 已退回池子）"
            )
            return sync_stats

        # cancel_waiting
        cancel_resp = cancel_waiting_tasks(settings)
        cancelled_cnt = _to_int(cancel_resp.get("cancelled"), 0)
        sync_stats = self.sync_run(ctx)
        sync_stats["action"] = act
        sync_stats["cancelled"] = cancelled_cnt
        sync_stats["message"] = f"已撤回远端 {cancelled_cnt} 条等待提链任务"
        return sync_stats

    def execute_provider_action(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """渠道级工具动作（启动前清池 / 结束远端活跃批次）。"""
        act = str(action or "").strip().lower()
        settings = load_settings()
        if act == "clear_pool":
            resp = clear_at_pool(settings)
            cleared = _to_int(resp.get("cleared"), 0)
            return {
                "action": "clear_pool",
                "cleared": cleared,
                "message": f"已清空远端 AT 池中 {cleared} 条未派发 AT",
            }
        if act == "end_active_batch":
            ov = fetch_overview(settings, limit=10)
            active = _normalize_batch_view(ov.get("active_batch"))
            if not active or active["status"] not in ("running", "paused"):
                return {
                    "action": "end_active_batch",
                    "ended": False,
                    "message": "当前远端没有活跃批次",
                }
            bid = active["id"]
            end_batch(settings, bid)
            return {
                "action": "end_active_batch",
                "ended": True,
                "batch_id": bid,
                "message": f"已结束远端活跃批次 #{bid}（未提链 AT 已退回 AT 池）",
            }
        raise ValueError(f"不支持的 Seashore 渠道动作：{act}")
