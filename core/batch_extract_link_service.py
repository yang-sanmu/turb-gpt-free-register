# -*- coding: utf-8 -*-
"""独立的一键批量提链服务（支持 Lumen Flow 原生批量接口 & 其他已配置提链服务）。

特性：
  - 独立持久化表（batch_extract_link_runs / batch_extract_link_items），不修改上游账号巡检队列，
    可与查活 / 查套餐 / 换绑邮箱并行执行。
  - 支持主范围「所有（有 AT、未废且未开通套餐）」/「可 Plus 试用（free 且可试用）」，
    可叠加「当前归档全部 / 当前筛选 / 已勾选 / 重试历史失败项」，自动跳过已开通套餐账号，默认跳过已提链成功账号。
  - 实时落库：任一账号提链成功立即写入账号表和任务成功表，前端可零延迟看到并复制链接/二维码。
  - Lumen Flow 模式下直接走 /submit-batch + /batch 5 秒批量轮询 + /cancel-queued / /cancel。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from core import db, extract_link_service, link_providers, lumen_flow_client, pix_client

logger = logging.getLogger(__name__)

DEFAULT_WORKERS = 3
MAX_WORKERS = 16
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="batch-extract-link")
_CONTROL_LOCK = threading.Lock()
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY_DBS: set[str] = set()

PROVIDER_LABELS = {
    "pix": "Colorarr PIX",
    "lumen_flow": "Lumen Flow",
    "nerver_upi": "Nerver UPI",
    "cdk": "CDK 提链服务",
}

_HISTORY_RETRY_SCOPES = frozenset({"history_failed", "history_skipped_canceled"})

FAILURE_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("unprocessed_canceled", "未受理 / 被取消"),
    ("ineligible", "资格不符"),
    ("token_dead", "AT 失效"),
    ("risk_blocked", "风控 / 拒付"),
    ("upstream_network", "上游 / 网络异常"),
    ("other", "其他失败"),
)
FAILURE_CATEGORY_LABELS: dict[str, str] = dict(FAILURE_CATEGORIES)
FAILURE_CATEGORY_KEYS: frozenset[str] = frozenset(FAILURE_CATEGORY_LABELS)


def classify_failure(
    failure_code: str | None = "",
    failure_type: str | None = "",
    error: str | None = "",
    message: str | None = "",
) -> str:
    """将提链失败原因归类为标准失败分类键，兼容新旧历史记录。"""
    ftype = str(failure_type or "").strip().lower()
    if ftype in FAILURE_CATEGORY_KEYS:
        return ftype
    code = str(failure_code or "").strip().upper()
    text = f"{error or ''} {message or ''}".strip().lower()

    if (
        code in ("PIX_CANCELLED", "CANCELED", "PIX_HTTP_422", "PIX_REJECTED")
        or "pix cancelled" in text
        or (("cdk" in text or "卡密" in text) and any(k in text for k in ("扣完", "无可用次数", "余额不足", "用完", "剩余 0 次", "exhausted", "no remaining")))
        or any(k in text for k in ("系统正在准备升级", "暂时暂停接收新任务", "暂停接收新任务", "剩余任务已自动取消"))
    ):
        return "unprocessed_canceled"

    if (
        code in ("PIX_INELIGIBLE", "PIX_PROMO_REMOVED", "INELIGIBLE", "NOT_ELIGIBLE", "PROMOTION_NOT_ELIGIBLE", "PROMO_NOT_ELIGIBLE", "PLAN_NOT_AVAILABLE", "AMOUNT_POLICY_REJECTED")
        or any(k in text for k in ("pix ineligible", "pix promo_removed", "今日应付非 0", "not eligible", "ineligible", "promo_removed", "不符合资格", "无试用资格"))
    ):
        return "ineligible"

    if (
        code in ("PIX_TOKEN_DEAD", "TOKEN_DEAD", "TOKEN_EXPIRED", "UNAUTHORIZED", "MISSING_TOKEN")
        or any(k in text for k in ("pix token_dead", "at 已失效", "check_coupon 401", "缺少 access_token", "invalid_token", "token expired", "401 unauthorized"))
    ):
        return "token_dead"

    if (
        code in ("PIX_BLOCKED", "BLOCKED", "BLOCKED_EMAIL_DOMAIN", "ACCOUNT_FAILURE_COOLDOWN", "ACCOUNT_DAILY_LIMIT", "ACCOUNT_SUBMISSION_RESTRICTED")
        or any(k in text for k in ("pix blocked", "账号风控受限", "status=blocked", "generic_decline", "card_declined", "限制邮箱域名"))
    ):
        return "risk_blocked"

    if (
        code in ("NETWORK_ERROR", "UPSTREAM_ERROR", "TIMEOUT")
        or any(k in text for k in (
            "payment_pages/init", "api.stripe.com", "proxy responded", "502 bad gateway",
            "503 service", "504 gateway", "unexpected eof", "client.timeout", "timed out",
            "timeout", "connection reset", "connection refused", "check_coupon", "bad gateway",
        ))
    ):
        return "upstream_network"

    return "other"

_NON_PAID_PLAN_NORMALIZED = frozenset({
    "",
    "free",
    "chatgptfreeplan",
    "chatgptfree",
    "freeplan",
    "freetier",
    "-",
    "none",
    "null",
    "unknown",
    "false",
    "0",
})
_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})
_SQL_WS_CHARS = "' ' || char(9, 10, 13)"


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_FLAGS
    return False


def _is_paid_plan_value(value: Any) -> bool:
    """判断单个套餐字段值是否代表已开通付费套餐（排除非字符串、空值、free、chatgptfreeplan 等）。"""
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    normalized = text.replace("-", "").replace("_", "").replace(" ", "")
    if text in _NON_PAID_PLAN_NORMALIZED or normalized in _NON_PAID_PLAN_NORMALIZED:
        return False
    if text.startswith(("free(", "free ", "free（")):
        return False
    return True


def _sql_text_trimmed(json_path: str) -> str:
    return (
        f"CASE WHEN json_type(payload, '{json_path}') = 'text' "
        f"THEN trim(json_extract(payload, '{json_path}'), {_SQL_WS_CHARS}) ELSE '' END"
    )


def _sql_text_lower(json_path: str) -> str:
    return f"lower({_sql_text_trimmed(json_path)})"


def _sql_flag_lower(json_path: str) -> str:
    return (
        f"lower(trim(COALESCE(CAST(json_extract(payload, '{json_path}') AS TEXT), ''), "
        f"{_SQL_WS_CHARS}))"
    )


def _paid_plan_sql(expr: str) -> str:
    normalized = f"replace(replace(replace({expr}, '-', ''), '_', ''), ' ', '')"
    non_paid_list = (
        "'', 'free', 'chatgptfreeplan', 'chatgptfree', 'freeplan', 'freetier', "
        "'-', 'none', 'null', 'unknown', 'false', '0'"
    )
    return (
        f"({expr} NOT IN ({non_paid_list}) "
        f"AND {normalized} NOT IN ({non_paid_list}) "
        f"AND {expr} NOT LIKE 'free(%' "
        f"AND {expr} NOT LIKE 'free %' "
        f"AND {expr} NOT LIKE 'free（%')"
    )


def _sql_success_timestamp(last_success_path: str, checked_at_path: str, status_path: str, ok_path: str) -> str:
    last_ts = _sql_text_trimmed(last_success_path)
    checked_ts = _sql_text_trimmed(checked_at_path)
    st_expr = _sql_text_lower(status_path)
    ok_expr = _sql_flag_lower(ok_path)
    return (
        f"COALESCE(NULLIF({last_ts}, ''), "
        f"CASE WHEN {st_expr} = 'success' OR {ok_expr} IN ('1', 'true', 'yes', 'on') "
        f"THEN {checked_ts} ELSE '' END)"
    )


def _effective_success_timestamp(
    acc: dict[str, Any],
    *,
    last_success_key: str,
    checked_at_key: str,
    status_key: str,
    ok_key: str,
) -> str:
    last_raw = acc.get(last_success_key)
    last_ts = last_raw.strip() if isinstance(last_raw, str) else ""
    if last_ts:
        return last_ts
    st_raw = acc.get(status_key)
    st = st_raw.strip().lower() if isinstance(st_raw, str) else ""
    if st == "success" or _is_truthy_flag(acc.get(ok_key)):
        checked_raw = acc.get(checked_at_key)
        return checked_raw.strip() if isinstance(checked_raw, str) else ""
    return ""


def _subscribed_sql() -> str:
    """SQLite 条件：账号已开通任意付费套餐（Plus / Go / Pro / Pro Lite / Team / Business 等）。

    与 _subscribed_plan_label() 保持完全一致：
    - current_plan_type / plan_type / subscription_plan 任一为付费套餐，或 has_active_subscription 为真；
    - quota_plan_type（来自查限额）为付费套餐且未早于最近一次成功的套餐查询。
    """
    cur_plan = _sql_text_lower("$.current_plan_type")
    plan_type = _sql_text_lower("$.plan_type")
    sub_plan = _sql_text_lower("$.subscription_plan")
    active_sub = _sql_flag_lower("$.has_active_subscription")
    quota_plan = _sql_text_lower("$.quota_plan_type")
    plan_ts = _sql_success_timestamp(
        "$.plan_last_success_at", "$.plan_checked_at", "$.plan_check_status", "$.plan_check_ok"
    )
    quota_ts = _sql_success_timestamp(
        "$.quota_last_success_at", "$.quota_checked_at", "$.quota_check_status", "$.quota_check_ok"
    )
    quota_paid = (
        f"({_paid_plan_sql(quota_plan)} "
        f"AND ({plan_ts} = '' OR {quota_ts} = '' OR {quota_ts} >= {plan_ts}))"
    )
    return (
        f"({_paid_plan_sql(cur_plan)} "
        f"OR {_paid_plan_sql(plan_type)} "
        f"OR {_paid_plan_sql(sub_plan)} "
        f"OR {active_sub} IN ('1', 'true', 'yes', 'on') "
        f"OR {quota_paid})"
    )


def _subscribed_plan_label(acc: dict[str, Any]) -> str | None:
    """若账号已开通付费套餐，返回套餐标识（无具体名称时返回空串）；未开通返回 None。"""
    for key in ("current_plan_type", "plan_type", "subscription_plan"):
        raw = acc.get(key)
        if _is_paid_plan_value(raw):
            return str(raw).strip()
    if _is_truthy_flag(acc.get("has_active_subscription")):
        return ""
    quota_raw = acc.get("quota_plan_type")
    if _is_paid_plan_value(quota_raw):
        plan_ts = _effective_success_timestamp(
            acc,
            last_success_key="plan_last_success_at",
            checked_at_key="plan_checked_at",
            status_key="plan_check_status",
            ok_key="plan_check_ok",
        )
        quota_ts = _effective_success_timestamp(
            acc,
            last_success_key="quota_last_success_at",
            checked_at_key="quota_checked_at",
            status_key="quota_check_status",
            ok_key="quota_check_ok",
        )
        if not plan_ts or not quota_ts or quota_ts >= plan_ts:
            return str(quota_raw).strip()
    return None


@dataclass
class _RunControl:
    stop_event: threading.Event = field(default_factory=threading.Event)
    stop_requested: bool = False
    force_cancel: bool = False
    finishing: bool = False


_ACTIVE_CONTROLS: dict[int, _RunControl] = {}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _now_sec() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _conn():
    db._ensure_sqlite()
    db_path = str(db._active_sqlite_path())
    conn = db._sqlite_conn()
    try:
        if db_path not in _SCHEMA_READY_DBS:
            with _SCHEMA_LOCK:
                if db_path not in _SCHEMA_READY_DBS:
                    _ensure_schema(conn)
                    _SCHEMA_READY_DBS.add(db_path)
    except Exception:
        conn.close()
        raise
    return conn


def _ensure_schema(conn) -> None:
    with conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS batch_extract_link_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL,
                provider TEXT NOT NULL,
                link_type TEXT NOT NULL,
                created_at TEXT NOT NULL,
                finished_at TEXT,
                payload TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_batch_extract_active
               ON batch_extract_link_runs(1)
               WHERE status IN ('queued', 'running')"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS batch_extract_link_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                account_id INTEGER NOT NULL,
                email TEXT NOT NULL,
                status TEXT NOT NULL,
                remote_task_id TEXT DEFAULT '',
                link_type TEXT DEFAULT '',
                long_url TEXT DEFAULT '',
                copy_paste TEXT DEFAULT '',
                image_url_png TEXT DEFAULT '',
                image_url_svg TEXT DEFAULT '',
                expires_at TEXT DEFAULT '',
                payment_status TEXT DEFAULT '',
                payment_status_checked_at TEXT DEFAULT '',
                payment_status_detail TEXT DEFAULT '',
                progress_percent INTEGER DEFAULT 0,
                current_step TEXT DEFAULT '',
                message TEXT DEFAULT '',
                error TEXT DEFAULT '',
                failure_code TEXT DEFAULT '',
                failure_type TEXT DEFAULT '',
                updated_at TEXT NOT NULL,
                completed_at TEXT DEFAULT '',
                UNIQUE(run_id, account_id)
            )"""
        )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_batch_extract_items_run_status
               ON batch_extract_link_items(run_id, status, completed_at DESC, id DESC)"""
        )
        cols = {
            str(r["name"] or "")
            for r in conn.execute("PRAGMA table_info(batch_extract_link_items)").fetchall()
        }
        if "payment_status_checked_at" not in cols:
            conn.execute("ALTER TABLE batch_extract_link_items ADD COLUMN payment_status_checked_at TEXT DEFAULT ''")
        if "payment_status_detail" not in cols:
            conn.execute("ALTER TABLE batch_extract_link_items ADD COLUMN payment_status_detail TEXT DEFAULT ''")


def _reset_schema_cache() -> None:
    with _SCHEMA_LOCK:
        _SCHEMA_READY_DBS.clear()


def current_provider_summary() -> dict[str, Any]:
    """返回当前生效的提链服务及安全配置摘要（不含任何 CDK/代理密钥）。"""
    provider = link_providers.active()
    if provider is None:
        try:
            lt = extract_link_service._link_type()
        except Exception:
            lt = "pix"
        return {
            "provider": "cdk",
            "provider_label": PROVIDER_LABELS["cdk"],
            "link_type": lt,
            "default_workers": extract_link_service.queue_settings().get("workers", DEFAULT_WORKERS),
        }
    if provider.name == "lumen_flow":
        opts = lumen_flow_client.current_options()
        has_cdk = bool(str(getattr(link_providers.cfg, "LUMEN_FLOW_CDK", "") or "").strip())
        return {
            "provider": "lumen_flow",
            "provider_label": PROVIDER_LABELS["lumen_flow"],
            "link_type": opts["payment_method"].lower(),
            "has_cdk": has_cdk,
            "lumen_options": opts,
            "supported_payment_methods": list(lumen_flow_client.SUPPORTED_PAYMENT_METHODS),
            "supported_plan_names": list(lumen_flow_client.SUPPORTED_PLAN_NAMES),
        }
    if provider.name == "pix":
        return {
            "provider": "pix", "provider_label": PROVIDER_LABELS["pix"],
            "link_type": "pix", "batch_size": pix_client.BATCH_SIZE,
        }
    return {
        "provider": provider.name,
        "provider_label": PROVIDER_LABELS.get(provider.name, provider.name),
        "link_type": provider.link_type,
        "default_workers": extract_link_service.queue_settings().get("workers", DEFAULT_WORKERS),
    }


def _validate_request(
    *,
    archived: str | bool = "0",
    eligibility: str = "all",
    scope: str = "all",
    skip_succeeded: bool = True,
    workers: int | None = None,
    account_ids: list[int] | None = None,
    filters: dict[str, str] | None = None,
    source_run_id: int | None = None,
    failure_categories: list[str] | None = None,
    lumen_options: dict[str, Any] | None = None,
    auto_list: dict[str, Any] | None = None,
    require_auto_list_ready: bool = False,
) -> dict[str, Any]:
    if type(archived) is bool:
        archived = "only" if archived else "0"
    if not isinstance(archived, str) or archived not in ("0", "only", "all"):
        raise ValueError("归档范围必须为 0（未归档）、only（已归档）或 all（全部）")
    if not isinstance(eligibility, str) or eligibility not in ("all", "plus_trial"):
        raise ValueError("提链资格范围必须为 all（所有）或 plus_trial（可Plus试用）")
    if not isinstance(scope, str) or scope not in ("all", "filtered", "selected", "history_failed", "history_skipped_canceled"):
        raise ValueError("来源范围必须为 all / filtered / selected / history_failed / history_skipped_canceled")
    if not isinstance(skip_succeeded, bool):
        raise ValueError("skip_succeeded 必须为布尔值")

    provider = link_providers.active()
    provider_name = provider.name if provider else "cdk"
    if provider_name == "pix":
        workers_val = None  # 启动后取官网并发上限，不使用本地线程数。
    elif workers is None:
        workers_val = DEFAULT_WORKERS
    else:
        if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
            raise ValueError(f"并发数必须为 1–{MAX_WORKERS} 的整数")
        workers_val = workers

    clean_ids: list[int] | None = None
    if scope == "selected":
        if (
            not isinstance(account_ids, list)
            or not account_ids
            or len(account_ids) > 10000
            or any(type(i) is not int or not 0 < i <= 2**63 - 1 for i in account_ids)
        ):
            raise ValueError("已勾选账号必须是 1–10000 个有效账号 ID")
        clean_ids = list(dict.fromkeys(account_ids))
    elif account_ids is not None:
        raise ValueError("只有已勾选范围可以指定 account_ids")

    clean_filters: dict[str, str] | None = None
    if scope == "filtered":
        allowed = {"q", "plan", "codex_status", "totp_status", "otp_link_status", "sold_status", "listed_status", "date_from", "date_to", "email_suffix", "extract_link_status"}
        if not isinstance(filters, dict) or set(filters) - allowed or any(
            not isinstance(v, str) or len(v) > 500 for v in filters.values()
        ):
            raise ValueError("筛选条件无效")
        clean_filters = dict(filters)
    elif filters is not None:
        raise ValueError("只有当前筛选范围可以指定 filters")

    clean_source_run_id: int | None = None
    if scope in _HISTORY_RETRY_SCOPES:
        if type(source_run_id) is not int or not 0 < source_run_id <= 2**63 - 1:
            raise ValueError("来源一键提链任务 ID 无效")
        clean_source_run_id = source_run_id
    elif source_run_id is not None:
        raise ValueError("只有历史重试范围可以指定 source_run_id")

    clean_failure_categories: list[str] | None = None
    if failure_categories is not None:
        if scope != "history_failed":
            raise ValueError("只有重试历史失败项时可以指定 failure_categories")
        if not isinstance(failure_categories, list):
            raise ValueError("failure_categories 必须为字符串列表")
        normalized_cats: list[str] = []
        for cat in failure_categories:
            if not isinstance(cat, str):
                raise ValueError("failure_categories 含无效类型")
            c = cat.strip().lower()
            if not c:
                continue
            if c not in FAILURE_CATEGORY_KEYS:
                raise ValueError(f"未知的失败分类：{cat}")
            if c not in normalized_cats:
                normalized_cats.append(c)
        if normalized_cats:
            clean_failure_categories = normalized_cats

    resolved_lumen: dict[str, Any] | None = None
    if provider_name == "lumen_flow":
        ov = dict(lumen_options) if isinstance(lumen_options, dict) else {}
        allowed_lumen_keys = {
            "payment_method", "plan_name", "processing_mode", "checkout_country",
            "apply_promotion", "promotion_campaign_id", "promo_code",
            "max_amount_cents", "max_concurrent",
        }
        unknown_lumen = set(ov) - allowed_lumen_keys
        if unknown_lumen:
            raise ValueError(f"包含未知 Lumen Flow 参数：{', '.join(sorted(unknown_lumen))}")
        resolved_lumen = lumen_flow_client.current_options(ov)
        link_type = resolved_lumen["payment_method"].lower()
    elif provider_name == "cdk":
        link_type = extract_link_service._link_type()
    else:
        link_type = provider.link_type

    resolved_auto_list: dict[str, Any] | None = None
    if auto_list is not None:
        if not isinstance(auto_list, dict):
            raise ValueError("auto_list 配置必须是 JSON 对象")
        if bool(auto_list.get("enabled")):
            if str(link_type or "").strip().lower() != "pix":
                raise ValueError("一键提链自动上架预设仅支持 PIX 支付方式")
            from core import batch_auto_list_ext
            from core.wzyp_client import WzypConfigError
            if require_auto_list_ready:
                try:
                    resolved_auto_list = batch_auto_list_ext.validate_auto_list_options(
                        auto_list,
                        source_type=batch_auto_list_ext.SOURCE_EXTRACT_LINK,
                        require_configured=True,
                    )
                except WzypConfigError as exc:
                    raise ValueError(str(exc)) from exc
            else:
                try:
                    resolved_auto_list = batch_auto_list_ext.validate_auto_list_options(
                        auto_list,
                        source_type=batch_auto_list_ext.SOURCE_EXTRACT_LINK,
                        require_configured=False,
                    )
                except Exception:
                    resolved_auto_list = dict(auto_list)

    return {
        "archived": archived,
        "eligibility": eligibility,
        "scope": scope,
        "skip_succeeded": skip_succeeded,
        "workers": workers_val,
        "account_ids": clean_ids,
        "filters": clean_filters,
        "source_run_id": clean_source_run_id,
        "failure_categories": clean_failure_categories,
        "provider": provider_name,
        "_provider_impl": provider,  # 仅用于本次执行，不写入任务记录或预览结果。
        "_pix_options": pix_client.settings() if provider_name == "pix" else None,
        "link_type": link_type,
        "lumen_options": resolved_lumen,
        "auto_list": resolved_auto_list,
    }


def _selection_where(
    conn,
    *,
    archived: str,
    eligibility: str,
    scope: str,
    account_ids: list[int] | None,
    filters: dict[str, str] | None,
    source_run_id: int | None,
    failure_categories: list[str] | None = None,
    include_succeeded: bool,
    include_busy: bool = False,
    include_subscribed: bool = False,
) -> tuple[list[str], list[Any]]:
    live_expr = "lower(trim(COALESCE(json_extract(payload, '$.live_check_status'), '')))"
    ext_expr = "lower(trim(COALESCE(json_extract(payload, '$.extract_link_status'), '')))"
    where = [
        f"{live_expr} != 'deactivated'",
        "length(trim(COALESCE(CAST(json_extract(payload, '$.access_token') AS TEXT), ''))) > 0",
    ]
    params: list[Any] = []
    if not include_subscribed:
        where.append(f"NOT {_subscribed_sql()}")
    if not include_busy:
        where.append(f"{ext_expr} NOT IN ('queued', 'running', 'result_unknown')")
    if not include_succeeded:
        where.append(f"{ext_expr} != 'success'")
    if eligibility == "plus_trial":
        clauses, values = db._account_filter_sql("plus_trial")
        where.extend(clauses)
        params.extend(values)
    if archived != "all":
        where.append("archived=?")
        params.append(int(archived == "only"))
    if scope == "selected":
        where.append("id IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(account_ids or []))
    elif scope == "filtered":
        flt = filters or {}
        clauses, values = db._account_filter_sql(flt.get("plan"), flt.get("codex_status"), flt.get("totp_status"))
        where.extend(clauses)
        params.extend(values)
        if flt.get("email_suffix", "").strip():
            from core import email_suffix_archive_ext
            s_clauses, s_values = email_suffix_archive_ext.email_suffix_filter_sql(flt.get("email_suffix"))
            where.extend(s_clauses)
            params.extend(s_values)
        if flt.get("extract_link_status", "").strip():
            from core import account_quick_filters_ext
            e_clauses, e_values = account_quick_filters_ext.extract_link_filter_sql(flt.get("extract_link_status"))
            where.extend(e_clauses)
            params.extend(e_values)
        if flt.get("otp_link_status", "").strip():
            from core import otp_gateway_ext
            o_clauses, o_values = otp_gateway_ext.otp_link_filter_sql(flt.get("otp_link_status"))
            where.extend(o_clauses)
            params.extend(o_values)
        if flt.get("sold_status", "").strip() or flt.get("listed_status", "").strip():
            from core import account_sale_status_ext
            if flt.get("sold_status", "").strip():
                sd_clauses, sd_values = account_sale_status_ext.sold_filter_sql(flt.get("sold_status"))
                where.extend(sd_clauses)
                params.extend(sd_values)
            if flt.get("listed_status", "").strip():
                ls_clauses, ls_values = account_sale_status_ext.listed_filter_sql(flt.get("listed_status"))
                where.extend(ls_clauses)
                params.extend(ls_values)
        if flt.get("q", "").strip():
            where.append("lower(payload) LIKE ?")
            params.append("%" + flt["q"].strip().lower() + "%")
        for key, op, suffix in (("date_from", ">=", "T00:00:00"), ("date_to", "<=", "T23:59:59.999999")):
            value = flt.get(key)
            if value:
                where.append(f"created_at {op} ?")
                params.append(value + (suffix if len(value) == 10 else ""))
    elif scope in _HISTORY_RETRY_SCOPES:
        src = conn.execute("SELECT status FROM batch_extract_link_runs WHERE id=?", (source_run_id,)).fetchone()
        if src is None:
            raise ValueError("来源一键提链任务不存在")
        if src["status"] in ("queued", "running"):
            raise ValueError(
                "来源任务尚未结束，请等待完成后再重试跳过/取消项"
                if scope == "history_skipped_canceled"
                else "来源任务尚未结束，请等待完成后再重试失败项"
            )
        if scope == "history_failed" and failure_categories:
            target_cats = set(failure_categories)
            item_rows = conn.execute(
                """SELECT account_id, failure_code, failure_type, error, message
                   FROM batch_extract_link_items
                   WHERE run_id=? AND status='failed'""",
                (source_run_id,),
            ).fetchall()
            matched_ids = list(dict.fromkeys(
                int(r["account_id"])
                for r in item_rows
                if classify_failure(r["failure_code"], r["failure_type"], r["error"], r["message"]) in target_cats
            ))
            where.append("accounts.id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(matched_ids))
        else:
            status_cond = (
                "bi.status IN ('skipped', 'canceled')"
                if scope == "history_skipped_canceled"
                else "bi.status = 'failed'"
            )
            where.append(
                f"""EXISTS (
                    SELECT 1 FROM batch_extract_link_items bi
                    WHERE bi.run_id=?
                      AND bi.account_id=accounts.id
                      AND {status_cond}
                )"""
            )
            params.append(source_run_id)
    return where, params


def _select_accounts(conn, spec: dict[str, Any]) -> tuple[list[tuple[int, str]], int, int, int]:
    skip_succ = bool(spec["skip_succeeded"]) or spec["scope"] in _HISTORY_RETRY_SCOPES
    where_base, params_base = _selection_where(
        conn,
        archived=spec["archived"],
        eligibility=spec["eligibility"],
        scope=spec["scope"],
        account_ids=spec["account_ids"],
        filters=spec["filters"],
        source_run_id=spec["source_run_id"],
        failure_categories=spec.get("failure_categories"),
        include_succeeded=True,
        include_busy=True,
        include_subscribed=True,
    )
    sub_sql = _subscribed_sql()
    ext_expr = "lower(trim(COALESCE(json_extract(payload, '$.extract_link_status'), '')))"
    os_expr = "lower(trim(COALESCE(json_extract(payload, '$.one_stop_status'), '')))"
    rows = conn.execute(
        f"""SELECT id, email, ({sub_sql}) AS is_sub, ({ext_expr}) AS ext_st, ({os_expr}) AS os_st
            FROM accounts
            WHERE """ + " AND ".join(where_base) + " ORDER BY id DESC",
        params_base,
    ).fetchall()
    selected: list[tuple[int, str]] = []
    skipped_subscribed_count = 0
    busy_excluded_count = 0
    skipped_succeeded_count = 0
    for r in rows:
        if r["is_sub"]:
            skipped_subscribed_count += 1
            continue
        ext_st = str(r["ext_st"] or "")
        os_st = str(r["os_st"] or "")
        if ext_st in ("queued", "running", "result_unknown") or os_st in ("queued", "running"):
            busy_excluded_count += 1
            continue
        if skip_succ and ext_st == "success":
            skipped_succeeded_count += 1
            continue
        selected.append((int(r["id"]), str(r["email"] or "")))
    return selected, skipped_succeeded_count, busy_excluded_count, skipped_subscribed_count


def preview_batch_extract(**options) -> dict[str, Any]:
    """预览本次一键提链预计执行的账号数量与当前提链服务摘要。"""
    spec = _validate_request(**options)
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        selected, skipped_succeeded_count, busy_excluded_count, skipped_subscribed_count = _select_accounts(conn, spec)
    return {
        "total_count": len(selected),
        "skipped_subscribed_count": skipped_subscribed_count,
        "skipped_succeeded_count": skipped_succeeded_count,
        "busy_excluded_count": busy_excluded_count,
        "provider": spec["provider"],
        "provider_label": PROVIDER_LABELS.get(spec["provider"], spec["provider"]),
        "link_type": spec["link_type"],
        "lumen_options": spec["lumen_options"],
    }


def _recompute_counts_locked(conn, run_id: int) -> dict[str, int]:
    counts = {
        "pending_count": 0,
        "queued_count": 0,
        "running_count": 0,
        "succeeded_count": 0,
        "failed_count": 0,
        "skipped_count": 0,
        "canceled_count": 0,
        "unknown_count": 0,
    }
    status_map = {
        "pending": "pending_count",
        "queued": "queued_count",
        "running": "running_count",
        "succeeded": "succeeded_count",
        "failed": "failed_count",
        "skipped": "skipped_count",
        "canceled": "canceled_count",
        "result_unknown": "unknown_count",
    }
    for row in conn.execute(
        """SELECT status,
                  CASE WHEN status='result_unknown' AND COALESCE(completed_at, '') = '' THEN 1 ELSE 0 END AS is_live_unknown,
                  COUNT(*) AS cnt
           FROM batch_extract_link_items
           WHERE run_id=?
           GROUP BY status, is_live_unknown""",
        (run_id,),
    ):
        st = str(row["status"] or "")
        cnt = int(row["cnt"] or 0)
        if st == "result_unknown" and int(row["is_live_unknown"] or 0) == 1:
            counts["running_count"] += cnt
            continue
        key = status_map.get(st)
        if key:
            counts[key] += cnt
    counts["processed_count"] = (
        counts["succeeded_count"]
        + counts["failed_count"]
        + counts["skipped_count"]
        + counts["canceled_count"]
        + counts["unknown_count"]
    )
    counts["active_count"] = counts["queued_count"] + counts["running_count"]
    return counts


def _update_run_payload(run_id: int, *, status: str | None = None, finished_at: str | None = None, **patch) -> dict | None:
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status, payload FROM batch_extract_link_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload"])
        counts = _recompute_counts_locked(conn, run_id)
        payload.update(counts)
        payload.update(patch)
        new_status = status if status is not None else row["status"]
        payload["status"] = new_status
        if finished_at is not None:
            payload["finished_at"] = finished_at
        conn.execute(
            "UPDATE batch_extract_link_runs SET status=?, finished_at=COALESCE(?, finished_at), payload=? WHERE id=?",
            (new_status, finished_at, json.dumps(payload, ensure_ascii=False), run_id),
        )
        return payload


def _update_item(
    run_id: int,
    account_id: int,
    *,
    status: str,
    remote_task_id: str | None = None,
    link_type: str | None = None,
    long_url: str | None = None,
    copy_paste: str | None = None,
    image_url_png: str | None = None,
    image_url_svg: str | None = None,
    expires_at: str | None = None,
    payment_status: str | None = None,
    progress_percent: int | None = None,
    current_step: str | None = None,
    message: str | None = None,
    error: str | None = None,
    failure_code: str | None = None,
    failure_type: str | None = None,
    completed: bool = False,
    expected_status: str | None = None,
) -> bool:
    now = _now_iso()
    sets = ["status=?", "updated_at=?"]
    params: list[Any] = [status, now]
    optional_cols = {
        "remote_task_id": remote_task_id,
        "link_type": link_type,
        "long_url": long_url,
        "copy_paste": copy_paste,
        "image_url_png": image_url_png,
        "image_url_svg": image_url_svg,
        "expires_at": expires_at,
        "payment_status": payment_status,
        "progress_percent": progress_percent,
        "current_step": current_step,
        "message": message,
        "error": error,
        "failure_code": failure_code,
        "failure_type": failure_type,
    }
    for col, val in optional_cols.items():
        if val is not None:
            sets.append(f"{col}=?")
            params.append(val)
    if completed:
        sets.append("completed_at=?")
        params.append(now)

    where_sql = "run_id=? AND account_id=?"
    where_params: list[Any] = [run_id, account_id]
    if expected_status is not None:
        where_sql += " AND status=?"
        where_params.append(expected_status)

    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            f"UPDATE batch_extract_link_items SET {', '.join(sets)} WHERE {where_sql}",
            [*params, *where_params],
        )
        updated = int(cur.rowcount or 0) > 0
        if updated:
            row = conn.execute("SELECT status, payload FROM batch_extract_link_runs WHERE id=?", (run_id,)).fetchone()
            if row is not None and row["status"] in ("queued", "running"):
                payload = json.loads(row["payload"])
                payload.update(_recompute_counts_locked(conn, run_id))
                conn.execute(
                    "UPDATE batch_extract_link_runs SET payload=? WHERE id=?",
                    (json.dumps(payload, ensure_ascii=False), run_id),
                )
        return updated


def _cancel_remaining_pending_items(run_id: int, reason: str = "用户已停止排队") -> int:
    now = _now_iso()
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """UPDATE batch_extract_link_items
               SET status='canceled', message=?, updated_at=?, completed_at=?
               WHERE run_id=? AND status='pending'""",
            (reason, now, now, run_id),
        )
        row = conn.execute("SELECT payload FROM batch_extract_link_runs WHERE id=?", (run_id,)).fetchone()
        if row is not None:
            payload = json.loads(row["payload"])
            payload.update(_recompute_counts_locked(conn, run_id))
            conn.execute(
                "UPDATE batch_extract_link_runs SET payload=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), run_id),
            )
        return int(cur.rowcount or 0)


def _record_item_success(run_id: int, account_id: int, final: dict[str, Any]) -> None:
    """提链成功后立刻双写账号表和批量任务明细，前端下一次轮询即刻可见。"""
    db.update_account_extract(account_id, final)
    res = final.get("result") if isinstance(final.get("result"), dict) else {}
    _update_item(
        run_id,
        account_id,
        status="succeeded",
        remote_task_id=str(final.get("job_id") or res.get("task_id") or ""),
        link_type=str(final.get("link_type") or res.get("payment_method") or ""),
        long_url=str(res.get("long_url") or ""),
        copy_paste=str(res.get("copy_paste") or ""),
        image_url_png=str(res.get("image_url_png") or ""),
        image_url_svg=str(res.get("image_url_svg") or ""),
        expires_at=str(res.get("expires_at") or ""),
        payment_status=str(res.get("payment_status") or ""),
        progress_percent=100,
        current_step="DONE",
        message="提链成功",
        error="",
        completed=True,
    )


def _record_item_failure(
    run_id: int,
    account_id: int,
    error: str,
    *,
    remote_task_id: str | None = None,
    failure_code: str = "",
    failure_type: str = "",
    update_account: bool = True,
) -> None:
    err_text = str(error or "提链失败")[:1000]
    resolved_type = str(failure_type or "").strip() or classify_failure(failure_code, "", err_text)
    if update_account:
        try:
            db.update_account_extract(
                account_id,
                {
                    "ok": False,
                    "status": "failed",
                    "checked_at": _now_sec(),
                    "job_id": remote_task_id,
                    "error": err_text[:500],
                    "message": err_text[:500],
                },
            )
        except Exception:
            logger.exception("[一键提链] 回写账号失败状态异常 account_id=%s", account_id)
    _update_item(
        run_id,
        account_id,
        status="failed",
        remote_task_id=remote_task_id,
        message=err_text[:300],
        error=err_text,
        failure_code=failure_code[:80],
        failure_type=resolved_type[:80],
        completed=True,
    )


def _record_item_canceled(
    run_id: int,
    account_id: int,
    message: str,
    *,
    remote_task_id: str | None = None,
    failure_code: str = "CANCELED",
    update_account: bool = True,
) -> None:
    """记录任务已取消（未执行或被服务端/批次中止）：归入跳过/取消列表，且不把账号状态污染为失败。"""
    msg_text = str(message or "任务已取消")[:1000]
    if update_account:
        try:
            db.update_account_extract(
                account_id,
                {
                    "ok": False,
                    "status": "stopped",
                    "checked_at": _now_sec(),
                    "job_id": remote_task_id,
                    "error": msg_text[:500],
                    "message": msg_text[:500],
                },
            )
        except Exception:
            logger.exception("[一键提链] 回写账号取消状态异常 account_id=%s", account_id)
    _update_item(
        run_id,
        account_id,
        status="canceled",
        remote_task_id=remote_task_id,
        message=msg_text[:300],
        error=msg_text,
        failure_code=failure_code[:80],
        completed=True,
    )


def _record_item_unknown(
    run_id: int,
    account_id: int,
    message: str,
    *,
    remote_task_id: str | None = None,
    update_account: bool = True,
) -> None:
    """记录结果待确认状态：批次明细与账号表保持一致，且不进入常规失败重试范围。"""
    msg_text = str(message or "结果待确认，请勿盲目重复提交")[:1000]
    if update_account:
        try:
            db.update_account_extract(
                account_id,
                {
                    "ok": False,
                    "status": "result_unknown",
                    "checked_at": _now_sec(),
                    "job_id": remote_task_id,
                    "error": msg_text[:500],
                    "message": msg_text[:500],
                },
            )
        except Exception:
            logger.exception("[一键提链] 回写账号待确认状态异常 account_id=%s", account_id)
    _update_item(
        run_id,
        account_id,
        status="result_unknown",
        remote_task_id=remote_task_id,
        message=msg_text[:300],
        error=msg_text,
        completed=True,
    )


def _claim_account_for_batch(
    acc_id: int,
    *,
    link_type: str,
    skip_succeeded: bool,
    blocked_domain_checker=None,
) -> tuple[str, dict | None, str]:
    """在同一把账号锁内原子校验账号状态、活跃提链、待确认、skip_succeeded 与忙碌占位。"""
    with db._LOCK:
        acc = db.get_account(acc_id)
        if acc is None:
            return "skipped", None, "账号已被删除"
        if str(acc.get("live_check_status") or "").strip().lower() == "deactivated":
            return "skipped", acc, "账号已废，自动跳过"
        subscribed_plan = _subscribed_plan_label(acc)
        if subscribed_plan is not None:
            reason = (
                f"账号已开通套餐（{subscribed_plan}），自动跳过"
                if subscribed_plan
                else "账号已开通套餐，自动跳过"
            )
            return "skipped", acc, reason
        token = str(acc.get("access_token") or "").strip()
        if not token:
            return "missing_token", acc, "缺少 access_token"
        ext_status = str(acc.get("extract_link_status") or "").strip().lower()
        if ext_status in ("queued", "running"):
            return "skipped", acc, "该账号正在其他提链任务中"
        if str(acc.get("one_stop_status") or "").strip().lower() in ("queued", "running"):
            return "skipped", acc, "该账号正在一条龙任务中"
        if ext_status == "result_unknown":
            return "skipped", acc, "该账号存在待确认提链任务，请先核对结果"
        if skip_succeeded and ext_status == "success":
            return "skipped", acc, "等待期间已提链成功，自动跳过"
        if blocked_domain_checker is not None:
            blocked = blocked_domain_checker(str(acc.get("email") or ""))
            if blocked:
                return "blocked_domain", acc, blocked
        if not db.claim_account_extract(acc_id, trigger="one_click_extract", link_type=link_type):
            return "skipped", acc, "该账号正在其他提链任务中"
        return "claimed", acc, ""


def _mark_items_submitting(run_id: int, account_ids: list[int], *, pix: bool = False) -> None:
    """整批标记为提交中，重启时按服务的在途状态恢复为待确认。"""
    if not account_ids:
        return
    now = _now_iso()
    placeholders = ",".join("?" for _ in account_ids)
    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            f"""UPDATE batch_extract_link_items
                SET status=?, message=?, updated_at=?
                WHERE run_id=? AND status='pending' AND account_id IN ({placeholders})""",
            ["running" if pix else "queued", "PIX 批量提链中…" if pix else "正在向 Lumen Flow 提交…",
             now, run_id, *account_ids],
        )
        row = conn.execute("SELECT status, payload FROM batch_extract_link_runs WHERE id=?", (run_id,)).fetchone()
        if row is not None and row["status"] in ("queued", "running"):
            payload = json.loads(row["payload"])
            payload.update(_recompute_counts_locked(conn, run_id))
            conn.execute(
                "UPDATE batch_extract_link_runs SET payload=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), run_id),
            )


def _wait_interruptible(control: _RunControl, seconds: float) -> bool:
    """可响应停止信号的等待；返回 True 表示收到停止请求。"""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if control.stop_event.is_set():
            return True
        rem = end - time.monotonic()
        if rem <= 0:
            return False
        control.stop_event.wait(min(0.5, rem))


def _sanitize_cdk_info(info: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(info, dict):
        return {}
    return {
        "valid": bool(info.get("valid", True)),
        "remainingUses": info.get("remainingUses"),
        "reservedUses": info.get("reservedUses"),
        "allowedPlans": info.get("allowedPlans") or [],
        "expiresAt": info.get("expiresAt"),
        "flowUses": info.get("flowUses"),
        "defaultConcurrent": info.get("defaultConcurrent"),
        "maxConcurrent": info.get("maxConcurrent"),
        "maxActiveTasks": info.get("maxActiveTasks"),
        "accountSubmissionLimitExempt": bool(info.get("accountSubmissionLimitExempt")),
    }


def _run_lumen_flow_batch(run_id: int, items: list[tuple[int, str]], spec: dict[str, Any], control: _RunControl) -> str:
    options = spec["lumen_options"]
    base = options["api_base"]
    code = lumen_flow_client.configured_cdk()
    payment_method = options["payment_method"]
    link_type = payment_method.lower()
    plan_name = options["plan_name"]
    poll_interval = int(options.get("poll_interval") or 5)
    task_timeout = int(options.get("timeout") or 1800)

    # 1. 启动前校验 CDK 与服务状态
    cdk_info = lumen_flow_client.validate_cdk(code, base_url=base)
    cdk_snapshot = _sanitize_cdk_info(cdk_info)
    _update_run_payload(run_id, cdk_info=cdk_snapshot)

    allowed_plans = [str(p or "").strip().lower() for p in (cdk_info.get("allowedPlans") or []) if str(p or "").strip()]
    if allowed_plans and plan_name not in allowed_plans:
        raise ValueError(f"当前 CDK 不允许套餐 {plan_name}（允许：{', '.join(allowed_plans)}）")

    service_status = lumen_flow_client.get_service_status(base_url=base)
    if service_status.get("acceptingTasks") is False:
        raise RuntimeError("Lumen Flow 服务当前暂停接收新任务（acceptingTasks=false）")

    resolved_mode = lumen_flow_client.resolve_processing_mode(options["processing_mode"], payment_method, service_status)
    _update_run_payload(
        run_id,
        service_status={
            "acceptingTasks": service_status.get("acceptingTasks"),
            "acceptUserProxy": bool(service_status.get("acceptUserProxy")),
            "resolvedProcessingMode": resolved_mode,
            "strictModePaymentMethods": service_status.get("strictModePaymentMethods") or [],
        },
    )

    max_active_limit = max(1, min(int(cdk_info.get("maxActiveTasks") or 100), 500))
    cdk_max_concurrent = int(cdk_info.get("maxConcurrent") or 0)
    req_max_concurrent = options.get("max_concurrent")
    if isinstance(req_max_concurrent, int) and req_max_concurrent > 0:
        if cdk_max_concurrent > 0:
            req_max_concurrent = min(req_max_concurrent, cdk_max_concurrent)
    else:
        req_max_concurrent = None
    submit_chunk_size = min(max_active_limit, 100)

    pending_queue: deque[tuple[int, str]] = deque(items)
    # remote_task_id -> dict(account_ids, status, submitted_at, running_started_at, missing_count, next_poll_at, last_msg)
    active_remote: dict[str, dict[str, Any]] = {}
    skip_succeeded = bool(spec.get("skip_succeeded", True)) or spec.get("scope") in _HISTORY_RETRY_SCOPES
    queue_timeout = max(task_timeout, 10800)  # 文档第 3 节：排队最长 3 小时，与执行时限分开计算
    submit_halted = False
    submit_halt_reason = ""
    queued_cancel_sent = False
    queued_cancel_attempts = 0
    consecutive_poll_errors = 0
    next_submit_at = 0.0

    def handle_terminal_snapshot(tid: str, info: dict[str, Any], snap: dict[str, Any]) -> None:
        acc_ids = [int(x) for x in (info.get("account_ids") or [])]
        st = str(snap.get("status") or "").upper()
        if st == "SUCCEEDED":
            try:
                final = lumen_flow_client.map_snapshot_to_extract_result(snap)
            except Exception as exc:
                for acc_id in acc_ids:
                    _record_item_failure(run_id, acc_id, str(exc), remote_task_id=tid, failure_code="PAYMENT_ARTIFACT_MISSING")
            else:
                for acc_id in acc_ids:
                    _record_item_success(run_id, acc_id, final)
            return
        if st == "CANCELED":
            msg = lumen_flow_client.format_failure(snap)
            for acc_id in acc_ids:
                db.update_account_extract(
                    acc_id,
                    {"ok": False, "status": "stopped", "checked_at": _now_sec(), "job_id": tid, "error": msg, "message": "任务已取消"},
                )
                _update_item(
                    run_id,
                    acc_id,
                    status="canceled",
                    remote_task_id=tid,
                    message="任务已取消",
                    error=msg,
                    failure_code="CANCELED",
                    completed=True,
                )
            return
        # FAILED
        err = lumen_flow_client.format_failure(snap)
        for acc_id in acc_ids:
            _record_item_failure(
                run_id,
                acc_id,
                err,
                remote_task_id=tid,
                failure_code=str(snap.get("failureCode") or ""),
                failure_type=str(snap.get("failureType") or ""),
            )

    while True:
        with _CONTROL_LOCK:
            stop_req = control.stop_requested
            force_cancel = control.force_cancel

        # 停止排队：立刻取消本地未提交项 + 批量取消远端仍在 QUEUED 的任务（失败不误记已取消）
        if stop_req:
            if pending_queue:
                pending_queue.clear()
                _cancel_remaining_pending_items(run_id, "用户已停止排队")
            if not queued_cancel_sent and active_remote:
                queued_tids = [tid for tid, info in active_remote.items() if info.get("status") == "QUEUED"]
                if not queued_tids:
                    queued_cancel_sent = True
                elif queued_cancel_attempts < 3:
                    try:
                        c_resp = lumen_flow_client.cancel_queued_tasks(queued_tids, base_url=base)
                    except Exception as exc:
                        queued_cancel_attempts += 1
                        logger.warning("[一键提链] 批量取消远端排队任务异常(%s/3): %s", queued_cancel_attempts, exc)
                    else:
                        for snap in c_resp.get("tasks") or []:
                            tid = str(snap.get("taskId") or "").strip()
                            st = str(snap.get("status") or "").upper()
                            if tid in active_remote and st in lumen_flow_client.TERMINAL_STATUSES:
                                handle_terminal_snapshot(tid, active_remote.pop(tid), snap)
                        missing_cancel = {str(x).strip() for x in (c_resp.get("missingTaskIds") or []) if x}
                        if missing_cancel and queued_cancel_attempts + 1 < 3:
                            queued_cancel_attempts += 1
                        else:
                            queued_cancel_sent = True
            # 清理 stop_event，避免收尾轮询进行中任务时 _wait_interruptible 空转；
            # 若后续用户点击「强制取消」，stop_batch_extract(force=True) 会再次置位 stop_event。
            if not force_cancel:
                control.stop_event.clear()

            if force_cancel and active_remote:
                for tid, info in list(active_remote.items()):
                    resolved_snap = None
                    try:
                        snap = lumen_flow_client.cancel_task(tid, base_url=base)
                        if str(snap.get("status") or "").upper() in lumen_flow_client.TERMINAL_STATUSES:
                            resolved_snap = snap
                    except Exception as exc:
                        logger.warning("[一键提链] 强制取消远端任务失败 taskId=%s err=%s", tid, exc)
                    if resolved_snap is None:
                        # 文档第 5 节：取消响应超时/404 时先查询原任务，不得伪造 CANCELED
                        try:
                            verify = lumen_flow_client.poll_batch([tid], base_url=base)
                            for s in verify.get("tasks") or []:
                                if str(s.get("taskId") or "").strip() == tid and str(s.get("status") or "").upper() in lumen_flow_client.TERMINAL_STATUSES:
                                    resolved_snap = s
                                    break
                        except Exception:
                            pass
                    popped = active_remote.pop(tid)
                    if resolved_snap is not None:
                        handle_terminal_snapshot(tid, popped, resolved_snap)
                    else:
                        msg = f"取消请求未确认，远端任务状态待核对，请点击「核对待确认」勿盲目重提 [taskId={tid}]"
                        for acc_id in popped.get("account_ids") or []:
                            _record_item_unknown(run_id, int(acc_id), msg, remote_task_id=tid)
                break

        # 1) 按滑动窗口批量提交
        now_mono = time.monotonic()
        if (
            not stop_req
            and not submit_halted
            and pending_queue
            and len(active_remote) < max_active_limit
            and now_mono >= next_submit_at
        ):
            slots = min(max_active_limit - len(active_remote), submit_chunk_size)
            batch_meta: list[tuple[int, str]] = []
            batch_requests: list[dict[str, Any]] = []

            while pending_queue and len(batch_requests) < slots:
                acc_id, fallback_email = pending_queue.popleft()
                claim_state, acc, claim_reason = _claim_account_for_batch(
                    acc_id,
                    link_type=link_type,
                    skip_succeeded=skip_succeeded,
                    blocked_domain_checker=lambda em: lumen_flow_client.check_blocked_email_domain(em, payment_method, service_status),
                )
                if claim_state == "skipped":
                    _update_item(run_id, acc_id, status="skipped", message=claim_reason, completed=True)
                    continue
                if claim_state == "missing_token":
                    _record_item_failure(run_id, acc_id, claim_reason, update_account=False)
                    continue
                if claim_state == "blocked_domain":
                    _record_item_failure(
                        run_id,
                        acc_id,
                        f"当前支付方式 {payment_method} 限制邮箱域名：{claim_reason}",
                        failure_code="BLOCKED_EMAIL_DOMAIN",
                        update_account=False,
                    )
                    continue
                email = str((acc or {}).get("email") or fallback_email or "")
                token = str((acc or {}).get("access_token") or "").strip()
                try:
                    req_item = lumen_flow_client.build_submit_item(
                        cdk=code,
                        access_token=token,
                        options=options,
                        service_status=service_status,
                    )
                except Exception as exc:
                    _record_item_failure(run_id, acc_id, str(exc))
                    continue
                batch_meta.append((acc_id, email))
                batch_requests.append(req_item)

            if batch_requests:
                _mark_items_submitting(run_id, [acc_id for acc_id, _ in batch_meta])
                try:
                    resp = lumen_flow_client.submit_batch(
                        batch_requests,
                        max_concurrent=req_max_concurrent,
                        base_url=base,
                    )
                except Exception as exc:
                    is_explicit_4xx = isinstance(exc, lumen_flow_client.LumenFlowApiError) and 400 <= exc.status_code < 500
                    if is_explicit_4xx:
                        err_text = f"批量提交被拒绝：{exc}"
                        for acc_id, _ in batch_meta:
                            _record_item_failure(run_id, acc_id, err_text)
                    else:
                        # 文档第 3 节：断网/超时/5xx 响应丢失时服务端可能已受理部分任务，记为 result_unknown 防止盲目重试
                        err_text = f"批量提交响应未确认（服务端可能已受理，切勿直接重提）：{exc}"
                        for acc_id, _ in batch_meta:
                            _record_item_unknown(run_id, acc_id, err_text)
                    submit_halted = True
                    submit_halt_reason = err_text
                    _update_run_payload(run_id, error=err_text)
                else:
                    res_by_index = {
                        int(r.get("index")): r
                        for r in (resp.get("results") or [])
                        if isinstance(r, dict) and r.get("index") is not None
                    }
                    requeue_after_active: list[tuple[int, str]] = []
                    checked_503_status = False
                    for idx, (acc_id, email) in enumerate(batch_meta):
                        item_res = res_by_index.get(idx) or {}
                        outcome = str(item_res.get("outcome") or "").upper()
                        if outcome in ("ACCEPTED", "REUSED"):
                            task_snap = item_res.get("task") if isinstance(item_res.get("task"), dict) else {}
                            tid = str(task_snap.get("taskId") or "").strip()
                            if not tid:
                                _record_item_failure(run_id, acc_id, "Lumen Flow 受理成功但未返回 taskId")
                                continue
                            db.mark_account_extract_running(acc_id)
                            snap_status = str(task_snap.get("status") or "QUEUED").upper()
                            if snap_status in lumen_flow_client.TERMINAL_STATUSES:
                                handle_terminal_snapshot(tid, {"account_ids": [acc_id]}, task_snap)
                                continue
                            msg = lumen_flow_client.format_progress(task_snap)
                            db.update_account_extract(
                                acc_id,
                                {
                                    "ok": False,
                                    "status": "running",
                                    "job_id": tid,
                                    "link_type": link_type,
                                    "message": msg,
                                },
                            )
                            item_st = "queued" if snap_status == "QUEUED" else ("result_unknown" if snap_status == "RESULT_UNKNOWN" else "running")
                            _update_item(
                                run_id,
                                acc_id,
                                status=item_st,
                                remote_task_id=tid,
                                link_type=link_type,
                                progress_percent=int(task_snap.get("progressPercent") or 0),
                                current_step=str(task_snap.get("currentStep") or ""),
                                message=msg,
                            )
                            now_sub = time.monotonic()
                            if tid in active_remote:
                                if acc_id not in active_remote[tid]["account_ids"]:
                                    active_remote[tid]["account_ids"].append(acc_id)
                            else:
                                active_remote[tid] = {
                                    "account_ids": [acc_id],
                                    "status": snap_status,
                                    "submitted_at": now_sub,
                                    "running_started_at": None if snap_status == "QUEUED" else now_sub,
                                    "missing_count": 0,
                                    "next_poll_at": 0.0,
                                    "last_msg": msg,
                                }
                        elif outcome == "UNKNOWN":
                            msg = lumen_flow_client.format_submit_rejection(item_res)
                            _record_item_unknown(run_id, acc_id, msg)
                        else:
                            http_st = int(item_res.get("status") or 0)
                            item_code = str(item_res.get("code") or "").strip().upper()
                            # 429 且非账号冷却/日限额 => CDK 活动任务数达上限，等已有任务完成后继续提交
                            is_account_limit = item_code in {
                                "ACCOUNT_FAILURE_COOLDOWN",
                                "ACCOUNT_DAILY_LIMIT",
                                "ACCOUNT_SUBMISSION_RESTRICTED",
                            }
                            if http_st == 429 and not is_account_limit and active_remote:
                                db.update_account_extract(
                                    acc_id,
                                    {"ok": False, "status": "stopped", "message": "等待活动任务槽位释放"},
                                )
                                _update_item(run_id, acc_id, status="pending", message="等待活动任务槽位释放")
                                requeue_after_active.append((acc_id, email))
                                next_submit_at = time.monotonic() + poll_interval
                                continue
                            err_msg = lumen_flow_client.format_submit_rejection(item_res)
                            _record_item_failure(run_id, acc_id, err_msg, failure_code=item_code)
                            if http_st == 403 and ("CDK" in err_msg.upper() or "PLAN_NOT_AVAILABLE" in err_msg.upper()):
                                submit_halted = True
                                submit_halt_reason = f"提交中止：{err_msg}"
                                _update_run_payload(run_id, error=submit_halt_reason)
                            elif http_st == 503 and not checked_503_status:
                                # 区分单账号级 503（如旧支付核对失败）与全局停服：重查 /status 确认 acceptingTasks=false 才中止整批
                                checked_503_status = True
                                try:
                                    latest_st = lumen_flow_client.get_service_status(base_url=base)
                                except Exception:
                                    latest_st = None
                                if isinstance(latest_st, dict) and latest_st.get("acceptingTasks") is False:
                                    submit_halted = True
                                    submit_halt_reason = f"服务端已暂停接收新任务：{err_msg}"
                                    _update_run_payload(run_id, error=submit_halt_reason)
                    if requeue_after_active:
                        for pair in reversed(requeue_after_active):
                            pending_queue.appendleft(pair)

        if submit_halted and pending_queue:
            pending_queue.clear()
            _cancel_remaining_pending_items(run_id, submit_halt_reason or "已停止继续提交")

        if not active_remote:
            if not pending_queue or stop_req or submit_halted:
                break
            _wait_interruptible(control, 1.0)
            continue

        # 2) 等待轮询周期并批量查询所有活动任务
        wait_sec = max(poll_interval, 15) if consecutive_poll_errors > 0 else poll_interval
        _wait_interruptible(control, wait_sec)
        now_mono = time.monotonic()
        poll_ids = [
            tid for tid, info in active_remote.items()
            if now_mono >= float(info.get("next_poll_at") or 0.0)
        ]
        if poll_ids:
            try:
                poll_resp = lumen_flow_client.poll_batch(poll_ids, base_url=base)
            except Exception as exc:
                consecutive_poll_errors += 1
                logger.warning("[一键提链] 批量轮询异常(%s/5): %s", consecutive_poll_errors, exc)
                if consecutive_poll_errors >= 5:
                    err_msg = f"批量轮询连续失败 {consecutive_poll_errors} 次，已保留 taskId 待核对：{exc}"
                    if pending_queue:
                        pending_queue.clear()
                        _cancel_remaining_pending_items(run_id, err_msg)
                    for tid, info in list(active_remote.items()):
                        active_remote.pop(tid, None)
                        item_msg = f"批量轮询连续失败，远端结果待确认，恢复后请点击「核对待确认」[taskId={tid}]：{exc}"
                        for acc_id in info.get("account_ids") or []:
                            _record_item_unknown(run_id, int(acc_id), item_msg, remote_task_id=tid)
                    submit_halted = True
                    submit_halt_reason = err_msg
                    _update_run_payload(run_id, error=err_msg)
                    break
            else:
                consecutive_poll_errors = 0
                tasks_by_id = {
                    str(t.get("taskId") or "").strip(): t
                    for t in (poll_resp.get("tasks") or [])
                    if isinstance(t, dict) and t.get("taskId")
                }
                missing_set = {str(x).strip() for x in (poll_resp.get("missingTaskIds") or []) if x}

                for tid in poll_ids:
                    info = active_remote.get(tid)
                    if info is None:
                        continue
                    acc_ids = [int(x) for x in (info.get("account_ids") or [])]
                    snap = tasks_by_id.get(tid)
                    if snap is not None:
                        info["missing_count"] = 0
                        info["next_poll_at"] = 0.0
                        snap_status = str(snap.get("status") or "").upper()
                        info["status"] = snap_status
                        if snap_status != "QUEUED" and info.get("running_started_at") is None:
                            info["running_started_at"] = time.monotonic()
                        if snap_status in lumen_flow_client.TERMINAL_STATUSES:
                            handle_terminal_snapshot(tid, active_remote.pop(tid), snap)
                            continue
                        msg = lumen_flow_client.format_progress(snap)
                        item_st = (
                            "queued" if snap_status == "QUEUED"
                            else ("result_unknown" if snap_status == "RESULT_UNKNOWN" else "running")
                        )
                        msg_changed = msg != info.get("last_msg")
                        if msg_changed:
                            info["last_msg"] = msg
                        for acc_id in acc_ids:
                            _update_item(
                                run_id,
                                acc_id,
                                status=item_st,
                                remote_task_id=tid,
                                progress_percent=int(snap.get("progressPercent") or 0),
                                current_step=str(snap.get("currentStep") or ""),
                                message=msg,
                            )
                            if msg_changed:
                                db.update_account_extract(
                                    acc_id,
                                    {
                                        "ok": False,
                                        "status": "running",
                                        "job_id": tid,
                                        "link_type": link_type,
                                        "message": msg,
                                    },
                                )
                        if snap.get("pollingRequired") is False:
                            active_remote.pop(tid, None)
                            stop_msg = f"服务端停止轮询（status={snap_status}），请核对 taskId={tid}"
                            for acc_id in acc_ids:
                                _record_item_unknown(run_id, acc_id, stop_msg, remote_task_id=tid)
                    elif tid in missing_set:
                        info["missing_count"] = int(info.get("missing_count") or 0) + 1
                        info["next_poll_at"] = time.monotonic() + 60.0
                        msg = f"快照暂不可用，结果仍待确认（第 {info['missing_count']} 次，切勿重复提交）[taskId={tid}]"
                        for acc_id in acc_ids:
                            _update_item(run_id, acc_id, status="result_unknown", remote_task_id=tid, message=msg)
                        if info["missing_count"] >= 5:
                            active_remote.pop(tid, None)
                            for acc_id in acc_ids:
                                _record_item_unknown(run_id, acc_id, msg, remote_task_id=tid)

        # 3) 检查单任务等待超时（排队最长 3 小时，开始执行后按 task_timeout；超时保留 result_unknown 可继续核对）
        now_mono = time.monotonic()
        for tid, info in list(active_remote.items()):
            run_started = info.get("running_started_at")
            if run_started is None:
                timed_out = (now_mono - float(info["submitted_at"])) >= queue_timeout
            else:
                timed_out = (now_mono - float(run_started)) >= task_timeout
            if timed_out:
                active_remote.pop(tid, None)
                err = f"本地等待超时，远端任务可能仍在执行，请点击「核对待确认」查询最新结果 [taskId={tid}]"
                for acc_id in info.get("account_ids") or []:
                    _record_item_unknown(run_id, int(acc_id), err, remote_task_id=tid)

    # 结束后刷新一次 CDK 余额快照（尽力而为，不影响任务终态）
    try:
        refreshed_cdk = _sanitize_cdk_info(lumen_flow_client.validate_cdk(code, base_url=base))
        _update_run_payload(run_id, cdk_info=refreshed_cdk)
    except Exception:
        pass

    with _CONTROL_LOCK:
        stopped_by_user = control.stop_requested
    return "stopped" if stopped_by_user else "completed"


def _run_pix_batch(run_id: int, items: list[tuple[int, str]], spec: dict, control: _RunControl) -> str:
    opts = spec["_pix_options"]
    cap = pix_client.batch_concurrency(opts)
    skip = spec["skip_succeeded"] or spec["scope"] in _HISTORY_RETRY_SCOPES
    for start in range(0, len(items), pix_client.BATCH_SIZE):
        accounts = {}
        for aid, email in items[start:start + pix_client.BATCH_SIZE]:
            if control.stop_requested:
                break
            state, acc, reason = _claim_account_for_batch(aid, link_type="pix", skip_succeeded=skip)
            if state == "missing_token":
                _record_item_failure(run_id, aid, reason, update_account=False)
            elif state == "skipped" or not db.mark_account_extract_running(aid):
                _update_item(run_id, aid, status="skipped", message=reason or "账号已删除或状态被重置", completed=True)
            else:
                accounts[aid] = (acc.get("email") or email, acc["access_token"].strip())

        if control.stop_requested:
            for aid in accounts:
                db.update_account_extract(aid, {"status": "stopped", "message": "用户已停止排队"})
            break
        if not accounts:
            continue
        concurrency = min(cap, len(accounts))
        _update_run_payload(run_id, workers=concurrency)
        _mark_items_submitting(run_id, list(accounts), pix=True)
        pending = set(accounts)
        batch_unconfirmed = False
        cdk_exhausted_reason = ""
        try:
            for aid, final in pix_client.iter_batch(accounts, opts, concurrency):
                if final["status"] == "success":
                    _record_item_success(run_id, aid, final)
                elif final["status"] == "canceled":
                    msg = final.get("error") or final.get("message") or "PIX 任务已取消"
                    _record_item_canceled(
                        run_id,
                        aid,
                        msg,
                        remote_task_id=final.get("job_id"),
                        failure_code=str(final.get("failure_code") or "PIX_CANCELLED"),
                    )
                    if final.get("cdk_exhausted") and not cdk_exhausted_reason:
                        cdk_exhausted_reason = msg
                elif final["status"] == "failed":
                    _record_item_failure(
                        run_id,
                        aid,
                        final["error"],
                        remote_task_id=final["job_id"],
                        failure_code=str(final.get("failure_code") or ""),
                    )
                else:
                    batch_unconfirmed |= final.get("batch_unconfirmed", False)
                    _record_item_unknown(run_id, aid, final["message"], remote_task_id=final["job_id"])
                pending.remove(aid)
        except pix_client.PixRequestError as exc:
            # 整批提交被远端明确拒收（如 HTTP 422 CDK 无可用次数 / 系统正在准备升级）：
            # 当批账号并未实际执行，统一归入 canceled（跳过/取消），方便后续一键重试跳过/取消项。
            code = f"PIX_HTTP_{exc.status}" if exc.status else "PIX_REJECTED"
            for aid in pending:
                _record_item_canceled(run_id, aid, str(exc), failure_code=code)
            raise
        except Exception:
            for aid in pending:
                _record_item_unknown(run_id, aid, "PIX 结果未确认，请先核对查卡历史")
            raise
        if cdk_exhausted_reason:
            _cancel_remaining_pending_items(run_id, f"任务自动停止：{cdk_exhausted_reason}")
            _update_run_payload(run_id, error=cdk_exhausted_reason)
            return "stopped"
        if batch_unconfirmed and start + pix_client.BATCH_SIZE < len(items):
            raise RuntimeError("PIX 当前批次是否结束尚未确认，已停止提交后续批次")
    if control.stop_requested:
        _cancel_remaining_pending_items(run_id)
        return "stopped"
    return "completed"


def _run_generic_one(acc_id: int, email: str, token: str, provider, link_type: str, cdk: str) -> dict[str, Any]:
    if provider is not None:
        return provider.run(account_id=acc_id, access_token=token)
    # 复用上游 CDK SSE 提链逻辑
    logs: list[str] = []
    last_event = None
    job = extract_link_service._create_extract_job(token=token, link_type=link_type, cdk=cdk)
    job_id = str(job.get("job_id") or "")
    db.update_account_extract(
        acc_id,
        {
            "ok": False,
            "status": "running",
            "job_id": job_id,
            "link_type": link_type,
            "message": "提链任务已创建，等待结果",
            "cdk_remaining": job.get("cdk_remaining"),
        },
    )
    for event, data in extract_link_service._iter_sse_events(job_id=job_id, cdk=cdk):
        last_event = {"event": event, "data": data}
        if event == "log":
            msg = str((data or {}).get("message") or "")[:300]
            if msg:
                logs.append(msg)
                db.update_account_extract(
                    acc_id,
                    {"ok": False, "status": "running", "job_id": job_id, "link_type": link_type, "message": msg},
                )
        elif event == "result":
            result = (data or {}).get("result") if isinstance(data, dict) else {}
            if not isinstance(result, dict):
                result = {}
            return {"ok": True, "status": "success", "job_id": job_id, "link_type": link_type, "result": result, "logs": logs}
        elif event == "error":
            raise RuntimeError(extract_link_service._extract_error_message(data) or "提链任务失败")
        elif event == "done":
            break
    raise RuntimeError(f"提链事件流结束但未返回 result: {last_event}")


def _run_generic_provider_batch(run_id: int, items: list[tuple[int, str]], spec: dict[str, Any], control: _RunControl) -> str:
    provider = spec["_provider_impl"]
    link_type = spec["link_type"]
    workers = int(spec["workers"])
    cdk = "" if provider is not None else extract_link_service._cdk()
    skip_succeeded = bool(spec.get("skip_succeeded", True)) or spec.get("scope") in _HISTORY_RETRY_SCOPES

    pending_iter = iter(items)
    iter_lock = threading.Lock()

    def worker() -> None:
        while True:
            with iter_lock:
                if control.stop_requested:
                    return
                nxt = next(pending_iter, None)
            if nxt is None:
                return
            acc_id, fallback_email = nxt
            claim_state, acc, claim_reason = _claim_account_for_batch(
                acc_id,
                link_type=link_type,
                skip_succeeded=skip_succeeded,
            )
            if claim_state == "skipped":
                _update_item(run_id, acc_id, status="skipped", message=claim_reason, completed=True)
                continue
            if claim_state == "missing_token":
                _record_item_failure(run_id, acc_id, claim_reason, update_account=False)
                continue
            email = str((acc or {}).get("email") or fallback_email or "")
            token = str((acc or {}).get("access_token") or "").strip()
            if not db.mark_account_extract_running(acc_id):
                _update_item(run_id, acc_id, status="skipped", message="账号已删除或状态被重置", completed=True)
                continue
            _update_item(run_id, acc_id, status="running", link_type=link_type, message="正在提链…")
            try:
                final = _run_generic_one(acc_id, email, token, provider, link_type, cdk)
            except Exception as exc:
                _record_item_failure(run_id, acc_id, f"{type(exc).__name__}: {exc}")
            else:
                if final.get("status") == "result_unknown":
                    _record_item_unknown(run_id, acc_id, final.get("message"), remote_task_id=final.get("job_id"))
                else:
                    _record_item_success(run_id, acc_id, final)

    with ThreadPoolExecutor(max_workers=min(workers, max(1, len(items))), thread_name_prefix="batch-extract-worker") as pool:
        futs = [pool.submit(worker) for _ in range(min(workers, max(1, len(items))))]
        for f in futs:
            f.result()

    if control.stop_requested:
        _cancel_remaining_pending_items(run_id, "用户已停止排队")
        return "stopped"
    return "completed"


def _execute_run(run_id: int, items: list[tuple[int, str]], spec: dict[str, Any], control: _RunControl) -> None:
    final_status = "completed"
    run_error = ""
    try:
        _update_run_payload(run_id, status="running")
        if spec["provider"] == "lumen_flow":
            final_status = _run_lumen_flow_batch(run_id, items, spec, control)
        elif spec["provider"] == "pix":
            final_status = _run_pix_batch(run_id, items, spec, control)
        else:
            final_status = _run_generic_provider_batch(run_id, items, spec, control)
    except Exception as exc:
        logger.exception("[一键提链] 批量任务 #%s 异常", run_id)
        final_status = "failed"
        run_error = f"{type(exc).__name__}: {exc}"[:500]
        _cancel_remaining_pending_items(run_id, f"任务异常终止：{run_error}")
    finally:
        with _CONTROL_LOCK:
            control.finishing = True
            _ACTIVE_CONTROLS.pop(run_id, None)
        patch: dict[str, Any] = {}
        if run_error:
            patch["error"] = run_error
        _update_run_payload(run_id, status=final_status, finished_at=_now_sec(), **patch)


def start_batch_extract(**options) -> tuple[dict[str, Any], bool]:
    """创建并后台启动一键提链任务。若已有进行中的一键提链任务，返回 (active_run, False)。"""
    spec = _validate_request(require_auto_list_ready=True, **options)
    now = _now_sec()
    now_ms = _now_iso()

    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        active_row = conn.execute(
            "SELECT payload FROM batch_extract_link_runs WHERE status IN ('queued', 'running')"
        ).fetchone()
        if active_row is not None:
            return json.loads(active_row["payload"]), False

        selected, skipped_succeeded_count, busy_excluded_count, skipped_subscribed_count = _select_accounts(conn, spec)
        if not selected:
            raise ValueError("当前范围没有可提链的账号（已排除已废、无 AT、已开通套餐、忙碌及已提链成功的账号）")

        run_payload: dict[str, Any] = {
            "status": "queued",
            "provider": spec["provider"],
            "provider_label": PROVIDER_LABELS.get(spec["provider"], spec["provider"]),
            "link_type": spec["link_type"],
            "archived": spec["archived"],
            "eligibility": spec["eligibility"],
            "scope": spec["scope"],
            "skip_succeeded": spec["skip_succeeded"],
            "workers": spec["workers"],
            "source_run_id": spec["source_run_id"],
            "failure_categories": spec.get("failure_categories") or [],
            "lumen_options": spec["lumen_options"],
            "auto_list": spec.get("auto_list"),
            "created_at": now,
            "finished_at": None,
            "total_count": len(selected),
            "pending_count": len(selected),
            "queued_count": 0,
            "running_count": 0,
            "active_count": 0,
            "succeeded_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "canceled_count": 0,
            "unknown_count": 0,
            "processed_count": 0,
            "skipped_subscribed_excluded_count": skipped_subscribed_count,
            "skipped_succeeded_excluded_count": skipped_succeeded_count,
            "busy_excluded_count": busy_excluded_count,
            "cdk_info": {},
            "service_status": {},
            "error": "",
        }
        cur = conn.execute(
            """INSERT INTO batch_extract_link_runs(status, provider, link_type, created_at, finished_at, payload)
               VALUES (?, ?, ?, ?, NULL, ?)""",
            ("queued", spec["provider"], spec["link_type"], now, json.dumps(run_payload, ensure_ascii=False)),
        )
        run_id = int(cur.lastrowid)
        run_payload["id"] = run_id
        conn.execute(
            "UPDATE batch_extract_link_runs SET payload=? WHERE id=?",
            (json.dumps(run_payload, ensure_ascii=False), run_id),
        )
        conn.executemany(
            """INSERT INTO batch_extract_link_items
               (run_id, account_id, email, status, link_type, updated_at)
               VALUES (?, ?, ?, 'pending', ?, ?)""",
            [(run_id, acc_id, email, spec["link_type"], now_ms) for acc_id, email in selected],
        )

    if spec.get("auto_list"):
        try:
            from core import batch_auto_list_ext
            batch_auto_list_ext.ensure_extract_link_stream_job(run_id, spec["auto_list"])
        except Exception as exc:
            _update_run_payload(run_id, status="failed", finished_at=_now_sec(), error=f"初始化自动上架失败：{exc}")
            raise

    control = _RunControl()
    with _CONTROL_LOCK:
        _ACTIVE_CONTROLS[run_id] = control
    try:
        _EXECUTOR.submit(_execute_run, run_id, selected, spec, control)
    except Exception as exc:
        with _CONTROL_LOCK:
            _ACTIVE_CONTROLS.pop(run_id, None)
        _update_run_payload(run_id, status="failed", finished_at=_now_sec(), error=f"后台启动失败：{exc}")
        raise
    return _decorate_run(run_payload), True


def resume_canceled_items(run_id: int) -> tuple[dict[str, Any], bool]:
    """原地继续一键提链任务中已取消（canceled）的项：仅重置 canceled -> pending，不触碰成功/失败/跳过/待确认项。"""
    rid = int(run_id)
    now_ms = _now_iso()
    allowed_lumen_keys = (
        "payment_method", "plan_name", "processing_mode", "checkout_country",
        "apply_promotion", "promotion_campaign_id", "promo_code",
        "max_amount_cents", "max_concurrent",
    )

    with closing(_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        active_row = conn.execute(
            "SELECT payload FROM batch_extract_link_runs WHERE status IN ('queued', 'running')"
        ).fetchone()
        if active_row is not None:
            return _decorate_run(json.loads(active_row["payload"])), False

        row = conn.execute(
            "SELECT status, provider, link_type, payload FROM batch_extract_link_runs WHERE id=?",
            (rid,),
        ).fetchone()
        if row is None:
            raise LookupError("一键提链任务不存在")
        cur_status = str(row["status"] or "")
        if cur_status not in ("stopped", "interrupted", "failed", "completed"):
            raise ValueError(f"当前任务状态（{cur_status}）不支持继续取消项")

        orig_provider = str(row["provider"] or "").strip()
        orig_link_type = str(row["link_type"] or "").strip()
        active_provider = link_providers.active()
        cur_provider = active_provider.name if active_provider else "cdk"
        if cur_provider != orig_provider:
            raise ValueError(
                f"当前提链服务（{cur_provider}）与原任务（{orig_provider}）不一致，请先切回原服务再继续，或新建提链任务"
            )
        payload = json.loads(row["payload"])

        lumen_opts: dict[str, Any] | None = None
        if orig_provider == "lumen_flow" and isinstance(payload.get("lumen_options"), dict):
            raw_lumen = payload["lumen_options"]
            lumen_opts = {
                k: raw_lumen[k]
                for k in allowed_lumen_keys
                if k in raw_lumen and raw_lumen[k] is not None
            }
            pm = str(lumen_opts.get("payment_method") or "").strip().upper()
            if pm != "PAYPAL" and not lumen_opts.get("checkout_country"):
                lumen_opts.pop("checkout_country", None)

        raw_workers = payload.get("workers")
        workers_val = (
            None
            if orig_provider == "pix"
            else (raw_workers if type(raw_workers) is int and 1 <= raw_workers <= MAX_WORKERS else None)
        )
        spec = _validate_request(
            archived=payload.get("archived") or "0",
            eligibility=payload.get("eligibility") or "all",
            scope="all",
            skip_succeeded=True,
            workers=workers_val,
            lumen_options=lumen_opts,
        )
        if spec["provider"] != orig_provider:
            raise ValueError(
                f"当前提链服务（{spec['provider']}）与原任务（{orig_provider}）不一致，请先切回原服务再继续，或新建提链任务"
            )
        if orig_provider == "cdk" and orig_link_type and spec["link_type"] != orig_link_type:
            raise ValueError(
                f"当前 CDK 链接类型（{spec['link_type']}）与原任务（{orig_link_type}）不一致，请先切回原类型再继续"
            )

        cancel_rows = conn.execute(
            """SELECT account_id, email
               FROM batch_extract_link_items
               WHERE run_id=? AND status='canceled'
               ORDER BY id ASC""",
            (rid,),
        ).fetchall()
        if not cancel_rows:
            raise ValueError("该任务没有可继续的取消项")
        items = [(int(r["account_id"]), str(r["email"] or "")) for r in cancel_rows]

        conn.execute(
            """UPDATE batch_extract_link_items
               SET status='pending', remote_task_id='', progress_percent=0, current_step='',
                   message='等待继续提交…', error='', failure_code='', failure_type='',
                   completed_at='', updated_at=?
               WHERE run_id=? AND status='canceled'""",
            (now_ms, rid),
        )

        payload.pop("stop_requested", None)
        payload.pop("force_cancel", None)
        payload["status"] = "queued"
        payload["finished_at"] = None
        payload["error"] = ""
        payload["resume_count"] = int(payload.get("resume_count") or 0) + 1
        payload.update(_recompute_counts_locked(conn, rid))
        conn.execute(
            "UPDATE batch_extract_link_runs SET status='queued', finished_at=NULL, payload=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False), rid),
        )

    control = _RunControl()
    with _CONTROL_LOCK:
        _ACTIVE_CONTROLS[rid] = control
    try:
        _EXECUTOR.submit(_execute_run, rid, items, spec, control)
    except Exception as exc:
        with _CONTROL_LOCK:
            _ACTIVE_CONTROLS.pop(rid, None)
        _cancel_remaining_pending_items(rid, f"续跑后台启动失败：{exc}")
        _update_run_payload(rid, status="failed", finished_at=_now_sec(), error=f"续跑后台启动失败：{exc}")
        raise
    return _decorate_run(payload), True


def stop_batch_extract(run_id: int, *, force: bool = False) -> bool:
    """停止继续排队；Lumen Flow 模式下取消远端 QUEUED 任务，force=True 时连同进行中任务一并取消。"""
    with _CONTROL_LOCK:
        control = _ACTIVE_CONTROLS.get(int(run_id))
        if control is None or control.finishing:
            return False
        control.stop_requested = True
        if force:
            control.force_cancel = True
        control.stop_event.set()
    _update_run_payload(int(run_id), stop_requested=True, force_cancel=bool(force))
    return True


def _decorate_run(run: dict[str, Any]) -> dict[str, Any]:
    out = dict(run)
    run_id = int(out.get("id") or 0)
    with _CONTROL_LOCK:
        control = _ACTIVE_CONTROLS.get(run_id)
        if control is not None:
            out["can_stop"] = not control.finishing and not control.stop_requested
            out["can_force_cancel"] = (
                not control.finishing
                and control.stop_requested
                and not control.force_cancel
                and out.get("provider") == "lumen_flow"
                and int(out.get("active_count") or 0) > 0
            )
            out["stop_requested"] = control.stop_requested
            out["force_cancel"] = control.force_cancel
        else:
            out["can_stop"] = False
            out["can_force_cancel"] = False
    status_str = str(out.get("status") or "")
    is_active = status_str in ("queued", "running")
    out["can_resume_canceled"] = (
        (not is_active)
        and status_str in ("stopped", "interrupted", "failed", "completed")
        and int(out.get("canceled_count") or 0) > 0
    )
    return out


def list_runs(limit: int = 20, offset: int = 0) -> dict[str, Any]:
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT payload FROM batch_extract_link_runs ORDER BY id DESC LIMIT ? OFFSET ?",
            (max(1, min(100, int(limit))), max(0, int(offset))),
        ).fetchall()
        active_row = conn.execute(
            "SELECT payload FROM batch_extract_link_runs WHERE status IN ('queued', 'running')"
        ).fetchone()
        total = int(conn.execute("SELECT COUNT(*) FROM batch_extract_link_runs").fetchone()[0])
    items = [_decorate_run(json.loads(r["payload"])) for r in rows]
    active = _decorate_run(json.loads(active_row["payload"])) if active_row else None
    return {"items": items, "total": total, "active": active}


def get_run_detail(
    run_id: int,
    *,
    succeeded_limit: int = 200,
    succeeded_offset: int = 0,
    failed_limit: int = 100,
    failed_offset: int = 0,
    failed_categories: list[str] | None = None,
    skipped_canceled_limit: int = 100,
    skipped_canceled_offset: int = 0,
    active_limit: int = 100,
) -> dict[str, Any] | None:
    """读取一键提链任务实时详情：汇总 + 实时成功列表（最新在前）+ 进行中列表 + 失败列表（含分类汇总与过滤）+ 跳过/取消/待确认列表。"""
    clean_failed_cats = [
        c for c in (str(x or "").strip().lower() for x in (failed_categories or []))
        if c in FAILURE_CATEGORY_KEYS
    ]
    filter_cat_set = set(clean_failed_cats)
    f_limit = max(1, min(500, int(failed_limit)))
    f_offset = max(0, int(failed_offset))
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        row = conn.execute("SELECT payload FROM batch_extract_link_runs WHERE id=?", (int(run_id),)).fetchone()
        if row is None:
            return None
        run = _decorate_run(json.loads(row["payload"]))
        succeeded_rows = conn.execute(
            """SELECT id, account_id, email, status, remote_task_id, link_type,
                      long_url, copy_paste, image_url_png, image_url_svg, expires_at,
                      payment_status, payment_status_checked_at, payment_status_detail,
                      completed_at, updated_at
               FROM batch_extract_link_items
               WHERE run_id=? AND status='succeeded'
               ORDER BY completed_at DESC, id DESC
               LIMIT ? OFFSET ?""",
            (int(run_id), max(1, min(1000, int(succeeded_limit))), max(0, int(succeeded_offset))),
        ).fetchall()
        succeeded_total = int(
            conn.execute(
                "SELECT COUNT(*) FROM batch_extract_link_items WHERE run_id=? AND status='succeeded'",
                (int(run_id),),
            ).fetchone()[0]
        )
        active_rows = conn.execute(
            """SELECT id, account_id, email, status, remote_task_id, link_type,
                      progress_percent, current_step, message, updated_at
               FROM batch_extract_link_items
               WHERE run_id=? AND (
                   status IN ('running', 'queued')
                   OR (status = 'result_unknown' AND COALESCE(completed_at, '') = '')
               )
               ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'result_unknown' THEN 1 ELSE 2 END, updated_at DESC
               LIMIT ?""",
            (int(run_id), max(1, min(500, int(active_limit)))),
        ).fetchall()
        cat_counts: dict[str, int] = {k: 0 for k, _ in FAILURE_CATEGORIES}
        failed_total = 0
        for gr in conn.execute(
            """SELECT failure_code, failure_type, error, message, COUNT(*) AS cnt
               FROM batch_extract_link_items
               WHERE run_id=? AND status='failed'
               GROUP BY failure_code, failure_type, error, message""",
            (int(run_id),),
        ):
            cnt = int(gr["cnt"] or 0)
            failed_total += cnt
            cat = classify_failure(gr["failure_code"], gr["failure_type"], gr["error"], gr["message"])
            cat_counts[cat] = cat_counts.get(cat, 0) + cnt
        failed_categories_summary = [
            {"key": k, "label": label, "count": cat_counts[k]}
            for k, label in FAILURE_CATEGORIES
            if cat_counts.get(k, 0) > 0
        ]
        if filter_cat_set:
            all_failed_rows = conn.execute(
                """SELECT id, account_id, email, status, remote_task_id, link_type,
                          message, error, failure_code, failure_type, completed_at, updated_at
                   FROM batch_extract_link_items
                   WHERE run_id=? AND status='failed'
                   ORDER BY completed_at DESC, id DESC""",
                (int(run_id),),
            ).fetchall()
            matched_failed: list[dict[str, Any]] = []
            for r in all_failed_rows:
                cat = classify_failure(r["failure_code"], r["failure_type"], r["error"], r["message"])
                if cat in filter_cat_set:
                    item = dict(r)
                    item["failure_category"] = cat
                    item["failure_category_label"] = FAILURE_CATEGORY_LABELS.get(cat, cat)
                    matched_failed.append(item)
            failed_filtered_total = len(matched_failed)
            failed_items = matched_failed[f_offset:f_offset + f_limit]
        else:
            failed_rows = conn.execute(
                """SELECT id, account_id, email, status, remote_task_id, link_type,
                          message, error, failure_code, failure_type, completed_at, updated_at
                   FROM batch_extract_link_items
                   WHERE run_id=? AND status='failed'
                   ORDER BY completed_at DESC, id DESC
                   LIMIT ? OFFSET ?""",
                (int(run_id), f_limit, f_offset),
            ).fetchall()
            failed_filtered_total = failed_total
            failed_items = []
            for r in failed_rows:
                item = dict(r)
                cat = classify_failure(item.get("failure_code"), item.get("failure_type"), item.get("error"), item.get("message"))
                item["failure_category"] = cat
                item["failure_category_label"] = FAILURE_CATEGORY_LABELS.get(cat, cat)
                failed_items.append(item)
        skipped_canceled_rows = conn.execute(
            """SELECT id, account_id, email, status, remote_task_id, link_type,
                      message, error, failure_code, failure_type, completed_at, updated_at
               FROM batch_extract_link_items
               WHERE run_id=? AND (
                   status IN ('skipped', 'canceled')
                   OR (status = 'result_unknown' AND COALESCE(completed_at, '') != '')
               )
               ORDER BY CASE WHEN status='result_unknown' THEN 0 ELSE 1 END, completed_at DESC, id DESC
               LIMIT ? OFFSET ?""",
            (
                int(run_id),
                max(1, min(500, int(skipped_canceled_limit))),
                max(0, int(skipped_canceled_offset)),
            ),
        ).fetchall()
        skipped_canceled_total = int(
            conn.execute(
                """SELECT COUNT(*) FROM batch_extract_link_items
                   WHERE run_id=? AND (
                       status IN ('skipped', 'canceled')
                       OR (status = 'result_unknown' AND COALESCE(completed_at, '') != '')
                   )""",
                (int(run_id),),
            ).fetchone()[0]
        )
    return {
        "run": run,
        "succeeded": [dict(r) for r in succeeded_rows],
        "succeeded_total": succeeded_total,
        "active_items": [dict(r) for r in active_rows],
        "failed": failed_items,
        "failed_total": failed_total,
        "failed_filtered_total": failed_filtered_total,
        "failed_categories": failed_categories_summary,
        "skipped_canceled": [dict(r) for r in skipped_canceled_rows],
        "skipped_canceled_total": skipped_canceled_total,
    }


def list_run_account_ids(
    run_id: int,
    *,
    tab: str = "succeeded",
    failed_categories: list[str] | None = None,
) -> list[int] | None:
    """返回一键提链任务指定 Tab 下的去重账号 ID 列表（不限分页；失败 Tab 支持按分类过滤）。"""
    clean_tab = str(tab or "succeeded").strip().lower()
    if clean_tab not in ("succeeded", "active", "failed", "skipped_canceled", "all"):
        raise ValueError("tab 必须为 succeeded / active / failed / skipped_canceled / all")
    filter_cat_set = {
        c for c in (str(x or "").strip().lower() for x in (failed_categories or []))
        if c in FAILURE_CATEGORY_KEYS
    }
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        if conn.execute("SELECT 1 FROM batch_extract_link_runs WHERE id=?", (int(run_id),)).fetchone() is None:
            return None
        if clean_tab == "failed" and filter_cat_set:
            rows = conn.execute(
                """SELECT account_id, failure_code, failure_type, error, message
                   FROM batch_extract_link_items
                   WHERE run_id=? AND status='failed'
                   ORDER BY completed_at DESC, id DESC""",
                (int(run_id),),
            ).fetchall()
            raw_ids = [
                int(r["account_id"])
                for r in rows
                if int(r["account_id"] or 0) > 0
                and classify_failure(r["failure_code"], r["failure_type"], r["error"], r["message"]) in filter_cat_set
            ]
            return list(dict.fromkeys(raw_ids))
        tab_where = {
            "succeeded": "status='succeeded'",
            "active": "(status IN ('running', 'queued') OR (status = 'result_unknown' AND COALESCE(completed_at, '') = ''))",
            "failed": "status='failed'",
            "skipped_canceled": "(status IN ('skipped', 'canceled') OR (status = 'result_unknown' AND COALESCE(completed_at, '') != ''))",
            "all": "1=1",
        }
        rows = conn.execute(
            f"""SELECT account_id FROM batch_extract_link_items
                WHERE run_id=? AND {tab_where[clean_tab]}
                ORDER BY completed_at DESC, id DESC""",
            (int(run_id),),
        ).fetchall()
    return list(dict.fromkeys(int(r["account_id"]) for r in rows if int(r["account_id"] or 0) > 0))


def export_succeeded_items(run_id: int) -> list[dict[str, Any]] | None:
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        exists = conn.execute("SELECT 1 FROM batch_extract_link_runs WHERE id=?", (int(run_id),)).fetchone()
        if exists is None:
            return None
        rows = conn.execute(
            """SELECT account_id, email, link_type, long_url, copy_paste,
                      image_url_png, image_url_svg, expires_at, remote_task_id, completed_at
               FROM batch_extract_link_items
               WHERE run_id=? AND status='succeeded'
               ORDER BY completed_at DESC, id DESC""",
            (int(run_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def _normalize_live_refresh_categories(failure_categories: list[str] | None) -> list[str]:
    if failure_categories is None:
        return ["token_dead"]
    if not isinstance(failure_categories, list):
        raise ValueError("failure_categories 必须为字符串列表")
    out: list[str] = []
    for cat in failure_categories:
        if not isinstance(cat, str):
            raise ValueError("failure_categories 含无效类型")
        c = cat.strip().lower()
        if not c:
            continue
        if c not in FAILURE_CATEGORY_KEYS:
            raise ValueError(f"未知的失败分类：{cat}")
        if c not in out:
            out.append(c)
    return out or ["token_dead"]


def _collect_failed_ids_for_live_refresh(
    run_id: int,
    *,
    failure_categories: list[str] | None = None,
    skip_succeeded: bool = True,
) -> dict[str, Any]:
    if not isinstance(skip_succeeded, bool):
        raise ValueError("skip_succeeded 必须为布尔值")
    clean_cats = _normalize_live_refresh_categories(failure_categories)
    target_cats = set(clean_cats)
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        row = conn.execute("SELECT id FROM batch_extract_link_runs WHERE id=?", (int(run_id),)).fetchone()
        if row is None:
            raise LookupError("一键提链任务不存在")
        item_rows = conn.execute(
            """SELECT account_id, failure_code, failure_type, error, message
               FROM batch_extract_link_items
               WHERE run_id=? AND status='failed'
               ORDER BY completed_at DESC, id DESC""",
            (int(run_id),),
        ).fetchall()
        matched_ids = list(dict.fromkeys(
            int(r["account_id"])
            for r in item_rows
            if int(r["account_id"] or 0) > 0
            and classify_failure(r["failure_code"], r["failure_type"], r["error"], r["message"]) in target_cats
        ))
        candidate_ids: list[int] = []
        skipped_succeeded_count = 0
        extract_busy_count = 0
        missing_count = 0
        if matched_ids:
            ext_expr = "lower(trim(COALESCE(json_extract(payload, '$.extract_link_status'), '')))"
            acc_rows = conn.execute(
                f"SELECT id, ({ext_expr}) AS ext_st FROM accounts WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(matched_ids),),
            ).fetchall()
            status_by_id = {int(r["id"]): str(r["ext_st"] or "") for r in acc_rows}
            for aid in matched_ids:
                if aid not in status_by_id:
                    missing_count += 1
                    continue
                ext_st = status_by_id[aid]
                if ext_st in ("queued", "running"):
                    extract_busy_count += 1
                    continue
                if skip_succeeded and ext_st == "success":
                    skipped_succeeded_count += 1
                    continue
                candidate_ids.append(aid)
    if len(candidate_ids) > 10000:
        raise ValueError("单次最多同时查活刷新 10000 个账号")
    return {
        "run_id": int(run_id),
        "failure_categories": clean_cats,
        "failure_category_labels": [FAILURE_CATEGORY_LABELS[c] for c in clean_cats],
        "matched_ids": matched_ids,
        "candidate_ids": candidate_ids,
        "matched_count": len(matched_ids),
        "skipped_succeeded_count": skipped_succeeded_count,
        "extract_busy_count": extract_busy_count,
        "missing_count": missing_count,
    }


def preview_live_refresh_for_failed(
    run_id: int,
    *,
    failure_categories: list[str] | None = None,
    skip_succeeded: bool = True,
) -> dict[str, Any]:
    """预览提链历史任务中指定失败分类可发起查活刷新 AT 的账号数量。"""
    from core import account_inspection_service

    collected = _collect_failed_ids_for_live_refresh(
        run_id,
        failure_categories=failure_categories,
        skip_succeeded=skip_succeeded,
    )
    candidate_ids = collected["candidate_ids"]
    if candidate_ids:
        insp_preview = account_inspection_service.preview_inspection(
            archived="all",
            mode="live",
            scope="selected",
            account_ids=candidate_ids,
        )
        eligible_count = int(insp_preview.get("total_count") or 0)
    else:
        eligible_count = 0
    inspection_excluded = max(0, len(candidate_ids) - eligible_count)
    return {
        "run_id": collected["run_id"],
        "failure_categories": collected["failure_categories"],
        "failure_category_labels": collected["failure_category_labels"],
        "matched_count": collected["matched_count"],
        "eligible_count": eligible_count,
        "skipped_succeeded_count": collected["skipped_succeeded_count"],
        "extract_busy_count": collected["extract_busy_count"],
        "excluded_deactivated_or_busy_count": inspection_excluded + collected["missing_count"],
        "default_workers": account_inspection_service.DEFAULT_WORKERS,
        "max_workers": account_inspection_service.MAX_WORKERS,
    }


def start_live_refresh_for_failed(
    run_id: int,
    *,
    failure_categories: list[str] | None = None,
    workers: int | None = None,
    skip_succeeded: bool = True,
) -> tuple[dict[str, Any], bool, dict[str, Any]]:
    """对提链历史任务中指定失败分类（默认 AT 失效）的账号启动一轮查活刷新 AT 任务。"""
    from core import account_inspection_service

    if workers is None:
        workers_val = account_inspection_service.DEFAULT_WORKERS
    elif type(workers) is not int or not 1 <= workers <= account_inspection_service.MAX_WORKERS:
        raise ValueError(f"并发线程数必须为 1–{account_inspection_service.MAX_WORKERS} 的整数")
    else:
        workers_val = workers

    collected = _collect_failed_ids_for_live_refresh(
        run_id,
        failure_categories=failure_categories,
        skip_succeeded=skip_succeeded,
    )
    if not collected["matched_ids"]:
        raise ValueError("该任务中没有符合所选失败分类的账号")
    candidate_ids = collected["candidate_ids"]
    if not candidate_ids:
        raise ValueError("所选失败账号均已提链成功、正在提链中或已被删除，无需刷新 AT")

    task, created = account_inspection_service.start_inspection(
        workers=workers_val,
        archived="all",
        mode="live",
        scope="selected",
        account_ids=candidate_ids,
    )
    summary = {
        "run_id": collected["run_id"],
        "failure_categories": collected["failure_categories"],
        "failure_category_labels": collected["failure_category_labels"],
        "matched_count": collected["matched_count"],
        "candidate_count": len(candidate_ids),
        "skipped_succeeded_count": collected["skipped_succeeded_count"],
        "extract_busy_count": collected["extract_busy_count"],
    }
    return task, created, summary


def _sync_account_if_matching_unknown(acc_id: int, tid: str, update_payload: dict[str, Any]) -> bool:
    """仅当账号表仍处于待确认且 job_id 匹配同一远端 taskId 时回写，防止旧批次核对覆盖同账号较新的成功/状态。"""
    with db._LOCK:
        cur = db.get_account(acc_id)
        if cur is None:
            return False
        cur_status = str(cur.get("extract_link_status") or "").strip().lower()
        cur_job = str(cur.get("extract_link_job_id") or "").strip()
        if cur_status != "result_unknown" or cur_job != tid:
            return False
        return db.update_account_extract(acc_id, update_payload)


def refresh_unknown_items(run_id: int) -> dict[str, Any]:
    """对已结束/已中断 Lumen Flow 任务中待确认项做一次批量核对，找回已完成的成功链接。"""
    with closing(_conn()) as conn:
        conn.execute("BEGIN")
        row = conn.execute("SELECT status, provider, payload FROM batch_extract_link_runs WHERE id=?", (int(run_id),)).fetchone()
        if row is None:
            raise LookupError("一键提链任务不存在")
        if row["status"] in ("queued", "running"):
            raise ValueError("任务仍在运行中，会自动轮询更新")
        if row["provider"] != "lumen_flow":
            raise ValueError("仅 Lumen Flow 任务支持按 taskId 核对待确认项")
        payload = json.loads(row["payload"])
        rows = conn.execute(
            """SELECT account_id, remote_task_id FROM batch_extract_link_items
               WHERE run_id=? AND status='result_unknown'""",
            (int(run_id),),
        ).fetchall()

    by_tid: dict[str, list[int]] = {}
    no_task_id_count = 0
    for r in rows:
        tid = str(r["remote_task_id"] or "").strip()
        if lumen_flow_client.is_valid_uuid(tid):
            by_tid.setdefault(tid, []).append(int(r["account_id"]))
        else:
            no_task_id_count += 1
    if not by_tid:
        return {
            "checked": 0, "succeeded": 0, "failed": 0, "canceled": 0,
            "still_unknown": no_task_id_count, "no_task_id": no_task_id_count,
        }

    base = ((payload.get("lumen_options") or {}).get("api_base")) or None
    poll_resp = lumen_flow_client.poll_batch(list(by_tid.keys()), base_url=base)
    tasks_by_id = {
        str(t.get("taskId") or "").strip(): t
        for t in (poll_resp.get("tasks") or [])
        if isinstance(t, dict) and t.get("taskId")
    }
    missing_set = {str(x).strip() for x in (poll_resp.get("missingTaskIds") or []) if x}

    stats = {
        "checked": len(by_tid), "succeeded": 0, "failed": 0, "canceled": 0,
        "still_unknown": no_task_id_count, "no_task_id": no_task_id_count,
    }
    for tid, acc_ids in by_tid.items():
        snap = tasks_by_id.get(tid)
        if snap is None:
            stats["still_unknown"] += len(acc_ids)
            if tid in missing_set:
                msg = f"核对时快照暂不可用，结果仍待确认 [taskId={tid}]"
                for acc_id in acc_ids:
                    if _update_item(run_id, acc_id, status="result_unknown", remote_task_id=tid, message=msg[:300], error=msg, completed=True, expected_status="result_unknown"):
                        _sync_account_if_matching_unknown(acc_id, tid, {"ok": False, "status": "result_unknown", "checked_at": _now_sec(), "job_id": tid, "error": msg[:500], "message": msg[:500]})
            continue
        st = str(snap.get("status") or "").upper()
        if st == "SUCCEEDED":
            try:
                final = lumen_flow_client.map_snapshot_to_extract_result(snap)
            except Exception as exc:
                err_text = str(exc)[:1000]
                for acc_id in acc_ids:
                    if _update_item(run_id, acc_id, status="failed", remote_task_id=tid, message=err_text[:300], error=err_text, failure_code="PAYMENT_ARTIFACT_MISSING", completed=True, expected_status="result_unknown"):
                        stats["failed"] += 1
                        _sync_account_if_matching_unknown(acc_id, tid, {"ok": False, "status": "failed", "checked_at": _now_sec(), "job_id": tid, "error": err_text[:500], "message": err_text[:500]})
            else:
                res = final.get("result") if isinstance(final.get("result"), dict) else {}
                for acc_id in acc_ids:
                    if _update_item(
                        run_id, acc_id, status="succeeded",
                        remote_task_id=str(final.get("job_id") or res.get("task_id") or ""),
                        link_type=str(final.get("link_type") or res.get("payment_method") or ""),
                        long_url=str(res.get("long_url") or ""),
                        copy_paste=str(res.get("copy_paste") or ""),
                        image_url_png=str(res.get("image_url_png") or ""),
                        image_url_svg=str(res.get("image_url_svg") or ""),
                        expires_at=str(res.get("expires_at") or ""),
                        payment_status=str(res.get("payment_status") or ""),
                        progress_percent=100, current_step="DONE", message="提链成功", error="",
                        completed=True, expected_status="result_unknown",
                    ):
                        stats["succeeded"] += 1
                        _sync_account_if_matching_unknown(acc_id, tid, final)
        elif st == "FAILED":
            err = lumen_flow_client.format_failure(snap)[:1000]
            for acc_id in acc_ids:
                if _update_item(
                    run_id, acc_id, status="failed", remote_task_id=tid,
                    message=err[:300], error=err,
                    failure_code=str(snap.get("failureCode") or "")[:80],
                    failure_type=str(snap.get("failureType") or "")[:80],
                    completed=True, expected_status="result_unknown",
                ):
                    stats["failed"] += 1
                    _sync_account_if_matching_unknown(acc_id, tid, {"ok": False, "status": "failed", "checked_at": _now_sec(), "job_id": tid, "error": err[:500], "message": err[:500]})
        elif st == "CANCELED":
            msg = lumen_flow_client.format_failure(snap)
            for acc_id in acc_ids:
                if _update_item(run_id, acc_id, status="canceled", remote_task_id=tid, message="任务已取消", error=msg, failure_code="CANCELED", completed=True, expected_status="result_unknown"):
                    stats["canceled"] += 1
                    _sync_account_if_matching_unknown(acc_id, tid, {"ok": False, "status": "stopped", "checked_at": _now_sec(), "job_id": tid, "error": msg[:500], "message": "任务已取消"})
        else:
            stats["still_unknown"] += len(acc_ids)
            msg = f"核对时远端仍未终态（{lumen_flow_client.format_progress(snap)}），请稍后再次核对 [taskId={tid}]"
            for acc_id in acc_ids:
                if _update_item(run_id, acc_id, status="result_unknown", remote_task_id=tid, message=msg[:300], error=msg, completed=True, expected_status="result_unknown"):
                    _sync_account_if_matching_unknown(acc_id, tid, {"ok": False, "status": "result_unknown", "checked_at": _now_sec(), "job_id": tid, "error": msg[:500], "message": msg[:500]})

    _update_run_payload(int(run_id))
    return stats


def recover_interrupted_runs(reason: str = "WebUI 重启导致一键提链中断，已保留全部已成功结果") -> int:
    """服务启动时将遗留 queued/running 批量提链任务标记为 interrupted；已发出的远端项收口为 result_unknown 以便核对。"""
    now = _now_sec()
    now_ms = _now_iso()
    unknown_reason = "WebUI 重启中断追踪，远端任务可能仍在执行，可点击「核对待确认」查询最新结果"
    submitting_reason = "WebUI 重启时请求已发出但未确认受理结果，请人工核实切勿盲目重提"
    with closing(_conn()) as conn, conn:
        if not conn.execute(
            "SELECT 1 FROM batch_extract_link_runs WHERE status IN ('queued', 'running') LIMIT 1"
        ).fetchone():
            return 0
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id, provider, payload FROM batch_extract_link_runs WHERE status IN ('queued', 'running')"
        ).fetchall()
        unknown_accounts: list[tuple[int, str, str]] = []
        for row in rows:
            run_id = int(row["id"])
            is_lumen = row["provider"] == "lumen_flow"
            # 1) 已有远端 taskId 的排队/运行/活跃待确认项：标为可核对的 result_unknown
            unk_rows = conn.execute(
                """SELECT account_id, remote_task_id FROM batch_extract_link_items
                   WHERE run_id=?
                     AND COALESCE(remote_task_id, '') != ''
                     AND (status IN ('queued', 'running') OR (status='result_unknown' AND COALESCE(completed_at, '') = ''))""",
                (run_id,),
            ).fetchall()
            for ur in unk_rows:
                unknown_accounts.append((int(ur["account_id"]), str(ur["remote_task_id"] or ""), unknown_reason))
            conn.execute(
                """UPDATE batch_extract_link_items
                   SET status='result_unknown', message=?, error=?, updated_at=?, completed_at=?
                   WHERE run_id=?
                     AND COALESCE(remote_task_id, '') != ''
                     AND (status IN ('queued', 'running') OR (status='result_unknown' AND COALESCE(completed_at, '') = ''))""",
                (unknown_reason, unknown_reason, now_ms, now_ms, run_id),
            )
            # Lumen Flow 提交中、PIX 轮询中都可能已被远端受理，但明细还没有远端 ID。
            if is_lumen or row["provider"] == "pix":
                in_flight = "queued" if is_lumen else "running"
                sub_rows = conn.execute(
                    """SELECT account_id FROM batch_extract_link_items
                       WHERE run_id=? AND status=? AND COALESCE(remote_task_id, '') = ''""",
                    (run_id, in_flight),
                ).fetchall()
                for sr in sub_rows:
                    unknown_accounts.append((int(sr["account_id"]), "", submitting_reason))
                conn.execute(
                    """UPDATE batch_extract_link_items
                       SET status='result_unknown', message=?, error=?, updated_at=?, completed_at=?
                       WHERE run_id=? AND status=? AND COALESCE(remote_task_id, '') = ''""",
                    (submitting_reason, submitting_reason, now_ms, now_ms, run_id, in_flight),
                )
            # 2) 其余未完成项标为 canceled
            conn.execute(
                """UPDATE batch_extract_link_items
                   SET status='canceled', message=?, updated_at=?, completed_at=?
                   WHERE run_id=?
                     AND (
                         status IN ('pending', 'queued', 'running')
                         OR (status='result_unknown' AND COALESCE(completed_at, '') = '')
                     )""",
                (reason, now_ms, now_ms, run_id),
            )
            payload = json.loads(row["payload"])
            payload.update(_recompute_counts_locked(conn, run_id))
            payload.update(status="interrupted", finished_at=now, error=reason)
            conn.execute(
                "UPDATE batch_extract_link_runs SET status='interrupted', finished_at=?, payload=? WHERE id=?",
                (now, json.dumps(payload, ensure_ascii=False), run_id),
            )
        recovered_count = len(rows)
    for acc_id, tid, msg in unknown_accounts:
        try:
            db.update_account_extract(
                acc_id,
                {"ok": False, "status": "result_unknown", "checked_at": now, "job_id": tid or None, "error": msg, "message": msg},
            )
        except Exception:
            logger.exception("[一键提链] 启动恢复同步账号待确认状态失败 account_id=%s", acc_id)
    return recovered_count
