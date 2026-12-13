# -*- coding: utf-8 -*-
"""iCloud 邮箱经 CloudMail（自建 Cloudflare Worker 邮箱）收码扩展模块。

配合 Cloud Mail 的 `/api/public/emailList` 接口使用：
- 多个 iCloud+ 账号分别转发到不同的自建域名邮箱前缀（例如 `icloud-<appid>@zhiaojiyun.com`）；
- 通过 `ICLOUD_CLOUDMAIL_TO_PATTERN`（支持 SQL LIKE 通配，例如 `icloud-%@zhiaojiyun.com`）
  一次性拉取全部转发邮件，复用 `CLOUDMAIL_API_BASE` 与 `CLOUDMAIL_AUTH_TOKEN`；
- 利用 Cloud Mail 返回的 `recipient` 与 `recipientHeaders`（包含 `Received-SPF` /
  `Authentication-Results` 中的 OpenAI VERP 地址）调用 `icloud_mail_client.is_addressed_to`
  精确区分裸母邮箱与同母邮箱下并发的 `+后缀` 子邮箱；
- 内置短 TTL 单飞缓存，避免多线程并发轮询对 Cloudflare Workers 产生重复请求。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any

from config import email as _email_cfg
from config import icloud as _icloud_cfg
from core import cloudmail_client
from core.otp_utils import extract_otp, looks_like_openai_email
from core.task_control import check_stop_requested as _check_task_stop
from core.task_control import sleep as _task_sleep

logger = logging.getLogger(__name__)

_DEFAULT_PAGE_SIZE = 50
_MAX_CACHE_TTL = 2.0

_CACHE_LOCK = threading.Lock()
_INFLIGHT_LOCKS: dict[tuple[str, str, str, int], threading.Lock] = {}
_CACHE: dict[tuple[str, str, str, int], tuple[float, str, list[dict[str, Any]]]] = {}


def clear_cache() -> None:
    """清空共享短缓存（供测试或切换配置后调用）。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def parse_to_patterns(raw: str | list[str] | None) -> list[str | None]:
    """解析 `ICLOUD_CLOUDMAIL_TO_PATTERN` 为去重后的模式列表；留空返回 `[None]` 表示不按 toEmail 过滤。"""
    if raw is None:
        return [None]
    if isinstance(raw, str):
        parts = raw.replace(";", "\n").replace(",", "\n").splitlines()
    else:
        try:
            parts = list(raw)
        except TypeError:
            parts = [raw]
    out: list[str] = []
    for item in parts:
        pattern = str(item or "").strip()
        if pattern and pattern not in out:
            out.append(pattern)
    return out or [None]


def _extract_recipient_text(raw_recipient: Any) -> str:
    """将 Cloud Mail 的 `recipient`（JSON 数组或字符串）格式化为类似 To 头的文本。"""
    if raw_recipient is None or raw_recipient == "":
        return ""
    parsed: Any = raw_recipient
    if isinstance(raw_recipient, str):
        text = raw_recipient.strip()
        if not text:
            return ""
        if text.startswith("[") or text.startswith("{"):
            try:
                parsed = json.loads(text)
            except ValueError:
                return text
        else:
            return text

    items = parsed if isinstance(parsed, list) else [parsed]
    parts: list[str] = []
    for item in items:
        if isinstance(item, dict):
            addr = str(item.get("address") or item.get("email") or "").strip()
            name = str(item.get("name") or "").strip()
            if addr and name:
                parts.append(f"{name} <{addr}>")
            elif addr:
                parts.append(addr)
            elif name:
                parts.append(name)
        elif item:
            parts.append(str(item).strip())
    return ", ".join(p for p in parts if p)


def _extract_to_lines(headers_text: str) -> str:
    if not headers_text:
        return ""
    lines = []
    for line in str(headers_text).splitlines():
        if line.lower().startswith("to:"):
            lines.append(line.split(":", 1)[1].strip())
    return ", ".join(line for line in lines if line)


def _build_header_and_to(mail: dict[str, Any]) -> tuple[str, str]:
    """组装供 `is_addressed_to` 使用的 `(header_text, to_text)`。"""
    recipient_headers = str(
        mail.get("recipientHeaders") or mail.get("recipient_headers") or ""
    ).strip()
    to_text = _extract_recipient_text(mail.get("recipient"))
    if not to_text and recipient_headers:
        to_text = _extract_to_lines(recipient_headers)
    sender_email = str(mail.get("senderEmail") or mail.get("sender_email") or "").strip()
    header_parts = [p for p in (recipient_headers, to_text, sender_email) if p]
    return "\n".join(header_parts), to_text


def _get_key_lock(cache_key: tuple[str, str, str, int]) -> threading.Lock:
    with _CACHE_LOCK:
        lock = _INFLIGHT_LOCKS.get(cache_key)
        if lock is None:
            lock = threading.Lock()
            _INFLIGHT_LOCKS[cache_key] = lock
        return lock


