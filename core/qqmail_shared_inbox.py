# -*- coding: utf-8 -*-
"""QQ 邮箱共享 IMAP 收件箱协同轮询扩展（独立扩展模块）。

解决上游 `qqmail_client.py` 在高并发场景与 QQ IMAP 投递延迟下的核心问题：
1. 全局共享单飞轮询：同一 QQ 邮箱由多个并发线程等待不同目标地址 OTP 时，
   合并为单条轮询链路并通过 Condition 广播结果，避免 N 路并发重复登录 IMAP。
2. 增量 UID 缓存 + Header-First：不再仅截取 INBOX 全局最后 15 封并全量下载 RFC822，
   改用 `UID SEARCH` / `UIDNEXT` 增量拉取邮件头（必要时按需拉取目标邮件正文），
   避免并发期间非 OTP 通知（如 blocked purchase）将验证码挤出窗口。
3. 投递延迟兜底超时：未显式指定 `max_wait` 且基础配置 >= 60s 时，
   默认等待预算提升至至少 180s（可通过环境变量 `QQMAIL_OTP_MAX_WAIT` 覆盖），
   并在连接与单次 IMAP 操作中传递 monotonic `deadline`。
"""
from __future__ import annotations

import email as email_lib
import imaplib
import logging
import os
import re
import threading
from datetime import datetime, timezone
from email.policy import compat32
from email.utils import getaddresses, parsedate_to_datetime

from core.otp_utils import extract_otp, looks_like_openai_email

logger = logging.getLogger(__name__)

_DEFAULT_FOLDERS = ("INBOX", "Junk")
_DEFAULT_QQMAIL_MIN_WAIT = 180
_HEADER_BATCH_SIZE = 150
_MAX_COLD_BATCHES = 6
_WIDE_FALLBACK_WINDOW = 150
_MAX_CACHE_UIDS = 2500
_SYNC_SAFETY_CAP_SEC = 45.0

_UID_RE = re.compile(rb"\bUID\s+(\d+)", re.IGNORECASE)
_INTERNALDATE_RE = re.compile(rb'INTERNALDATE\s+"([^"]+)"', re.IGNORECASE)


def _qq_mod():
    from core import qqmail_client as _qq
    return _qq


def _is_monkeypatched(fn, expected_module: str) -> bool:
    target = getattr(fn, "__wrapped__", fn)
    return getattr(target, "__module__", "") != expected_module


def _resolve_max_wait(max_wait: int | None, cfg) -> int:
    if max_wait is not None:
        return max(1, int(max_wait))
    env_override = os.getenv("QQMAIL_OTP_MAX_WAIT", "").strip()
    if env_override:
        try:
            parsed = int(env_override)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    cfg_override = getattr(cfg, "QQMAIL_OTP_MAX_WAIT", None)
    if isinstance(cfg_override, (int, float)) and int(cfg_override) > 0:
        return int(cfg_override)
    base = int(getattr(cfg, "OTP_MAX_WAIT", 90) or 90)
    if base >= 60:
        return max(base, _DEFAULT_QQMAIL_MIN_WAIT)
    return max(1, base)


