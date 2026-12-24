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
_SHARED_START_BUCKET_SEC = 120
_MAX_CACHE_TTL = 2.0
_MAX_BUFFER_MAILS = 300
_MAX_INCREMENTAL_AGE_SEC = 600.0
_MAX_GAP_FILL_PAGES = 4

_CACHE_LOCK = threading.Lock()
_INFLIGHT_LOCKS: dict[tuple[str, str, str, int], threading.Lock] = {}
# cache_key -> {
#   "fetched_mono": float,
#   "covered_start": str,   # 覆盖到的最早 startTime（"" 表示无下界）
#   "last_id": int,         # 缓冲区内最大数值 emailId
#   "last_utc": str,        # 最大 emailId 对应的 UTC createTime（供旧版 Worker 回退边界）
#   "mails": list[dict],    # 按最新优先去重合并后的窗口邮件缓存
# }
_CACHE: dict[tuple[str, str, str, int], dict[str, Any]] = {}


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


def _safe_int_id(mail: dict[str, Any]) -> int:
    raw_id = mail.get("emailId") or mail.get("id")
    if raw_id is None or raw_id == "":
        return 0
    try:
        val = int(raw_id)
    except (TypeError, ValueError):
        return 0
    return val if val > 0 else 0


def _bucket_start_time(unix_ts: float, bucket_seconds: int = _SHARED_START_BUCKET_SEC) -> str:
    step = max(1, int(bucket_seconds))
    aligned = max(0.0, (int(unix_ts) // step) * step)
    return datetime.fromtimestamp(aligned, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _shift_utc_seconds(utc_str: str, delta_seconds: int) -> str:
    if not utc_str:
        return ""
    ts = cloudmail_client._parse_time(utc_str)
    if ts is None:
        return ""
    shifted = max(0.0, ts + float(delta_seconds))
    return datetime.fromtimestamp(shifted, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _merge_buffer_mails(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    *,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], int, str, bool, str]:
    """合并去重邮件并保留最新 limit 封，返回 `(merged, highest_id, highest_utc, evicted, oldest_utc)`。"""
    eff_limit = _MAX_BUFFER_MAILS if limit is None else int(limit)
    by_id: dict[Any, dict[str, Any]] = {}
    anonymous: list[dict[str, Any]] = []
    for mail in (*existing, *incoming):
        if not isinstance(mail, dict):
            continue
        raw_id = mail.get("emailId") or mail.get("id")
        if raw_id is not None and raw_id != "":
            by_id[str(raw_id)] = mail
        else:
            anonymous.append(mail)
    merged = list(by_id.values()) + anonymous
    merged.sort(key=_mail_sort_key, reverse=True)
    evicted = False
    if eff_limit > 0 and len(merged) > eff_limit:
        merged = merged[:eff_limit]
        evicted = True

    highest_id = 0
    highest_utc = ""
    oldest_utc = ""
    for mail in merged:
        mid = _safe_int_id(mail)
        ts = cloudmail_client._parse_time(mail.get("createTime"))
        utc_str = (
            datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            if ts is not None
            else ""
        )
        if mid > highest_id:
            highest_id = mid
            highest_utc = utc_str
        if utc_str and (not oldest_utc or utc_str < oldest_utc):
            oldest_utc = utc_str
    return merged, highest_id, highest_utc, evicted, oldest_utc


def _request_email_list(body: dict[str, Any]) -> list[dict[str, Any]]:
    mails = cloudmail_client._request("/api/public/emailList", body)
    if not isinstance(mails, list):
        raise cloudmail_client.CloudMailError("CloudMail 邮件查询响应 data 不是数组")
    return [m for m in mails if isinstance(m, dict)]


def _fetch_mails_for_pattern(
    to_pattern: str | None,
    *,
    start_time: str = "",
    size: int = _DEFAULT_PAGE_SIZE,
    cache_ttl: float = 0.0,
) -> list[dict[str, Any]]:
    api_base = cloudmail_client._base_url()
    token = cloudmail_client._token()
    size_int = int(size)
    cache_key = (api_base, token, to_pattern or "", size_int)

    def read_fresh_cache() -> list[dict[str, Any]] | None:
        if cache_ttl <= 0:
            return None
        with _CACHE_LOCK:
            entry = _CACHE.get(cache_key)
        # 只复用覆盖当前起点的窗口。时间不放入锁键，避免每次轮询新增一把锁。
        if (
            entry is None
            or time.monotonic() - entry["fetched_mono"] >= cache_ttl
            or entry["covered_start"] > start_time
        ):
            return None
        return list(entry["mails"])

    rows = read_fresh_cache()
    if rows is not None:
        return rows

    key_lock = _get_key_lock(cache_key)
    with key_lock:
        rows = read_fresh_cache()
        if rows is not None:
            return rows

        with _CACHE_LOCK:
            prev_entry = _CACHE.get(cache_key)

        now_mono = time.monotonic()
        can_incremental = (
            cache_ttl > 0
            and prev_entry is not None
            and bool(start_time)
            and prev_entry["last_id"] > 0
            and prev_entry["covered_start"] <= start_time
            and (now_mono - prev_entry["fetched_mono"]) < _MAX_INCREMENTAL_AGE_SEC
        )

        if can_incremental:
            prev_last_id = int(prev_entry["last_id"])
            inc_start = _shift_utc_seconds(prev_entry["last_utc"], -60) or start_time
            body: dict[str, Any] = {
                "timeSort": "desc",
                "type": 0,
                "isDel": 0,
                "num": 1,
                "size": size_int,
                "afterEmailId": prev_last_id,
            }
            if to_pattern:
                body["toEmail"] = to_pattern
            if inc_start:
                body["startTime"] = inc_start

            fetched = _request_email_list(body)
            # 极端突发防漏码：若 3 秒内新增 >= size 封且服务端确实支持 afterEmailId，
            # 说明 desc 页与 prev_last_id 之间可能存在缺口，顺着 asc 补齐缺口，确保 0 漏码。
            returned_ids = [_safe_int_id(m) for m in fetched if _safe_int_id(m) > 0]
            if (
                len(fetched) >= size_int
                and returned_ids
                and min(returned_ids) > prev_last_id + 1
            ):
                gap_ceiling = min(returned_ids)
                cursor_id = prev_last_id
                for _ in range(_MAX_GAP_FILL_PAGES):
                    gap_body: dict[str, Any] = {
                        "timeSort": "asc",
                        "type": 0,
                        "isDel": 0,
                        "num": 1,
                        "size": size_int,
                        "afterEmailId": cursor_id,
                    }
                    if to_pattern:
                        gap_body["toEmail"] = to_pattern
                    if inc_start:
                        gap_body["startTime"] = inc_start
                    gap_rows = _request_email_list(gap_body)
                    if not gap_rows:
                        break
                    gap_ids = [_safe_int_id(m) for m in gap_rows if _safe_int_id(m) > 0]
                    # 若旧版 Worker 忽略 afterEmailId 返回了 <= cursor_id 的行，立即停止补洞避免死循环
                    if not gap_ids or min(gap_ids) <= cursor_id:
                        break
                    fetched.extend(gap_rows)
                    cursor_id = max(gap_ids)
                    if cursor_id >= gap_ceiling or len(gap_rows) < size_int:
                        break

            merged, highest_id, highest_utc, evicted, oldest_utc = _merge_buffer_mails(
                prev_entry["mails"], fetched
            )
            next_covered = prev_entry["covered_start"]
            if evicted and oldest_utc and oldest_utc > next_covered:
                next_covered = oldest_utc
            with _CACHE_LOCK:
                _CACHE[cache_key] = {
                    "fetched_mono": time.monotonic(),
                    "covered_start": next_covered,
                    "last_id": max(prev_last_id, highest_id),
                    "last_utc": highest_utc or prev_entry["last_utc"],
                    "mails": merged,
                }
            return list(merged)

        body = {
            "timeSort": "desc",
            "type": 0,
            "isDel": 0,
            "num": 1,
            "size": size_int,
        }
        if to_pattern:
            body["toEmail"] = to_pattern
        if start_time:
            body["startTime"] = start_time

        clean_mails = _request_email_list(body)
        if cache_ttl > 0:
            merged, highest_id, highest_utc, evicted, oldest_utc = _merge_buffer_mails([], clean_mails)
            truncated = len(clean_mails) >= size_int
            covered_start = start_time
            if (evicted or truncated) and oldest_utc and oldest_utc > covered_start:
                covered_start = oldest_utc
            keep_prev_id = (
                bool(start_time)
                and prev_entry is not None
                and (now_mono - prev_entry["fetched_mono"]) < _MAX_INCREMENTAL_AGE_SEC
            )
            prev_last_id = int(prev_entry["last_id"]) if keep_prev_id else 0
            prev_last_utc = prev_entry["last_utc"] if keep_prev_id else ""
            with _CACHE_LOCK:
                _CACHE[cache_key] = {
                    "fetched_mono": time.monotonic(),
                    "covered_start": covered_start,
                    "last_id": max(prev_last_id, highest_id),
                    "last_utc": highest_utc or prev_last_utc,
                    "mails": merged,
                }
            return list(merged)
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
    # 将查询起点向下对齐到 120s 桶，避免同批次并发线程因 after_ts 相差几秒频繁击穿共享缓存。
    start_time = _bucket_start_time(after_ts - 60)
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
            _check_task_stop()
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
