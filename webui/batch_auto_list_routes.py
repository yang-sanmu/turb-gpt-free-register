# -*- coding: utf-8 -*-
"""一键提链 / 一条龙 联动链动小铺验活自动上架 WebUI 路由模块（独立扩展，遵循 AGENTS.md）。

通过 `core/db_perf_ext.py` -> `core/batch_auto_list_ext.install_webui(app)` 自动挂载。

提供接口（均受 `webui/auth.py` 保护，响应设置 `Cache-Control: no-store`）：
- POST /api/wzyp/batch-list/preview                             预览批次验活上架预检明细
- POST /api/wzyp/batch-list/start                               创建/更新并启动批次验活上架任务
- GET  /api/wzyp/batch-list/by-source/<source_type>/<run_id>    查询某批次当前上架任务状态与明细
- POST /api/wzyp/batch-list/jobs/<job_id>/retry-failed          手动一键重试失败/指定账号上架
- POST /api/wzyp/batch-list/jobs/<job_id>/pause                 暂停自动上架
- POST /api/wzyp/batch-list/jobs/<job_id>/resume                恢复自动上架
- POST /api/wzyp/batch-list/jobs/<job_id>/stop                  停止自动上架
"""
from __future__ import annotations

from typing import Any

from flask import jsonify, make_response, request

from core import batch_auto_list_ext as bal
from core.wzyp_client import WzypAuthError, WzypConfigError, WzypError, WzypRateLimitError


def _no_store_json(payload: dict[str, Any], status: int = 200):
    resp = make_response(jsonify(payload), status)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _read_json_obj() -> dict[str, Any]:
    raw = request.get_json(silent=True)
    if raw is None:
        if (request.data or b"").strip():
            raise ValueError("请求体 JSON 格式无效")
        return {}
    if not isinstance(raw, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return raw


def _parse_bool(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on")
    return bool(raw)


def _error_status(exc: Exception) -> int:
    if isinstance(exc, LookupError):
        return 404
    if isinstance(exc, (WzypConfigError, ValueError)):
        return 400
    if isinstance(exc, WzypAuthError):
        return 401
    if isinstance(exc, WzypRateLimitError):
        return 429
    return 502


def register_routes(app) -> None:
    if "api_wzyp_batch_list_preview" in app.view_functions:
        return

    @app.post("/api/wzyp/batch-list/preview")
    def api_wzyp_batch_list_preview():
        try:
            body = _read_json_obj()
            raw_gid = body.get("goods_id")
            if isinstance(raw_gid, bool):
                raise ValueError("goods_id 必须是正整数")
            gid = int(raw_gid) if raw_gid not in (None, "") else None
            raw_rid = body.get("source_run_id")
            if raw_rid in (None, "") or isinstance(raw_rid, bool):
                raise ValueError("缺少 source_run_id")
            res = bal.preview_batch_auto_list(
                source_type=str(body.get("source_type") or ""),
                source_run_id=int(raw_rid),
                account_ids=body.get("account_ids"),
                goods_id=gid,
                verify_mode=body.get("verify_mode") or bal.VERIFY_MODE_REFRESH_AT,
                preset_quota_type=body.get("preset_quota_type") or "",
                auto_generate_otp=_parse_bool(body.get("auto_generate_otp"), default=True),
                skip_confirmed_plus=_parse_bool(body.get("skip_confirmed_plus"), default=False),
            )
            return _no_store_json({"ok": True, **res})
        except (WzypError, LookupError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/batch-list/start")
    def api_wzyp_batch_list_start():
        try:
            body = _read_json_obj()
            raw_rid = body.get("source_run_id")
            if raw_rid in (None, "") or isinstance(raw_rid, bool):
                raise ValueError("缺少 source_run_id")
            res = bal.start_batch_auto_list(
                source_type=str(body.get("source_type") or ""),
                source_run_id=int(raw_rid),
                options=body,
                account_ids=body.get("account_ids"),
                mode=body.get("mode"),
                retry_failed=_parse_bool(body.get("retry_failed"), default=True),
            )
            return _no_store_json({"ok": True, **res}, 202)
        except (WzypError, LookupError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.get("/api/wzyp/batch-list/by-source/<source_type>/<int:source_run_id>")
    def api_wzyp_batch_list_by_source(source_type: str, source_run_id: int):
        try:
            include_items = _parse_bool(request.args.get("include_items"), default=True)
            job = bal.get_job_by_source(source_type, source_run_id, include_items=include_items)
            return _no_store_json({"ok": True, "job": job})
        except (WzypError, LookupError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/batch-list/jobs/<int:job_id>/retry-failed")
    def api_wzyp_batch_list_retry_failed(job_id: int):
        try:
            body = _read_json_obj()
            raw_gid = body.get("goods_id")
            if isinstance(raw_gid, bool):
                raise ValueError("goods_id 必须是正整数")
            gid = int(raw_gid) if raw_gid not in (None, "") else None
            unit_cost = body["unit_cost"] if "unit_cost" in body else bal._UNSET
            preset_quota = body["preset_quota_type"] if "preset_quota_type" in body else bal._UNSET
            res = bal.retry_failed_items(
                job_id,
                account_ids=body.get("account_ids"),
                include_not_plus=_parse_bool(body.get("include_not_plus"), default=False),
                only_email_failed=_parse_bool(body.get("only_email_failed"), default=False),
                goods_id=gid,
                unit_cost=unit_cost,
                override_verify_mode=body.get("override_verify_mode"),
                preset_quota_type=preset_quota,
            )
            return _no_store_json({"ok": True, **res}, 202)
        except (WzypError, LookupError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/batch-list/jobs/<int:job_id>/confirm-plus")
    def api_wzyp_batch_list_confirm_plus(job_id: int):
        try:
            body = _read_json_obj()
            raw_gid = body.get("goods_id")
            if isinstance(raw_gid, bool):
                raise ValueError("goods_id 必须是正整数")
            gid = int(raw_gid) if raw_gid not in (None, "") else None
            unit_cost = body["unit_cost"] if "unit_cost" in body else bal._UNSET
            preset_quota = body["preset_quota_type"] if "preset_quota_type" in body else bal._UNSET
            res = bal.confirm_plus_and_list_items(
                job_id,
                account_ids=body.get("account_ids"),
                include_not_plus=_parse_bool(body.get("include_not_plus"), default=True),
                preset_quota_type=preset_quota,
                goods_id=gid,
                unit_cost=unit_cost,
            )
            return _no_store_json({"ok": True, **res}, 202)
        except (WzypError, LookupError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/batch-list/jobs/<int:job_id>/pause")
    def api_wzyp_batch_list_pause(job_id: int):
        try:
            body = _read_json_obj()
            job = bal.pause_job(job_id, reason=str(body.get("reason") or "用户手动暂停"))
            return _no_store_json({"ok": True, "job": job})
        except (WzypError, LookupError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/batch-list/jobs/<int:job_id>/resume")
    def api_wzyp_batch_list_resume(job_id: int):
        try:
            job = bal.resume_job(job_id)
            return _no_store_json({"ok": True, "job": job})
        except (WzypError, LookupError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/batch-list/jobs/<int:job_id>/stop")
    def api_wzyp_batch_list_stop(job_id: int):
        try:
            job = bal.stop_job(job_id)
            return _no_store_json({"ok": True, "job": job})
        except (WzypError, LookupError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))