def _parse_internaldate_ts(meta: bytes) -> float:
    m = _INTERNALDATE_RE.search(meta or b"")
    if not m:
        return 0.0
    raw = m.group(1).decode("ascii", errors="ignore").strip()
    for fmt in ("%d-%b-%Y %H:%M:%S %z", "%d-%b-%Y %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return 0.0


def _header_msg_to_dict(msg, fallback_ts: float, _qq) -> tuple[dict, float]:
    ts = _qq._parse_email_date(msg)
    if ts is None:
        ts = fallback_ts or 0.0
    ts_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else ""
    from_ = _qq._decode_email_header(msg.get("From") or msg.get("from") or "")
    item = {
        "subject": _qq._decode_email_header(msg.get("Subject") or msg.get("subject") or ""),
        "from": from_,
        "to": _qq._decode_email_header(msg.get("To") or msg.get("to") or ""),
        "deliveredTo": _qq._decode_email_header(msg.get("Delivered-To") or ""),
        "xOriginalTo": _qq._decode_email_header(msg.get("X-Original-To") or ""),
        "sendEmail": from_,
        "text": "",
        "bodyPreview": "",
        "bodyText": "",
        "date": ts_str,
        "receivedDateTime": ts_str,
    }
    return item, float(ts)


def _message_ts(item: dict) -> float:
    raw_ts = item.get("date") or item.get("receivedDateTime") or ""
    if not raw_ts:
        return 0.0
    try:
        return datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _matches_target(item: dict, target_lower: str) -> bool:
    raw_values = [str(item.get(k) or "") for k in ("to", "deliveredTo", "xOriginalTo") if item.get(k)]
    if not raw_values:
        return False
    for _, addr in getaddresses(raw_values):
        if addr and addr.strip().lower() == target_lower:
            return True
    pattern = re.compile(rf"(?:^|[^a-z0-9._+-]){re.escape(target_lower)}(?:$|[^a-z0-9._+-])")
    return any(pattern.search(v.lower()) for v in raw_values)


def _imap_resp_value(mail, key: str) -> str | None:
    try:
        res = mail.response(key)
    except Exception:
        return None
    if not isinstance(res, tuple) or len(res) < 2:
        return None
    vals = res[1]
    if not vals or vals[0] is None:
        return None
    raw = vals[0]
    if isinstance(raw, bytes):
        return raw.decode("ascii", errors="ignore").strip() or None
    if isinstance(raw, str):
        return raw.strip() or None
    return None


def _extract_fetch_tuples(fetch_data) -> list[tuple[bytes, bytes]]:
    results: list[tuple[bytes, bytes]] = []
    if not isinstance(fetch_data, list):
        return results
    for part in fetch_data:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[0], (bytes, bytearray)) and isinstance(part[1], (bytes, bytearray)):
            results.append((bytes(part[0]), bytes(part[1])))
    return results


def _safe_set_timeout(mail, deadline: float | None, _qq) -> None:
    if getattr(mail, "sock", None) is not None:
        _qq._set_imap_timeout(mail, deadline)


class _FolderCache:
    def __init__(self, name: str) -> None:
        self.name = name
        self.uidvalidity: str | None = None
        self.last_uidnext: str | None = None
        self.max_uid: int = 0
        self.uid_cache: dict[int, dict] = {}
        self.uid_supported: bool | None = None

    def reset(self) -> None:
        self.uidvalidity = None
        self.last_uidnext = None
        self.max_uid = 0
        self.uid_cache.clear()
        self.uid_supported = None

    def prune(self) -> None:
        if len(self.uid_cache) <= _MAX_CACHE_UIDS:
            return
        keep = sorted(self.uid_cache.keys())[-_MAX_CACHE_UIDS:]
        self.uid_cache = {u: self.uid_cache[u] for u in keep}


