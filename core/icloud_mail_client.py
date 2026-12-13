# -*- coding: utf-8 -*-
"""iCloud 邮箱来源：母邮箱转发到 QQ 邮箱，复用 QQ IMAP 收码。

iCloud 转发后 To 头只剩母邮箱（不带 +后缀），但发件方的 VERP 退信地址
（Sender / X-QQ-CSender / smtp.mailfrom）会带上完整收件人，例如
``bounces+20216706-738d-foo.bar+kj59aaf=icloud.com``。plus 模式靠它区分
同一母邮箱下并行注册的验证码。
"""
from __future__ import annotations

import email as email_lib
import itertools
import logging
import random
import re
import string
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timezone

from config import email as _email_cfg
from config import icloud as cfg
from core import db
from core.otp_utils import extract_otp, looks_like_openai_email
from core.qqmail_client import (
    _connect_imap, _decode_email_header, _disconnect_imap, _msg_to_dict,
    _parse_email_date, _set_imap_timeout,
)

logger = logging.getLogger(__name__)

_TABLE = "icloud_email_usage"
_FIXED_ALIAS_TABLE = "icloud_fixed_aliases"
_ROUND_ROBIN = itertools.count(random.randrange(1000))
# 仅保护本进程内的工作线程；领取和状态回写均在 db._LOCK 下核对。
_CLAIMS: dict[str, object] = {}
_CLAIM_CONTEXT = threading.local()
_RECIPIENT_HEADERS = ("To", "Sender", "X-QQ-CSender", "Return-Path", "Authentication-Results", "Received-SPF")
_RECENT_MESSAGES = 40
# QQ 会把部分 iCloud 转发的 OpenAI 邮件判为垃圾邮件（IMAP 目录名 Junk）。
_FOLDERS = ("INBOX", "Junk")


class ICloudMailError(RuntimeError):
    pass


def _conn():
    conn = db._sqlite_conn()
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {_TABLE} (email TEXT PRIMARY KEY COLLATE NOCASE, "
        "base TEXT, status TEXT, note TEXT, updated_at TEXT)"
    )
    return conn


def _bases() -> list[str]:
    out = []
    for raw in cfg.ICLOUD_EMAILS or []:
        local, _, domain = str(raw or "").strip().lower().partition("@")
        addr = f"{local.split('+', 1)[0]}@{domain}"  # 母邮箱不带 +后缀
        if local and domain and addr not in out:
            out.append(addr)
    if not out:
        raise ICloudMailError("ICLOUD_EMAILS 为空，请在 配置 → 邮箱 / OTP 填写 iCloud 母邮箱（每行一个）")
    return out


def _record(conn, email: str, base: str, status: str, note: str | None = None) -> None:
    conn.execute(
        f"INSERT INTO {_TABLE}(email, base, status, note, updated_at) VALUES(?,?,?,?,?) "
        "ON CONFLICT(email) DO UPDATE SET base=excluded.base, status=excluded.status, "
        "note=excluded.note, updated_at=excluded.updated_at",
        (email, base, status, note, datetime.now().isoformat(timespec="microseconds")),
    )


def _base_of(email: str) -> str:
    local, _, domain = str(email or "").strip().lower().partition("@")
    if not local or not domain:
        return str(email or "").strip().lower()
    return f"{local.split('+', 1)[0]}@{domain}"


def _plus_base(email: str) -> str | None:
    local, _, domain = str(email or "").strip().lower().partition("@")
    base, plus, suffix = local.partition("+")
    return f"{base}@{domain}" if base and plus and suffix and domain else None


def _table_exists(conn, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table_name,),
        ).fetchone()
        is not None
    )


def _account_exists(conn, email: str) -> bool:
    if not _table_exists(conn, "accounts"):
        return False
    return (
        conn.execute(
            "SELECT 1 FROM accounts WHERE account_email_lower(email)=? LIMIT 1",
            (str(email or "").strip().lower(),),
        ).fetchone()
        is not None
    )


def _has_active_registration_job(conn, email: str) -> bool:
    if not _table_exists(conn, "registration_jobs"):
        return False
    return (
        conn.execute(
            "SELECT 1 FROM registration_jobs "
            "WHERE status IN ('pending', 'running', 'stopping') "
            "  AND email = ? COLLATE NOCASE LIMIT 1",
            (str(email or "").strip(),),
        ).fetchone()
        is not None
    )