def _fetch_mails_for_pattern(
    to_pattern: str | None,
    *,
    start_time: str = "",
    size: int = _DEFAULT_PAGE_SIZE,
    cache_ttl: float = 0.0,
) -> list[dict[str, Any]]:
    api_base = cloudmail_client._base_url()
    token = cloudmail_client._token()
    cache_key = (api_base, token, to_pattern or "", int(size))

    def read_cache() -> list[dict[str, Any]] | None:
        if cache_ttl <= 0:
            return None
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
        # 只复用覆盖当前起点的窗口。时间不放入锁键，避免每次轮询新增一把锁。
        if cached is None or time.monotonic() - cached[0] >= cache_ttl or cached[1] > start_time:
            return None
        return list(cached[2])

    rows = read_cache()
    if rows is not None:
        return rows

    key_lock = _get_key_lock(cache_key)
    with key_lock:
        rows = read_cache()
        if rows is not None:
            return rows

        body: dict[str, Any] = {
            "timeSort": "desc",
            "type": 0,
            "isDel": 0,
            "num": 1,
            "size": int(size),
        }
        if to_pattern:
            body["toEmail"] = to_pattern
        if start_time:
            body["startTime"] = start_time

        mails = cloudmail_client._request("/api/public/emailList", body)
        if not isinstance(mails, list):
            raise cloudmail_client.CloudMailError("CloudMail 邮件查询响应 data 不是数组")
        clean_mails = [m for m in mails if isinstance(m, dict)]

        if cache_ttl > 0:
            with _CACHE_LOCK:
                _CACHE[cache_key] = (time.monotonic(), start_time, clean_mails)
        return list(clean_mails)


def _fetch_recent_mails(
    patterns: list[str | None],
    *,
    start_time: str = "",
    size: int = _DEFAULT_PAGE_SIZE,
    cache_ttl: float = 0.0,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for pattern in patterns:
        rows = _fetch_mails_for_pattern(pattern, start_time=start_time, size=size, cache_ttl=cache_ttl)
        for mail in rows:
            mid = mail.get("emailId") or mail.get("id")
            if mid is not None:
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
            merged.append(mail)
    return merged


def _mail_sort_key(mail: dict[str, Any]) -> tuple[float, int]:
    ts = cloudmail_client._parse_time(mail.get("createTime"))
    raw_id = mail.get("emailId") or mail.get("id") or 0
    try:
        email_id = int(raw_id)
    except (TypeError, ValueError):
        email_id = 0
    return (float("-inf") if ts is None else ts, email_id)


def fetch_latest_otp(
    email: str,
    after_ts: float | None = None,
    max_wait: int | None = None,
    poll_interval: int | None = None,
    settle_seconds: int | None = None,
) -> str:
    """经 CloudMail `/api/public/emailList` 轮询获取发往指定 iCloud 地址的最新 OpenAI OTP。"""
    from core.icloud_mail_client import ICloudMailError, is_addressed_to

    _check_task_stop()
    target = str(email or "").strip()
    if not target:
        raise ICloudMailError("iCloud (CloudMail) 取码缺少邮箱地址")

    after_ts = float(after_ts if after_ts is not None else time.time())
    # 查询窗口固定在本次请求前 60 秒，后续重试仍能看到同一批邮件。
    start_time = datetime.fromtimestamp(after_ts - 60, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if max_wait is None:
        max_wait = max(
            int(getattr(_email_cfg, "OTP_MAX_WAIT", 90) or 90),
            int(getattr(_icloud_cfg, "ICLOUD_OTP_MAX_WAIT", 0) or 0),
        )
    wait_seconds = max(1, int(max_wait))
    interval = max(1, int(poll_interval if poll_interval is not None else getattr(_email_cfg, "OTP_POLL_INTERVAL", 3)))
    settle = max(0, int(settle_seconds if settle_seconds is not None else getattr(_email_cfg, "OTP_SETTLE_SECONDS", 5)))
    patterns = parse_to_patterns(getattr(_icloud_cfg, "ICLOUD_CLOUDMAIL_TO_PATTERN", ""))
    cache_ttl = min(_MAX_CACHE_TTL, max(0.0, interval * 0.6))

    deadline = time.monotonic() + wait_seconds
    best_otp: str | None = None
    best_rank: tuple[float, int] = (float("-inf"), -1)
    settle_until: float | None = None
    last_error = "收件箱为空或尚未出现匹配该 iCloud 地址的 OpenAI 验证码"

    logger.info(
        "[iCloud] 经 CloudMail 轮询验证码：%s（toEmail=%s），最长 %ss",
        target,
        ",".join(p or "*" for p in patterns),
        wait_seconds,
    )

    while True:
        _check_task_stop()
        try:
            mails = _fetch_recent_mails(patterns, start_time=start_time, size=_DEFAULT_PAGE_SIZE, cache_ttl=cache_ttl)
            for mail in sorted(mails, key=_mail_sort_key, reverse=True):
                ts = cloudmail_client._parse_time(mail.get("createTime"))
                if ts is not None and ts < after_ts - 30:
                    continue
                header_text, to_text = _build_header_and_to(mail)
                if not is_addressed_to(header_text, to_text, target):
                    continue
                item = cloudmail_client._otp_item(mail)
                if not looks_like_openai_email(item):
                    continue
                otp = extract_otp(item)
                if not otp:
                    continue
                rank = _mail_sort_key(mail)
                if best_otp is None or rank > best_rank or (rank == best_rank and otp != best_otp):
                    best_otp = otp
                    best_rank = rank
                    settle_until = time.monotonic() + settle
                    logger.info(
                        "[iCloud] 经 CloudMail 锁定验证码 %s（toEmail=%s，subject=%r），等待 %ss settle",
                        otp,
                        mail.get("toEmail") or "",
                        item.get("subject") or "",
                        settle,
                    )

            now = time.monotonic()
            if best_otp and settle_until is not None and now >= settle_until:
                return best_otp
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("[iCloud] CloudMail 取件失败：%s", last_error)

        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            break
        sleep_cap = min(interval, remaining)
        if best_otp and settle_until is not None:
            sleep_cap = min(sleep_cap, max(0.0, settle_until - now))
        if sleep_cap > 0:
            _task_sleep(sleep_cap)

    if best_otp:
        return best_otp
    raise ICloudMailError(f"等待 iCloud 验证码超时（{wait_seconds}s）：{target}；{last_error}")