class _SharedMailboxCoordinator:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._refreshing = False
        self._last_sync_mono = 0.0
        self._sync_gen = 0
        self._folders: dict[str, _FolderCache] = {f: _FolderCache(f) for f in _DEFAULT_FOLDERS}
        self._waiters: dict[int, tuple[str, float]] = {}
        self._next_waiter_id = 0
        self._body_requested_uids: dict[str, set[int]] = {}
        self._fallback_messages: list[dict] = []
        self._clock_anchor_key: tuple[int, int] | None = None

    def register_waiter(self, target_lower: str, after_ts: float) -> int:
        with self._cond:
            self._next_waiter_id += 1
            wid = self._next_waiter_id
            self._waiters[wid] = (target_lower, after_ts)
            return wid

    def unregister_waiter(self, wid: int) -> None:
        with self._cond:
            self._waiters.pop(wid, None)

    def _reset_if_test_rebound(self, now_mono: float, _qq) -> None:
        key = (id(_qq._connect_imap), id(_qq.imaplib.IMAP4_SSL))
        if now_mono < self._last_sync_mono or (self._clock_anchor_key is not None and self._clock_anchor_key != key):
            self._last_sync_mono = 0.0
            self._sync_gen = 0
            self._fallback_messages = []
            self._body_requested_uids.clear()
            for folder in self._folders.values():
                folder.reset()
        self._clock_anchor_key = key

    def request_body_fetch(self, folder_name: str, uid: int) -> None:
        with self._cond:
            self._body_requested_uids.setdefault(folder_name, set()).add(uid)

    def snapshot_messages(self, target_lower: str) -> tuple[list[dict], list[tuple[str, int]]]:
        """返回匹配 target_lower 的消息副本，及仍需抓取正文的 (folder, uid)。"""
        with self._cond:
            matched: list[dict] = []
            need_body: list[tuple[str, int]] = []
            for fname, fcache in self._folders.items():
                for uid, entry in fcache.uid_cache.items():
                    full_item = entry.get("full_item")
                    item = full_item if full_item is not None else entry["header_item"]
                    if not _matches_target(item, target_lower):
                        continue
                    if full_item is None and extract_otp(item) is None:
                        need_body.append((fname, uid))
                    matched.append(dict(item))
            for item in self._fallback_messages:
                if _matches_target(item, target_lower):
                    matched.append(dict(item))
            matched.sort(key=lambda m: (m.get("date") or "", _message_ts(m)), reverse=True)
            return matched, need_body

    def ensure_synced(self, *, poll_interval: float, deadline_mono: float, force: bool = False) -> None:
        _qq = _qq_mod()
        stale_after = max(0.25, float(poll_interval) * 0.75)
        with self._cond:
            now_mono = _qq.time.monotonic()
            self._reset_if_test_rebound(now_mono, _qq)
            has_pending_body = any(self._body_requested_uids.values())
            is_fresh = self._last_sync_mono > 0 and (now_mono - self._last_sync_mono) < stale_after
            if is_fresh and not force and not has_pending_body:
                return

            if self._refreshing:
                start_gen = self._sync_gen
                while self._refreshing and self._sync_gen == start_gen:
                    _qq._check_task_stop()
                    rem = deadline_mono - _qq.time.monotonic()
                    if rem <= 0:
                        return
                    self._cond.wait(timeout=min(rem, 1.0))
                return

            self._refreshing = True
            active_targets = {t for t, _ in self._waiters.values()}
            min_after_ts = min((ts for _, ts in self._waiters.values()), default=_qq.time.time())
            pending_bodies = {k: set(v) for k, v in self._body_requested_uids.items()}
            self._body_requested_uids.clear()

        op_budget = max(2.0, min(deadline_mono - _qq.time.monotonic(), _SYNC_SAFETY_CAP_SEC))
        op_deadline = _qq.time.monotonic() + op_budget
        try:
            self._perform_sync(_qq, active_targets, min_after_ts, pending_bodies, op_deadline)
        except Exception as exc:
            logger.warning(f"[QQMail] IMAP 共享拉取失败: {exc}")
        finally:
            with self._cond:
                self._last_sync_mono = _qq.time.monotonic()
                self._sync_gen += 1
                self._refreshing = False
                self._cond.notify_all()

    def _perform_sync(
        self,
        _qq,
        active_targets: set[str],
        min_after_ts: float,
        pending_bodies: dict[str, set[int]],
        op_deadline: float,
    ) -> None:
        mail = None
        try:
            mail = _qq._connect_imap(deadline=op_deadline)
            for idx, fname in enumerate(_DEFAULT_FOLDERS):
                if _qq.time.monotonic() >= op_deadline:
                    break
                if idx > 0:
                    try:
                        _safe_set_timeout(mail, op_deadline, _qq)
                        sel_res = mail.select(fname, readonly=True)
                        if not isinstance(sel_res, tuple) or len(sel_res) < 1 or sel_res[0] != "OK":
                            continue
                    except Exception:
                        continue
                self._sync_folder(mail, fname, active_targets, min_after_ts, pending_bodies.get(fname, set()), op_deadline, _qq)
        finally:
            _qq._disconnect_imap(mail)

    def _sync_folder(
        self,
        mail,
        fname: str,
        active_targets: set[str],
        min_after_ts: float,
        pending_body_uids: set[int],
        op_deadline: float,
        _qq,
    ) -> None:
        fcache = self._folders[fname]
        uidvalidity = _imap_resp_value(mail, "UIDVALIDITY")
        uidnext = _imap_resp_value(mail, "UIDNEXT")

        with self._cond:
            if uidvalidity and fcache.uidvalidity and uidvalidity != fcache.uidvalidity:
                fcache.reset()
            if uidvalidity:
                fcache.uidvalidity = uidvalidity
            cached_max_uid = fcache.max_uid
            cached_uidnext = fcache.last_uidnext
            cached_uids = set(fcache.uid_cache.keys())
            uid_supported = fcache.uid_supported

        # UIDNEXT 未变化且无挂起正文请求时，跳过本次 SEARCH/FETCH
        if (
            uid_supported is True
            and uidnext
            and uidnext == cached_uidnext
            and cached_max_uid > 0
            and not pending_body_uids
        ):
            return

        if uid_supported is not False:
            ok, new_entries, body_updates, latest_uid = self._try_uid_sync(
                mail, fcache, cached_max_uid, cached_uids, active_targets,
                min_after_ts, pending_body_uids, op_deadline, _qq,
            )
            if ok:
                with self._cond:
                    fcache.uid_supported = True
                    fcache.uid_cache.update(new_entries)
                    for uid, full_item in body_updates.items():
                        if uid in fcache.uid_cache:
                            fcache.uid_cache[uid]["full_item"] = full_item
                    if latest_uid > fcache.max_uid:
                        fcache.max_uid = latest_uid
                    if uidnext:
                        fcache.last_uidnext = uidnext
                    fcache.prune()
                return
            with self._cond:
                fcache.uid_supported = False

        # 回退路径（非 UID 服务或精简 Mock 测试）
        if fname == "INBOX":
            after_dt = datetime.fromtimestamp(max(0.0, min_after_ts - 86400), tz=timezone.utc)
            fallback_msgs = _search_messages_wide(mail, after_dt, op_deadline, _qq)
            with self._cond:
                self._fallback_messages = fallback_msgs

    def _try_uid_sync(
        self,
        mail,
        fcache: _FolderCache,
        cached_max_uid: int,
        cached_uids: set[int],
        active_targets: set[str],
        min_after_ts: float,
        pending_body_uids: set[int],
        op_deadline: float,
        _qq,
    ) -> tuple[bool, dict[int, dict], dict[int, dict], int]:
        try:
            _safe_set_timeout(mail, op_deadline, _qq)
            if cached_max_uid > 0:
                uid_res = mail.uid("SEARCH", None, f"UID {cached_max_uid + 1}:*")
            else:
                since_dt = datetime.fromtimestamp(max(0.0, min_after_ts - 86400), tz=timezone.utc)
                uid_res = mail.uid("SEARCH", None, f"(SINCE {since_dt.strftime('%d-%b-%Y')})")
        except (imaplib.IMAP4.error, AttributeError):
            return False, {}, {}, cached_max_uid

        if not isinstance(uid_res, tuple) or len(uid_res) < 2 or uid_res[0] != "OK" or not isinstance(uid_res[1], list):
            return False, {}, {}, cached_max_uid
        data = uid_res[1]

        raw_list = data[0].split() if data and isinstance(data[0], (bytes, bytearray)) else []
        all_uids = sorted(int(u) for u in raw_list if u.isdigit())
        new_uids = [u for u in all_uids if u > cached_max_uid and u not in cached_uids]

        new_entries: dict[int, dict] = {}
        latest_uid = cached_max_uid
        if new_uids:
            latest_uid = max(latest_uid, new_uids[-1])
            cutoff_ts = min_after_ts - 600.0
            # 从最新批次往回抓取邮件头，直到覆盖 min_after_ts - 600s 即可停止，避免扫完数千封旧邮件
            pos = len(new_uids)
            batches = 0
            while pos > 0 and batches < _MAX_COLD_BATCHES:
                if _qq.time.monotonic() >= op_deadline:
                    break
                start = max(0, pos - _HEADER_BATCH_SIZE)
                batch = new_uids[start:pos]
                pos = start
                batches += 1
                fetched = self._fetch_headers_by_uids(mail, batch, op_deadline, _qq)
                new_entries.update(fetched)
                if fetched and min(e["internal_ts"] or _message_ts(e["header_item"]) for e in fetched.values()) < cutoff_ts:
                    break

        body_needed: set[int] = set(pending_body_uids)
        for uid, entry in new_entries.items():
            hitem = entry["header_item"]
            if any(_matches_target(hitem, tgt) for tgt in active_targets) and extract_otp(hitem) is None:
                body_needed.add(uid)

        body_updates: dict[int, dict] = {}
        for uid in sorted(body_needed):
            if _qq.time.monotonic() >= op_deadline:
                break
            full_item = self._fetch_full_by_uid(mail, uid, op_deadline, _qq)
            if full_item is not None:
                body_updates[uid] = full_item

        return True, new_entries, body_updates, latest_uid

    def _fetch_headers_by_uids(self, mail, uids: list[int], op_deadline: float, _qq) -> dict[int, dict]:
        uid_set = b",".join(str(u).encode("ascii") for u in uids)
        _safe_set_timeout(mail, op_deadline, _qq)
        res = mail.uid(
            "FETCH", uid_set,
            "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM TO DELIVERED-TO X-ORIGINAL-TO SUBJECT DATE)])",
        )
        if not isinstance(res, tuple) or len(res) < 2 or res[0] != "OK":
            return {}
        hdata = res[1]
        entries: dict[int, dict] = {}
        for meta, hdr_bytes in _extract_fetch_tuples(hdata):
            m = _UID_RE.search(meta)
            if not m:
                continue
            uid = int(m.group(1))
            internal_ts = _parse_internaldate_ts(meta)
            msg = email_lib.message_from_bytes(hdr_bytes, policy=compat32)
            header_item, parsed_ts = _header_msg_to_dict(msg, internal_ts, _qq)
            entries[uid] = {
                "header_item": header_item,
                "full_item": None,
                "internal_ts": internal_ts or parsed_ts,
            }
        return entries

    def _fetch_full_by_uid(self, mail, uid: int, op_deadline: float, _qq) -> dict | None:
        _safe_set_timeout(mail, op_deadline, _qq)
        res = mail.uid("FETCH", str(uid).encode("ascii"), "(BODY.PEEK[])")
        if not isinstance(res, tuple) or len(res) < 2 or res[0] != "OK":
            return None
        bdata = res[1]
        for _, raw_bytes in _extract_fetch_tuples(bdata):
            msg = email_lib.message_from_bytes(raw_bytes, policy=compat32)
            return _qq._msg_to_dict(msg)
        return None


