# -*- coding: utf-8 -*-
"""Cloud Mail 多语言 ChatGPT Plus 订阅确认邮件增量识别与本地缓存扩展模块。

遵循 AGENTS.md：独立扩展模块与独立 SQLite 表，零改动 Cloud Mail 与上游核心模块。

核心特性：
1. 跨语言 100% 精准识别（英语/日语/阿拉伯语/韩语/西语/葡语/法语/瑞典语/马来语等全语种）：
   - 元特征初筛：发件人 `noreply@tm.openai.com`（含 Apple iCloud HME 改写）+ `mandrillapp.com` 通道
     + 主题 `^ChatGPT\\s*[-–—:：]\\s*`（排除 OTP 6 位验证码、`[C-xxx]` 封号邮件、`[Task Update]`）；
   - 正文硬核验（语言无关）：固定英文商品行 `ChatGPT Plus Subscription` + Stripe 订阅单号 `sub_...`
     + 订阅管理链接中的 `account_id=<UUID>`。
2. 完美解决 iCloud `+后缀` 子邮箱匹配问题：
   - Mandrill 邮件无 SendGrid/Mailgun VERP，iCloud 转发会剥离 `+后缀`；
   - 借助正文 `account_id=<UUID>` 与本地 `accounts.payload.account_id`（及 JWT 兜底）一对一精准绑定。
3. 零改动 Cloud Mail，同时兼容旧版（`startTime` + 内联正文）与新版 `6349513`（`afterEmailId` + `includeBody=false`）：
   - 旧版 Worker 一次增量请求即含正文，零二次请求；
   - 新版 Worker 先用 `afterEmailId` + `includeBody=false` 零流量初筛，再仅对极少数候选邮件按 `toEmail` + `afterEmailId` 精准单封拉正文；
   - 全局单飞同步 + 本地短冷却 + SQLite 持久缓存，多账号并发等待共享同一次增量同步，极省 CF D1 免费额度。
"""
from __future__ import annotations

from contextlib import closing, nullcontext
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable

from config import email as email_cfg
from core import ban_monitor_ext
from core import cloudmail_client

logger = logging.getLogger(__name__)

db: Any = None
_SCHEMA_PATH: Path | None = None
_SYNC_LOCK = threading.Lock()
_LAST_SYNC_MONO = 0.0

# 同步节流与窗口保护（单元测试可覆写）
SYNC_MIN_COOLDOWN_SEC = 3.0
MAX_BACKFILL_AGE_SEC = 48 * 3600
EMAIL_MATCH_CLOCK_SKEW_SEC = 180
_MAX_PAGES_PER_SYNC = 20

