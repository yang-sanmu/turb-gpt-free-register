# -*- coding: utf-8 -*-
"""Cloud Mail 封号邮件监控、小铺删库亏损、补发提醒与分段条件封号率独立 WebUI 路由模块（遵循 AGENTS.md）。

通过 `core/db_perf_ext.py` -> `core/ban_monitor_ext.install_webui(app)` 自动挂载，无需修改上游 `webui/app.py`。

提供以下接口（均受 `webui/auth.py` 全局鉴权保护，响应头设 `Cache-Control: no-store`）：
- GET  /api/ban-monitor/status                  配置、同步水位线、待删库数与待补发数摘要
- POST /api/ban-monitor/config                  保存定时监控、自动删库、补发窗口与默认 Plus 成本配置
- POST /api/ban-monitor/sync                    手动触发一次 Cloud Mail 增量封号同步（含标废、删库与补发核对）
- POST /api/ban-monitor/cleanup-stock           手动触发一次待清理封号账号的链动小铺全商品未售删库
- GET  /api/ban-monitor/events                  查询已记录的封号邮件明细
- POST /api/ban-monitor/loss-cost               修改单条封号事件或账号的亏损成本
- GET  /api/ban-monitor/reissues                查询需要补发的订单列表与明细（支持 `?status=pending|reissued|ignored|all`）
- POST /api/ban-monitor/reissues/<id>/resolve   将单条补发提醒标记为已补发 / 忽略 / 恢复待补发
- POST /api/ban-monitor/reissues/resolve-order  将整笔订单的所有补发提醒一键标记为已补发 / 忽略 / 恢复待补发
- GET  /api/ban-monitor/rates                   查询已开通 Plus 账号 1/2/3/4/4+天 分段条件封号率及按开通日期明细
- GET  /api/ban-monitor/logs                    查询封号监控同步运行历史
"""
from __future__ import annotations

from typing import Any

from flask import jsonify, make_response, request

from core import ban_monitor_ext as ban_ext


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


def register_routes(app) -> None:
    if "api_ban_monitor_status" in app.view_functions:
        return

    @app.get("/api/ban-monitor/status")
    def api_ban_monitor_status():
        return _no_store_json({"ok": True, **ban_ext.get_ban_monitor_status()})

    @app.post("/api/ban-monitor/config")
    def api_ban_monitor_config():
        try:
            body = _read_json_obj()
            res = ban_ext.save_ban_monitor_config(body)
            return _no_store_json({"ok": True, **res})
        except ValueError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 500)

    @app.post("/api/ban-monitor/sync")
    def api_ban_monitor_sync():
        try:
            body = _read_json_obj()
            cleanup = _parse_bool(body["cleanup_stock"]) if "cleanup_stock" in body else None
            reset_cursor = _parse_bool(body.get("reset_cursor"), default=False)
            res = ban_ext.run_ban_sync(
                trigger="manual",
                cleanup_stock=cleanup,
                reset_cursor=reset_cursor,
            )
            if res.get("ok"):
                return _no_store_json(res, 200)
            if res.get("busy"):
                return _no_store_json(res, 409)
            return _no_store_json(res, 502)
        except ValueError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 502)

    @app.post("/api/ban-monitor/cleanup-stock")
    def api_ban_monitor_cleanup_stock():
        try:
            res = ban_ext.cleanup_banned_wzyp_stock(
                respect_scheduler_pause=False,
                sweep_listed_deactivated=True,
            )
            code = 200 if res.get("ok") else (409 if res.get("busy") else 502)
            return _no_store_json({**res, "status": ban_ext.get_ban_monitor_status()}, code)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 502)

    @app.get("/api/ban-monitor/events")
    def api_ban_monitor_events():
        try:
            date_from = str(request.args.get("date_from") or "").strip()
            date_to = str(request.args.get("date_to") or "").strip()
            cleanup_status = str(request.args.get("cleanup_status") or "").strip()
            try:
                lim = int(request.args.get("limit", "200"))
            except ValueError:
                lim = 200
            items = ban_ext.list_ban_events(
                date_from=date_from,
                date_to=date_to,
                cleanup_status=cleanup_status,
                limit=lim,
            )
            return _no_store_json({"ok": True, "count": len(items), "items": items})
        except ValueError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)

    @app.post("/api/ban-monitor/loss-cost")
    def api_ban_monitor_loss_cost():
        try:
            body = _read_json_obj()
            raw_eid = body.get("event_id")
            raw_aid = body.get("account_id")
            if isinstance(raw_eid, bool) or isinstance(raw_aid, bool):
                raise ValueError("event_id / account_id 必须是整数")
            event_id = int(raw_eid) if raw_eid not in (None, "") else None
            account_id = int(raw_aid) if raw_aid not in (None, "") else None
            if "unit_cost" not in body and "cost" not in body:
                raise ValueError("缺少 unit_cost 字段")
            raw_cost = body["unit_cost"] if "unit_cost" in body else body.get("cost")
            res = ban_ext.update_ban_loss_cost(event_id=event_id, account_id=account_id, unit_cost=raw_cost)
            return _no_store_json({"ok": True, **res})
        except ValueError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 500)

    @app.get("/api/ban-monitor/reissues")
    def api_ban_monitor_reissues():
        st = str(request.args.get("status") or "pending").strip().lower()
        try:
            lim = int(request.args.get("limit", "200"))
        except ValueError:
            lim = 200
        res = ban_ext.list_reissue_alerts(status=st, limit=lim)
        return _no_store_json({"ok": True, **res})

    @app.post("/api/ban-monitor/reissues/<int:alert_id>/resolve")
    def api_ban_monitor_reissue_resolve(alert_id: int):
        try:
            body = _read_json_obj()
            res = ban_ext.resolve_reissue_alert(
                alert_id=alert_id,
                action=str(body.get("action") or "reissued"),
                note=str(body.get("note") or ""),
            )
            return _no_store_json({"ok": True, **res})
        except ValueError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 500)

    @app.post("/api/ban-monitor/reissues/resolve-order")
    def api_ban_monitor_reissue_resolve_order():
        try:
            body = _read_json_obj()
            trade_no = str(body.get("trade_no") or "").strip()
            if not trade_no:
                raise ValueError("trade_no 不能为空")
            res = ban_ext.resolve_reissue_alert(
                trade_no=trade_no,
                action=str(body.get("action") or "reissued"),
                note=str(body.get("note") or ""),
            )
            return _no_store_json({"ok": True, **res})
        except ValueError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 500)

    @app.get("/api/ban-monitor/rates")
    def api_ban_monitor_rates():
        try:
            paid_from = str(request.args.get("paid_from") or "").strip()
            paid_to = str(request.args.get("paid_to") or "").strip()
            res = ban_ext.get_ban_rate_stats(paid_from=paid_from, paid_to=paid_to)
            return _no_store_json({"ok": True, **res})
        except ValueError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)

    @app.get("/api/ban-monitor/logs")
    def api_ban_monitor_logs():
        try:
            lim = int(request.args.get("limit", "30"))
        except ValueError:
            lim = 30
        return _no_store_json({"ok": True, "logs": ban_ext.list_ban_sync_logs(limit=lim)})