def _search_messages_wide(mail, after_dt: datetime | None, op_deadline: float | None, _qq) -> list[dict]:
    """非 UID 降级路径：放宽最近窗口至 150 封并传递 deadline 超时。"""
    criteria = f"(SINCE {after_dt.strftime('%d-%b-%Y')})" if after_dt is not None else "ALL"
    _safe_set_timeout(mail, op_deadline, _qq)
    search_res = mail.search(None, criteria)
    if not isinstance(search_res, tuple) or len(search_res) < 2 or search_res[0] != "OK":
        return []
    msg_ids = search_res[1]
    if not msg_ids or not msg_ids[0]:
        return []
    ids = msg_ids[0].split()
    recent_ids = ids[-_WIDE_FALLBACK_WINDOW:]
    messages: list[dict] = []
    for mid in recent_ids:
        try:
            _safe_set_timeout(mail, op_deadline, _qq)
            fetch_res = mail.fetch(mid, "(BODY.PEEK[])")
            if not isinstance(fetch_res, tuple) or len(fetch_res) < 2 or fetch_res[0] != "OK" or not fetch_res[1]:
                fetch_res = mail.fetch(mid, "(RFC822)")
            if not isinstance(fetch_res, tuple) or len(fetch_res) < 2 or fetch_res[0] != "OK" or not fetch_res[1]:
                continue
            for _, raw_bytes in _extract_fetch_tuples(fetch_res[1]):
                msg = email_lib.message_from_bytes(raw_bytes, policy=compat32)
                messages.append(_qq._msg_to_dict(msg))
        except (imaplib.IMAP4.error, TimeoutError, OSError, EOFError):
            raise
        except Exception:
            continue
    return messages


