# -*- coding: utf-8 -*-
"""链动小铺（wzyp.cn）与销售利润统计独立 WebUI 路由模块（遵循 AGENTS.md）。

通过 `core/db_perf_ext.py` -> `core/wzyp_shop_ext.install_webui(app)` 自动挂载，无需修改上游 `webui/app.py`。

提供以下页面与接口（均受 `webui/auth.py` 全局鉴权保护，写接口与含状态接口均设 `Cache-Control: no-store`）：
- GET  /wzyp-shop                          重定向到主控制台「卡网统计」标签页（`/?tab=wzyp`）
- GET  /api/wzyp/status                    脱敏配置与同步状态摘要（绝不回显 Token/Cookie/密码）
- POST /api/wzyp/config                    保存连接与定时同步配置到 `.env`
- POST /api/wzyp/login                     账号密码（含可选二级密码）一键登录换取并保存 Token
- POST /api/wzyp/test                      检测当前或临时凭证连通性
- GET  /api/wzyp/goods                     获取本地缓存商品列表（支持 `?refresh=1` 先从链动小铺刷新）
- POST /api/wzyp/goods/refresh             强制从链动小铺刷新商品目录
- POST /api/wzyp/goods/<id>/config         更新商品同步开关与默认单号成本（可选回填缺失成本并重算利润）
- POST /api/wzyp/auto-list/preview         预览选中账号自动上架情况（不回显密码/2FA/取码链接）
- POST /api/wzyp/auto-list/execute         执行自动上架（支持勾选缺失 OTP 链接自动生成）+ 成本记录
- POST /api/wzyp/sync                      触发一次手动增量同步（支持可选 `start_date`/`end_date` 区间回补）
- GET  /api/wzyp/sync/logs                 查询同步运行历史
- GET  /api/wzyp/discrepancies             查询待确认/历史同步差异列表
- POST /api/wzyp/discrepancies/<id>/resolve 人工确认处理单条差异（含退款作废计亏/回收未上架、卡网消失回退等）
- GET  /api/wzyp/stats                     查询销售与利润统计（KPI、每日趋势、按商品汇总、订单明细）
- POST /api/wzyp/orders/<trade_no>/cost    修改单笔订单单号成本并立即重算利润
"""
from __future__ import annotations

from typing import Any

from flask import jsonify, make_response, redirect, request

from core import wzyp_shop_ext as shop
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
            raise WzypConfigError("请求体 JSON 格式无效")
        return {}
    if not isinstance(raw, dict):
        raise WzypConfigError("请求体必须是 JSON 对象")
    return raw


