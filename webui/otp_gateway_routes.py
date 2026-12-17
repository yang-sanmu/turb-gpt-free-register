# -*- coding: utf-8 -*-
"""CloudMail OTP Gateway WebUI 扩展路由（独立模块，最小化 webui/app.py 改动）。

提供：
- GET  /otp-gateway                       独立接码网关配置、连通测试与按范围一键批量生成页面
- GET  /api/otp-gateway/status            脱敏状态摘要（绝不回显 SIGNING_SECRET）
- POST /api/otp-gateway/config            安全保存网关配置到 .env（SIGNING_SECRET 留空则保持原值）
- POST /api/otp-gateway/health            测试网关 /health 连通性
- GET  /api/accounts/<id>/otp-link        读取单账号已保存的取码链接（不自动覆盖）
- POST /api/accounts/<id>/otp-link        单账号一键生成并保存签名取码链接
- DELETE /api/accounts/<id>/otp-link      清除单账号已保存的取码链接（恢复为未设）
- POST /api/otp-gateway/preview           按已勾选 / 当前筛选 / 归档范围预览可签发数量与跳过原因
- POST /api/otp-gateway/generate          按范围批量签发接码链接与交付文本
"""
from __future__ import annotations

from typing import Any

from flask import jsonify, make_response, render_template, request

from core import otp_gateway_ext as gw


