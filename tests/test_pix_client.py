import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch

from config import link_providers as cfg
from core import extract_link_service, link_providers, pix_client
from webui.config_editor import EDITABLE_FIELDS


def response(data, status=200):
    resp = MagicMock(status_code=status)
    resp.json.return_value = data
    return resp


class PixTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(
            cfg, LINK_PROVIDER="pix", PIX_API_BASE="https://pix.example/", PIX_CDK="EXT-TEST",
            PIX_RETRY_COUNT=2, PIX_POLL_INTERVAL=3, PIX_TIMEOUT=60,
        ))
        self.db = self.enterContext(patch.object(pix_client, "db"))
        self.sleep = self.enterContext(patch.object(pix_client.time, "sleep"))

    def mock_session(self):
        factory = self.enterContext(patch.object(pix_client.curl_requests, "Session"))
        session = factory.return_value.__enter__.return_value
        session.post.return_value = response({"batch_id": "batch-1"})
        return session

    def test_real_session_preserves_cookie_and_pins_settings(self):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, body))
                self.send_response(202)
                self.send_header("Set-Cookie", "pixflow_sid=test; HttpOnly; Path=/")
                self.end_headers()
                self.wfile.write(b'{"batch_id":"abc"}')

            def do_GET(self):
                calls.append((self.path, self.headers.get("Cookie")))
                job = {"status": "running", "percent": 30}
                if len(calls) > 2:
                    job = {"status": "done", "result": {
                        "pix_link": "https://pay.example/x", "qr_image_png": "/qr/x",
                        "expires_at": 1799999999, "token": "secret-token",
                    }}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"jobs": [job], "running": len(calls) == 2}).encode())

        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Handler))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with patch.object(cfg, "PIX_API_BASE", base + "/"):
            provider = link_providers.for_submission()
        with patch.object(cfg, "PIX_CDK", "EXT-CHANGED"):
            final = provider.run(account_id=1, access_token="secret-token")
        self.assertEqual(calls[0], ("/api/pix/batch", {
            "platform_cdk": "EXT-TEST", "tokens": ["secret-token"], "concurrency": 1,
            "retry_count": 2, "use_promo": True, "publisher": {"enabled": False},
        }))
        self.assertEqual(calls[1:], [("/api/pix/batch/abc", "pixflow_sid=test")] * 2)
        self.assertEqual(self.db.update_account_extract.call_args.args[1]["message"], "PIX 提链中 30%")
        self.assertEqual(final["job_id"], "abc")
        self.assertEqual(final["result"]["long_url"], "https://pay.example/x")
        self.assertEqual(final["result"]["image_url_png"], base + "/qr/x")
        self.assertEqual(final["result"]["expires_at"], 1799999999)
        self.assertNotIn("secret-token", str(final))

    def test_query_cdk_returns_only_usage(self):
        session = self.mock_session()
        session.post.return_value = response({
            "scope": "extract", "available_uses": 0, "reserved_uses": 1, "code": "EXT-TEST",
        })
        info = extract_link_service.query_cdk()
        self.assertEqual(session.post.call_args.args[0], "https://pix.example/api/cdk/check")
        self.assertEqual(session.post.call_args.kwargs["json"], {"code": "EXT-TEST", "scope": "extract"})
        self.assertEqual(info, {"provider": "pix", "remaining": 0, "reserved_uses": 1})

    def test_batch_concurrency_uses_card_channel_and_global_caps(self):
        session = self.mock_session()
        for card, channel, server, expected in (
            (80, 550, 1000, 80), (500, 550, 1000, 500), (400, 350, 200, 200), (None, 550, 1000, 90),
        ):
            with self.subTest(card=card, channel=channel, server=server):
                session.get.return_value = response({
                    "global_max_concurrency": server, "cdk_conc_medium": 90,
                    "channels": [{"id": "other", "max_concurrency": 1}, {"id": "pix", "max_concurrency": channel}],
                })
                session.post.return_value = response({"available_uses": 3, "max_concurrency": card, "max_uses": 100})
                self.assertEqual(pix_client.batch_concurrency(pix_client.settings()), expected)
        session.post.return_value = response({"available_uses": 0, "max_concurrency": 100})
        with self.assertRaisesRegex(ValueError, "没有可用次数"):
            pix_client.batch_concurrency(pix_client.settings())
        session.get.return_value = response({"channels": [{"id": "pix", "enabled": False}]})
        with self.assertRaisesRegex(ValueError, "通道当前不可用"):
            pix_client.batch_concurrency(pix_client.settings())

    def test_batch_maps_partial_snapshots_once_and_keeps_failures_separate(self):
        session = self.mock_session()
        accounts = {7: ("a@example.test", "token-a"), 8: ("b@example.test", "token-b")}
        session.post.return_value = response({"batch_id": "ab", "jobs": [
            {"index": 1, "job_id": "b", "account_email": "B@example.test"},
            {"index": 2, "job_id": "a", "account_email": "a@example.test"},
        ]})
        done = {"id": "b", "status": "done", "result": {"pix_link": "https://pay.example/b"}}
        session.get.side_effect = [
            response({"running": True, "jobs": [done, {"id": "a", "status": "running"}]}),
            response({"running": False, "jobs": [{"id": "a", "status": "error", "error": "token-a 无效"}, done]}),
        ]
        results = list(pix_client.iter_batch(accounts, pix_client.settings(), 2))
        self.assertEqual([aid for aid, _ in results], [8, 7])
        self.assertEqual(results[0][1]["result"]["long_url"], "https://pay.example/b")
        self.assertEqual(results[1][1]["status"], "failed")
        self.assertNotIn("token-a", str(results))
        session.post.assert_called_once()
        self.assertEqual(session.get.call_count, 2)

    def test_batch_duplicate_email_uses_receipt_index_and_job_id(self):
        session = self.mock_session()
        accounts = {7: ("user@example.test", "token-a"), 8: ("USER@example.test", "token-b")}
        session.post.return_value = response({"batch_id": "ab", "jobs": [
            {"index": 1, "job_id": "a", "account_email": "user@example.test"},
            {"index": 2, "job_id": "b", "account_email": "user@example.test"},
        ]})
        session.get.return_value = response({"running": False, "jobs": [
            {"id": "a", "status": "done", "account_email": "user@example.test",
             "result": {"pix_link": "https://pay.example/a"}},
            {"id": "b", "status": "error"},
        ]})
        results = dict(pix_client.iter_batch(accounts, pix_client.settings(), 2))
        self.assertEqual(results[7]["status"], "success")
        self.assertEqual(results[8]["status"], "failed")

    def test_wrong_mode_rejected_before_queue(self):
        with patch.object(extract_link_service, "db") as db:
            for code in ("", "PLUS-X", "PIX-X"):
                with patch.object(cfg, "PIX_CDK", code), self.assertRaisesRegex(ValueError, "EXT-"):
                    extract_link_service.enqueue_account_extract(account_id=1, email="x", access_token="t")
            db.claim_account_extract.assert_not_called()

    def test_api_failures_do_not_leak_credentials(self):
        session = self.mock_session()
        session.post.return_value = response({"error": "卡密 EXT-TEST 不可用 tok-test"}, 422)
        with self.assertRaisesRegex(RuntimeError, "422.*不可用") as error:
            pix_client.run_single(account_id=1, access_token="tok-test")
        self.assertNotIn("EXT-TEST", str(error.exception))
        self.assertNotIn("tok-test", str(error.exception))
        session.get.assert_not_called()

    def test_terminal_errors_are_not_retried(self):
        session = self.mock_session()
        for status in ("error", "token_dead", "ineligible", "blocked", "cancelled", "promo_removed"):
            with self.subTest(status=status):
                session.get.return_value = response({"running": False, "jobs": [{"status": status, "text": "原因"}]})
                with self.assertRaisesRegex(RuntimeError, status + " 原因"):
                    pix_client.run_single(account_id=1, access_token="tok")
        self.sleep.assert_not_called()

    def test_poll_retries_only_the_get(self):
        session = self.mock_session()
        session.get.side_effect = [response({}, 503), response({
            "running": False, "jobs": [{"status": "done", "result": {"qr_image_svg": "https://pay.example/qr"}}],
        })]
        final = pix_client.run_single(account_id=1, access_token="token")
        self.assertTrue(final["ok"])
        self.assertEqual(final["result"]["image_url_svg"], "https://pay.example/qr")
        session.post.assert_called_once()
        self.assertEqual(session.get.call_count, 2)

    def test_ambiguous_submission_or_poll_is_never_resubmitted(self):
        session = self.mock_session()
        session.post.side_effect = pix_client.curl_requests.exceptions.Timeout("timeout")
        self.assertEqual(pix_client.run_single(account_id=1, access_token="tok")["status"], "result_unknown")
        session.get.assert_not_called()
        session.post.assert_called_once()
        session.post.side_effect = None
        for resp in (response({}, 404), response({"running": False, "jobs": []}),
                     response({"jobs": [{"status": "done", "result": {}}]}), response({"jobs": [{}, {}]})):
            session.reset_mock()
            session.get.return_value = resp
            final = pix_client.run_single(account_id=1, access_token="tok")
            self.assertEqual(final["status"], "result_unknown")
            self.assertEqual(final["job_id"], "batch-1")
            session.post.assert_called_once()

    def test_total_timeout(self):
        session = self.mock_session()
        session.get.return_value = response({"running": True, "jobs": []})
        with patch.object(pix_client.time, "monotonic", side_effect=[0, 1, 59, 60]):
            result = pix_client.run_single(account_id=3, access_token="tok")
        self.sleep.assert_called_once_with(1)
        self.assertEqual(result["status"], "result_unknown")
        session.post.assert_called_once()

    def test_multi_batch_extends_idle_timeout_while_making_progress(self):
        session = self.mock_session()
        accounts = {7: ("a@example.test", "token-a"), 8: ("b@example.test", "token-b")}
        session.post.return_value = response({"batch_id": "ab", "jobs": [
            {"index": 1, "job_id": "a"}, {"index": 2, "job_id": "b"},
        ]})
        session.get.side_effect = [
            response({"running": True, "jobs": [
                {"id": "a", "status": "done", "result": {"pix_link": "https://pay.example/a"}},
                {"id": "b", "status": "running", "percent": 30},
            ]}),
            response({"running": False, "jobs": [
                {"id": "a", "status": "done", "result": {"pix_link": "https://pay.example/a"}},
                {"id": "b", "status": "done", "result": {"pix_link": "https://pay.example/b"}},
            ]}),
        ]
        # PIX_TIMEOUT=60: 第 1 次查询在 t=50 完成账号 7 并续期到 t=110，第 2 次查询在 t=90（超过初始 60s）仍顺利完成。
        clock = iter([0, 50, 50, 51, 90])
        with patch.object(pix_client.time, "monotonic", side_effect=lambda: next(clock)):
            results = dict(pix_client.iter_batch(accounts, pix_client.settings(), 2))
        self.assertEqual(results[7]["status"], "success")
        self.assertEqual(results[8]["status"], "success")
        session.post.assert_called_once()

    def test_multi_batch_stalled_timeout_cancels_and_confirms_end(self):
        session = self.mock_session()
        accounts = {7: ("a@example.test", "token-a"), 8: ("b@example.test", "token-b")}
        session.post.side_effect = [
            response({"batch_id": "ab", "jobs": [{"index": 1, "job_id": "a"}, {"index": 2, "job_id": "b"}]}),
            response({"ok": True, "cancelled": 1}),
        ]
        session.get.side_effect = [
            response({"running": True, "jobs": [
                {"id": "a", "status": "done", "result": {"pix_link": "https://pay.example/a"}},
                {"id": "b", "status": "running", "percent": 40},
            ]}),
            # 触发超时后，/cancel 后的确认轮询返回已停止
            response({"running": False, "jobs": [
                {"id": "a", "status": "done", "result": {"pix_link": "https://pay.example/a"}},
                {"id": "b", "status": "cancelled"},
            ]}),
        ]
        # t=0 启动；t=1 首次查询完成账号 7 并把无进度截止续期到 61；t=1 sleep；t=62 无新进度触发超时并自动 /cancel
        clock = iter([0, 1, 1, 2, 62])
        with patch.object(pix_client.time, "monotonic", side_effect=lambda: next(clock)):
            results = dict(pix_client.iter_batch(accounts, pix_client.settings(), 2))
        self.assertEqual(results[7]["status"], "success")
        self.assertEqual(results[8]["status"], "canceled")
        self.assertEqual(results[8]["failure_code"], "PIX_CANCELLED")
        self.assertIn("已自动停止该批次", results[8]["error"])
        self.assertEqual(session.post.call_count, 2)
        self.assertTrue(session.post.call_args_list[1].args[0].endswith("/api/pix/batch/ab/cancel"))

    def test_batch_cancelled_cdk_exhausted_returns_canceled_and_flag(self):
        session = self.mock_session()
        accounts = {7: ("a@example.test", "token-a"), 8: ("b@example.test", "token-b")}
        session.post.return_value = response({"batch_id": "ab", "jobs": [
            {"index": 1, "job_id": "a"}, {"index": 2, "job_id": "b"},
        ]})
        session.get.return_value = response({"running": False, "jobs": [
            {"id": "a", "status": "done", "result": {"pix_link": "https://pay.example/a"}},
            {"id": "b", "status": "cancelled", "error": "CDK 次数已扣完，剩余任务已自动取消"},
        ]})
        results = dict(pix_client.iter_batch(accounts, pix_client.settings(), 2))
        self.assertEqual(results[7]["status"], "success")
        self.assertEqual(results[8]["status"], "canceled")
        self.assertTrue(results[8]["cdk_exhausted"])
        self.assertEqual(results[8]["failure_code"], "PIX_CANCELLED")
        self.assertIn("CDK 次数已扣完", results[8]["error"])

    def test_multi_batch_stalled_timeout_running_false_without_item_marks_confirmed(self):
        session = self.mock_session()
        accounts = {7: ("a@example.test", "token-a"), 8: ("b@example.test", "token-b")}
        session.post.side_effect = [
            response({"batch_id": "ab"}),
            response({"ok": True, "cancelled": 1}),
        ]
        session.get.side_effect = [
            response({"running": True, "jobs": [{"batch_index": 1, "status": "done", "result": {"pix_link": "https://pay.example/a"}}]}),
            response({"running": False, "jobs": [{"batch_index": 1, "status": "done", "result": {"pix_link": "https://pay.example/a"}}]}),
        ]
        clock = iter([0, 1, 1, 2, 62])
        with patch.object(pix_client.time, "monotonic", side_effect=lambda: next(clock)):
            results = dict(pix_client.iter_batch(accounts, pix_client.settings(), 2))
        self.assertEqual(results[8]["status"], "result_unknown")
        self.assertFalse(results[8]["batch_unconfirmed"])

    def test_multi_batch_stalled_timeout_keeps_unconfirmed_if_cancel_unconfirmed(self):
        session = self.mock_session()
        accounts = {7: ("a@example.test", "token-a"), 8: ("b@example.test", "token-b")}
        session.post.side_effect = [
            response({"batch_id": "ab"}),
            response({}, 500),
        ]
        session.get.return_value = response({"running": True, "jobs": []})
        clock = iter([0, 1, 59, 60])
        with patch.object(pix_client.time, "monotonic", side_effect=lambda: next(clock)):
            results = dict(pix_client.iter_batch(accounts, pix_client.settings(), 2))
        self.assertTrue(results[7]["batch_unconfirmed"])
        self.assertTrue(results[8]["batch_unconfirmed"])

    def test_poll_tolerates_brief_transient_outage(self):
        session = self.mock_session()
        session.get.side_effect = [response({}, 503)] * 7 + [response({
            "running": False, "jobs": [{"status": "done", "result": {"pix_link": "https://pay.example/recovered"}}],
        })]
        final = pix_client.run_single(account_id=1, access_token="token")
        self.assertTrue(final["ok"])
        self.assertEqual(final["result"]["long_url"], "https://pay.example/recovered")
        session.post.assert_called_once()
        self.assertEqual(session.get.call_count, 8)

    def test_config_fields(self):
        fields = {f["key"]: f for f in EDITABLE_FIELDS if f["group"] == "提链"}
        self.assertIn("pix", [c["value"] for c in fields["LINK_PROVIDER"]["choices"]])
        self.assertTrue(fields["PIX_CDK"]["secret"])
        self.assertEqual(fields["PIX_CDK"]["storage"], "env")
        self.assertEqual({k for k in fields if k.startswith("PIX_")}, {
            "PIX_CDK", "PIX_API_BASE", "PIX_RETRY_COUNT", "PIX_TIMEOUT", "PIX_POLL_INTERVAL",
        })
