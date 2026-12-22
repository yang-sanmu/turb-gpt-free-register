# -*- coding: utf-8 -*-
"""PIX 支付链接状态检查服务（基于 Stripe Hosted QR Instructions 页面与 Intent API）。

特性：
  - 独立模块，避免侵入上游提链与数据库逻辑。
  - 仅支持 PIX 的 Stripe 托管二维码链接（https://payments.stripe.com/qr/instructions/...），
    带严格域名/路径白名单，防止 SSRF。
  - 从页面内嵌 <meta id="payload" data-message="..."> 解析实时 intent_state，
    对 requires_action 进一步校验 Stripe SetupIntent/PaymentIntent 以准确区分待支付与已过期。
  - 永不将 client_secret / publishable_key 写入数据库、日志或接口响应。
"""
from __future__ import annotations

import base64
import html as html_lib
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from curl_cffi import requests as curl_requests

from core import batch_extract_link_service, db

logger = logging.getLogger(__name__)

SUPPORTED_PAYMENT_METHOD = "pix"
ALLOWED_STRIPE_QR_HOST = "payments.stripe.com"
ALLOWED_STRIPE_QR_PATH_PREFIX = "/qr/instructions/"
STRIPE_API_BASE = "https://api.stripe.com/v1"

MAX_WORKERS = 8
MAX_BATCH_TARGETS = 1000
REQUEST_TIMEOUT = 15.0

STATUS_LABELS: dict[str, str] = {
    "succeeded": "已支付",
    "processing": "支付处理中",
    "requires_action": "待支付",
    "expired": "已过期",
    "canceled": "已取消",
    "check_failed": "检查失败",
}

