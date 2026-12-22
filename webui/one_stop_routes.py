# -*- coding: utf-8 -*-
"""「一条龙」（提链 + 支付直充到账）独立 WebUI 路由模块（最小化 webui/app.py 改动）。"""
from __future__ import annotations

import json
from datetime import datetime
from functools import wraps
from flask import Response, jsonify, request

from core import db, one_stop_service


def _format_login_credentials(acc: dict) -> str:
    extra_raw = acc.get("extra_json")
    extra = {}
    if isinstance(extra_raw, str) and extra_raw.strip():
        try:
            extra = json.loads(extra_raw)
        except Exception:
            extra = {}
    elif isinstance(extra_raw, dict):
        extra = extra_raw
    if not isinstance(extra, dict):
        extra = {}
    password = str(extra.get("registration_password") or acc.get("registration_password") or "")
    if password == "未设置":
        password = ""
    email = str(acc.get("email") or "").strip()
    totp = str(acc.get("totp_secret") or "").strip()
    if not (email or password or totp):
        return ""
    return "---".join((email, password, totp))


def _request_options(data: dict) -> dict:
    allowed = {
        "archived",
        "eligibility",
        "scope",
        "skip_succeeded",
        "account_ids",
        "filters",
        "source_run_id",
        "provider",
        "provider_options",
        "auto_list",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"请求含未知参数：{', '.join(sorted(unknown))}")
    return data


def _has_wrapper(fn, attr: str) -> bool:
    cur = fn
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if getattr(cur, attr, False):
            return True
        cur = getattr(cur, "__wrapped__", None)
    return False


def install_webui(app) -> None:
    """将账号列表精简视图补充透出轻量一条龙字段（不侵入上游 _compact_account_for_list）。"""
    from webui import app as webui_app_mod

    orig_compact = webui_app_mod._compact_account_for_list
    if not _has_wrapper(orig_compact, "_one_stop_ext_wrapped"):
        @wraps(orig_compact)
        def _compact_with_one_stop(row: dict) -> dict:
            out = orig_compact(row)
            one_stop_service.attach_public_account_fields(out, row)
            return out

        _compact_with_one_stop._one_stop_ext_wrapped = True
        webui_app_mod._compact_account_for_list = _compact_with_one_stop