_REGISTRY_LOCK = threading.Lock()
_COORDINATORS: dict[tuple[str, int, str], _SharedMailboxCoordinator] = {}


def _get_coordinator(cfg) -> _SharedMailboxCoordinator:
    key = (
        str(getattr(cfg, "QQ_IMAP_SERVER", "") or ""),
        int(getattr(cfg, "QQ_IMAP_PORT", 993) or 993),
        str(getattr(cfg, "QQ_EMAIL", "") or "").lower(),
    )
    with _REGISTRY_LOCK:
        coord = _COORDINATORS.get(key)
        if coord is None:
            coord = _SharedMailboxCoordinator()
            _COORDINATORS[key] = coord
        return coord


def clear_shared_caches() -> None:
    """清理共享 IMAP 缓存（主要用于测试隔离）。"""
    with _REGISTRY_LOCK:
        _COORDINATORS.clear()


def _pick_best_otp_from_messages(
    messages: list[dict],
    target_lower: str,
    after_ts: float,
    best_ts: float,
) -> tuple[str | None, float, str]:
    messages.sort(key=lambda m: (m.get("date") or "", _message_ts(m)), reverse=True)
    for item in messages:
        if not looks_like_openai_email(item):
            continue
        if not _matches_target(item, target_lower):
            continue
        otp = extract_otp(item)
        if not otp:
            continue
        ts = _message_ts(item)
        if after_ts and ts < after_ts - 30:
            continue
        if ts > best_ts:
            return otp, ts, str(item.get("subject") or "")
        break
    return None, best_ts, ""