_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""([A-Za-z0-9_:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
_CLIENT_SECRET_RE = re.compile(r"^(seti|pi)_[A-Za-z0-9]+_secret_[A-Za-z0-9]+$")
_PUBLISHABLE_KEY_RE = re.compile(r"^pk_(live|test)_[A-Za-z0-9]+$")
_STRIPE_ACCOUNT_RE = re.compile(r"^acct_[A-Za-z0-9]+$")


def _now_sec() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _to_int_ts(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    if num > 10**12:
        num //= 1000
    return num


def _has_env_proxy() -> bool:
    return any(
        str(os.environ.get(k) or "").strip()
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )


def _sanitize_text(text: Any, *secrets: str) -> str:
    out = str(text or "").strip()
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out[:240]


def is_supported_pix_link(url: str | None, link_type: str | None = "") -> bool:
    """校验是否为受支持的 PIX Stripe 支付链接（同时充当 SSRF 白名单）。"""
    lt = str(link_type or "").strip().lower()
    if lt and lt != SUPPORTED_PAYMENT_METHOD:
        return False
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    if (parts.hostname or "").lower() != ALLOWED_STRIPE_QR_HOST:
        return False
    if parts.port is not None or parts.username is not None or parts.password is not None:
        return False
    if not parts.path.startswith(ALLOWED_STRIPE_QR_PATH_PREFIX):
        return False
    token = parts.path[len(ALLOWED_STRIPE_QR_PATH_PREFIX):]
    if not token or "/" in token:
        return False
    return True


def _extract_payload_json(page_html: str) -> dict[str, Any] | None:
    """从 Stripe Hosted QR 页面 HTML 中提取并解码 <meta id="payload" data-message="..."> JSON。"""
    for tag_match in _META_TAG_RE.finditer(page_html or ""):
        attrs: dict[str, str] = {}
        for attr_match in _ATTR_RE.finditer(tag_match.group(0)):
            name = attr_match.group(1).lower()
            val = attr_match.group(2) if attr_match.group(2) is not None else (
                attr_match.group(3) if attr_match.group(3) is not None else (attr_match.group(4) or "")
            )
            attrs[name] = val
        if attrs.get("id", "").lower() != "payload":
            continue
        encoded = html_lib.unescape(attrs.get("data-message", "")).strip()
        if not encoded:
            return None
        try:
            decoded = base64.b64decode(encoded).decode("utf-8")
            obj = json.loads(decoded)
        except Exception:
            return None
        return obj if isinstance(obj, dict) else None
    return None


def _http_get_with_fallback(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = REQUEST_TIMEOUT,
):
    """默认直连（trust_env=False）；若直连发生网络异常且存在环境代理则自动回退重试一次。"""
    last_exc: Exception | None = None
    modes = (False, True) if _has_env_proxy() else (False,)
    for trust_env in modes:
        try:
            with curl_requests.Session(trust_env=trust_env) as session:
                return session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=timeout,
                    allow_redirects=False,
                )
        except curl_requests.exceptions.RequestException as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


def _fetch_live_intent(
    *,
    client_secret: str,
    publishable_key: str,
    stripe_account: str = "",
    timeout: float = REQUEST_TIMEOUT,
) -> dict[str, Any] | None:
    """对 requires_action 的 PIX Intent 调用 Stripe 公开检索接口以核对实时状态与二维码过期时间。"""
    if not _CLIENT_SECRET_RE.match(client_secret) or not _PUBLISHABLE_KEY_RE.match(publishable_key):
        return None
    intent_id = client_secret.split("_secret_", 1)[0]
    endpoint = "payment_intents" if intent_id.startswith("pi_") else "setup_intents"
    api_url = f"{STRIPE_API_BASE}/{endpoint}/{intent_id}"
    headers: dict[str, str] = {}
    if stripe_account and _STRIPE_ACCOUNT_RE.match(stripe_account):
        headers["Stripe-Account"] = stripe_account
    try:
        resp = _http_get_with_fallback(
            api_url,
            params={
                "key": publishable_key,
                "client_secret": client_secret,
                "is_stripe_sdk": "true",
            },
            headers=headers or None,
            timeout=timeout,
        )
    except Exception:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _map_intent_state(raw_state: str) -> str:
    st = str(raw_state or "").strip().lower()
    if st in ("succeeded", "requires_capture"):
        return "succeeded"
    if st == "processing":
        return "processing"
    if st == "canceled":
        return "canceled"
    if st in ("requires_action", "requires_source_action"):
        return "requires_action"
    return "expired"


def check_pix_payment_url(
    url: str,
    *,
    link_type: str = SUPPORTED_PAYMENT_METHOD,
    known_expires_at: Any = None,
    timeout: float = REQUEST_TIMEOUT,
) -> dict[str, Any]:
    """查询单个 PIX Stripe 支付链接的实时支付状态。"""
    checked_at = _now_sec()
    if not is_supported_pix_link(url, link_type):
        raise ValueError("当前仅支持检查 PIX 支付链接状态")

    try:
        resp = _http_get_with_fallback(url.strip(), timeout=timeout)
    except curl_requests.exceptions.RequestException as exc:
        err = _sanitize_text(f"请求 Stripe 页面失败（{type(exc).__name__}）")
        return {
            "ok": False,
            "payment_status": "check_failed",
            "payment_status_label": STATUS_LABELS["check_failed"],
            "intent_state": "",
            "checked_at": checked_at,
            "expires_at": "",
            "detail": err,
            "error": err,
        }

    if resp.status_code in (404, 410):
        err = f"Stripe HTTP {resp.status_code}（链接无效或已失效）"
        return {
            "ok": False,
            "payment_status": "check_failed",
            "payment_status_label": STATUS_LABELS["check_failed"],
            "intent_state": "",
            "checked_at": checked_at,
            "expires_at": "",
            "detail": err,
            "error": err,
        }
    if not 200 <= resp.status_code < 300:
        err = f"Stripe HTTP {resp.status_code}"
        return {
            "ok": False,
            "payment_status": "check_failed",
            "payment_status_label": STATUS_LABELS["check_failed"],
            "intent_state": "",
            "checked_at": checked_at,
            "expires_at": "",
            "detail": err,
            "error": err,
        }

    payload = _extract_payload_json(resp.text or "")
    if payload is None:
        err = "未能从 Stripe 页面解析支付状态载荷"
        return {
            "ok": False,
            "payment_status": "check_failed",
            "payment_status_label": STATUS_LABELS["check_failed"],
            "intent_state": "",
            "checked_at": checked_at,
            "expires_at": "",
            "detail": err,
            "error": err,
        }

    pm_type = str(payload.get("payment_method_type") or "").strip().lower()
    if pm_type and pm_type != SUPPORTED_PAYMENT_METHOD:
        err = f"页面支付方式为 {pm_type}，当前仅支持 PIX"
        return {
            "ok": False,
            "payment_status": "check_failed",
            "payment_status_label": STATUS_LABELS["check_failed"],
            "intent_state": "",
            "checked_at": checked_at,
            "expires_at": "",
            "detail": err,
            "error": err,
        }

    raw_state = str(payload.get("intent_state") or "").strip().lower()
    server_ts = _to_int_ts(payload.get("server_timestamp"))
    expires_after = _to_int_ts(payload.get("expires_after_timestamp"))
    client_secret = str(payload.get("client_secret") or "").strip()
    publishable_key = str(payload.get("publishable_key") or "").strip()
    stripe_account = str(payload.get("stripe_account") or "").strip()

    resolved_expires_at: int | None = None
    expired_reason = ""
    status = _map_intent_state(raw_state)

    if status == "requires_action":
        if expires_after and server_ts and server_ts > expires_after:
            status = "expired"
            expired_reason = "（支付页面已过期）"
        else:
            live_intent = _fetch_live_intent(
                client_secret=client_secret,
                publishable_key=publishable_key,
                stripe_account=stripe_account,
                timeout=timeout,
            )
            ref_ts = server_ts or int(time.time())
            if live_intent is not None:
                live_state = str(live_intent.get("status") or "").strip().lower()
                if live_state:
                    raw_state = live_state
                status = _map_intent_state(raw_state)
                if status == "requires_action":
                    next_action = live_intent.get("next_action")
                    pix_qr = (
                        next_action.get("pix_display_qr_code")
                        if isinstance(next_action, dict)
                        else None
                    )
                    if not isinstance(pix_qr, dict):
                        status = "expired"
                        expired_reason = "（二维码已失效）"
                    else:
                        qr_exp = _to_int_ts(pix_qr.get("expires_at"))
                        if qr_exp:
                            resolved_expires_at = qr_exp
                            if qr_exp < ref_ts:
                                status = "expired"
                                expired_reason = "（二维码已过期）"
            else:
                known_exp = _to_int_ts(known_expires_at)
                if known_exp and known_exp < ref_ts:
                    status = "expired"
                    expired_reason = "（已超过二维码到期时间）"

    detail = _sanitize_text(
        f"Stripe 状态: {raw_state or 'unknown'}{expired_reason}",
        client_secret,
        publishable_key,
    )
    return {
        "ok": True,
        "payment_status": status,
        "payment_status_label": STATUS_LABELS.get(status, status),
        "intent_state": raw_state,
        "checked_at": checked_at,
        "expires_at": str(resolved_expires_at) if resolved_expires_at else "",
        "detail": detail,
        "error": "",
    }


def _sync_account_payment_status(
    account_id: int,
    expected_url: str,
    *,
    payment_status: str,
    checked_at: str,
    detail: str,
    ok: bool,
) -> bool:
    """仅当账号当前 extract_link_long_url 仍为同一链接时同步支付状态，防止旧历史覆盖新提链。"""
    if account_id <= 0 or not expected_url:
        return False
    try:
        with db._LOCK, db._account_for_update(account_id) as row:
            if row is None:
                return False
            cur_url = str(row.get("extract_link_long_url") or "").strip()
            if cur_url != expected_url:
                return False
            prev_status = str(row.get("extract_link_payment_status") or "").strip().lower()
            prev_url = str(row.get("extract_link_payment_checked_url") or "").strip()
            if not ok and prev_status == "succeeded" and prev_url == expected_url:
                return False
            row["extract_link_payment_status"] = payment_status
            row["extract_link_payment_checked_at"] = checked_at
            row["extract_link_payment_checked_url"] = expected_url
            row["extract_link_payment_detail"] = detail[:240]
            row["updated_at"] = checked_at
            return True
    except Exception:
        logger.exception("[PIX查支付] 同步账号支付状态异常 account_id=%s", account_id)
        return False


def _sync_batch_items_by_url(
    account_id: int,
    long_url: str,
    *,
    payment_status: str,
    checked_at: str,
    detail: str,
    expires_at: str = "",
) -> list[int]:
    """单账号查支付成功后，顺带同步历史批量提链明细中对应同链接的支付状态，返回受影响的 run_id 列表。"""
    if account_id <= 0 or not long_url:
        return []
    try:
        with closing(batch_extract_link_service._conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            affected_rows = conn.execute(
                """SELECT DISTINCT run_id FROM batch_extract_link_items
                   WHERE account_id=? AND status='succeeded' AND long_url=?""",
                (account_id, long_url),
            ).fetchall()
            affected_run_ids = [int(r["run_id"]) for r in affected_rows if int(r["run_id"] or 0) > 0]
            if affected_run_ids:
                conn.execute(
                    """UPDATE batch_extract_link_items
                       SET payment_status=?,
                           payment_status_checked_at=?,
                           payment_status_detail=?,
                           expires_at=CASE WHEN COALESCE(expires_at, '') = '' AND ? != '' THEN ? ELSE expires_at END,
                           updated_at=?
                       WHERE account_id=? AND status='succeeded' AND long_url=?""",
                    (payment_status, checked_at, detail[:240], expires_at, expires_at, checked_at, account_id, long_url),
                )
            return affected_run_ids
    except Exception:
        logger.exception("[PIX查支付] 同步批量明细支付状态异常 account_id=%s", account_id)
        return []


def _normalize_id_list(values: list[Any] | None, *, field_name: str) -> list[int] | None:
    if values is None:
        return None
    if not isinstance(values, list) or not values:
        raise ValueError(f"{field_name} 必须是非空整数数组")
    if len(values) > MAX_BATCH_TARGETS:
        raise ValueError(f"{field_name} 单次最多支持 {MAX_BATCH_TARGETS} 条")
    out: list[int] = []
    seen: set[int] = set()
    for raw in values:
        if isinstance(raw, bool):
            raise ValueError(f"{field_name} 包含无效 ID")
        try:
            num = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{field_name} 包含无效 ID") from None
        if num <= 0 or num > 2**63 - 1:
            raise ValueError(f"{field_name} 包含无效 ID")
        if num not in seen:
            seen.add(num)
            out.append(num)
    return out


def check_batch_run_payment_status(
    run_id: int,
    *,
    item_ids: list[int] | None = None,
    account_ids: list[int] | None = None,
) -> dict[str, Any]:
    """检查一键提链任务中成功项的 PIX 支付状态，并持久化到明细表与对应账号。"""
    clean_item_ids = _normalize_id_list(item_ids, field_name="item_ids")
    clean_account_ids = _normalize_id_list(account_ids, field_name="account_ids")

    with closing(batch_extract_link_service._conn()) as conn:
        conn.execute("BEGIN")
        exists = conn.execute(
            "SELECT id, provider, link_type FROM batch_extract_link_runs WHERE id=?",
            (int(run_id),),
        ).fetchone()
        if exists is None:
            raise LookupError("一键提链任务不存在")

        where = ["run_id=?", "status='succeeded'"]
        params: list[Any] = [int(run_id)]
        if clean_item_ids is not None:
            placeholders = ",".join("?" for _ in clean_item_ids)
            where.append(f"id IN ({placeholders})")
            params.extend(clean_item_ids)
        if clean_account_ids is not None:
            placeholders = ",".join("?" for _ in clean_account_ids)
            where.append(f"account_id IN ({placeholders})")
            params.extend(clean_account_ids)

        rows = conn.execute(
            f"""SELECT id, account_id, email, link_type, long_url, expires_at,
                       payment_status, payment_status_checked_at
                FROM batch_extract_link_items
                WHERE {' AND '.join(where)}
                ORDER BY completed_at DESC, id DESC""",
            params,
        ).fetchall()

    targets: list[dict[str, Any]] = []
    unsupported_count = 0
    for r in rows:
        item = dict(r)
        if is_supported_pix_link(item.get("long_url"), item.get("link_type")):
            targets.append(item)
        else:
            unsupported_count += 1

    if not targets:
        raise ValueError("当前范围没有可检查的 PIX 支付链接（暂仅支持 PIX）")
    if len(targets) > MAX_BATCH_TARGETS:
        targets = targets[:MAX_BATCH_TARGETS]

    def _check_one(item: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        res = check_pix_payment_url(
            str(item.get("long_url") or ""),
            link_type=str(item.get("link_type") or SUPPORTED_PAYMENT_METHOD),
            known_expires_at=item.get("expires_at"),
        )
        return item, res

    workers = min(MAX_WORKERS, max(1, len(targets)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pix-pay-check") as pool:
        checked_pairs = list(pool.map(_check_one, targets))

    counts = {
        "paid_count": 0,
        "processing_count": 0,
        "unpaid_count": 0,
        "expired_count": 0,
        "canceled_count": 0,
        "failed_count": 0,
    }
    response_items: list[dict[str, Any]] = []

    with closing(batch_extract_link_service._conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for item, res in checked_pairs:
            prev_status = str(item.get("payment_status") or "").strip().lower()
            prev_checked_at = str(item.get("payment_status_checked_at") or "").strip()
            preserve_paid = (not res["ok"]) and prev_status == "succeeded" and bool(prev_checked_at)
            persisted_status = "succeeded" if preserve_paid else res["payment_status"]
            persisted_checked_at = prev_checked_at if preserve_paid else res["checked_at"]
            persisted_detail = res["detail"]

            if not preserve_paid:
                conn.execute(
                    """UPDATE batch_extract_link_items
                       SET payment_status=?,
                           payment_status_checked_at=?,
                           payment_status_detail=?,
                           expires_at=CASE WHEN COALESCE(expires_at, '') = '' AND ? != '' THEN ? ELSE expires_at END,
                           updated_at=?
                       WHERE id=? AND run_id=?""",
                    (
                        persisted_status,
                        persisted_checked_at,
                        persisted_detail[:240],
                        res["expires_at"],
                        res["expires_at"],
                        res["checked_at"],
                        int(item["id"]),
                        int(run_id),
                    ),
                )

            if not res["ok"]:
                counts["failed_count"] += 1
            elif res["payment_status"] == "succeeded":
                counts["paid_count"] += 1
            elif res["payment_status"] == "processing":
                counts["processing_count"] += 1
            elif res["payment_status"] == "requires_action":
                counts["unpaid_count"] += 1
            elif res["payment_status"] == "expired":
                counts["expired_count"] += 1
            elif res["payment_status"] == "canceled":
                counts["canceled_count"] += 1

            response_items.append({
                "id": int(item["id"]),
                "account_id": int(item["account_id"]),
                "email": str(item.get("email") or ""),
                "ok": bool(res["ok"]),
                "payment_status": persisted_status,
                "payment_status_label": STATUS_LABELS.get(persisted_status, persisted_status),
                "payment_status_checked_at": persisted_checked_at,
                "payment_status_detail": persisted_detail,
                "intent_state": res["intent_state"],
                "expires_at": res["expires_at"] or str(item.get("expires_at") or ""),
                "error": res["error"],
            })

    for item, res in checked_pairs:
        _sync_account_payment_status(
            int(item["account_id"]),
            str(item.get("long_url") or "").strip(),
            payment_status=res["payment_status"],
            checked_at=res["checked_at"],
            detail=res["detail"],
            ok=bool(res["ok"]),
        )

    paid_account_ids = [
        int(item["account_id"])
        for item, res in checked_pairs
        if bool(res["ok"]) and str(res.get("payment_status") or "").strip().lower() == "succeeded"
    ]
    if paid_account_ids:
        try:
            from core import batch_auto_list_ext
            batch_auto_list_ext.on_extract_link_payment_succeeded(int(run_id), paid_account_ids)
        except Exception:
            logger.exception("[PIX查支付] 触发自动上架联动钩子异常 run_id=%s", run_id)

    return {
        "run_id": int(run_id),
        "checked_count": len(response_items),
        "unsupported_count": unsupported_count,
        **counts,
        "items": response_items,
    }


def attach_public_account_fields(out: dict[str, Any], row: dict[str, Any]) -> None:
    """仅当已核对的支付状态仍匹配账号当前提链 URL 时透出公开字段。"""
    if row.get("extract_link_payment_status") and (
        not row.get("extract_link_payment_checked_url")
        or row.get("extract_link_payment_checked_url") == row.get("extract_link_long_url")
    ):
        out["extract_link_payment_status"] = row.get("extract_link_payment_status")
        if row.get("extract_link_payment_checked_at"):
            out["extract_link_payment_checked_at"] = row.get("extract_link_payment_checked_at")
        if row.get("extract_link_payment_detail"):
            out["extract_link_payment_detail"] = row.get("extract_link_payment_detail")


def check_account_payment_status(account_id: int) -> dict[str, Any]:
    """检查单个账号当前已提取 PIX 链接的实时支付状态，并同步到账号表与历史批量明细。"""
    acc = db.get_account(int(account_id))
    if acc is None:
        raise LookupError("账号不存在")
    if str(acc.get("extract_link_status") or "").strip().lower() != "success":
        raise ValueError("该账号暂无提链成功记录")
    long_url = str(acc.get("extract_link_long_url") or "").strip()
    link_type = str(acc.get("extract_link_type") or acc.get("extract_link_payment_method") or "").strip().lower()
    if not is_supported_pix_link(long_url, link_type):
        raise ValueError("当前仅支持检查 PIX 支付链接状态")

    res = check_pix_payment_url(
        long_url,
        link_type=link_type or SUPPORTED_PAYMENT_METHOD,
        known_expires_at=acc.get("extract_link_expires_at"),
    )

    _sync_account_payment_status(
        int(account_id),
        long_url,
        payment_status=res["payment_status"],
        checked_at=res["checked_at"],
        detail=res["detail"],
        ok=bool(res["ok"]),
    )
    if res["ok"]:
        affected_runs = _sync_batch_items_by_url(
            int(account_id),
            long_url,
            payment_status=res["payment_status"],
            checked_at=res["checked_at"],
            detail=res["detail"],
            expires_at=res["expires_at"],
        )
        if str(res.get("payment_status") or "").strip().lower() == "succeeded" and affected_runs:
            try:
                from core import batch_auto_list_ext
                for rid in affected_runs:
                    batch_auto_list_ext.on_extract_link_payment_succeeded(rid, [int(account_id)])
            except Exception:
                logger.exception("[PIX查支付] 单账号触发自动上架联动钩子异常 account_id=%s", account_id)

    return {
        "account_id": int(account_id),
        "email": str(acc.get("email") or ""),
        **res,
    }