def register_routes(app) -> None:
    install_webui(app)

    @app.get("/api/one-stop/status")
    def api_one_stop_status():
        include_remote = request.args.get("include_remote", "1").strip().lower() not in ("0", "false", "no")
        provider = (request.args.get("provider") or "").strip().lower() or None
        try:
            summary = one_stop_service.current_provider_summary(
                provider_name=provider,
                include_remote=include_remote,
            )
            resp = jsonify({"ok": True, **summary})
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/one-stop/preview")
    def api_one_stop_preview():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        try:
            res = one_stop_service.preview_run(**_request_options(data))
            return jsonify({"ok": True, **res})
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/one-stop/runs")
    def api_one_stop_start():
        data = request.get_json(silent=True)
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        try:
            run, created = one_stop_service.start_run(**_request_options(data or {}))
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({
            "ok": created,
            "run": run,
            "error": "" if created else "已有正在执行的一条龙任务，请查看实时进度",
        }), 202 if created else 409

    @app.get("/api/one-stop/runs")
    def api_one_stop_list():
        try:
            page = int(request.args.get("page", 1))
            if not 1 <= page <= 1 + (2**63 - 1) // 20:
                raise ValueError("page 超出范围")
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "page 必须为正整数"}), 400
        result = one_stop_service.list_runs(limit=20, offset=(page - 1) * 20)
        return jsonify({"ok": True, **result})

    @app.get("/api/one-stop/runs/<int:run_id>")
    def api_one_stop_detail(run_id: int):
        try:
            succ_page = max(1, int(request.args.get("succeeded_page", 1)))
            succ_size = max(1, min(500, int(request.args.get("succeeded_size", 200))))
            fail_page = max(1, int(request.args.get("failed_page", 1)))
            fail_size = max(1, min(200, int(request.args.get("failed_size", 100))))
            skip_page = max(1, int(request.args.get("skipped_canceled_page", 1)))
            skip_size = max(1, min(200, int(request.args.get("skipped_canceled_size", 100))))
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "分页参数无效"}), 400
        detail = one_stop_service.get_run_detail(
            run_id,
            succeeded_limit=succ_size,
            succeeded_offset=(succ_page - 1) * succ_size,
            failed_limit=fail_size,
            failed_offset=(fail_page - 1) * fail_size,
            skipped_canceled_limit=skip_size,
            skipped_canceled_offset=(skip_page - 1) * skip_size,
        )
        if detail is None:
            return jsonify({"ok": False, "error": "一条龙任务不存在"}), 404
        return jsonify({"ok": True, **detail})

    @app.get("/api/one-stop/runs/<int:run_id>/account-ids")
    def api_one_stop_account_ids(run_id: int):
        tab = str(request.args.get("tab", "succeeded") or "succeeded").strip().lower()
        try:
            ids = one_stop_service.list_run_account_ids(run_id, tab=tab)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if ids is None:
            return jsonify({"ok": False, "error": "一条龙任务不存在"}), 404
        return jsonify({"ok": True, "run_id": run_id, "tab": tab, "account_ids": ids, "count": len(ids)})

    @app.post("/api/one-stop/runs/<int:run_id>/stop")
    def api_one_stop_stop(run_id: int):
        data = request.get_json(silent=True)
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        raw_mode = (data or {}).get("mode", "local")
        if raw_mode is not None and not isinstance(raw_mode, str):
            return jsonify({"ok": False, "error": "mode 必须为字符串"}), 400
        mode = str(raw_mode or "local").strip().lower()
        try:
            stopped = one_stop_service.stop_run(run_id, mode=mode)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if not stopped:
            return jsonify({"ok": False, "error": "当前没有可停止的一条龙任务"}), 409
        resp = jsonify({"ok": True, "mode": mode})
        resp.headers["Cache-Control"] = "no-store"
        return resp, 202

    @app.post("/api/one-stop/runs/<int:run_id>/remote-action")
    def api_one_stop_remote_action(run_id: int):
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"action"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        raw_action = data.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            return jsonify({"ok": False, "error": "action 必须为非空字符串"}), 400
        action = raw_action.strip().lower()
        try:
            res, is_async = one_stop_service.execute_run_remote_action(run_id, action)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        resp = jsonify({"ok": True, "async": is_async, **res})
        resp.headers["Cache-Control"] = "no-store"
        return resp, 202 if is_async else 200

    @app.post("/api/one-stop/provider-action")
    def api_one_stop_provider_action():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"provider", "action", "params"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        raw_action = data.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            return jsonify({"ok": False, "error": "action 必须为非空字符串"}), 400
        action = raw_action.strip().lower()
        raw_provider = data.get("provider")
        if raw_provider is not None and not isinstance(raw_provider, str):
            return jsonify({"ok": False, "error": "provider 必须为字符串"}), 400
        provider = raw_provider.strip().lower() if isinstance(raw_provider, str) and raw_provider.strip() else None
        raw_params = data.get("params")
        if raw_params is not None and not isinstance(raw_params, dict):
            return jsonify({"ok": False, "error": "params 必须为 JSON 对象"}), 400
        params = raw_params or {}
        try:
            res = one_stop_service.execute_provider_action(provider, action, params)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        resp = jsonify({"ok": True, **res})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/one-stop/runs/<int:run_id>/sync")
    def api_one_stop_sync(run_id: int):
        try:
            stats = one_stop_service.sync_run(run_id)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, **stats})

    @app.post("/api/one-stop/runs/<int:run_id>/resume")
    def api_one_stop_resume(run_id: int):
        try:
            run, resumed = one_stop_service.resume_run(run_id)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({
            "ok": resumed,
            "run": run,
            "error": "" if resumed else "已有正在执行的一条龙任务，请等待完成后再续跑",
        }), 202 if resumed else 409

    @app.post("/api/one-stop/runs/<int:run_id>/unlock-unknown")
    def api_one_stop_unlock_unknown(run_id: int):
        try:
            res = one_stop_service.unlock_unknown_items(run_id)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, **res})

    @app.post("/api/one-stop/runs/<int:run_id>/check-plans/preview")
    def api_one_stop_check_plans_preview(run_id: int):
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"only_unconfirmed_plus", "mode"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        try:
            res = one_stop_service.preview_plan_check_for_run(
                run_id,
                only_unconfirmed_plus=data.get("only_unconfirmed_plus", True),
                mode=data.get("mode", "plan"),
            )
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, **res})

    @app.post("/api/one-stop/runs/<int:run_id>/check-plans")
    def api_one_stop_check_plans(run_id: int):
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"only_unconfirmed_plus", "workers", "mode"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        try:
            task, created, summary = one_stop_service.start_plan_check_for_run(
                run_id,
                only_unconfirmed_plus=data.get("only_unconfirmed_plus", True),
                workers=data.get("workers"),
                mode=data.get("mode", "plan"),
            )
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({
            "ok": created,
            "task": task,
            **summary,
            "error": "" if created else "已有正在进行的账号巡检/查套餐任务，请等待完成",
        }), 202 if created else 409

    @app.post("/api/one-stop/runs/<int:run_id>/check-quota")
    def api_one_stop_check_quota(run_id: int):
        """对一条龙已到账账号批量查限额（使用现有 AT，不自动查活；AT 过期请先执行一键刷新 AT）。"""
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"account_ids", "only_unconfirmed_plus", "proxy"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        try:
            res = one_stop_service.start_quota_check_for_run(
                run_id,
                account_ids=data.get("account_ids"),
                only_unconfirmed_plus=data.get("only_unconfirmed_plus", False),
                proxy=data.get("proxy") if "proxy" in data else None,
            )
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify(res), 202

    @app.post("/api/one-stop/runs/<int:run_id>/refresh-failed-at/preview")
    def api_one_stop_refresh_failed_preview(run_id: int):
        try:
            res = one_stop_service.preview_live_refresh_for_failed(run_id)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, **res})

    @app.post("/api/one-stop/runs/<int:run_id>/refresh-failed-at")
    def api_one_stop_refresh_failed(run_id: int):
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"workers"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        try:
            task, created, summary = one_stop_service.start_live_refresh_for_failed(
                run_id,
                workers=data.get("workers"),
            )
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({
            "ok": created,
            "task": task,
            **summary,
            "error": "" if created else "已有正在进行的账号巡检/查活任务，请等待完成",
        }), 202 if created else 409

    @app.get("/api/one-stop/runs/<int:run_id>/export")
    def api_one_stop_export(run_id: int):
        items = one_stop_service.export_succeeded_items(run_id)
        if items is None:
            return jsonify({"ok": False, "error": "一条龙任务不存在"}), 404
        fmt = (request.args.get("format") or "emails").strip().lower()
        lines: list[str] = []
        if fmt in ("tokens", "login_credentials", "login_credentials_with_otp"):
            from core import db_perf_ext, otp_gateway_ext
            acc_ids = [int(it.get("account_id") or 0) for it in items if int(it.get("account_id") or 0) > 0]
            acc_map = db_perf_ext.get_accounts_by_ids(db, acc_ids)
            for item in items:
                acc_id = int(item.get("account_id") or 0)
                acc = acc_map.get(acc_id)
                if not acc:
                    continue
                if fmt == "tokens":
                    val = str(acc.get("access_token") or "").strip()
                elif fmt == "login_credentials_with_otp":
                    val = otp_gateway_ext.format_login_credentials_with_otp(acc)
                else:
                    val = _format_login_credentials(acc)
                if val:
                    lines.append(val)
        elif fmt == "email_paid_at":
            for item in items:
                em = str(item.get("email") or "").strip()
                paid = str(item.get("paid_at") or "").strip()
                if em:
                    lines.append(f"{em}----{paid}" if paid else em)
        else:
            for item in items:
                em = str(item.get("email") or "").strip()
                if em:
                    lines.append(em)
        content = "\n".join(lines) + ("\n" if lines else "")
        if request.args.get("raw", "").strip() == "1":
            resp = jsonify({"ok": True, "count": len(lines), "text": content})
            resp.headers["Cache-Control"] = "no-store"
            return resp
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"one_stop_run{run_id}_{fmt}_{ts}.txt"
        return Response(
            content,
            mimetype="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )
