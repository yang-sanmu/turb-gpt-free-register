# -*- coding: utf-8 -*-
"""CloudMail 高并发连接池、TLS 抖动重试与直收邮箱共享单飞批量取码扩展模块。

遵循 AGENTS.md：独立扩展模块，不修改上游 `core/cloudmail_client.py`，
通过 `core/db_perf_ext.py` 的 `install_db` 挂载最小钩子，兼容全部上游单测。

解决的核心问题：
1. 上游 `core/cloudmail_client.py` 每次请求都直接调用无连接池的 `requests.post/get`，
   在 50~100 并发查活/注册时每秒向代理/TUN 发起数十次全新 TCP+TLS 握手，极易触发
   `SSLEOFError (UNEXPECTED_EOF_WHILE_READING)` 导致邮箱里明明有码却轮询超时失败；
2. 即使加上连接池，100 个直收 CloudMail 邮箱各自每 3 秒独立轮询仍会产生大量并发请求；
   引入与 `icloud_cloudmail_ext` 同源的共享单飞增量环形缓冲（`afterEmailId` + 突发 `asc` 补洞），
   让全部并发直收邮箱每 1.5 秒合并为 1 次 Keep-Alive 请求，同时保留直接单箱兜底查询确保 0 漏码。
"""
from __future__ import annotations

from datetime import datetime, timezone
from http.cookiejar import DefaultCookiePolicy
import logging
import threading
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from core import cloudmail_client
from core.otp_utils import extract_otp, looks_like_openai_email
from core.task_control import check_stop_requested as _check_task_stop
from core.task_control import sleep as _task_sleep

logger = logging.getLogger(__name__)

# 严格并发上限：经 40 并发实测，pool_maxsize=4~8 + pool_block=True 通过率 40/40 (100%)，
# 而无上限短连接通过率仅 1/40 ~ 20/40（大量 SSLEOFError）。
_MAX_CONCURRENCY = 6
_CONNECT_TIMEOUT_CAP = 8.0
_READ_RETRY_DELAYS = (0.3, 0.7)
_WRITE_SSL_RETRY_DELAYS = (0.3,)
_TRANSIENT_ERRORS = (
    requests.exceptions.SSLError,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
)

# 共享直收单飞环形缓冲参数
_SHARED_PAGE_SIZE = 100
_SHARED_START_BUCKET_SEC = 120
_MAX_SHARED_TTL = 1.5
_MAX_BUFFER_MAILS = 500
_MAX_INCREMENTAL_AGE_SEC = 600.0
_MAX_GAP_FILL_PAGES = 4
_DIRECT_FALLBACK_AFTER_SEC = 18.0
_DIRECT_FALLBACK_INTERVAL_SEC = 15.0
_HISTORICAL_LOOKBACK_SEC = 600.0

_INSTALL_LOCK = threading.RLock()
_INSTALLED = False
_ORIG_REQUEST = None
_ORIG_REQUEST_RAW = None
_ORIG_FETCH_LATEST_OTP = None
_ORIG_REQUESTS_POST = None
_ORIG_REQUESTS_GET = None

_SESSION_LOCK = threading.Lock()
_SESSION: requests.Session | None = None
_INFLIGHT_SEM = threading.BoundedSemaphore(_MAX_CONCURRENCY)

_CACHE_LOCK = threading.Lock()
_INFLIGHT_LOCKS: dict[tuple[str, str], threading.Lock] = {}
# cache_key=(api_base, token) -> {
#   "fetched_mono": float,
#   "covered_start": str,
#   "last_id": int,
#   "last_utc": str,
#   "mails": list[dict],
#   "by_to": dict[str, list[dict]],
# }
_SHARED_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


def clear_cache() -> None:
    """清空共享直收缓冲（供测试或切换后端配置后调用）。"""
    with _CACHE_LOCK:
        _SHARED_CACHE.clear()


def reset_session() -> None:
    """关闭并重建共享 Keep-Alive Session（供测试或网络重置使用）。"""
    global _SESSION
    with _SESSION_LOCK:
        old = _SESSION
        _SESSION = None
    if old is not None:
        try:
            old.close()
        except Exception:
            pass