_OPENAI_NOREPLY_DIRECT_RE = re.compile(r"^noreply@(?:[a-z0-9-]+\.)*openai\.com$", re.IGNORECASE)
_OPENAI_NOREPLY_HME_RE = re.compile(r"^noreply_at_[a-z0-9_]*openai_com_[^@]+@icloud\.com$", re.IGNORECASE)
_OPENAI_NOREPLY_HDR_RE = re.compile(
    r"(?:\bs=noreply@(?:[a-z0-9-]+\.)*openai\.com\b|header\.i=noreply@(?:[a-z0-9-]+\.)*openai\.com\b)",
    re.IGNORECASE,
)
_PLAN_SUBJECT_RE = re.compile(r"^chatgpt\s*[-–—:：]\s*\S", re.IGNORECASE)
_NEGATIVE_PLAN_SUBJECT_RE = re.compile(
    r"(?:\b(?:cancel[a-z\u00c0-\u024f]*|refund[a-z]*|declined?|failed|payment\s+issue|past\s+due|expired?|suspend[a-z\u00c0-\u024f]*|deactivat[a-z]*|terminat[a-z]*|ended|reembols[a-z\u00c0-\u024f]*|annul[a-z\u00c0-\u024f]*|rembours[a-z\u00c0-\u024f]*|stornier[a-z\u00c0-\u024f]*|r[uü]ckerstatt[a-z\u00c0-\u024f]*)\b"
    r"|取消|退款|失败|过期|停用|封禁|キャンセル|返金|취소|환불|إلغاء|استرداد)",
    re.IGNORECASE,
)
_OTP_SIX_DIGIT_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
_CASE_ID_RE = re.compile(r"\[C-[A-Za-z0-9_-]{4,}\]", re.IGNORECASE)
_PLUS_SUB_TEXT_RE = re.compile(r"chatgpt\s+plus\s+subscription", re.IGNORECASE)
_STRIPE_SUB_ID_RE = re.compile(r"\b(sub_[A-Za-z0-9]{8,})\b")
_ACCOUNT_UUID_RE = re.compile(
    r"chatgpt\.com(?:\\?/|%2F)account(?:\\?/|%2F)subscription(?:\?|%3F)[^\s\"'<>\\]*?"
    r"account_id(?:=|%3D)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)
_PAYMENT_METHOD_RE = re.compile(
    r"\b(UPI|PIX|iDEAL|PayPal|Apple Pay|Google Pay|Link|SEPA|Card)\b",
    re.IGNORECASE,
)
_ICLOUD_DOMAINS = frozenset({"icloud.com", "me.com", "mac.com"})


def _get_db():
    global db
    if db is not None:
        return db
    mod = sys.modules.get("core.db")
    if mod is None:
        import core.db as mod
    db = mod
    return db


def _read_ctx(db_module):
    lock = getattr(db_module, "_LOCK", None)
    bypass = getattr(lock, "bypass", None)
    return bypass() if callable(bypass) else nullcontext()


def _now_sec() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _reset_state_for_tests() -> None:
    global _SCHEMA_PATH, _LAST_SYNC_MONO
    _SCHEMA_PATH = None
    _LAST_SYNC_MONO = 0.0


def cloudmail_configured() -> bool:
    base = str(getattr(email_cfg, "CLOUDMAIL_API_BASE", "") or "").strip()
    token = str(getattr(email_cfg, "CLOUDMAIL_AUTH_TOKEN", "") or "").strip()
    return bool(base and token)


def _ensure_schema_locked(db_module) -> None:
    global _SCHEMA_PATH
    active_path = db_module._active_sqlite_path()
    if _SCHEMA_PATH == active_path:
        return
    with closing(db_module._sqlite_conn()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS wzyp_plan_confirm_emails (
                cloudmail_email_id INTEGER PRIMARY KEY,
                account_uuid TEXT NOT NULL DEFAULT '',
                target_email TEXT NOT NULL DEFAULT '',
                base_email TEXT NOT NULL DEFAULT '',
                to_email TEXT NOT NULL DEFAULT '',
                send_email TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                sub_id TEXT NOT NULL DEFAULT '',
                payment_method TEXT NOT NULL DEFAULT '',
                received_ts INTEGER NOT NULL DEFAULT 0,
                received_at_utc TEXT NOT NULL DEFAULT '',
                received_at_local TEXT NOT NULL DEFAULT '',
                body_verified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_wzyp_plan_emails_uuid
                ON wzyp_plan_confirm_emails(account_uuid, received_ts DESC);
            CREATE INDEX IF NOT EXISTS idx_wzyp_plan_emails_target
                ON wzyp_plan_confirm_emails(target_email, received_ts DESC);
            CREATE INDEX IF NOT EXISTS idx_wzyp_plan_emails_base
                ON wzyp_plan_confirm_emails(base_email, received_ts DESC);

            CREATE TABLE IF NOT EXISTS wzyp_plan_email_sync_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            """
        )
    _SCHEMA_PATH = active_path


def ensure_schema(db_module=None) -> None:
    d = db_module or _get_db()
    active_path = d._active_sqlite_path()
    if (
        getattr(d, "_SQLITE_READY", False)
        and getattr(d, "_SQLITE_READY_PATH", None) == active_path
        and _SCHEMA_PATH == active_path
    ):
        return
    d._ensure_sqlite()
    with d._SQLITE_LOCK:
        _ensure_schema_locked(d)


def _state_get(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM wzyp_plan_email_sync_state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def _state_set(conn, key: str, value: str, now: str) -> None:
    conn.execute(
        """
        INSERT INTO wzyp_plan_email_sync_state(key, value, updated_at)
        VALUES(?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, str(value), now),
    )


def _base_email_for_match(email_addr: str) -> str:
    em = str(email_addr or "").strip().lower()
    if "@" not in em:
        return em
    local, dom = em.rsplit("@", 1)
    if dom in _ICLOUD_DOMAINS and "+" in local:
        return f"{local.split('+', 1)[0]}@{dom}"
    return em


def extract_account_uuid(acc: dict[str, Any] | None) -> str:
    """读取账号的 ChatGPT account_id UUID，缺失时回退解码 access_token JWT。"""
    if not isinstance(acc, dict):
        return ""
    direct = str(acc.get("account_id") or "").strip().lower()
    if direct and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", direct):
        return direct
    token = str(acc.get("access_token") or "").strip()
    if token:
        try:
            from core import chatgpt_plan
            claims = chatgpt_plan.token_claims(token)
            cand = str((claims or {}).get("account_id") or "").strip().lower()
            if cand and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", cand):
                return cand
        except Exception:
            pass
    return ""


def _safe_email_id(mail: dict[str, Any] | None) -> int:
    if not isinstance(mail, dict):
        return 0
    try:
        return max(0, int(mail.get("emailId") or mail.get("id") or 0))
    except (TypeError, ValueError):
        return 0


def _is_openai_noreply_sender(mail: dict[str, Any]) -> bool:
    send_email = str(mail.get("sendEmail") or mail.get("send_email") or "").strip().lower()
    headers = str(mail.get("recipientHeaders") or mail.get("recipient_headers") or "")
    return bool(
        _OPENAI_NOREPLY_DIRECT_RE.match(send_email)
        or _OPENAI_NOREPLY_HME_RE.match(send_email)
        or _OPENAI_NOREPLY_HDR_RE.search(headers)
    )


def is_plan_confirm_email_candidate(mail: dict[str, Any] | None) -> bool:
    """纯元数据初筛：判断一封邮件是否疑似 OpenAI Plus 订阅确认邮件（不依赖主题语言）。"""
    if not isinstance(mail, dict):
        return False
    subject = str(mail.get("subject") or "").strip()
    subj_lower = subject.lower()
    if not subject:
        return False
    if "[task update]" in subj_lower or _CASE_ID_RE.search(subject) or _OTP_SIX_DIGIT_RE.search(subject):
        return False
    if _NEGATIVE_PLAN_SUBJECT_RE.search(subject):
        return False
    if not _is_openai_noreply_sender(mail):
        return False

    headers = str(mail.get("recipientHeaders") or mail.get("recipient_headers") or "").lower()
    is_mandrill = "mandrillapp.com" in headers
    subj_ok = bool(_PLAN_SUBJECT_RE.match(subject))

    if is_mandrill and subj_ok:
        return True

    # 若邮件已携带正文，即便未来 OpenAI 更换发信商或改主题分隔符，仍以正文硬特征为准
    if ("text" in mail or "content" in mail or "html" in mail) and parse_plan_confirm_email_body(mail) is not None:
        return True
    return False


def parse_plan_confirm_email_body(mail: dict[str, Any] | None) -> dict[str, Any] | None:
    """基于正文语言无关硬特征核验是否为 ChatGPT Plus 新开通确认邮件，并提取 UUID/订阅号。"""
    if not isinstance(mail, dict):
        return None
    subject = str(mail.get("subject") or "").strip()
    if subject and _NEGATIVE_PLAN_SUBJECT_RE.search(subject):
        return None
    text = str(mail.get("text") or "")
    html = str(mail.get("content") or mail.get("html") or "")
    if not (text.strip() or html.strip()):
        return None

    combined = f"{text}\n{html}"
    if not _PLUS_SUB_TEXT_RE.search(combined):
        return None
    sub_m = _STRIPE_SUB_ID_RE.search(combined)
    if not sub_m:
        return None

    uuid_m = _ACCOUNT_UUID_RE.search(combined)
    account_uuid = uuid_m.group(1).lower() if uuid_m else ""

    pm_m = _PAYMENT_METHOD_RE.search(text or combined)
    payment_method = pm_m.group(1).upper() if pm_m else ""

    target_email, _ = ban_monitor_ext.extract_target_email(mail)
    target_email = str(target_email or "").strip().lower()
    base_email = _base_email_for_match(target_email)

    received_ts, received_utc, received_local, _ = ban_monitor_ext.parse_cloudmail_utc_time(mail.get("createTime"))
    raw_mid = mail.get("emailId") or mail.get("id")
    try:
        mid = int(raw_mid or 0)
    except (TypeError, ValueError):
        mid = 0

    return {
        "cloudmail_email_id": mid,
        "account_uuid": account_uuid,
        "target_email": target_email,
        "base_email": base_email,
        "to_email": str(mail.get("toEmail") or mail.get("to_email") or "").strip().lower(),
        "send_email": str(mail.get("sendEmail") or mail.get("send_email") or "").strip().lower(),
        "subject": str(mail.get("subject") or "").strip(),
        "sub_id": sub_m.group(1),
        "payment_method": payment_method,
        "received_ts": received_ts,
        "received_at_utc": received_utc,
        "received_at_local": received_local,
        "body_verified": 1,
    }


def _default_cloudmail_fetch(body: dict[str, Any]) -> list[dict[str, Any]]:
    data = cloudmail_client._request("/api/public/emailList", body)
    if not isinstance(data, list):
        raise cloudmail_client.CloudMailError("CloudMail 邮件查询响应 data 不是数组")
    return [m for m in data if isinstance(m, dict)]


def _fetch_bodies_for_metadata_candidates(
    candidates: list[dict[str, Any]],
    *,
    fetcher: Callable[[dict[str, Any]], list[dict[str, Any]]],
) -> tuple[dict[int, dict[str, Any]], list[int]]:
    """新版 Cloud Mail（includeBody=false）按需拉取候选邮件正文。

    按 toEmail 分组并使用 afterEmailId + timeSort=asc + 小 size 精准拉取，
    零修改 Cloud Mail 即可覆盖直收域名与 iCloud 转发件，且 D1 读行数极低。
    返回 `(fetched_by_id, failed_candidate_ids)`。
    """
    by_to: dict[str, list[int]] = {}
    for mail in candidates:
        raw_mid = mail.get("emailId") or mail.get("id")
        try:
            mid = int(raw_mid or 0)
        except (TypeError, ValueError):
            continue
        if mid <= 0:
            continue
        to_em = str(mail.get("toEmail") or mail.get("to_email") or "").strip().lower()
        by_to.setdefault(to_em, []).append(mid)

    fetched: dict[int, dict[str, Any]] = {}
    failed_ids: list[int] = []

    for to_em, mids in by_to.items():
        unique_ids = sorted(set(mids))
        idx = 0
        while idx < len(unique_ids):
            chunk = unique_ids[idx : idx + 8]
            idx += 8
            first_id = chunk[0]
            body: dict[str, Any] = {
                "type": 0,
                "isDel": 0,
                "timeSort": "asc",
                "num": 1,
                "size": max(5, len(chunk) + 5),
                "includeBody": True,
            }
            if first_id > 1:
                body["afterEmailId"] = first_id - 1
            if to_em:
                body["toEmail"] = to_em
            try:
                rows = fetcher(body)
            except Exception as exc:
                logger.warning("[Plus邮件确认] 拉取候选正文失败 toEmail=%s afterId=%s: %s", to_em, first_id - 1, exc)
                failed_ids.extend(chunk)
                continue

            for row in rows:
                try:
                    rid = int(row.get("emailId") or row.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                if rid > 0:
                    fetched[rid] = row

            # 若同收件箱（如 iCloud 转发总箱）在两个候选之间夹杂了大量其他邮件，补查未命中的单封
            missing = [cid for cid in chunk if cid not in fetched]
            for cid in missing:
                single_body: dict[str, Any] = {
                    "type": 0,
                    "isDel": 0,
                    "timeSort": "asc",
                    "num": 1,
                    "size": 3,
                    "includeBody": True,
                }
                if cid > 1:
                    single_body["afterEmailId"] = cid - 1
                if to_em:
                    single_body["toEmail"] = to_em
                try:
                    s_rows = fetcher(single_body)
                except Exception as exc:
                    logger.warning("[Plus邮件确认] 单封补拉正文失败 emailId=%s: %s", cid, exc)
                    failed_ids.append(cid)
                    continue
                for row in s_rows:
                    try:
                        rid = int(row.get("emailId") or row.get("id") or 0)
                    except (TypeError, ValueError):
                        continue
                    if rid > 0:
                        fetched[rid] = row
                if cid not in fetched:
                    # 邮件可能已被清理或不可见，不再卡死水位
                    logger.debug("[Plus邮件确认] 单封补拉未找到 emailId=%s（可能已过期清理）", cid)

    return fetched, failed_ids


def _ingest_emails_batch(
    mails: list[dict[str, Any]],
    *,
    meta_mode: str,
    fetcher: Callable[[dict[str, Any]], list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], int | None]:
    """从拉取结果中识别并核验 Plus 确认邮件。返回 `(verified_records, min_failed_candidate_id)`。"""
    verified: list[dict[str, Any]] = []
    need_body: list[dict[str, Any]] = []

    for mail in mails:
        has_body = ("text" in mail) or ("content" in mail) or ("html" in mail)
        if not is_plan_confirm_email_candidate(mail):
            continue
        if has_body:
            parsed = parse_plan_confirm_email_body(mail)
            if parsed is not None and parsed["cloudmail_email_id"] > 0:
                verified.append(parsed)
        else:
            need_body.append(mail)

    min_failed_id: int | None = None
    if need_body:
        fetched_map, failed_ids = _fetch_bodies_for_metadata_candidates(need_body, fetcher=fetcher)
        if failed_ids:
            min_failed_id = min(failed_ids)
        for cand in need_body:
            try:
                cid = int(cand.get("emailId") or cand.get("id") or 0)
            except (TypeError, ValueError):
                continue
            full_mail = fetched_map.get(cid)
            if full_mail is None:
                continue
            parsed = parse_plan_confirm_email_body(full_mail)
            if parsed is not None and parsed["cloudmail_email_id"] > 0:
                verified.append(parsed)

    return verified, min_failed_id


def _persist_verified_records(conn, records: list[dict[str, Any]], now: str) -> int:
    inserted = 0
    for rec in records:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO wzyp_plan_confirm_emails(
                cloudmail_email_id, account_uuid, target_email, base_email, to_email,
                send_email, subject, sub_id, payment_method,
                received_ts, received_at_utc, received_at_local, body_verified, created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(rec["cloudmail_email_id"]),
                str(rec.get("account_uuid") or ""),
                str(rec.get("target_email") or ""),
                str(rec.get("base_email") or ""),
                str(rec.get("to_email") or ""),
                str(rec.get("send_email") or ""),
                str(rec.get("subject") or "")[:300],
                str(rec.get("sub_id") or ""),
                str(rec.get("payment_method") or ""),
                int(rec.get("received_ts") or 0),
                str(rec.get("received_at_utc") or ""),
                str(rec.get("received_at_local") or ""),
                int(rec.get("body_verified") or 1),
                now,
            ),
        )
        if int(cur.rowcount or 0) > 0:
            inserted += 1
    return inserted


def sync_plan_confirm_emails(
    *,
    min_needed_ts: float | None = None,
    force: bool = False,
    db_module=None,
    fetch_emails_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """单飞增量同步 Cloud Mail 中的 Plus 确认邮件到本地缓存表（兼容新旧两版 Cloud Mail）。"""
    global _LAST_SYNC_MONO
    d = db_module or _get_db()
    ensure_schema(d)

    if fetch_emails_fn is None and not cloudmail_configured():
        raise cloudmail_client.CloudMailError(
            "Cloud Mail 尚未配置（请先在 配置 → 邮箱 / OTP 填写 CLOUDMAIL_API_BASE 与 CLOUDMAIL_AUTH_TOKEN）"
        )

    fetcher = fetch_emails_fn or _default_cloudmail_fetch
    now_epoch = int(time.time())
    raw_floor = int(min_needed_ts) - 300 if (min_needed_ts is not None and float(min_needed_ts) > 0) else (now_epoch - 600)
    clamped_floor = max(now_epoch - MAX_BACKFILL_AGE_SEC, min(now_epoch, raw_floor))
    floor_utc = datetime.fromtimestamp(clamped_floor, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    with _SYNC_LOCK:
        with _read_ctx(d), closing(d._sqlite_conn()) as conn:
            last_id_raw = _state_get(conn, "last_email_id", "0")
            last_email_id = int(last_id_raw) if last_id_raw.isdigit() else 0
            last_utc_time = _state_get(conn, "last_email_create_time_utc", "")
            meta_hint = _state_get(conn, "cloudmail_meta_supported", "")
            floor_ts_raw = _state_get(conn, "backfill_floor_ts", "0")
            backfill_floor_ts = int(floor_ts_raw) if floor_ts_raw.isdigit() else 0
            first_id_raw = _state_get(conn, "first_seen_email_id", "0")
            first_seen_email_id = int(first_id_raw) if first_id_raw.isdigit() else 0

        needs_backfill = last_email_id > 0 and backfill_floor_ts > 0 and clamped_floor < backfill_floor_ts
        cooldown = float(SYNC_MIN_COOLDOWN_SEC or 0.0)
        if not force and not needs_backfill and last_email_id > 0 and cooldown > 0:
            if (time.monotonic() - _LAST_SYNC_MONO) < cooldown:
                return {
                    "ok": True,
                    "skipped_cooldown": True,
                    "emails_scanned": 0,
                    "matched_inserted": 0,
                }

        all_verified: list[dict[str, Any]] = []
        total_scanned = 0
        new_meta_mode = meta_hint
        new_last_id = last_email_id
        new_last_utc = last_utc_time
        new_floor_ts = backfill_floor_ts
        new_first_id = first_seen_email_id
        backfill_failed = False

        # 1) 若对更早的批次手动开启邮箱确认，有界回补 [clamped_floor, first_seen_email_id)
        if needs_backfill:
            def _bounded_backfill_fetcher(body: dict[str, Any]) -> list[dict[str, Any]]:
                rows = fetcher(body)
                if first_seen_email_id <= 0 or not rows:
                    return rows
                return [
                    m for m in rows
                    if 0 < _safe_email_id(m) < first_seen_email_id
                ]

            bf_res = ban_monitor_ext._fetch_incremental_cloudmail_emails(
                last_email_id=0,
                last_utc_time=floor_utc,
                meta_supported_hint="0",  # 强制带 startTime 锚点起步
                fetch_emails_fn=_bounded_backfill_fetcher,
                max_pages=_MAX_PAGES_PER_SYNC,
            )
            bf_mails = bf_res["emails"]
            total_scanned += len(bf_mails)
            if bf_res.get("meta_mode"):
                new_meta_mode = str(bf_res["meta_mode"])
            bf_verified, bf_min_fail = _ingest_emails_batch(bf_mails, meta_mode=new_meta_mode, fetcher=fetcher)
            all_verified.extend(bf_verified)
            if bf_min_fail is not None or bf_res.get("truncated"):
                backfill_failed = True
            else:
                new_floor_ts = clamped_floor
                bf_ids = [_safe_email_id(m) for m in bf_mails if _safe_email_id(m) > 0]
                if bf_ids:
                    bf_min_id = min(bf_ids)
                    if new_first_id <= 0 or bf_min_id < new_first_id:
                        new_first_id = bf_min_id

        # 2) 主增量推进：首次初始化按 floor_utc 起步，之后纯水位增量推进
        start_id = last_email_id
        start_utc = last_utc_time if last_email_id > 0 else floor_utc
        eff_hint = meta_hint if last_email_id > 0 else "0"
        inc_res = ban_monitor_ext._fetch_incremental_cloudmail_emails(
            last_email_id=start_id,
            last_utc_time=start_utc,
            meta_supported_hint=eff_hint,
            fetch_emails_fn=fetcher,
            max_pages=_MAX_PAGES_PER_SYNC,
        )
        inc_mails = inc_res["emails"]
        total_scanned += len(inc_mails)
        if inc_res.get("meta_mode"):
            new_meta_mode = str(inc_res["meta_mode"])
        inc_verified, inc_min_fail = _ingest_emails_batch(inc_mails, meta_mode=new_meta_mode, fetcher=fetcher)
        all_verified.extend(inc_verified)

        inc_highest_id = int(inc_res.get("highest_email_id") or last_email_id)
        inc_highest_utc = str(inc_res.get("highest_utc_time") or last_utc_time)
        if inc_min_fail is not None:
            # 候选正文拉取失败时，绝不越过失败邮件推进水位，下次自动重拉
            safe_id = max(last_email_id, inc_min_fail - 1)
            new_last_id = min(inc_highest_id, safe_id)
        else:
            new_last_id = max(last_email_id, inc_highest_id)
            if inc_highest_utc and inc_highest_utc >= new_last_utc:
                new_last_utc = inc_highest_utc

        if last_email_id == 0:
            if not backfill_failed and inc_min_fail is None and not inc_res.get("truncated"):
                new_floor_ts = clamped_floor
            valid_ids = [_safe_email_id(m) for m in inc_mails if _safe_email_id(m) > 0]
            if valid_ids:
                new_first_id = min(valid_ids)
            elif new_last_id > 0:
                new_first_id = new_last_id

        now = _now_sec()
        with d._LOCK, closing(d._sqlite_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            inserted = _persist_verified_records(conn, all_verified, now)
            if new_last_id > 0:
                _state_set(conn, "last_email_id", str(new_last_id), now)
            if new_last_utc:
                _state_set(conn, "last_email_create_time_utc", new_last_utc, now)
            if new_meta_mode:
                _state_set(conn, "cloudmail_meta_supported", new_meta_mode, now)
            if new_floor_ts > 0:
                _state_set(conn, "backfill_floor_ts", str(new_floor_ts), now)
            if new_first_id > 0:
                _state_set(conn, "first_seen_email_id", str(new_first_id), now)

        if inc_min_fail is None and not backfill_failed:
            _LAST_SYNC_MONO = time.monotonic()

        return {
            "ok": True,
            "skipped_cooldown": False,
            "emails_scanned": total_scanned,
            "matched_inserted": inserted,
            "highest_email_id": new_last_id,
            "meta_mode": new_meta_mode,
        }


def find_matching_plan_confirm_email(
    acc: dict[str, Any] | None,
    *,
    confirm_since_ts: float = 0.0,
    db_module=None,
) -> dict[str, Any] | None:
    """在本地已缓存的 Plus 确认邮件中查找匹配该账号的记录（优先 UUID，回退邮箱）。"""
    if not isinstance(acc, dict):
        return None
    d = db_module or _get_db()
    ensure_schema(d)

    acc_uuid = extract_account_uuid(acc)
    acc_email = str(acc.get("email") or "").strip().lower()
    min_ts = max(0, int(confirm_since_ts) - EMAIL_MATCH_CLOCK_SKEW_SEC) if confirm_since_ts and confirm_since_ts > 0 else 0

    with _read_ctx(d), closing(d._sqlite_conn()) as conn:
        # 1) 最强匹配：正文订阅链接中的 ChatGPT account_id UUID（完美区分 iCloud +后缀与换绑邮箱）
        if acc_uuid:
            row = conn.execute(
                """
                SELECT * FROM wzyp_plan_confirm_emails
                WHERE account_uuid = ? AND received_ts >= ?
                ORDER BY received_ts DESC, cloudmail_email_id DESC
                LIMIT 1
                """,
                (acc_uuid, min_ts),
            ).fetchone()
            if row is not None:
                return dict(row)

        # 2) 回退：精确目标邮箱匹配（若双方都有 UUID 且不一致则拒绝防串号）
        if acc_email:
            rows = conn.execute(
                """
                SELECT * FROM wzyp_plan_confirm_emails
                WHERE target_email = ? AND received_ts >= ?
                ORDER BY received_ts DESC, cloudmail_email_id DESC
                LIMIT 5
                """,
                (acc_email, min_ts),
            ).fetchall()
            for r in rows:
                r_uuid = str(r["account_uuid"] or "").strip().lower()
                if acc_uuid and r_uuid and r_uuid != acc_uuid:
                    continue
                return dict(r)

            # 3) 裸 iCloud 邮箱（不含 +后缀）在无 UUID 情况下可回退 base_email
            if "@" in acc_email:
                local, dom = acc_email.rsplit("@", 1)
                if dom in _ICLOUD_DOMAINS and "+" not in local:
                    rows_b = conn.execute(
                        """
                        SELECT * FROM wzyp_plan_confirm_emails
                        WHERE base_email = ? AND received_ts >= ?
                        ORDER BY received_ts DESC, cloudmail_email_id DESC
                        LIMIT 5
                        """,
                        (acc_email, min_ts),
                    ).fetchall()
                    for r in rows_b:
                        r_uuid = str(r["account_uuid"] or "").strip().lower()
                        if acc_uuid and r_uuid and r_uuid != acc_uuid:
                            continue
                        if not acc_uuid and r_uuid:
                            # 目标账号无 UUID 而邮件有明确 UUID 时，仅无歧义裸地址可兜底
                            return dict(r)
                        if not r_uuid:
                            return dict(r)
    return None
