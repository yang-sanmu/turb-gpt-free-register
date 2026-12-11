# -*- coding: utf-8 -*-
"""账号限额类型查询 WebUI 路由（独立扩展模块，最小化 webui/app.py 改动）。"""
from __future__ import annotations

from flask import jsonify, request

from core import batch_extract_link_service, db, quota_check_service


def _parse_id_list_arg(raw: str) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            acc_id = int(part)
        except ValueError:
            continue
        if acc_id > 0 and acc_id not in seen:
            seen.add(acc_id)
            ids.append(acc_id)
    return ids


def register_routes(app) -> None:
    @app.post("/api/accounts/check-quota")
    def api_account_check_quota():
        """单账号限额类型查询入队。Body {account_id|id|email, trigger?, proxy?}"""
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        acc_id = data.get("account_id") if data.get("account_id") is not None else data.get("id")
        email = str(data.get("email") or "").strip()
        acc = None
        if acc_id is not None:
            try:
                acc = db.get_account(int(acc_id))
            except Exception:
                acc = None
        if acc is None and email:
            acc = db.get_account_by_email(email)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        token = str(acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400
        queued = quota_check_service.enqueue_account_quota_check(
            account_id=int(acc["id"]),
            email=acc.get("email") or "",
            access_token=token,
            trigger=str(data.get("trigger") or "manual"),
            proxy=data.get("proxy") if "proxy" in data else None,
        )
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued}), 503
        return jsonify({"ok": True, "started": True, **queued}), 202

    @app.post("/api/accounts/check-quota-bulk")
    def api_accounts_check_quota_bulk():
        """批量限额类型查询入队。Body {account_ids:[...], trigger?, proxy?}"""
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        ids = data.get("account_ids") if data.get("account_ids") is not None else data.get("ids")
        proxy = data.get("proxy") if "proxy" in data else None
        trigger = str(data.get("trigger") or "manual_bulk")
        try:
            res = quota_check_service.enqueue_accounts_quota_bulk(
                ids,
                trigger=trigger,
                proxy=proxy,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(res), 202

    @app.post("/api/accounts/extract-link-batch/<int:run_id>/check-quota")
    def api_batch_extract_check_quota(run_id: int):
        """一键提链成功列表批量查限额。Body 可选 {account_ids:[...]}；未传时查询该任务全部成功项。"""
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400

        succeeded_items = batch_extract_link_service.export_succeeded_items(run_id)
        if succeeded_items is None:
            return jsonify({"ok": False, "error": "一键提链任务不存在"}), 404

        succeeded_ids = [int(it["account_id"]) for it in succeeded_items if it.get("account_id")]
        succeeded_set = set(succeeded_ids)
        requested = data.get("account_ids") if isinstance(data, dict) else None
        if requested is not None:
            if not isinstance(requested, list) or not requested:
                return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
            target_ids = []
            seen: set[int] = set()
            for raw in requested:
                try:
                    aid = int(raw)
                except (TypeError, ValueError):
                    continue
                if aid in succeeded_set and aid not in seen:
                    seen.add(aid)
                    target_ids.append(aid)
        else:
            target_ids = list(dict.fromkeys(succeeded_ids))

        if not target_ids:
            return jsonify({"ok": False, "error": "当前暂无可查限额的成功账号"}), 400

        try:
            res = quota_check_service.enqueue_accounts_quota_bulk(
                target_ids,
                trigger="batch_extract_bulk",
                proxy=data.get("proxy") if isinstance(data, dict) and "proxy" in data else None,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        res["run_id"] = run_id
        res["total_targets"] = len(target_ids)
        return jsonify(res), 202

    @app.get("/api/accounts/quota-status")
    def api_accounts_quota_status():
        """按 account_ids 或 run_id 轻量查询账号限额状态，供前端快速轮询。"""
        ids = _parse_id_list_arg(request.args.get("account_ids", ""))
        run_id_raw = str(request.args.get("run_id", "") or "").strip()
        if not ids and run_id_raw:
            try:
                run_id = int(run_id_raw)
            except ValueError:
                return jsonify({"ok": False, "error": "run_id 必须为整数"}), 400
            succeeded_items = batch_extract_link_service.export_succeeded_items(run_id)
            if succeeded_items is None:
                return jsonify({"ok": False, "error": "一键提链任务不存在"}), 404
            ids = [int(it["account_id"]) for it in succeeded_items if it.get("account_id")]

        if len(ids) > 1000:
            ids = ids[:1000]
        snapshots = quota_check_service.get_accounts_quota_snapshot(ids)
        active_count = sum(
            1 for snap in snapshots.values()
            if snap.get("quota_check_status") in ("queued", "running")
        )
        return jsonify({
            "ok": True,
            "items": {str(k): v for k, v in snapshots.items()},
            "active_count": active_count,
            "queue": quota_check_service.queue_settings(),
        })