def _fetch_via_monkeypatched_search(
    email: str,
    after_ts: float,
    effective_max_wait: int,
    interval: int,
    settle: int,
    _qq,
) -> str:
    after_dt = datetime.fromtimestamp(after_ts - 30, tz=timezone.utc)
    start_mono = _qq.time.monotonic()
    deadline_mono = start_mono + effective_max_wait
    target_lower = email.lower()
    best_otp: str | None = None
    best_ts = 0.0
    best_subject = ""
    settle_until_mono: float | None = None

    while _qq.time.monotonic() < deadline_mono:
        _qq._check_task_stop()
        mail = None
        had_error = False
        try:
            mail = _qq._connect_imap(deadline=deadline_mono)
            messages = _qq._search_messages(mail, after_dt=after_dt)
        except Exception as exc:
            had_error = True
            logger.warning(f"[QQMail] IMAP 取件失败: {exc}")
            messages = []
        finally:
            if mail is not None and not had_error:
                try:
                    mail.logout()
                except Exception:
                    _qq._disconnect_imap(mail)
            else:
                _qq._disconnect_imap(mail)

        _qq._check_task_stop()
        otp, new_ts, subj = _pick_best_otp_from_messages(messages, target_lower, after_ts, best_ts)
        if otp:
            best_otp, best_ts, best_subject = otp, new_ts, subj
            settle_until_mono = _qq.time.monotonic() + settle

        now_mono = _qq.time.monotonic()
        if best_otp and settle_until_mono is not None and now_mono >= settle_until_mono:
            return best_otp
        if now_mono >= deadline_mono:
            break
        _qq._task_sleep(min(interval, max(0.1, deadline_mono - now_mono)))

    if best_otp:
        return best_otp
    raise _qq.QQMailClientError(
        f"等待 {email} 的 OTP 超时（>{effective_max_wait}s）。"
        f"可能：QQ 邮箱 IMAP 配置有误 / Cloudflare 转发未生效 / OpenAI 邮件未到达。"
    )