def _thread_claims() -> dict[str, object]:
    # 复用已有任务 ID，避免线程池的新任务继承旧领取；CLI 不主动加载任务服务。
    service = sys.modules.get("core.registration_service")
    job_id = getattr(getattr(service, "_THREAD_CTX", None), "job_id", None)
    if not hasattr(_CLAIM_CONTEXT, "claims") or getattr(_CLAIM_CONTEXT, "job_id", None) != job_id:
        _CLAIM_CONTEXT.job_id = job_id
        _CLAIM_CONTEXT.claims = {}
    return _CLAIM_CONTEXT.claims


def _remember_claim(email: str) -> None:
    key = str(email or "").strip().lower()
    if key:
        _thread_claims()[key] = _CLAIMS[key] = object()


def _can_release_claim(email: str) -> bool:
    # 回收后保留标识：同一任务仍可追加停用；重新领取会换标识，拒绝旧任务回写。
    # 没有本线程领取记录的调用方保留原来的回收行为，只拦截明确过期的领取。
    key = str(email or "").strip().lower()
    current = _CLAIMS.get(key)
    claimed = _thread_claims().get(key)
    if current is None or claimed is None or claimed is current:
        return True
    logger.info("[iCloud] 忽略旧领取的状态回写: %s", email)
    return False


def pick_email() -> str:
    mode = cfg.normalize_icloud_mode(cfg.ICLOUD_MODE)
    if mode not in ("plus", "split_once"):
        raise ICloudMailError(f"ICLOUD_MODE={mode!r} 无效，可选 plus / split_once")
    bases = _bases()
    with db._LOCK:
        if mode == "split_once":
            db._ensure_sqlite()
        with closing(_conn()) as conn, conn:
            if mode == "split_once":
                # Python 锁只保护当前进程；数据库事务覆盖检查与领取，避免多进程重复领取或二次分裂。
                conn.execute("BEGIN IMMEDIATE")
                # 独立保存映射，回收只改 usage 状态；重试、重启、切模式和改后缀长度都不换后缀。
                conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {_FIXED_ALIAS_TABLE} ("
                    "base TEXT PRIMARY KEY COLLATE NOCASE, email TEXT UNIQUE COLLATE NOCASE NOT NULL)"
                )
                aliases = {
                    str(base).strip().lower(): str(alias).strip().lower()
                    for base, alias in conn.execute(f"SELECT base, email FROM {_FIXED_ALIAS_TABLE}")
                }
                usage_rows = conn.execute(
                    f"SELECT email, status, updated_at, rowid FROM {_TABLE}"
                ).fetchall()
                taken_emails = {
                    str(r[0]).strip().lower()
                    for r in usage_rows
                    if str(r[1] or "").strip().lower() != "available"
                }
                account_plus_emails = (
                    [
                        str(r[0]).strip().lower()
                        for r in conn.execute("SELECT email FROM accounts WHERE instr(email, '+') > 0")
                    ]
                    if _table_exists(conn, "accounts")
                    else []
                )
                # 同一母邮箱已有任意已消费或已落库的 +后缀，即不再分裂第 2 个子邮箱。
                taken_plus_bases = {
                    plus_base
                    for addr in itertools.chain(taken_emails, account_plus_emails)
                    if (plus_base := _plus_base(addr)) is not None
                }

                base_set = set(bases)
                fixed_alias_to_base = {aliases[b]: b for b in bases if b in aliases}

                # 1) 优先复用当前配置中已回收为 available 的槽位（裸邮箱或对应固定子邮箱）。
                available_rows = sorted(
                    (r for r in usage_rows if str(r[1] or "").strip().lower() == "available"),
                    key=lambda r: (str(r[2] or ""), int(r[3])),
                )
                for row in available_rows:
                    addr = str(row[0]).strip().lower()
                    if addr in base_set:
                        owner_base = addr
                    elif addr in fixed_alias_to_base:
                        owner_base = fixed_alias_to_base[addr]
                    else:
                        continue

                    if _account_exists(conn, addr):
                        _record(conn, addr, owner_base, "used", note="已存在本地账号，跳过复用")
                        taken_emails.add(addr)
                        if addr != owner_base:
                            taken_plus_bases.add(owner_base)
                        continue
                    if addr != owner_base and owner_base in taken_plus_bases:
                        continue
                    if _has_active_registration_job(conn, addr):
                        continue
                    _record(conn, addr, owner_base, "used")
                    _remember_claim(addr)
                    logger.info("[iCloud] 复用回收邮箱: %s", addr)
                    return addr

                # 2) 按母邮箱顺序逐个用满两次：先领裸母邮箱（第 1 次），紧接着立刻分裂唯一固定 +后缀（第 2 次）；
                #    分裂与裸邮箱是否注册成功无关，每个母邮箱严格最多 2 次（裸 1 次 + 固定分裂 1 次）。
                for base in bases:
                    if (
                        base not in taken_emails
                        and not _account_exists(conn, base)
                        and not _has_active_registration_job(conn, base)
                    ):
                        _record(conn, base, base, "used")
                        _remember_claim(base)
                        logger.info("[iCloud] 领取母邮箱: %s", base)
                        return base

                    if base in taken_plus_bases:
                        continue
                    addr = aliases.get(base)
                    if addr is None:
                        addr = _new_plus_email(conn, base, check_account=True)
                        conn.execute(f"INSERT INTO {_FIXED_ALIAS_TABLE}(base, email) VALUES(?,?)", (base, addr))
                    elif _account_exists(conn, addr) or _has_active_registration_job(conn, addr):
                        continue
                    _record(conn, addr, base, "used")
                    _remember_claim(addr)
                    logger.info("[iCloud] 母邮箱分裂复用（+后缀）: %s -> %s", base, addr)
                    return addr

                raise ICloudMailError(
                    f"ICLOUD_EMAILS 中 {len(bases)} 个邮箱（含各一次分裂）均已使用，请补充或切换 plus 模式"
                )

            base = bases[next(_ROUND_ROBIN) % len(bases)]
            addr = _new_plus_email(conn, base)
            _record(conn, addr, base, "used")
            _remember_claim(addr)
            logger.info("[iCloud] 生成子邮箱: %s", addr)
            return addr