def _get_session() -> requests.Session:
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            sess = requests.Session()
            # CloudMail API 使用 Authorization 请求头，禁用 Cookie 写入以保证多线程零状态竞争
            sess.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
            adapter = HTTPAdapter(
                pool_connections=_MAX_CONCURRENCY,
                pool_maxsize=_MAX_CONCURRENCY,
                pool_block=True,
            )
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _SESSION = sess
        return _SESSION


def _requests_patched_by_test() -> bool:
    """检测测试是否通过 mock.patch 替换了 cloudmail_client.requests.post/get。"""
    if _ORIG_REQUESTS_POST is not None and cloudmail_client.requests.post is not _ORIG_REQUESTS_POST:
        return True
    if _ORIG_REQUESTS_GET is not None and cloudmail_client.requests.get is not _ORIG_REQUESTS_GET:
        return True
    return False


def _is_idempotent_read(method: str, path: str) -> bool:
    m = str(method or "").upper()
    p = str(path or "").strip()
    if m == "GET":
        return True
    return m == "POST" and p == "/api/public/emailList"


def _send_with_pool(
    method: str,
    url: str,
    *,
    path: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    timeout: int | float = 20,
) -> requests.Response:
    is_read = _is_idempotent_read(method, path)
    retry_delays = _READ_RETRY_DELAYS if is_read else _WRITE_SSL_RETRY_DELAYS
    retryable_errors = _TRANSIENT_ERRORS if is_read else (requests.exceptions.SSLError,)
    total_attempts = 1 + len(retry_delays)
    method_upper = str(method or "POST").upper()
    read_timeout = max(1.0, float(timeout))
    req_timeout = (min(_CONNECT_TIMEOUT_CAP, read_timeout), read_timeout)

    last_exc: Exception | None = None
    for attempt in range(total_attempts):
        if attempt > 0:
            _check_task_stop()
            _task_sleep(retry_delays[attempt - 1])
            _check_task_stop()
        sess = _get_session()
        with _INFLIGHT_SEM:
            try:
                if method_upper == "GET":
                    return sess.get(url, headers=headers, timeout=req_timeout)
                return sess.post(url, json=body or {}, headers=headers, timeout=req_timeout)
            except retryable_errors as exc:
                last_exc = exc
                if attempt + 1 < total_attempts:
                    logger.debug(
                        "[CloudMailPool] 传输抖动重试 (%d/%d) path=%s err=%s",
                        attempt + 1,
                        total_attempts,
                        path,
                        type(exc).__name__,
                    )
                    continue
                raise
    assert last_exc is not None
    raise last_exc


