# -*- coding: utf-8 -*-
import json
import unittest
from unittest.mock import MagicMock, patch

from config import link_providers as cfg
from core import extract_link_service, link_providers, lumen_flow_client as lf


class _Resp:
    def __init__(self, payload=None, status=200, text=None):
        self.status_code = status
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload)
        else:
            self.text = ""


class LumenFlowClientTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.multiple(
            cfg,
            LINK_PROVIDER="lumen_flow",
            LUMEN_FLOW_API_BASE="https://api.int31.space/",
            LUMEN_FLOW_CDK="CDK-TEST-1234",
            LUMEN_FLOW_PAYMENT_METHOD="IDEAL",
            LUMEN_FLOW_PLAN_NAME="chatgptplusplan",
            LUMEN_FLOW_PROCESSING_MODE="auto",
            LUMEN_FLOW_CHECKOUT_COUNTRY="",
            LUMEN_FLOW_APPLY_PROMOTION="auto",
            LUMEN_FLOW_PROMOTION_CAMPAIGN_ID="",
            LUMEN_FLOW_PROMO_CODE="",
            LUMEN_FLOW_MAX_AMOUNT_CENTS=0,
            LUMEN_FLOW_PROXY_POOL=[],
            LUMEN_FLOW_MAX_CONCURRENT=0,
            LUMEN_FLOW_POLL_INTERVAL=5,
            LUMEN_FLOW_TIMEOUT=1800,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mock_session(self, *, get_side_effect=None, post_side_effect=None):
        session = MagicMock()
        if get_side_effect is not None:
            session.get.side_effect = get_side_effect
        if post_side_effect is not None:
            session.post.side_effect = post_side_effect
        return session

    def test_validate_cdk_and_reserved_zero_remaining_is_valid(self):
        payload = {
            "valid": True,
            "remainingUses": 0,
            "reservedUses": 3,
            "allowedPlans": ["chatgptplusplan"],
            "defaultConcurrent": 3,
            "maxConcurrent": 5,
            "maxActiveTasks": 100,
        }
        session = self._mock_session(post_side_effect=[_Resp(payload)])
        with patch.object(lf.curl_requests, "Session", return_value=session) as factory:
            res = lf.validate_cdk()
        factory.assert_called_once_with(trust_env=False)
        session.post.assert_called_once_with(
            "https://api.int31.space/public/api/checkout/cdk/validate",
            json={"cdk": "CDK-TEST-1234"},
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=30,
        )
        self.assertTrue(res["valid"])
        self.assertEqual(res["remainingUses"], 0)
        self.assertEqual(res["reservedUses"], 3)
        session.close.assert_called_once()

    def test_validate_cdk_403_parses_problem_details(self):
        session = self._mock_session(
            post_side_effect=[_Resp({"title": "Forbidden", "status": 403, "detail": "CDK is invalid or unavailable"}, status=403)]
        )
        with patch.object(lf.curl_requests, "Session", return_value=session):
            with self.assertRaises(lf.LumenFlowApiError) as ctx:
                lf.validate_cdk()
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("CDK is invalid or unavailable", str(ctx.exception))

    def test_build_submit_item_strict_auto_proxy_and_promo_rules(self):
        status = {
            "acceptingTasks": True,
            "acceptUserProxy": False,
            "strictModePaymentMethods": ["IDEAL", "UPI"],
            "paypalMarkets": [{"country": "DE", "currency": "EUR", "requiresCustomProxy": True}],
        }
        opts = lf.current_options()
        with patch.object(cfg, "LUMEN_FLOW_PROXY_POOL", ["1.2.3.4:8080:user-session-1:pass"]):
            item = lf.build_submit_item(
                cdk="CDK-1",
                access_token="Bearer eyJ.abc.def",
                options=opts,
                service_status=status,
            )
        self.assertEqual(item["accessToken"], "eyJ.abc.def")
        self.assertEqual(item["processingMode"], "STRICT")
        self.assertNotIn("proxyUrl", item)  # acceptUserProxy=False 必须省略
        self.assertNotIn("applyPromotion", item)  # auto 省略，沿用套餐默认

        # acceptUserProxy=True 时附加规范化代理
        status_proxy = {**status, "acceptUserProxy": True}
        with patch.object(cfg, "LUMEN_FLOW_PROXY_POOL", ["1.2.3.4:8080:user-session-1:pass"]):
            item2 = lf.build_submit_item(
                cdk="CDK-1",
                access_token="eyJ.abc.def",
                options=opts,
                service_status=status_proxy,
            )
        self.assertEqual(item2["proxyUrl"], "http://user-session-1:pass@1.2.3.4:8080")

        # PayPal 市场要求自定义代理但未开放时拒绝
        paypal_opts = lf.current_options({"payment_method": "PAYPAL", "checkout_country": "de"})
        self.assertEqual(paypal_opts["checkout_country"], "DE")
        with self.assertRaisesRegex(ValueError, "要求自定义代理"):
            lf.build_submit_item(cdk="CDK-1", access_token="tok", options=paypal_opts, service_status=status)

        # Go + promoCode 自动设 applyPromotion=False
        go_opts = lf.current_options({
            "plan_name": "chatgptgoplan",
            "payment_method": "GOPAY",
            "promo_code": "GOFREE2026",
        })
        go_item = lf.build_submit_item(cdk="CDK-1", access_token="tok", options=go_opts, service_status=status)
        self.assertEqual(go_item["promoCode"], "GOFREE2026")
        self.assertIs(go_item["applyPromotion"], False)
        self.assertEqual(go_item["processingMode"], "STANDARD")

        # promoCode 与 applyPromotion=true / campaignId 冲突校验
        with self.assertRaisesRegex(ValueError, "promoCode"):
            lf.current_options({"promo_code": "ABC", "apply_promotion": "true"})
        with self.assertRaisesRegex(ValueError, "promoCode"):
            lf.current_options({"promo_code": "ABC", "promotion_campaign_id": "plus-1-month-free"})

    def test_blocked_email_domain_exact_match_only(self):
        status = {"blockedEmailDomains": {"MOMO": ["example.com"]}}
        self.assertEqual(lf.check_blocked_email_domain("User@EXAMPLE.COM", "MOMO", status), "example.com")
        self.assertIsNone(lf.check_blocked_email_domain("user@sub.example.com", "MOMO", status))
        self.assertIsNone(lf.check_blocked_email_domain("user@example.com", "IDEAL", status))

    def test_poll_batch_chunks_over_500_and_deduplicates(self):
        ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(502)] + ["00000000-0000-0000-0000-000000000000"]
        session = self._mock_session(post_side_effect=[
            _Resp({"tasks": [{"taskId": ids[0], "status": "RUNNING"}], "missingTaskIds": []}),
            _Resp({"tasks": [], "missingTaskIds": [ids[501]]}),
        ])
        with patch.object(lf.curl_requests, "Session", return_value=session):
            res = lf.poll_batch(ids)
        self.assertEqual(session.post.call_count, 2)
        self.assertEqual(len(session.post.call_args_list[0].kwargs["json"]["taskIds"]), 500)
        self.assertEqual(len(session.post.call_args_list[1].kwargs["json"]["taskIds"]), 2)
        self.assertEqual(len(res["tasks"]), 1)
        self.assertEqual(res["missingTaskIds"], [ids[501]])

    def test_cancel_queued_filters_invalid_uuids(self):
        valid_id = "9c7f1f0e-2a8b-4c69-9d17-1f49f30a3e72"
        session = self._mock_session(post_side_effect=[
            _Resp({"tasks": [{"taskId": valid_id, "status": "CANCELED"}], "missingTaskIds": []})
        ])
        with patch.object(lf.curl_requests, "Session", return_value=session):
            res = lf.cancel_queued_tasks([valid_id, "not-a-uuid", "", valid_id])
        session.post.assert_called_once()
        self.assertEqual(session.post.call_args.kwargs["json"]["taskIds"], [valid_id])
        self.assertEqual(res["tasks"][0]["status"], "CANCELED")

    def test_map_snapshot_redirect_and_qr_artifacts(self):
        redirect_snap = {
            "taskId": "t-1",
            "status": "SUCCEEDED",
            "paymentMethodType": "IDEAL",
            "planName": "chatgptplusplan",
            "processingMode": "STANDARD",
            "result": {
                "sessionId": "cs_1",
                "paymentStatus": "requires_action",
                "hostedUrl": "https://hosted.example/1",
                "paymentArtifact": {
                    "url": "https://redirect.example/pay",
                    "processorUrl": "https://proc.example/pay",
                    "expiresAt": "2026-12-05T10:00:00Z",
                },
            },
        }
        mapped = lf.map_snapshot_to_extract_result(redirect_snap)
        self.assertTrue(mapped["ok"])
        self.assertEqual(mapped["link_type"], "ideal")
        self.assertEqual(mapped["job_id"], "t-1")
        self.assertEqual(mapped["result"]["long_url"], "https://redirect.example/pay")
        self.assertEqual(mapped["result"]["expires_at"], "2026-12-05T10:00:00Z")

        qr_snap = {
            "taskId": "t-2",
            "status": "SUCCEEDED",
            "paymentMethodType": "PIX",
            "result": {
                "hostedUrl": "https://chatgpt.com/checkout/openai_llc/oaics_xxx",
                "paymentArtifact": {
                    "data": "000201pixdata",
                    "imageUrlPng": "https://qr.example/p.png",
                    "imageUrlSvg": "https://qr.example/p.svg",
                    "hostedInstructionsUrl": "https://payments.stripe.com/qr/instructions/p",
                    "expiresAt": "2026-12-05T12:00:00Z",
                },
            },
        }
        mapped_qr = lf.map_snapshot_to_extract_result(qr_snap)
        self.assertEqual(mapped_qr["link_type"], "pix")
        self.assertEqual(mapped_qr["result"]["long_url"], "https://payments.stripe.com/qr/instructions/p")
        self.assertEqual(mapped_qr["result"]["hosted_url"], "https://chatgpt.com/checkout/openai_llc/oaics_xxx")
        self.assertEqual(mapped_qr["result"]["copy_paste"], "000201pixdata")
        self.assertEqual(mapped_qr["result"]["image_url_png"], "https://qr.example/p.png")
        self.assertEqual(mapped_qr["result"]["image_url_svg"], "https://qr.example/p.svg")

        # 缺失支付产物应报错
        with self.assertRaisesRegex(RuntimeError, "未包含支付链接或二维码"):
            lf.map_snapshot_to_extract_result({"taskId": "t-3", "status": "SUCCEEDED", "result": {}})

    def test_run_single_happy_path_and_provider_dispatch(self):
        tid = "9c7f1f0e-2a8b-4c69-9d17-1f49f30a3e72"
        session = self._mock_session(
            get_side_effect=[_Resp({"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}})],
            post_side_effect=[
                _Resp({
                    "total": 1, "accepted": 1, "reused": 0, "rejected": 0, "unknown": 0,
                    "results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": tid, "status": "QUEUED"}}],
                }),
                _Resp({
                    "tasks": [{"taskId": tid, "status": "RUNNING", "currentStep": "CREATE_PAYMENT_METHOD", "progressPercent": 58, "pollingRequired": True}],
                    "missingTaskIds": [],
                }),
                _Resp({
                    "tasks": [{
                        "taskId": tid, "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "pollingRequired": False,
                        "result": {"hostedUrl": "https://pay.lumen/ok", "paymentArtifact": {"url": "https://pay.lumen/redirect"}},
                    }],
                    "missingTaskIds": [],
                }),
            ],
        )
        with patch.object(lf.curl_requests, "Session", return_value=session), \
                patch.object(lf, "db") as mock_db, \
                patch.object(lf.time, "sleep"):
            mock_db.get_account.return_value = {"id": 9, "email": "u@example.com"}
            provider = link_providers.active()
            self.assertEqual(provider.name, "lumen_flow")
            self.assertEqual(provider.link_type, "ideal")
            res = provider.run(account_id=9, access_token="eyJ.token")
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["long_url"], "https://pay.lumen/redirect")
        self.assertGreaterEqual(mock_db.update_account_extract.call_count, 2)

    def test_run_single_failed_includes_failure_code_and_task_id(self):
        tid = "9c7f1f0e-2a8b-4c69-9d17-1f49f30a3e72"
        session = self._mock_session(
            get_side_effect=[_Resp({"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}})],
            post_side_effect=[
                _Resp({"results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": tid, "status": "QUEUED"}}]}),
                _Resp({"tasks": [{"taskId": tid, "status": "FAILED", "failureCode": "AMOUNT_POLICY_REJECTED", "failureType": "AMOUNT_REJECTED", "currentStep": "INIT_PAYMENT_PAGE", "pollingRequired": False}], "missingTaskIds": []}),
            ],
        )
        with patch.object(lf.curl_requests, "Session", return_value=session), \
                patch.object(lf, "db") as mock_db, \
                patch.object(lf.time, "sleep"):
            mock_db.get_account.return_value = {"id": 9, "email": "u@example.com"}
            with self.assertRaisesRegex(RuntimeError, "AMOUNT_POLICY_REJECTED"):
                lf.run_single(account_id=9, access_token="tok")

    def test_query_cdk_delegates_to_lumen_flow(self):
        with patch.object(lf, "validate_cdk", return_value={"valid": True, "remainingUses": 12, "reservedUses": 1}):
            info = extract_link_service.query_cdk()
        self.assertEqual(info["provider"], "lumen_flow")
        self.assertEqual(info["remaining"], 12)
        self.assertEqual(info["reservedUses"], 1)

    def test_strict_mode_policy_overrides_explicit_standard(self):
        status = {"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": ["IDEAL"]}
        opts = lf.current_options({"payment_method": "IDEAL", "processing_mode": "STANDARD"})
        item = lf.build_submit_item(cdk="CDK-1", access_token="tok", options=opts, service_status=status)
        self.assertEqual(item["processingMode"], "STRICT")

    def test_run_single_survives_transient_poll_error_and_marks_unknown_on_submit_unknown(self):
        tid = "9c7f1f0e-2a8b-4c69-9d17-1f49f30a3e72"
        # 1) 单次轮询网络抖动不退出，下一轮成功
        session = self._mock_session(
            get_side_effect=[_Resp({"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}})],
            post_side_effect=[
                _Resp({"results": [{"index": 0, "outcome": "ACCEPTED", "status": 202, "task": {"taskId": tid, "status": "QUEUED"}}]}),
                lf.LumenFlowApiError("Lumen Flow HTTP 502", status_code=502),
                _Resp({"tasks": [{"taskId": tid, "status": "SUCCEEDED", "paymentMethodType": "IDEAL", "pollingRequired": False, "result": {"paymentArtifact": {"url": "https://pay.lumen/ok"}}}], "missingTaskIds": []}),
            ],
        )
        with patch.object(lf.curl_requests, "Session", return_value=session), \
                patch.object(lf, "db") as mock_db, \
                patch.object(lf.time, "sleep"):
            mock_db.get_account.return_value = {"id": 9, "email": "u@example.com"}
            res = lf.run_single(account_id=9, access_token="tok")
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["long_url"], "https://pay.lumen/ok")

        # 2) submit 返回 UNKNOWN -> 返回 result_unknown 而非抛异常标为 failed
        session2 = self._mock_session(
            get_side_effect=[_Resp({"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}})],
            post_side_effect=[_Resp({"results": [{"index": 0, "outcome": "UNKNOWN", "error": "upstream timeout"}]})],
        )
        with patch.object(lf.curl_requests, "Session", return_value=session2), patch.object(lf, "db") as mock_db:
            mock_db.get_account.return_value = {"id": 9, "email": "u@example.com"}
            res2 = lf.run_single(account_id=9, access_token="tok")
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["status"], "result_unknown")

        # 3) F15: submit_batch 读取超时（非 4xx）同样返回 result_unknown，而不是抛出异常写为 failed
        session3 = self._mock_session(
            get_side_effect=[_Resp({"acceptingTasks": True, "acceptUserProxy": False, "strictModePaymentMethods": [], "blockedEmailDomains": {}})],
            post_side_effect=TimeoutError("read timed out"),
        )
        with patch.object(lf.curl_requests, "Session", return_value=session3), patch.object(lf, "db") as mock_db:
            mock_db.get_account.return_value = {"id": 9, "email": "u@example.com"}
            res3 = lf.run_single(account_id=9, access_token="tok")
        self.assertFalse(res3["ok"])
        self.assertEqual(res3["status"], "result_unknown")


if __name__ == "__main__":
    unittest.main()
