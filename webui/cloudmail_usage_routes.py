# -*- coding: utf-8 -*-
"""Cloud Mail / OTP Gateway 用量监控独立 WebUI 路由模块（遵循 AGENTS.md）。

通过 `core/db_perf_ext.py` -> `core/cloudmail_usage_ext.install_webui(app)` 自动挂载，
无需修改上游 `webui/app.py`。所有接口均受 `webui/auth.py` 全局鉴权保护，且强制 `no-store`。

提供以下接口：
- GET  /api/cloudmail-usage/status   获取双账号用量快照与脱敏配置（支持 `?force=1` 跳过缓存强制刷新）
- POST /api/cloudmail-usage/config   保存双账号 Account ID、只读 API Token（只写不回显）、代理与告警阈值到 `.env`
- POST /api/cloudmail-usage/test     使用表单或已保存凭据实测一次 Cloudflare Analytics 查询
"""
from __future__ import annotations

from typing import Any

from flask import jsonify, make_response, request

from core import cloudmail_usage_ext as usage_ext


def _no_store_json(payload: dict[str, Any], status: int = 200):
    resp = make_response(jsonify(payload), status)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _read_json_obj() -> dict[str, Any]:
    raw = request.get_json(silent=True)
    if raw is None:
        if (request.data or b"").strip():
            raise usage_ext.CloudMailUsageError("请求体 JSON 格式无效")
        return {}
    if not isinstance(raw, dict):
        raise usage_ext.CloudMailUsageError("请求体必须是 JSON 对象")
    return raw


def _parse_bool(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on")
    return bool(raw)


def register_routes(app) -> None:
    if "api_cloudmail_usage_status" in app.view_functions:
        return

    @app.get("/api/cloudmail-usage/status")
    def api_cloudmail_usage_status():
        force = _parse_bool(request.args.get("force"), default=False)
        try:
            data = usage_ext.get_usage_status(force=force)
            return _no_store_json({"ok": True, **data})
        except usage_ext.CloudMailUsageError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": f"查询异常：{type(exc).__name__}"}, 500)

    @app.post("/api/cloudmail-usage/config")
    def api_cloudmail_usage_config():
        try:
            body = _read_json_obj()
            res = usage_ext.save_usage_config(body)
            return _no_store_json({"ok": True, **res})
        except usage_ext.CloudMailUsageError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": f"保存配置失败：{type(exc).__name__}"}, 500)

    @app.post("/api/cloudmail-usage/test")
    def api_cloudmail_usage_test():
        try:
            body = _read_json_obj()
            res = usage_ext.test_slot_connection(body)
            return _no_store_json({"ok": True, "account": res})
        except usage_ext.CloudMailUsageError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": f"测试失败：{type(exc).__name__}"}, 502)