def _new_plus_email(conn, base: str, *, check_account: bool = False) -> str:
    length = max(4, min(16, int(cfg.ICLOUD_PLUS_LENGTH or 7)))
    local, domain = base.split("@", 1)
    for _ in range(20):
        suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=length))
        addr = f"{local}+{suffix}@{domain}"
        if conn.execute(f"SELECT 1 FROM {_TABLE} WHERE email=?", (addr,)).fetchone() is None:
            if not check_account or not _account_exists(conn, addr):
                return addr
    raise ICloudMailError("生成 iCloud 子邮箱失败：随机后缀连续冲突")


def is_known_email(email: str) -> bool:
    try:
        with closing(_conn()) as conn:
            return conn.execute(f"SELECT 1 FROM {_TABLE} WHERE email=?", (str(email or "").strip(),)).fetchone() is not None
    except Exception:
        return False


def release_email(email: str, status: str = "available", note: str | None = None) -> None:
    email = str(email or "").strip().lower()
    if not email:
        return
    normalized_status = str(status or "available").strip().lower() or "available"
    with db._LOCK, closing(_conn()) as conn, conn:
        if not _can_release_claim(email):
            return
        if normalized_status == "available" and _account_exists(conn, email):
            logger.info("[iCloud] 邮箱已生成本地账号，跳过回收为 available: %s", email)
            return
        row = conn.execute(f"SELECT base FROM {_TABLE} WHERE email=?", (email,)).fetchone()
        existing_base = str(row[0] or "").strip().lower() if row else ""
        base_addr = existing_base if "@" in existing_base else _base_of(email)
        _record(conn, email, base_addr, normalized_status, note)


def release_email_if_unconsumed(email: str, note: str | None = None) -> bool:
    """任务兜底只回收未落库且仍为 used 的领取，保留已判废状态及固定后缀。"""
    email = str(email or "").strip().lower()
    if not email:
        return False
    with db._LOCK, closing(_conn()) as conn, conn:
        if not _can_release_claim(email):
            return False
        if _account_exists(conn, email):
            return False
        changed = conn.execute(
            f"UPDATE {_TABLE} SET status='available', note=?, updated_at=? WHERE email=? AND status='used'",
            (note, datetime.now().isoformat(timespec="microseconds"), email),
        )
        return changed.rowcount > 0


def is_addressed_to(header_text: str, to_text: str, email: str) -> bool:
    """判断邮件是否发给 email。header_text 为收件相关头拼接，to_text 为 To 头。"""
    flat = re.sub(r"\s+", "", str(header_text or "")).lower()
    local, _, domain = str(email or "").strip().lower().partition("@")
    verp = re.compile(r"(?<![a-z0-9._+])" + re.escape(local) + "=" + re.escape(domain))
    if verp.search(flat):
        return True
    if "+" in local:
        # 子邮箱只认退信地址；To 头只有母邮箱，按 To 匹配会和同母邮箱的并行任务串码。
        return False
    # direct：To 是母邮箱，但若退信地址显示是某个 +子邮箱，就属于 plus 任务。
    return f"{local}@{domain}" in str(to_text or "").lower() and f"{local}+" not in flat


