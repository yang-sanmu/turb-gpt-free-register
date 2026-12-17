# -*- coding: utf-8 -*-
"""Colorarr PIX 仅提链接口。每批提交和轮询共用 pixflow_sid。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from urllib.parse import quote, urljoin, urlsplit

from curl_cffi import requests as curl_requests

from config import link_providers as cfg
from core import db

BATCH_SIZE = 500


def _base_url() -> str:
    base = str(cfg.PIX_API_BASE or "").strip().rstrip("/")
    parts = urlsplit(base)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.query or parts.fragment):
        raise ValueError("PIX_API_BASE 必须为有效的服务地址")
    return base


def _cdk(override: str | None = None) -> str:
    code = str(override or cfg.PIX_CDK or "").strip()
    if not code.upper().startswith("EXT-") or len(code) <= 4:
        raise ValueError("请在「提链 → Colorarr PIX」填写 EXT- 开头的仅提链卡密（PIX_CDK）")
    return code


@dataclass(frozen=True)
class Settings:
    base: str
    cdk: str = field(repr=False)
    retry_count: int
    poll_interval: int
    timeout: int


def settings() -> Settings:
    opts = Settings(_base_url(), _cdk(), int(cfg.PIX_RETRY_COUNT), int(cfg.PIX_POLL_INTERVAL), int(cfg.PIX_TIMEOUT))
    if not 1 <= opts.retry_count <= 50:
        raise ValueError("PIX 服务端重试次数必须在 1–50 之间")
    if opts.poll_interval < 1 or opts.timeout < 1:
        raise ValueError("PIX 轮询间隔和等待超时必须为正整数")
    return opts


def _detail(data: dict, *secrets: str) -> str:
    # 只保留错误摘要，绝不将完整响应、请求体或 Cookie 写入账号记录。
    text = str(data.get("error") or data.get("detail") or data.get("message") or data.get("text") or "")
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text[:240]


class PixRequestError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _request(session, url: str, *, timeout: float, secrets: tuple[str, ...], body: dict | None = None) -> dict:
    try:
        if body is None:
            resp = session.get(url, timeout=timeout, allow_redirects=False)
        else:
            resp = session.post(url, json=body, timeout=timeout, allow_redirects=False)
    except curl_requests.exceptions.RequestException as exc:
        raise PixRequestError(f"PIX 请求异常（{type(exc).__name__}）") from None
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not 200 <= resp.status_code < 300:
        detail = _detail(data, *secrets) if isinstance(data, dict) else ""
        raise PixRequestError(f"PIX HTTP {resp.status_code} {detail}".strip(), resp.status_code)
    if not isinstance(data, dict):
        raise PixRequestError("PIX 未返回有效的 JSON 对象")
    if data.get("ok") is False:
        raise PixRequestError(_detail(data, *secrets) or "PIX 请求被拒绝", 400)
    return data


def query_cdk(cdk: str | None = None, *, base: str | None = None) -> dict:
    code = _cdk(cdk)
    with curl_requests.Session(trust_env=False) as session:
        data = _request(session, f"{base or _base_url()}/api/cdk/check", timeout=20, secrets=(code,),
                        body={"code": code, "scope": "extract"})
    if data.get("scope", "extract") != "extract" or data.get("available_uses") is None:
        raise RuntimeError("PIX 未返回仅提链卡的可用次数")
    return {
        "provider": "pix", "remaining": data["available_uses"],
        **{k: data[k] for k in ("used_uses", "reserved_uses", "max_uses", "max_concurrency") if k in data},
    }


def batch_concurrency(opts: Settings) -> int:
    """读取官网 PIX 通道及卡密并发上限。仅在启动一键提链时查询。"""
    with curl_requests.Session(trust_env=False) as session:
        public = _request(session, opts.base + "/api/config/public", timeout=20, secrets=())
    channel = next((c for c in public.get("channels", []) if c.get("id") == "pix"), None)
    if not channel or channel.get("enabled") is False:
        raise ValueError("PIX 通道当前不可用")
    card = query_cdk(opts.cdk, base=opts.base)
    if int(card["remaining"]) <= 0:
        raise ValueError("PIX 提链卡没有可用次数")
    cap = int(card.get("max_concurrency") or 0)
    if cap <= 0:
        # 与官网一致，查卡未直接给出并发时按卡的总次数匹配公开档位。
        uses = int(card.get("max_uses") or 0)
        tier = "small" if uses < 10 else "medium" if uses <= 100 else "large"
        cap = int(public.get("cdk_conc_" + tier) or 0)
    if cap <= 0:
        raise ValueError("未能获取 PIX 提链卡并发上限")
    server = int(public.get("global_max_concurrency") or BATCH_SIZE)
    channel_cap = int(channel.get("max_concurrency") or server)
    return min(BATCH_SIZE, cap, server, channel_cap)


def _unknown(reason: str, batch_id: str = "", *, batch_unconfirmed: bool = False) -> dict:
    batch = f"（批次 {batch_id}）" if batch_id else ""
    message = f"{reason}{batch}，请先在 Colorarr PIX 查卡历史核对结果，避免重复扣次"
    return {"ok": False, "status": "result_unknown", "link_type": "pix", "batch_unconfirmed": batch_unconfirmed,
            "job_id": batch_id, "message": message, "error": message}


def _image_url(value, base: str) -> str:
    url = str(value or "").strip()
    if url.startswith(("/", "https://", "http://", "data:image/png;base64,", "data:image/svg+xml")):
        return urljoin(base + "/", url)
    return ""


def _success(job: dict, batch_id: str, base: str) -> dict:
    raw = job.get("result") if isinstance(job.get("result"), dict) else {}
    link = str(raw.get("pix_link") or raw.get("provider_redirect_url") or raw.get("checkout_url") or "").strip()
    result = {
        "payment_method": "pix",
        "long_url": link,
        "copy_paste": str(raw.get("copy_paste") or "").strip(),
        "image_url_png": _image_url(raw.get("qr_image_png"), base),
        "image_url_svg": _image_url(raw.get("qr_image_svg"), base),
        "expires_at": raw.get("expires_at"),
    }
    if not any(result[k] for k in ("long_url", "copy_paste", "image_url_png", "image_url_svg")):
        return _unknown("PIX 已完成但没有返回支付链接或二维码", batch_id)
    return {"ok": True, "status": "success", "link_type": "pix",
            "job_id": batch_id, "message": "提链成功", "result": result}


def _is_cdk_exhausted_text(text: str) -> bool:
    low = str(text or "").lower()
    if "cdk" not in low and "卡密" not in low:
        return False
    return any(k in low for k in ("扣完", "无可用次数", "余额不足", "用完", "剩余 0 次", "exhausted", "no remaining"))


def _consume_snapshot_jobs(
    jobs: list[dict],
    pending: set[int],
    resolve,
    batch_id: str,
    opts: Settings,
    secrets: tuple[str, ...],
    *,
    is_multi: bool = False,
    cancel_reason: str = "",
) -> tuple[list[tuple[int, dict]], dict[int, tuple[str, int | float | None]]]:
    finals: list[tuple[int, dict]] = []
    pending_states: dict[int, tuple[str, int | float | None]] = {}
    for job in jobs:
        aid = resolve(job)
        if aid not in pending:
            continue
        status = str(job.get("status") or "").lower()
        if status == "done":
            final = _success(job, batch_id, opts.base)
        elif status == "cancelled":
            detail = _detail(job, *secrets)
            if not detail and cancel_reason:
                detail = f"{cancel_reason}，已自动停止该批次"
            msg = f"PIX cancelled {detail}".strip()
            final = {
                "status": "canceled",
                "job_id": batch_id,
                "message": msg,
                "error": msg,
                "failure_code": "PIX_CANCELLED",
                "cdk_exhausted": _is_cdk_exhausted_text(detail),
            }
        elif status in ("error", "failed", "ineligible", "token_dead", "blocked", "promo_removed"):
            detail = _detail(job, *secrets)
            final = {
                "status": "failed",
                "job_id": batch_id,
                "error": f"PIX {status} {detail}".strip(),
                "failure_code": f"PIX_{status.upper()}",
            }
        else:
            if is_multi:
                pct = job.get("percent")
                pending_states[aid] = (status, pct if isinstance(pct, (int, float)) else None)
            continue
        pending.remove(aid)
        finals.append((aid, final))
    return finals, pending_states


def iter_batch(
    accounts: dict[int, tuple[str, str]],
    opts: Settings,
    concurrency: int,
    *,
    cancel_on_timeout: bool = True,
):
    """提交一批 {账号 ID: (邮箱, AT)}，每个账号只产出一次终态，不依赖轮询返回顺序。"""
    if not 1 <= len(accounts) <= BATCH_SIZE or concurrency <= 0:
        raise ValueError("PIX 单批需 1–500 个账号，并发必须为正数")
    tokens = [token for _, token in accounts.values()]
    secrets = (opts.cdk, *tokens)
    ids = list(accounts)
    pending = set(ids)
    by_email = {}
    for aid, (email, _) in accounts.items():
        key = email.strip().lower()
        if key:
            # 同批重复邮箱不能唯一定位账号，改用任务 ID 或批内序号。
            by_email[key] = aid if key not in by_email else None
    by_job = {}

    def resolve(job):
        if not isinstance(job, dict):
            return None
        if len(ids) == 1:
            return ids[0]
        result = job.get("result") if isinstance(job.get("result"), dict) else {}
        email = str(job.get("account_email") or result.get("account_email") or "").strip().lower()
        if by_email.get(email) is not None:
            return by_email[email]
        remote = str(job.get("job_id") or job.get("id") or "")
        if remote in by_job:
            return by_job[remote]
        # 官网提交回执用 index，轮询快照用 batch_index，均从 1 开始。
        index = int(job.get("batch_index") or job.get("index") or 0)
        return ids[index - 1] if 1 <= index <= len(ids) else None

    endpoint = opts.base + "/api/pix/batch"
    is_multi = len(ids) > 1
    effective_conc = min(concurrency, len(ids))
    started_at = time.monotonic()
    idle_deadline = started_at + opts.timeout
    if is_multi:
        # 多账号大批量按无新进度超时计时（每次有任务完成或状态/进度推进自动续期），
        # 并保留按波次估算的绝对上限，避免 500 账号正常执行中途被固定 300 秒截断。
        waves = (len(ids) + effective_conc - 1) // effective_conc
        hard_cap = max(opts.timeout, min(7200, opts.timeout * max(2, waves + 1)))
        hard_deadline = started_at + hard_cap
    else:
        hard_cap = opts.timeout
        hard_deadline = idle_deadline

    with curl_requests.Session(trust_env=False) as session:
        try:
            submitted = _request(session, endpoint, timeout=min(60, opts.timeout), secrets=secrets, body={
                "platform_cdk": opts.cdk, "tokens": tokens, "concurrency": effective_conc,
                "retry_count": opts.retry_count, "use_promo": True, "publisher": {"enabled": False},
            })
        except PixRequestError as exc:
            if 400 <= exc.status < 500 and exc.status != 408:
                raise
            for aid in ids:
                yield aid, _unknown(f"PIX 提交结果不明，{exc}", batch_unconfirmed=True)
            return
        batch_id = str(submitted.get("batch_id") or "").strip()
        if not batch_id:
            for aid in ids:
                yield aid, _unknown("PIX 提交后未返回批次 ID", batch_unconfirmed=True)
            return
        for item in submitted.get("jobs") or []:
            remote = str(item.get("job_id") or item.get("id") or "")
            aid = resolve(item)
            if remote and aid is not None:
                by_job[remote] = aid
        url = endpoint + "/" + quote(batch_id, safe="")
        last_progress = ""
        last_states = None
        errors = 0
        timed_out = False
        reason = f"PIX 等待超过 {opts.timeout} 秒"
        while True:
            deadline = idle_deadline if not is_multi else min(idle_deadline, hard_deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                if is_multi and idle_deadline < hard_deadline:
                    reason = f"PIX 连续 {opts.timeout} 秒无新进度"
                elif is_multi:
                    reason = f"PIX 批次总耗时超过 {hard_cap} 秒"
                else:
                    reason = f"PIX 等待超过 {opts.timeout} 秒"
                break
            try:
                snapshot = _request(session, url, timeout=min(20, remaining), secrets=secrets)
            except PixRequestError as exc:
                # 只重试查询，提交无响应时不可自动重发；放宽瞬断/5xx/429 容错避免误判整批失联。
                errors += 1
                if errors >= 8 or (400 <= exc.status < 500 and exc.status not in (408, 429)):
                    reason = f"PIX 查询失败，{exc}"
                    break
            else:
                errors = 0
                jobs = snapshot.get("jobs") or []
                if not isinstance(jobs, list) or len(jobs) > len(ids) or any(not isinstance(j, dict) for j in jobs):
                    reason = "PIX 返回的任务与提交批次不匹配"
                    break
                before_pending = len(pending)
                finals, pending_states = _consume_snapshot_jobs(
                    jobs, pending, resolve, batch_id, opts, secrets, is_multi=is_multi,
                )
                for aid, final in finals:
                    yield aid, final
                if not pending:
                    return
                if snapshot.get("running") is False:
                    for aid in pending:
                        yield aid, _unknown("PIX 批次已结束但未返回对应任务结果", batch_id)
                    return
                if is_multi:
                    progressed = (len(pending) < before_pending) or (
                        last_states is not None and pending_states != last_states
                    )
                    last_states = pending_states
                    if progressed:
                        idle_deadline = time.monotonic() + opts.timeout
                if len(ids) == 1:
                    job = jobs[0] if jobs else {}
                    progress = "PIX 排队中" if job.get("status") in (None, "queued") else "PIX 提链中"
                    if isinstance(job.get("percent"), (float, int)):
                        progress += f" {job['percent']}%"
                    if progress != last_progress:
                        db.update_account_extract(ids[0], {
                            "ok": False, "status": "running", "job_id": batch_id,
                            "link_type": "pix", "message": progress,
                        })
                        last_progress = progress
            sleep_base = min(10, opts.poll_interval * min(errors, 3)) if errors else opts.poll_interval
            deadline = idle_deadline if not is_multi else min(idle_deadline, hard_deadline)
            time.sleep(min(sleep_base, max(0, deadline - time.monotonic())))

        # 批次超时时主动调用官网 /cancel 收口停滞尾单并确认 running=False，
        # 避免少数尾单卡死导致整轮后续批次全部异常终止。
        if timed_out and cancel_on_timeout:
            try:
                _request(session, url + "/cancel", timeout=20, secrets=secrets, body={})
            except PixRequestError:
                pass
            for attempt in range(6):
                if attempt > 0:
                    time.sleep(min(opts.poll_interval, 2))
                try:
                    snapshot = _request(session, url, timeout=20, secrets=secrets)
                except PixRequestError as exc:
                    if 400 <= exc.status < 500 and exc.status not in (408, 429):
                        break
                    continue
                jobs = snapshot.get("jobs") or []
                if not isinstance(jobs, list) or len(jobs) > len(ids) or any(not isinstance(j, dict) for j in jobs):
                    break
                finals, _ = _consume_snapshot_jobs(
                    jobs, pending, resolve, batch_id, opts, secrets, cancel_reason=reason,
                )
                for aid, final in finals:
                    yield aid, final
                if not pending:
                    return
                if snapshot.get("running") is False:
                    for aid in pending:
                        yield aid, _unknown(f"{reason}，已自动停止该批次", batch_id, batch_unconfirmed=False)
                    return

        for aid in pending:
            yield aid, _unknown(reason, batch_id, batch_unconfirmed=True)


def run_single(*, account_id: int, access_token: str, options: Settings | None = None) -> dict:
    token = access_token.strip()
    if not token:
        raise ValueError("PIX 提链缺少账号访问令牌")
    final = dict(iter_batch({account_id: ("", token)}, options or settings(), 1, cancel_on_timeout=False))[account_id]
    if final["status"] in ("failed", "canceled"):
        raise RuntimeError(final.get("error") or final.get("message") or "PIX 提链失败")
    return final