def _parse_bool(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on")
    return bool(raw)


def _error_status(exc: Exception) -> int:
    if isinstance(exc, (WzypConfigError, ValueError)):
        return 400
    if isinstance(exc, WzypAuthError):
        return 401
    if isinstance(exc, WzypRateLimitError):
        return 429
    return 502


def register_routes(app) -> None:
    if "wzyp_shop_page" in app.view_functions:
        return

    @app.get("/wzyp-shop")
    def wzyp_shop_page():
        return redirect("/?tab=wzyp", code=302)

    @app.get("/api/wzyp/status")
    def api_wzyp_status():
        return _no_store_json({"ok": True, **shop.get_shop_status()})

    @app.post("/api/wzyp/config")
    def api_wzyp_save_config():
        try:
            body = _read_json_obj()
            res = shop.save_shop_config(body)
            return _no_store_json({"ok": True, **res})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/login")
    def api_wzyp_login():
        try:
            body = _read_json_obj()
            res = shop.login_and_save_token(
                username=body.get("username") if "username" in body else None,
                password=body.get("password") if "password" in body else None,
                safecode=body.get("safecode") if "safecode" in body else None,
                base_url=body.get("base_url") if "base_url" in body else None,
                proxy_url=body.get("proxy_url") if "proxy_url" in body else None,
                save_credentials=_parse_bool(body.get("save_credentials"), default=False),
            )
            return _no_store_json(res)
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/test")
    def api_wzyp_test():
        try:
            body = _read_json_obj()
            res = shop.test_connection(
                base_url=body.get("base_url") if body.get("base_url") else None,
                merchant_token=body.get("merchant_token") if body.get("merchant_token") else None,
                cookie=body.get("cookie") if "cookie" in body and body.get("cookie") else None,
                proxy_url=body.get("proxy_url") if "proxy_url" in body else None,
            )
            return _no_store_json(res)
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.get("/api/wzyp/goods")
    def api_wzyp_goods_list():
        try:
            if _parse_bool(request.args.get("refresh"), default=False):
                res = shop.refresh_goods_catalog()
                return _no_store_json({"ok": True, **res})
            goods = shop.list_local_goods()
            return _no_store_json({"ok": True, "count": len(goods), "goods": goods})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/goods/refresh")
    def api_wzyp_goods_refresh():
        try:
            res = shop.refresh_goods_catalog()
            return _no_store_json({"ok": True, **res})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/goods/<int:goods_id>/config")
    def api_wzyp_goods_config(goods_id: int):
        try:
            body = _read_json_obj()
            sync_en = _parse_bool(body["sync_enabled"]) if "sync_enabled" in body else None
            default_cost = body["default_cost"] if "default_cost" in body else shop.sale_ext._UNSET
            apply_missing = _parse_bool(body.get("apply_missing_orders"), default=False)
            res = shop.update_goods_config(
                goods_id,
                sync_enabled=sync_en,
                default_cost=default_cost,
                apply_missing_orders=apply_missing,
            )
            return _no_store_json({"ok": True, **res})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/auto-list/preview")
    def api_wzyp_auto_list_preview():
        try:
            body = _read_json_obj()
            ids = body.get("account_ids") if "account_ids" in body else body.get("ids")
            raw_gid = body.get("goods_id")
            if isinstance(raw_gid, bool):
                raise WzypConfigError("goods_id 必须是正整数")
            gid = int(raw_gid) if raw_gid not in (None, "") else None
            res = shop.preview_auto_list(
                account_ids=ids,
                goods_id=gid,
                auto_generate_otp=_parse_bool(body.get("auto_generate_otp"), default=True),
            )
            return _no_store_json({"ok": True, **res})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/auto-list/execute")
    def api_wzyp_auto_list_execute():
        try:
            body = _read_json_obj()
            ids = body.get("account_ids") if "account_ids" in body else body.get("ids")
            raw_gid = body.get("goods_id")
            if raw_gid in (None, "") or isinstance(raw_gid, bool):
                raise WzypConfigError("请选择目标上架商品")
            res = shop.execute_auto_list(
                account_ids=ids,
                goods_id=int(raw_gid),
                unit_cost=body.get("unit_cost"),
                save_as_default_cost=_parse_bool(body.get("save_as_default_cost"), default=False),
                auto_generate_otp=_parse_bool(body.get("auto_generate_otp"), default=True),
                first=_parse_bool(body.get("first"), default=False),
                remove_repeat=_parse_bool(body.get("remove_repeat"), default=True),
            )
            return _no_store_json({"ok": True, **res})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/sync")
    def api_wzyp_sync():
        try:
            body = _read_json_obj()
            res = shop.run_sync(
                trigger="manual",
                start_date=str(body.get("start_date") or "").strip() or None,
                end_date=str(body.get("end_date") or "").strip() or None,
                sync_stock=_parse_bool(body.get("sync_stock"), default=True),
            )
            if res.get("ok"):
                code = 200
            elif res.get("busy"):
                code = 409
            elif res.get("error_kind") == "auth":
                code = 401
            elif res.get("error_kind") == "rate_limit":
                code = 429
            elif res.get("error_kind") == "config":
                code = 400
            else:
                code = 502
            return _no_store_json(res, code)
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.get("/api/wzyp/sync/logs")
    def api_wzyp_sync_logs():
        raw_lim = request.args.get("limit", "30")
        try:
            lim = int(raw_lim)
        except ValueError:
            lim = 30
        return _no_store_json({"ok": True, "logs": shop.list_sync_logs(limit=lim)})

    @app.get("/api/wzyp/discrepancies")
    def api_wzyp_discrepancies():
        st = str(request.args.get("status") or "pending").strip().lower()
        try:
            lim = int(request.args.get("limit", "200"))
        except ValueError:
            lim = 200
        items = shop.list_discrepancies(status=st, limit=lim)
        return _no_store_json({"ok": True, "count": len(items), "items": items})

    @app.post("/api/wzyp/discrepancies/<int:discrepancy_id>/resolve")
    def api_wzyp_discrepancy_resolve(discrepancy_id: int):
        try:
            body = _read_json_obj()
            unit_cost = body["unit_cost"] if "unit_cost" in body else shop.sale_ext._UNSET
            res = shop.resolve_discrepancy(
                discrepancy_id,
                action=str(body.get("action") or ""),
                unit_cost=unit_cost,
            )
            return _no_store_json({"ok": True, **res})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.get("/api/wzyp/stats")
    def api_wzyp_stats():
        try:
            date_from = str(request.args.get("date_from") or "").strip()
            date_to = str(request.args.get("date_to") or "").strip()
            raw_gid = str(request.args.get("goods_id") or "").strip()
            gid = int(raw_gid) if raw_gid.isdigit() and int(raw_gid) > 0 else None
            try:
                lim = int(request.args.get("limit_orders", "200"))
            except ValueError:
                lim = 200
            res = shop.get_profit_stats(
                date_from=date_from,
                date_to=date_to,
                goods_id=gid,
                limit_orders=lim,
            )
            return _no_store_json({"ok": True, **res})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))

    @app.post("/api/wzyp/orders/<trade_no>/cost")
    def api_wzyp_order_cost(trade_no: str):
        try:
            body = _read_json_obj()
            if "unit_cost" not in body and "cost" not in body:
                raise WzypConfigError("缺少 unit_cost 字段")
            raw_cost = body["unit_cost"] if "unit_cost" in body else body.get("cost")
            res = shop.update_order_unit_cost(trade_no, raw_cost)
            return _no_store_json({"ok": True, **res})
        except (WzypError, ValueError) as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, _error_status(exc))