def _recent_headers(
    mail, after_dt: datetime, deadline: float | None = None,
) -> list[tuple[bytes, email_lib.message.Message]]:
    _set_imap_timeout(mail, deadline)
    status, data = mail.search(None, f"(SINCE {after_dt.strftime('%d-%b-%Y')})")
    ids = (data[0].split() if status == "OK" and data and data[0] else [])[-_RECENT_MESSAGES:]
    if not ids:
        return []
    _set_imap_timeout(mail, deadline)
    status, data = mail.fetch(b",".join(ids), "(BODY.PEEK[HEADER])")
    out = []
    for part in data or []:
        if isinstance(part, tuple) and len(part) == 2:
            mid = part[0].split()[0]
            out.append((mid, email_lib.message_from_bytes(part[1])))
    return out


def _latest_otp_in_folder(
    mail, email: str, after_ts: float, after_dt: datetime,
    deadline: float | None = None,
) -> tuple[str, float, str] | None:
    """当前已选目录里发给 email 的最新 OpenAI 验证码：(otp, ts, subject)。"""
    for mid, head in sorted(_recent_headers(mail, after_dt, deadline), key=lambda x: _parse_email_date(x[1]) or 0, reverse=True):
        ts = _parse_email_date(head) or 0.0
        if ts and ts < after_ts - 30:
            continue
        header_text = " ".join(_decode_email_header(v) for k in _RECIPIENT_HEADERS for v in (head.get_all(k) or []))
        if not is_addressed_to(header_text, _decode_email_header(head.get("To") or ""), email):
            continue
        _set_imap_timeout(mail, deadline)
        status, data = mail.fetch(mid, "(BODY.PEEK[])")
        if status != "OK" or not data or not isinstance(data[0], tuple):
            continue
        item = _msg_to_dict(email_lib.message_from_bytes(data[0][1]))
        otp = extract_otp(item) if looks_like_openai_email(item) else None
        if otp:
            return otp, ts, str(item.get("subject") or "")
    return None


def fetch_latest_otp(
    email: str,
    after_ts: float | None = None,
    max_wait: int | None = None,
    poll_interval: int | None = None,
    settle_seconds: int | None = None,
) -> str:
    backend = cfg.normalize_icloud_inbox_backend(getattr(cfg, "ICLOUD_INBOX_BACKEND", "qq"))
    if backend == "cloudmail":
        from core.icloud_cloudmail_ext import fetch_latest_otp as _fetch_via_cloudmail
        return _fetch_via_cloudmail(
            email,
            after_ts=after_ts,
            max_wait=max_wait,
            poll_interval=poll_interval,
            settle_seconds=settle_seconds,
        )
    if backend != "qq":
        raise ICloudMailError(f"ICLOUD_INBOX_BACKEND={backend!r} 无效，可选 qq / cloudmail")
    after_ts = float(after_ts or time.time())
    if max_wait is None:
        max_wait = max(int(_email_cfg.OTP_MAX_WAIT), int(getattr(cfg, "ICLOUD_OTP_MAX_WAIT", 0) or 0))
    max_wait = int(max_wait)
    interval = max(1, int(poll_interval if poll_interval is not None else _email_cfg.OTP_POLL_INTERVAL))
    settle = int(settle_seconds if settle_seconds is not None else _email_cfg.OTP_SETTLE_SECONDS)
    after_dt = datetime.fromtimestamp(after_ts - 30, tz=timezone.utc)
    deadline = time.monotonic() + max_wait
    best_otp, best_ts, settle_until = None, 0.0, None
    logger.info("[iCloud] 经 QQ 邮箱轮询验证码：%s，最长 %ss", email, max_wait)

    while time.monotonic() < deadline:
        mail = None
        try:
            mail = _connect_imap(deadline=deadline)  # 已 select INBOX
            for folder in _FOLDERS:
                if folder != "INBOX":
                    _set_imap_timeout(mail, deadline)
                    if mail.select(folder, readonly=True)[0] != "OK":
                        continue
                found = _latest_otp_in_folder(mail, email, after_ts, after_dt, deadline)
                if found and found[1] > best_ts:
                    otp, ts, subject = found
                    if otp != best_otp:
                        logger.info("[iCloud] 锁定验证码 %s（%s，subject=%r），等待 %ss settle", otp, folder, subject, settle)
                        best_otp, settle_until = otp, time.monotonic() + settle
                    best_ts = ts
        except Exception as exc:
            logger.warning("[iCloud] QQ 邮箱取件失败：%s: %s", type(exc).__name__, exc)
        finally:
            _disconnect_imap(mail)
        now = time.monotonic()
        if best_otp and now >= (settle_until or 0):
            return best_otp
        remaining = deadline - now
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining, (settle_until or deadline) - now))

    if best_otp:
        return best_otp
    raise ICloudMailError(f"等待 iCloud 验证码超时（{max_wait}s）：{email}")