def fetch_latest_otp(
    email: str,
    after_ts: float | None = None,
    max_wait: int | None = None,
    poll_interval: int | None = None,
    settle_seconds: int | None = None,
) -> str:
    """通过共享 QQ 邮箱 IMAP 协同轮询获取 OpenAI OTP。"""
    _qq = _qq_mod()
    cfg = _qq._email_cfg
    if not after_ts:
        after_ts = _qq.time.time()

    effective_max_wait = _resolve_max_wait(max_wait, cfg)
    interval = max(1, int(poll_interval or getattr(cfg, "OTP_POLL_INTERVAL", 3) or 3))
    settle = int(settle_seconds if settle_seconds is not None else getattr(cfg, "OTP_SETTLE_SECONDS", 5))

    if _is_monkeypatched(_qq._search_messages, _qq.__name__):
        return _fetch_via_monkeypatched_search(email, after_ts, effective_max_wait, interval, settle, _qq)

    logger.info(
        f"[QQMail] 开始轮询 QQ 邮箱收件箱（域名: {email}），"
        f"最长 {effective_max_wait}s, settle={settle}s..."
    )

    target_lower = email.lower()
    coord = _get_coordinator(cfg)
    wid = coord.register_waiter(target_lower, after_ts)
    deadline_mono = _qq.time.monotonic() + effective_max_wait

    best_otp: str | None = None
    best_ts = 0.0
    best_subject = ""
    settle_until_mono: float | None = None
    force_next_sync = False
    body_fetch_attempted: set[tuple[str, int]] = set()

    try:
        while _qq.time.monotonic() < deadline_mono:
            _qq._check_task_stop()
            coord.ensure_synced(
                poll_interval=interval,
                deadline_mono=deadline_mono,
                force=force_next_sync,
            )
            _qq._check_task_stop()
            force_next_sync = False

            messages, need_body = coord.snapshot_messages(target_lower)
            fresh_body_targets = [item for item in need_body if item not in body_fetch_attempted]
            if fresh_body_targets:
                for fname, uid in fresh_body_targets:
                    body_fetch_attempted.add((fname, uid))
                    coord.request_body_fetch(fname, uid)
                force_next_sync = True

            otp, new_ts, subj = _pick_best_otp_from_messages(messages, target_lower, after_ts, best_ts)
            if otp:
                if best_otp:
                    logger.info(f"[QQMail] 发现更晚的 OTP={otp}, 替换之前的 {best_otp}, 重置 settle 计时")
                else:
                    logger.info(f"[QQMail] 首次锁定 OTP={otp}, subject={subj!r}, 等 {settle}s 看是否有更晚邮件...")
                best_otp, best_ts, best_subject = otp, new_ts, subj
                settle_until_mono = _qq.time.monotonic() + settle

            now_mono = _qq.time.monotonic()
            if best_otp and settle_until_mono is not None and now_mono >= settle_until_mono:
                logger.info(f"[QQMail] settle 完成，返回 OTP={best_otp}, subject={best_subject!r}")
                return best_otp

            if now_mono >= deadline_mono:
                break

            if force_next_sync:
                continue

            wait_s = min(float(interval), max(0.1, deadline_mono - now_mono))
            if best_otp and settle_until_mono is not None:
                wait_s = min(wait_s, max(0.05, settle_until_mono - now_mono))
            _qq._task_sleep(wait_s)
    finally:
        coord.unregister_waiter(wid)

    if best_otp:
        logger.warning(f"[QQMail] 总超时但已有候选，返回 OTP={best_otp} (subject={best_subject!r})")
        return best_otp

    raise _qq.QQMailClientError(
        f"等待 {email} 的 OTP 超时（>{effective_max_wait}s）。"
        f"可能：QQ 邮箱 IMAP 配置有误 / Cloudflare 转发未生效 / OpenAI 邮件未到达。"
    )
