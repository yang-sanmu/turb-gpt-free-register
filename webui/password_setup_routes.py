# -*- coding: utf-8 -*-
"""无密码账号纯协议设置密码 WebUI 路由（独立扩展模块，最小化 webui/app.py 改动）。"""
from __future__ import annotations

from flask import jsonify, request

from core import db, password_setup_service


def _read_log_tail(path, *, max_bytes: int = 80_000, running_fn=None) -> dict:
    if not path.exists():
        running = False
        if callable(running_fn):
            try:
                running = bool(running_fn())
            except Exception:
                pass
        return {"ok": True, "log": "", "running": running}
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
        content = fh.read().decode("utf-8", errors="replace")
    running = False
    if callable(running_fn):
        try:
            running = bool(running_fn())
        except Exception:
            pass
    return {"ok": True, "log": content, "running": running}


def _parse_reset_if_exists(data: dict) -> bool:
    raw = data.get("reset_if_exists", False)
    if type(raw) is not bool:
        raise ValueError("reset_if_exists 必须是布尔值")
    return raw


def register_routes(app) -> None:
    @app.post("/api/accounts/<int:acc_id>/password-setup")
    def api_account_password_setup(acc_id: int):
        """为单个本地无密码账号纯协议设置密码。Body {reset_if_exists?, proxy?, trigger?}"""
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        try:
            reset_if_exists = _parse_reset_if_exists(data)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        if not str(acc.get("email") or "").strip():
            return jsonify({"ok": False, "error": "该账号缺少邮箱，无法设置密码"}), 400
        if str(acc.get("live_check_status") or "").strip().lower() == "deactivated":
            return jsonify({"ok": False, "error": "该账号已废，无法设置密码"}), 400
        if password_setup_service.account_has_password(acc):
            return jsonify({"ok": False, "error": "该账号已有密码，仅针对无密码账户"}), 400

        queued = password_setup_service.enqueue_account_password_setup(
            account_id=acc_id,
            trigger=str(data.get("trigger") or "manual") if isinstance(data, dict) else "manual",
            proxy=data.get("proxy") if isinstance(data, dict) and "proxy" in data else None,
            reset_if_exists=reset_if_exists,
        )
        public = {k: v for k, v in queued.items() if k != "future"}
        if queued.get("busy"):
            return jsonify({"ok": False, **public}), 409
        if queued.get("skipped"):
            return jsonify({"ok": False, **public}), 400
        if not queued.get("accepted"):
            return jsonify({"ok": False, **public}), 503
        return jsonify({
            "ok": True,
            "started": True,
            "queue": password_setup_service.queue_settings(),
            **public,
        }), 202

    @app.post("/api/accounts/password-setup-bulk")
    def api_accounts_password_setup_bulk():
        """批量为勾选的本地无密码账号入队纯协议设置密码。Body {account_ids:[...], reset_if_exists?, proxy?}"""
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        ids = data.get("account_ids") if data.get("account_ids") is not None else data.get("ids")
        proxy = data.get("proxy") if "proxy" in data else None
        trigger = str(data.get("trigger") or "manual_bulk")
        try:
            reset_if_exists = _parse_reset_if_exists(data)
            res = password_setup_service.enqueue_accounts_password_setup_bulk(
                ids,
                trigger=trigger,
                proxy=proxy,
                reset_if_exists=reset_if_exists,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(res), 202

    @app.get("/api/accounts/<int:acc_id>/password-setup-log")
    def api_account_password_setup_log(acc_id: int):
        """读取账号最近一次设置密码日志。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        data = _read_log_tail(
            password_setup_service.log_path(acc_id),
            max_bytes=80_000,
            running_fn=lambda: password_setup_service.is_running(acc_id),
        )
        data["account_id"] = acc_id
        data["email"] = acc.get("email")
        data["running"] = bool(
            data.get("running")
            or str(acc.get("password_setup_status") or "") in {"queued", "running"}
        )
        return jsonify(data)