def _no_store_json(payload: dict[str, Any], status: int = 200):
    resp = make_response(jsonify(payload), status)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _parse_bool(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on")
    return bool(raw)


def _clean_multiline_list(raw: Any) -> str:
    if raw is None:
        return "[]"
    if isinstance(raw, str):
        lines = [x.strip() for x in raw.replace(";", "\n").replace(",", "\n").splitlines() if x.strip()]
    elif isinstance(raw, (list, tuple, set)):
        lines = [str(x or "").strip() for x in raw if str(x or "").strip()]
    else:
        lines = [str(raw).strip()] if str(raw).strip() else []
    deduped = list(dict.fromkeys(lines))
    return "\n".join(deduped) if deduped else "[]"


def register_routes(app) -> None:
    @app.get("/otp-gateway")
    def otp_gateway_page():
        return render_template("otp_gateway_page.html")

    @app.get("/api/otp-gateway/status")
    def api_otp_gateway_status():
        return _no_store_json({"ok": True, **gw.get_gateway_status()})

    @app.post("/api/otp-gateway/config")
    def api_otp_gateway_save_config():
        """保存网关配置到 .env；OTP_GATEWAY_SIGNING_SECRET 只写不回显，留空则保留现有密钥。"""
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400

        env_updates: dict[str, str] = {}
        if "base_url" in data or "OTP_GATEWAY_BASE_URL" in data:
            raw_base = str(data.get("base_url", data.get("OTP_GATEWAY_BASE_URL", "")) or "").strip().rstrip("/")
            if raw_base:
                try:
                    raw_base = gw.validate_base_url(raw_base)
                except gw.OtpGatewayError as exc:
                    return jsonify({"ok": False, "error": str(exc)}), 400
            env_updates["OTP_GATEWAY_BASE_URL"] = raw_base

        # 签名密钥只写不回显：仅当显式传入非空字符串或 clear_secret=true 时才修改
        raw_secret = str(
            data.get("signing_secret", data.get("OTP_GATEWAY_SIGNING_SECRET", "")) or ""
        ).strip()
        if raw_secret:
            if any(ch.isspace() for ch in raw_secret):
                return _no_store_json({"ok": False, "error": "SIGNING_SECRET 不能包含空格或换行符"}, 400)
            if len(raw_secret) < 16:
                return _no_store_json({"ok": False, "error": "SIGNING_SECRET 长度至少需要 16 位"}, 400)
            env_updates["OTP_GATEWAY_SIGNING_SECRET"] = raw_secret
        elif bool(data.get("clear_secret")):
            env_updates["OTP_GATEWAY_SIGNING_SECRET"] = ""

        if "default_ttl_seconds" in data or "OTP_GATEWAY_DEFAULT_TTL_SECONDS" in data:
            raw_ttl = data.get("default_ttl_seconds", data.get("OTP_GATEWAY_DEFAULT_TTL_SECONDS"))
            if isinstance(raw_ttl, bool):
                return _no_store_json({"ok": False, "error": "默认有效期必须是整数秒"}, 400)
            try:
                ttl_val = int(raw_ttl)
            except (TypeError, ValueError):
                return _no_store_json({"ok": False, "error": "默认有效期必须是整数秒"}, 400)
            if ttl_val < 60:
                return _no_store_json({"ok": False, "error": "默认有效期不能小于 60 秒"}, 400)
            env_updates["OTP_GATEWAY_DEFAULT_TTL_SECONDS"] = str(ttl_val)

        if "max_ttl_seconds" in data or "OTP_GATEWAY_MAX_TTL_SECONDS" in data:
            raw_max = data.get("max_ttl_seconds", data.get("OTP_GATEWAY_MAX_TTL_SECONDS"))
            if isinstance(raw_max, bool):
                return _no_store_json({"ok": False, "error": "最大有效期上限必须是整数秒（0 表示不限）"}, 400)
            try:
                max_val = int(raw_max)
            except (TypeError, ValueError):
                return _no_store_json({"ok": False, "error": "最大有效期上限必须是整数秒（0 表示不限）"}, 400)
            if max_val < 0:
                return _no_store_json({"ok": False, "error": "最大有效期上限不能为负数"}, 400)
            env_updates["OTP_GATEWAY_MAX_TTL_SECONDS"] = str(max_val)

        if "require_exp" in data or "OTP_GATEWAY_REQUIRE_EXP" in data:
            raw_req = data.get("require_exp", data.get("OTP_GATEWAY_REQUIRE_EXP"))
            flag = (
                raw_req.strip().lower() in ("true", "1", "yes", "on")
                if isinstance(raw_req, str)
                else bool(raw_req)
            )
            env_updates["OTP_GATEWAY_REQUIRE_EXP"] = "True" if flag else "False"

        if "default_endpoint" in data or "OTP_GATEWAY_DEFAULT_ENDPOINT" in data:
            raw_ep = str(
                data.get("default_endpoint", data.get("OTP_GATEWAY_DEFAULT_ENDPOINT", "view")) or "view"
            ).strip().lower()
            if raw_ep not in ("view", "code", "both"):
                return jsonify({"ok": False, "error": "默认链接类型仅支持 view / code / both"}), 400
            env_updates["OTP_GATEWAY_DEFAULT_ENDPOINT"] = raw_ep

        if "allow_icloud" in data or "OTP_GATEWAY_ALLOW_ICLOUD" in data:
            raw_ic = data.get("allow_icloud", data.get("OTP_GATEWAY_ALLOW_ICLOUD"))
            flag = (
                raw_ic.strip().lower() in ("true", "1", "yes", "on")
                if isinstance(raw_ic, str)
                else bool(raw_ic)
            )
            env_updates["OTP_GATEWAY_ALLOW_ICLOUD"] = "True" if flag else "False"

        if "allowed_domains" in data or "OTP_GATEWAY_ALLOWED_DOMAINS" in data:
            raw_dom = data.get("allowed_domains", data.get("OTP_GATEWAY_ALLOWED_DOMAINS"))
            env_updates["OTP_GATEWAY_ALLOWED_DOMAINS"] = _clean_multiline_list(raw_dom)

        if "blocked_emails" in data or "OTP_GATEWAY_BLOCKED_EMAILS" in data:
            raw_blk = data.get("blocked_emails", data.get("OTP_GATEWAY_BLOCKED_EMAILS"))
            env_updates["OTP_GATEWAY_BLOCKED_EMAILS"] = _clean_multiline_list(raw_blk)

        if "proxy_url" in data or "OTP_GATEWAY_PROXY" in data:
            raw_proxy = str(data.get("proxy_url", data.get("OTP_GATEWAY_PROXY", "")) or "").strip()
            if raw_proxy:
                try:
                    raw_proxy = gw.validate_proxy_url(raw_proxy)
                except gw.OtpGatewayError as exc:
                    return jsonify({"ok": False, "error": str(exc)}), 400
            env_updates["OTP_GATEWAY_PROXY"] = raw_proxy

        next_default_ttl = int(env_updates.get("OTP_GATEWAY_DEFAULT_TTL_SECONDS", gw.effective_default_ttl()))
        next_max_ttl = int(env_updates.get("OTP_GATEWAY_MAX_TTL_SECONDS", gw.effective_max_ttl()))
        if next_max_ttl > 0 and next_default_ttl > next_max_ttl:
            return jsonify({"ok": False, "error": "默认有效期不能大于最大允许有效期上限"}), 400

        if not env_updates:
            return jsonify({"ok": False, "error": "没有需要保存的配置项"}), 400

        try:
            import config as _config_pkg
            from config.env_loader import write_env_values

            updated_keys = write_env_values(env_updates)
            _config_pkg.reload_all()
        except Exception as exc:
            return jsonify({"ok": False, "error": f"保存配置失败：{type(exc).__name__}: {exc}"}), 500

        return _no_store_json({
            "ok": True,
            "updated": updated_keys,
            "status": gw.get_gateway_status(),
        })

    @app.post("/api/otp-gateway/health")
    def api_otp_gateway_health():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        base_url = data.get("base_url") if "base_url" in data else None
        raw_proxy = str(data.get("proxy_url") or "").strip() if "proxy_url" in data else ""
        proxy_url = raw_proxy if raw_proxy else None
        try:
            result = gw.check_gateway_health(base_url=base_url, proxy_url=proxy_url)
            return jsonify(result)
        except gw.OtpGatewayError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.get("/api/accounts/<int:acc_id>/otp-link")
    def api_account_otp_link_get(acc_id: int):
        try:
            res = gw.get_account_saved_otp_link(acc_id)
            return _no_store_json({"ok": True, **res})
        except gw.OtpGatewayError as exc:
            status = 404 if "不存在" in str(exc) else 400
            return _no_store_json({"ok": False, "error": str(exc)}, status)

    @app.post("/api/accounts/<int:acc_id>/otp-link")
    def api_account_otp_link(acc_id: int):
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return _no_store_json({"ok": False, "error": "请求体必须是 JSON 对象"}, 400)
        try:
            res = gw.generate_single_account_link(
                acc_id,
                ttl_seconds=data.get("ttl_seconds"),
                endpoint=str(data.get("endpoint") or "both"),
                max_age=data.get("max_age"),
                persist=_parse_bool(data.get("persist"), default=True),
            )
            return _no_store_json({"ok": True, **res})
        except gw.OtpGatewayError as exc:
            status = 404 if "不存在" in str(exc) else 400
            return _no_store_json({"ok": False, "error": str(exc)}, status)

    @app.delete("/api/accounts/<int:acc_id>/otp-link")
    def api_account_otp_link_delete(acc_id: int):
        cleared = gw.clear_account_otp_link(acc_id)
        if not cleared:
            return _no_store_json({"ok": False, "error": "账号不存在"}, 404)
        return _no_store_json({"ok": True, "account_id": acc_id, "is_set": False})

    @app.post("/api/otp-gateway/preview")
    def api_otp_gateway_preview():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        try:
            res = gw.preview_account_links(
                scope=str(data.get("scope") or "filtered"),
                archived=str(data.get("archived", "0")),
                account_ids=data.get("account_ids"),
                filters=data.get("filters"),
                skip_deactivated=bool(data.get("skip_deactivated", False)),
            )
            return jsonify({"ok": True, **res})
        except gw.OtpGatewayError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.post("/api/otp-gateway/generate")
    def api_otp_gateway_generate():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        try:
            res = gw.generate_account_links(
                scope=str(data.get("scope") or "filtered"),
                archived=str(data.get("archived", "0")),
                account_ids=data.get("account_ids"),
                filters=data.get("filters"),
                skip_deactivated=bool(data.get("skip_deactivated", False)),
                ttl_seconds=data.get("ttl_seconds"),
                endpoint=data.get("endpoint"),
                export_format=str(data.get("export_format") or "email_url"),
                max_age=data.get("max_age"),
                persist=_parse_bool(data.get("persist"), default=True),
            )
            return _no_store_json({"ok": True, **res})
        except gw.OtpGatewayError as exc:
            return _no_store_json({"ok": False, "error": str(exc)}, 400)