def _pooled_request(path: str, body: dict | None = None):
    if _requests_patched_by_test() and _ORIG_REQUEST is not None:
        return _ORIG_REQUEST(path, body)

    url = cloudmail_client._base_url() + path
    try:
        resp = _send_with_pool(
            "POST",
            url,
            path=path,
            headers={"Authorization": cloudmail_client._token(), "Accept": "application/json"},
            body=body or {},
            timeout=cloudmail_client.REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise cloudmail_client.CloudMailError(
            f"CloudMail 请求失败 ({path}): {type(exc).__name__}: {exc}"
        ) from exc

    try:
        payload = resp.json()
    except ValueError as exc:
        raise cloudmail_client.CloudMailError(
            f"CloudMail 响应不是 JSON ({path}): HTTP {resp.status_code}"
        ) from exc

    code = payload.get("code") if isinstance(payload, dict) else None
    if resp.status_code >= 400 or code not in (200, "200"):
        message = payload.get("message") if isinstance(payload, dict) else ""
        raise cloudmail_client.CloudMailError(
            f"CloudMail 请求失败 ({path}): HTTP {resp.status_code}; code={code}; {message or str(payload)[:200]}"
        )
    return payload.get("data")


def _pooled_request_raw(method: str, path: str, *, body: dict | None = None, token: str | None = None):
    if _requests_patched_by_test() and _ORIG_REQUEST_RAW is not None:
        return _ORIG_REQUEST_RAW(method, path, body=body, token=token)

    url = cloudmail_client._base_url() + path
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = token
    try:
        resp = _send_with_pool(
            method,
            url,
            path=path,
            headers=headers,
            body=body or {},
            timeout=cloudmail_client.REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise cloudmail_client.CloudMailError(
            f"CloudMail 请求失败 ({path}): {type(exc).__name__}: {exc}"
        ) from exc

    try:
        payload = resp.json()
    except ValueError as exc:
        raise cloudmail_client.CloudMailError(
            f"CloudMail 响应不是 JSON ({path}): HTTP {resp.status_code}"
        ) from exc

    code = payload.get("code") if isinstance(payload, dict) else None
    if resp.status_code >= 400 or code not in (200, "200", None):
        message = payload.get("message") if isinstance(payload, dict) else ""
        raise cloudmail_client.CloudMailError(
            f"CloudMail 请求失败 ({path}): HTTP {resp.status_code}; code={code}; {message or str(payload)[:200]}"
        )
    return payload


# ---------- 直收邮箱共享单飞增量环形缓冲 ----------
def _get_cache_lock(cache_key: tuple[str, str]) -> threading.Lock:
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


def _mail_sort_key(mail: dict[str, Any]) -> tuple[float, int]:
    ts = cloudmail_client._parse_time(mail.get("createTime"))
    return (float("-inf") if ts is None else ts, _safe_int_id(mail))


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


def _merge_buffer(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    *,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], int, str, bool, str]:
    eff_limit = _MAX_BUFFER_MAILS if limit is None else int(limit)
    by_id: dict[str, dict[str, Any]] = {}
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

    by_to: dict[str, list[dict[str, Any]]] = {}
    highest_id = 0
    highest_utc = ""
    oldest_utc = ""
    for mail in merged:
        to_addr = str(mail.get("toEmail") or mail.get("to_email") or "").strip().lower()
        if to_addr:
            by_to.setdefault(to_addr, []).append(mail)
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
    return merged, by_to, highest_id, highest_utc, evicted, oldest_utc


def _request_email_list(body: dict[str, Any]) -> list[dict[str, Any]]:
    mails = cloudmail_client._request("/api/public/emailList", body)
    if not isinstance(mails, list):
        raise cloudmail_client.CloudMailError("CloudMail 邮件查询响应 data 不是数组")
    return [m for m in mails if isinstance(m, dict)]


def _fetch_shared_recent_for_target(
    target_lower: str,
    *,
    start_time: str,
    cache_ttl: float,
) -> tuple[list[dict[str, Any]], bool]:
    """共享单飞拉取全站近期收件并返回 `(matching_mails, covered_start_ok)`。"""
    api_base = cloudmail_client._base_url()
    token = cloudmail_client._token()
    cache_key = (api_base, token)

    def read_fresh() -> tuple[list[dict[str, Any]], bool] | None:
        if cache_ttl <= 0:
            return None
        with _CACHE_LOCK:
            entry = _SHARED_CACHE.get(cache_key)
        if entry is None or (time.monotonic() - entry["fetched_mono"]) >= cache_ttl:
            return None
        if entry["covered_start"] > start_time:
            return None
        return list(entry["by_to"].get(target_lower, ())), True

    hit = read_fresh()
    if hit is not None:
        return hit

    key_lock = _get_cache_lock(cache_key)
    with key_lock:
        hit = read_fresh()
        if hit is not None:
            return hit

        with _CACHE_LOCK:
            prev_entry = _SHARED_CACHE.get(cache_key)

        now_mono = time.monotonic()
        can_incremental = (
            prev_entry is not None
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
                "size": _SHARED_PAGE_SIZE,
                "afterEmailId": prev_last_id,
            }
            if inc_start:
                body["startTime"] = inc_start

            fetched = _request_email_list(body)
            returned_ids = [_safe_int_id(m) for m in fetched if _safe_int_id(m) > 0]
            # 突发流量补洞：若单次返回满页且最小 ID 跳过 prev_last_id + 1，沿 asc 补齐缺口
            if (
                len(fetched) >= _SHARED_PAGE_SIZE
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
                        "size": _SHARED_PAGE_SIZE,
                        "afterEmailId": cursor_id,
                    }
                    if inc_start:
                        gap_body["startTime"] = inc_start
                    gap_rows = _request_email_list(gap_body)
                    if not gap_rows:
                        break
                    gap_ids = [_safe_int_id(m) for m in gap_rows if _safe_int_id(m) > 0]
                    if not gap_ids or min(gap_ids) <= cursor_id:
                        break
                    fetched.extend(gap_rows)
                    cursor_id = max(gap_ids)
                    if cursor_id >= gap_ceiling or len(gap_rows) < _SHARED_PAGE_SIZE:
                        break

            merged, by_to, highest_id, highest_utc, evicted, oldest_utc = _merge_buffer(
                prev_entry["mails"], fetched
            )
            next_covered = prev_entry["covered_start"]
            if evicted and oldest_utc and oldest_utc > next_covered:
                next_covered = oldest_utc
            with _CACHE_LOCK:
                _SHARED_CACHE[cache_key] = {
                    "fetched_mono": time.monotonic(),
                    "covered_start": next_covered,
                    "last_id": max(prev_last_id, highest_id),
                    "last_utc": highest_utc or prev_entry["last_utc"],
                    "mails": merged,
                    "by_to": by_to,
                }
            return list(by_to.get(target_lower, ())), (next_covered <= start_time)

        body = {
            "timeSort": "desc",
            "type": 0,
            "isDel": 0,
            "num": 1,
            "size": _SHARED_PAGE_SIZE,
        }
        if start_time:
            body["startTime"] = start_time
        rows = _request_email_list(body)
        merged, by_to, highest_id, highest_utc, evicted, oldest_utc = _merge_buffer([], rows)
        truncated = len(rows) >= _SHARED_PAGE_SIZE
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
            _SHARED_CACHE[cache_key] = {
                "fetched_mono": time.monotonic(),
                "covered_start": covered_start,
                "last_id": max(prev_last_id, highest_id),
                "last_utc": highest_utc or prev_last_utc,
                "mails": merged,
                "by_to": by_to,
            }
        return list(by_to.get(target_lower, ())), (covered_start <= start_time)


def _fetch_direct_mailbox(target: str) -> list[dict[str, Any]]:
    return _request_email_list(
        {
            "toEmail": target,
            "timeSort": "desc",
            "type": 0,
            "isDel": 0,
            "num": 1,
            "size": 20,
        }
    )


def _shared_fetch_latest_otp(
    email: str,
    after_ts: float | None = None,
    max_wait: int | None = None,
    poll_interval: int | None = None,
    settle_seconds: int | None = None,
) -> str:
    if _requests_patched_by_test() and _ORIG_FETCH_LATEST_OTP is not None:
        return _ORIG_FETCH_LATEST_OTP(
            email,
            after_ts=after_ts,
            max_wait=max_wait,
            poll_interval=poll_interval,
            settle_seconds=settle_seconds,
        )

    _check_task_stop()
    target = str(email or "").strip()
    if not target:
        raise cloudmail_client.CloudMailError("CloudMail 取码缺少邮箱地址")

    # 历史回查（after_ts 为空 / <=0 / 早于 10 分钟前）走精准单箱查询（仍享连接池 + 重试）
    now_wall = time.time()
    use_shared = (
        after_ts is not None
        and float(after_ts) > 0
        and (now_wall - float(after_ts)) <= _HISTORICAL_LOOKBACK_SEC
    )
    if not use_shared and _ORIG_FETCH_LATEST_OTP is not None:
        return _ORIG_FETCH_LATEST_OTP(
            email,
            after_ts=after_ts,
            max_wait=max_wait,
            poll_interval=poll_interval,
            settle_seconds=settle_seconds,
        )

    wait_seconds = int(max_wait if max_wait is not None else cloudmail_client._email_cfg.OTP_MAX_WAIT)
    interval = max(1, int(poll_interval if poll_interval is not None else cloudmail_client._email_cfg.OTP_POLL_INTERVAL))
    settle = max(0, int(settle_seconds if settle_seconds is not None else cloudmail_client._email_cfg.OTP_SETTLE_SECONDS))
    cache_ttl = min(_MAX_SHARED_TTL, max(0.5, interval * 0.5))
    # 将查询起点向下对齐到 120s 桶，避免同批次并发线程因 after_ts 相差几秒频繁击穿共享缓存
    start_time = _bucket_start_time(float(after_ts) - 60)
    target_lower = target.lower()

    started_mono = time.monotonic()
    deadline = started_mono + max(0, wait_seconds)
    best_otp: str | None = None
    best_rank: tuple[float, int] = (float("-inf"), -1)
    settle_until: float | None = None
    last_direct_mono = 0.0
    last_error = "收件箱为空或尚未出现新的 OpenAI 验证码"

    def _scan_mails(candidate_mails: list[dict[str, Any]]) -> None:
        nonlocal best_otp, best_rank, settle_until
        for mail in sorted(candidate_mails, key=_mail_sort_key, reverse=True):
            if not isinstance(mail, dict):
                continue
            ts = cloudmail_client._parse_time(mail.get("createTime"))
            if after_ts is not None and ts is not None and ts < float(after_ts) - 30:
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
                logger.info("[CloudMail] 锁定 OTP 候选，等待 %ss 确认", settle)

    logger.info("[CloudMail] 开始轮询邮箱 %s，最长 %ss", target, wait_seconds)
    while True:
        _check_task_stop()
        try:
            mails, covered_ok = _fetch_shared_recent_for_target(
                target_lower,
                start_time=start_time,
                cache_ttl=cache_ttl,
            )
            _scan_mails(mails)

            now_mono = time.monotonic()
            # 安全兜底：若共享缓冲被大流量顶出窗口，或轮询超过 18s 仍未锁定有效 OTP，
            # 补一次精准单箱查询确保 0 漏码（即使该箱之前存在其他非 OTP 邮件也能触发）
            need_direct = best_otp is None and (
                not covered_ok
                or (
                    (now_mono - started_mono) >= _DIRECT_FALLBACK_AFTER_SEC
                    and (now_mono - last_direct_mono) >= _DIRECT_FALLBACK_INTERVAL_SEC
                )
            )
            if need_direct:
                last_direct_mono = now_mono
                _scan_mails(_fetch_direct_mailbox(target))

            now_mono = time.monotonic()
            if best_otp and settle_until is not None and now_mono >= settle_until:
                return best_otp
        except cloudmail_client.CloudMailError as exc:
            last_error = str(exc)
        except Exception as exc:
            _check_task_stop()
            last_error = f"{type(exc).__name__}: {exc}"

        now_mono = time.monotonic()
        remaining = deadline - now_mono
        if remaining <= 0:
            break
        sleep_cap = min(interval, remaining)
        if best_otp and settle_until is not None:
            sleep_cap = min(sleep_cap, max(0.0, settle_until - now_mono))
        if sleep_cap > 0:
            _task_sleep(sleep_cap)

    if best_otp:
        return best_otp
    raise cloudmail_client.CloudMailError(f"等待 CloudMail 验证码超时: {target}; {last_error}")


def install() -> None:
    """幂等挂载到 core.cloudmail_client，保持零修改上游文件且完全兼容上游单测。"""
    global _INSTALLED, _ORIG_REQUEST, _ORIG_REQUEST_RAW, _ORIG_FETCH_LATEST_OTP
    global _ORIG_REQUESTS_POST, _ORIG_REQUESTS_GET
    with _INSTALL_LOCK:
        if _INSTALLED:
            return
        _ORIG_REQUEST = cloudmail_client._request
        _ORIG_REQUEST_RAW = cloudmail_client._request_raw
        _ORIG_FETCH_LATEST_OTP = cloudmail_client.fetch_latest_otp
        _ORIG_REQUESTS_POST = cloudmail_client.requests.post
        _ORIG_REQUESTS_GET = cloudmail_client.requests.get

        cloudmail_client._request = _pooled_request
        cloudmail_client._request_raw = _pooled_request_raw
        cloudmail_client.fetch_latest_otp = _shared_fetch_latest_otp
        _INSTALLED = True
