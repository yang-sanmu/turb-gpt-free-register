# -*- coding: utf-8 -*-
"""Lumen Flow 与一键批量提链 WebUI 路由（独立扩展模块，最小化 webui/app.py 改动）。"""
from __future__ import annotations

import json
from datetime import datetime
from flask import Response, jsonify, request

from core import (
    batch_extract_link_service,
    db,
    lumen_flow_client,
    pix_payment_status_service,
    quota_check_service,
)


def _format_login_credentials(acc: dict) -> str:
    """与上游 webui/app.py 的 login_credentials 保持一致：邮箱---密码---2FA密钥。"""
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


def _batch_request_options(data: dict) -> dict:
    allowed = {
        "archived",
        "eligibility",
        "scope",
        "skip_succeeded",
        "workers",
        "account_ids",
        "filters",
        "source_run_id",
        "failure_categories",
        "lumen_options",
        "auto_list",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"请求含未知参数：{', '.join(sorted(unknown))}")
    return data


def register_routes(app) -> None:
    @app.get("/api/extract-link/lumen-flow/status")
    def api_lumen_flow_status():
        """返回当前提链服务配置摘要，并在使用或指定 Lumen Flow 时查询 /status 与可选 CDK 余额。"""
        summary = batch_extract_link_service.current_provider_summary()
        include_status = request.args.get("include_status", "1").strip().lower() not in ("0", "false", "no")
        include_cdk = request.args.get("include_cdk", "1").strip().lower() not in ("0", "false", "no")
        force_lumen = request.args.get("provider", "").strip().lower() == "lumen_flow"

        resp: dict = {"ok": True, **summary}
        if summary.get("provider") != "lumen_flow" and not force_lumen:
            return jsonify(resp)

        if include_status:
            try:
                resp["service_status"] = lumen_flow_client.get_service_status()
            except Exception as exc:
                resp["service_status_error"] = str(exc)

        if include_cdk and summary.get("has_cdk"):
            try:
                cdk_raw = lumen_flow_client.validate_cdk()
                resp["cdk_info"] = batch_extract_link_service._sanitize_cdk_info(cdk_raw)
            except Exception as exc:
                resp["cdk_error"] = str(exc)
        return jsonify(resp)

    @app.post("/api/extract-link/lumen-flow/validate-cdk")
    def api_lumen_flow_validate_cdk():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        code = (str(data.get("cdk") or "").strip()) or None
        try:
            info = lumen_flow_client.validate_cdk(cdk=code)
            return jsonify({
                "ok": True,
                "cdk_info": batch_extract_link_service._sanitize_cdk_info(info),
                "raw_valid": bool(info.get("valid", True)),
            })
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.post("/api/accounts/extract-link-batch/preview")
    def api_preview_batch_extract_link():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        try:
            result = batch_extract_link_service.preview_batch_extract(**_batch_request_options(data))
            return jsonify({"ok": True, **result})
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.post("/api/accounts/extract-link-batch")
    def api_start_batch_extract_link():
        data = request.get_json(silent=True)
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        try:
            run, created = batch_extract_link_service.start_batch_extract(**_batch_request_options(data or {}))
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({
            "ok": created,
            "run": run,
            "error": "" if created else "已有正在执行的一键提链任务，请查看实时进度",
        }), 202 if created else 409

    @app.get("/api/accounts/extract-link-batch")
    def api_list_batch_extract_links():
        try:
            page = int(request.args.get("page", 1))
            if not 1 <= page <= 1 + (2**63 - 1) // 20:
                raise ValueError("page 超出范围")
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "page 必须为正整数"}), 400
        result = batch_extract_link_service.list_runs(limit=20, offset=(page - 1) * 20)
        return jsonify({"ok": True, **result})

    @app.get("/api/accounts/extract-link-batch/<int:run_id>")
    def api_get_batch_extract_link_detail(run_id: int):
        try:
            succ_page = max(1, int(request.args.get("succeeded_page", 1)))
            succ_size = max(1, min(500, int(request.args.get("succeeded_size", 200))))
            fail_page = max(1, int(request.args.get("failed_page", 1)))
            fail_size = max(1, min(200, int(request.args.get("failed_size", 100))))
            skip_page = max(1, int(request.args.get("skipped_canceled_page", 1)))
            skip_size = max(1, min(200, int(request.args.get("skipped_canceled_size", 100))))
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "分页参数无效"}), 400
        raw_failed_cats = (request.args.get("failed_categories") or "").strip()
        failed_categories = [c.strip() for c in raw_failed_cats.split(",") if c.strip()] if raw_failed_cats else None
        detail = batch_extract_link_service.get_run_detail(
            run_id,
            succeeded_limit=succ_size,
            succeeded_offset=(succ_page - 1) * succ_size,
            failed_limit=fail_size,
            failed_offset=(fail_page - 1) * fail_size,
            failed_categories=failed_categories,
            skipped_canceled_limit=skip_size,
            skipped_canceled_offset=(skip_page - 1) * skip_size,
        )
        if detail is None:
            return jsonify({"ok": False, "error": "一键提链任务不存在"}), 404
        succeeded = detail.get("succeeded") or []
        if succeeded:
            snapshots = quota_check_service.get_accounts_quota_snapshot(
                [int(it["account_id"]) for it in succeeded if it.get("account_id")]
            )
            for it in succeeded:
                snap = snapshots.get(int(it.get("account_id") or 0))
                if snap:
                    it.update(snap)
        try:
            from core import batch_auto_list_ext
            batch_auto_list_ext.attach_run_detail_fields(
                batch_auto_list_ext.SOURCE_EXTRACT_LINK, int(run_id), detail,
            )
        except Exception:
            pass
        return jsonify({"ok": True, **detail})

    @app.get("/api/accounts/extract-link-batch/<int:run_id>/account-ids")
    def api_batch_extract_account_ids(run_id: int):
        tab = str(request.args.get("tab", "succeeded") or "succeeded").strip().lower()
        raw_failed_cats = (request.args.get("failed_categories") or "").strip()
        failed_categories = [c.strip() for c in raw_failed_cats.split(",") if c.strip()] if raw_failed_cats else None
        try:
            ids = batch_extract_link_service.list_run_account_ids(
                run_id, tab=tab, failed_categories=failed_categories,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if ids is None:
            return jsonify({"ok": False, "error": "一键提链任务不存在"}), 404
        return jsonify({"ok": True, "run_id": run_id, "tab": tab, "account_ids": ids, "count": len(ids)})

    @app.post("/api/accounts/extract-link-batch/<int:run_id>/stop")
    def api_stop_batch_extract_link(run_id: int):
        data = request.get_json(silent=True) or {}
        force = bool(data.get("force")) if isinstance(data, dict) else False
        if not batch_extract_link_service.stop_batch_extract(run_id, force=force):
            return jsonify({"ok": False, "error": "当前没有可停止的一键提链任务"}), 409
        return jsonify({"ok": True, "force": force}), 202

    @app.post("/api/accounts/extract-link-batch/<int:run_id>/resume-canceled")
    def api_resume_batch_extract_canceled(run_id: int):
        try:
            run, resumed = batch_extract_link_service.resume_canceled_items(run_id)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({
            "ok": resumed,
            "run": run,
            "resumed_count": int(run.get("pending_count") or 0) if resumed else 0,
            "error": "" if resumed else "已有正在执行的一键提链任务，请先等待完成或停止后再继续",
        }), 202 if resumed else 409

    @app.post("/api/accounts/extract-link-batch/<int:run_id>/refresh-unknown")
    def api_refresh_unknown_batch_extract_link(run_id: int):
        try:
            stats = batch_extract_link_service.refresh_unknown_items(run_id)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, **stats})

    @app.post("/api/accounts/extract-link-batch/<int:run_id>/refresh-failed-at/preview")
    def api_preview_refresh_failed_at(run_id: int):
        """预览提链任务中失败项（默认 AT 失效）可查活刷新 AT 的账号数。"""
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"failure_categories", "skip_succeeded"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        try:
            res = batch_extract_link_service.preview_live_refresh_for_failed(
                run_id,
                failure_categories=data.get("failure_categories"),
                skip_succeeded=data.get("skip_succeeded", True),
            )
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, **res})

    @app.post("/api/accounts/extract-link-batch/<int:run_id>/refresh-failed-at")
    def api_start_refresh_failed_at(run_id: int):
        """对提链任务中指定失败分类（默认 AT 失效）的账号发起批量查活刷新 AT。"""
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"failure_categories", "workers", "skip_succeeded"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        try:
            task, created, summary = batch_extract_link_service.start_live_refresh_for_failed(
                run_id,
                failure_categories=data.get("failure_categories"),
                workers=data.get("workers"),
                skip_succeeded=data.get("skip_succeeded", True),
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
            "error": "" if created else "已有正在进行的账号查活/巡检任务，请查看进度并等待完成",
        }), 202 if created else 409

    @app.post("/api/accounts/extract-link-batch/<int:run_id>/check-payment-status")
    def api_check_batch_extract_payment_status(run_id: int):
        """检查一键提链成功项的 PIX 支付状态（暂仅支持 PIX）。"""
        data = request.get_json(silent=True) or {}
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        unknown = set(data) - {"item_ids", "account_ids"}
        if unknown:
            return jsonify({"ok": False, "error": f"请求含未知参数：{', '.join(sorted(unknown))}"}), 400
        try:
            stats = pix_payment_status_service.check_batch_run_payment_status(
                run_id,
                item_ids=data.get("item_ids"),
                account_ids=data.get("account_ids"),
            )
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, **stats})

    @app.post("/api/accounts/<int:account_id>/check-payment-status")
    def api_check_account_payment_status(account_id: int):
        """检查单账号当前 PIX 提链的支付状态（暂仅支持 PIX）。"""
        try:
            res = pix_payment_status_service.check_account_payment_status(account_id)
        except LookupError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify(res)

    @app.get("/api/accounts/extract-link-batch/<int:run_id>/export")
    def api_export_batch_extract_link(run_id: int):
        items = batch_extract_link_service.export_succeeded_items(run_id)
        if items is None:
            return jsonify({"ok": False, "error": "一键提链任务不存在"}), 404
        fmt = (request.args.get("format") or "links").strip().lower()
        lines: list[str] = []
        if fmt in ("tokens", "login_credentials", "login_credentials_with_otp"):
            from core import otp_gateway_ext
            for item in items:
                acc_id = int(item.get("account_id") or 0)
                if acc_id <= 0:
                    continue
                acc = db.get_account(acc_id)
                if not acc:
                    continue
                val = (
                    str(acc.get("access_token") or "").strip()
                    if fmt == "tokens"
                    else (
                        otp_gateway_ext.format_login_credentials_with_otp(acc)
                        if fmt == "login_credentials_with_otp"
                        else _format_login_credentials(acc)
                    )
                )
                if val:
                    lines.append(val)
        else:
            for item in items:
                link = (item.get("long_url") or item.get("copy_paste") or item.get("image_url_png") or item.get("image_url_svg") or "").strip()
                if not link:
                    continue
                if fmt == "email_link":
                    lines.append(f"{item.get('email') or ''}----{link}")
                else:
                    lines.append(link)
        content = "\n".join(lines) + ("\n" if lines else "")
        if request.args.get("raw", "").strip() == "1":
            resp = jsonify({"ok": True, "count": len(lines), "text": content})
            resp.headers["Cache-Control"] = "no-store"
            return resp
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"extract_links_run{run_id}_{fmt}_{ts}.txt"
        return Response(
            content,
            mimetype="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )
