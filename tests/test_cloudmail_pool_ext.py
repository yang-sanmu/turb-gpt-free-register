# -*- coding: utf-8 -*-
import concurrent.futures
from datetime import datetime, timezone
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests

from core import cloudmail_client, cloudmail_pool_ext


def _utc_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class CloudMailPoolExtTests(unittest.TestCase):
    def setUp(self):
        cloudmail_pool_ext.install()
        cloudmail_pool_ext.clear_cache()
        cloudmail_pool_ext.reset_session()

    def tearDown(self):
        cloudmail_pool_ext.clear_cache()
        cloudmail_pool_ext.reset_session()

    def test_session_enforces_strict_blocking_keepalive_pool_without_cookies(self):
        sess = cloudmail_pool_ext._get_session()
        adapter = sess.get_adapter("https://inbox.zhiaojiyun.com")
        self.assertEqual(adapter._pool_maxsize, cloudmail_pool_ext._MAX_CONCURRENCY)
        self.assertTrue(adapter._pool_block)
        self.assertEqual(tuple(sess.cookies._policy.allowed_domains()), ())

    def test_pooled_request_retries_transient_ssl_eof_on_email_list_only(self):
        fake_sess = Mock()
        ok_resp = Mock(status_code=200)
        ok_resp.json.return_value = {"code": 200, "data": [{"emailId": 1001}]}
        fake_sess.post.side_effect = [
            requests.exceptions.SSLError("SSLEOFError: UNEXPECTED_EOF_WHILE_READING"),
            requests.exceptions.ConnectionError("RemoteDisconnected"),
            ok_resp,
        ]

        with patch.object(cloudmail_pool_ext, "_get_session", return_value=fake_sess), patch.object(
            cloudmail_pool_ext, "_task_sleep"
        ) as sleep_mock, patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-1", create=True
        ):
            data = cloudmail_client._request("/api/public/emailList", {"num": 1, "size": 5})

        self.assertEqual(data, [{"emailId": 1001}])
        self.assertEqual(fake_sess.post.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)

        # 非幂等写接口 addUser 仅允许对握手期 SSLError 重试 1 次，ConnectionError 不盲目重试
        fake_sess2 = Mock()
        fake_sess2.post.side_effect = requests.exceptions.ConnectionError("reset")
        with patch.object(cloudmail_pool_ext, "_get_session", return_value=fake_sess2), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-1", create=True
        ):
            with self.assertRaises(cloudmail_client.CloudMailError):
                cloudmail_client._request("/api/public/addUser", {"list": []})
        self.assertEqual(fake_sess2.post.call_count, 1)
        # 确认使用了 (connect, read) 元组超时，连接超时受 8s 上限保护
        self.assertEqual(fake_sess2.post.call_args.kwargs["timeout"], (8.0, float(cloudmail_client.REQUEST_TIMEOUT)))

        fake_sess3 = Mock()
        ok_add = Mock(status_code=200)
        ok_add.json.return_value = {"code": 200, "data": None}
        fake_sess3.post.side_effect = [
            requests.exceptions.SSLError("SSLEOFError during handshake"),
            ok_add,
        ]
        with patch.object(cloudmail_pool_ext, "_get_session", return_value=fake_sess3), patch.object(
            cloudmail_pool_ext, "_task_sleep"
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-1", create=True
        ):
            cloudmail_client._request("/api/public/addUser", {"list": []})
        self.assertEqual(fake_sess3.post.call_count, 2)

    def test_truncated_initial_page_marks_uncovered_and_triggers_direct_fallback(self):
        now = time.time()
        calls = []

        def fake_req(path, body):
            calls.append(dict(body))
            if body.get("toEmail") == "missed@522eeff.tech":
                return [
                    {
                        "emailId": 801,
                        "toEmail": "missed@522eeff.tech",
                        "sendEmail": "noreply@tm.openai.com",
                        "subject": "Your code is 314159",
                        "text": "314159",
                        "createTime": _utc_str(now - 10),
                    }
                ]
            # 模拟初始页满页（size=2），oldest_utc 晚于 bucket start_time，应立即触发精准单箱兜底
            return [
                {
                    "emailId": 810,
                    "toEmail": "other1@522eeff.tech",
                    "sendEmail": "noreply@tm.openai.com",
                    "subject": "Code",
                    "text": "111111",
                    "createTime": _utc_str(now),
                },
                {
                    "emailId": 809,
                    "toEmail": "other2@522eeff.tech",
                    "sendEmail": "noreply@tm.openai.com",
                    "subject": "Code",
                    "text": "222222",
                    "createTime": _utc_str(now - 1),
                },
            ]

        with patch.object(cloudmail_client, "_request", side_effect=fake_req), patch.object(
            cloudmail_pool_ext, "_SHARED_PAGE_SIZE", 2
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-trunc", create=True
        ):
            code = cloudmail_client.fetch_latest_otp(
                "missed@522eeff.tech",
                after_ts=now - 15,
                max_wait=2,
                poll_interval=1,
                settle_seconds=0,
            )
        self.assertEqual(code, "314159")
        self.assertTrue(any(c.get("toEmail") == "missed@522eeff.tech" for c in calls))

    def test_staggered_after_ts_within_bucket_shares_cache_and_earlier_bucket_preserves_last_id(self):
        # 选同一 120s 桶内的两个不同 after_ts（如 100s 与 115s，减 60s 后为 40s 和 55s，同属 0s 桶）
        base_bucket = (int(time.time()) // 120) * 120
        ts1 = float(base_bucket + 100)
        ts2 = float(base_bucket + 85)
        calls = []

        def fake_req(path, body):
            calls.append(dict(body))
            return [
                {
                    "emailId": 1200,
                    "toEmail": "a@522eeff.tech",
                    "sendEmail": "noreply@tm.openai.com",
                    "subject": "Code 112233",
                    "text": "112233",
                    "createTime": _utc_str(ts1),
                },
                {
                    "emailId": 1199,
                    "toEmail": "b@522eeff.tech",
                    "sendEmail": "noreply@tm.openai.com",
                    "subject": "Code 445566",
                    "text": "445566",
                    "createTime": _utc_str(ts2),
                },
            ]

        with patch.object(cloudmail_client, "_request", side_effect=fake_req), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-bkt", create=True
        ):
            c1 = cloudmail_client.fetch_latest_otp("a@522eeff.tech", after_ts=ts1, max_wait=2, poll_interval=2, settle_seconds=0)
            c2 = cloudmail_client.fetch_latest_otp("b@522eeff.tech", after_ts=ts2, max_wait=2, poll_interval=2, settle_seconds=0)
        self.assertEqual(c1, "112233")
        self.assertEqual(c2, "445566")
        self.assertEqual(len(calls), 1)

    def test_stop_requested_propagates_immediately_during_fetch(self):
        class FakeStop(RuntimeError):
            pass

        stop_flag = {"stopped": False}

        def fake_check():
            if stop_flag["stopped"]:
                raise FakeStop("stopped")

        def fake_req(path, body):
            stop_flag["stopped"] = True
            raise FakeStop("stopped")

        with patch.object(cloudmail_pool_ext, "_check_task_stop", side_effect=fake_check), patch.object(
            cloudmail_client, "_request", side_effect=fake_req
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-stop", create=True
        ):
            with self.assertRaises(FakeStop):
                cloudmail_client.fetch_latest_otp(
                    "stop@522eeff.tech",
                    after_ts=time.time(),
                    max_wait=10,
                    poll_interval=2,
                    settle_seconds=0,
                )

    def test_concurrent_direct_fetch_coalesces_20_mailboxes_into_single_request(self):
        now = time.time()
        created = _utc_str(now)
        all_mails = [
            {
                "emailId": 2000 + i,
                "toEmail": f"user{i}@522eeff.tech",
                "sendEmail": "noreply@tm.openai.com",
                "subject": "Your temporary ChatGPT login code",
                "text": f"Your verification code is {100000 + i}",
                "createTime": created,
            }
            for i in range(20)
        ]

        calls = []
        call_lock = threading.Lock()

        def fake_req(path, body):
            with call_lock:
                calls.append((path, dict(body)))
            time.sleep(0.05)
            return list(all_mails)

        with patch.object(cloudmail_client, "_request", side_effect=fake_req), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-20", create=True
        ):
            with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
                futs = [
                    ex.submit(
                        cloudmail_client.fetch_latest_otp,
                        f"user{i}@522eeff.tech",
                        after_ts=now - 2,
                        max_wait=5,
                        poll_interval=2,
                        settle_seconds=0,
                    )
                    for i in range(20)
                ]
                results = [f.result() for f in futs]

        self.assertEqual(results, [str(100000 + i) for i in range(20)])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("toEmail", calls[0][1])

    def test_incremental_after_email_id_and_burst_gap_fill_never_miss_otp(self):
        now = time.time()
        created = _utc_str(now)
        calls = []

        def fake_req(path, body):
            calls.append(dict(body))
            if len(calls) == 1:
                return [
                    {
                        "emailId": 500,
                        "toEmail": "other@522eeff.tech",
                        "sendEmail": "noreply@tm.openai.com",
                        "subject": "Your code",
                        "text": "code 111111",
                        "createTime": created,
                    }
                ]
            if len(calls) == 2:
                # 模拟突发满页，跳过了目标邮件 501
                return [
                    {
                        "emailId": 503,
                        "toEmail": "burst3@522eeff.tech",
                        "sendEmail": "noreply@tm.openai.com",
                        "subject": "Your code",
                        "text": "code 333333",
                        "createTime": created,
                    },
                    {
                        "emailId": 502,
                        "toEmail": "burst2@522eeff.tech",
                        "sendEmail": "noreply@tm.openai.com",
                        "subject": "Your code",
                        "text": "code 222222",
                        "createTime": created,
                    },
                ]
            # 第 3 次为 asc 补洞，补回 501
            return [
                {
                    "emailId": 501,
                    "toEmail": "target@522eeff.tech",
                    "sendEmail": "noreply@tm.openai.com",
                    "subject": "Your code",
                    "text": "code 778899",
                    "createTime": created,
                }
            ]

        with patch.object(cloudmail_client, "_request", side_effect=fake_req), patch.object(
            cloudmail_pool_ext, "_SHARED_PAGE_SIZE", 2
        ), patch.object(
            cloudmail_pool_ext, "_MAX_SHARED_TTL", 0.01
        ), patch.object(
            cloudmail_pool_ext, "_task_sleep", side_effect=lambda _: time.sleep(0.02)
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-gap", create=True
        ):
            code = cloudmail_client.fetch_latest_otp(
                "target@522eeff.tech",
                after_ts=now - 2,
                max_wait=5,
                poll_interval=1,
                settle_seconds=0,
            )

        self.assertEqual(code, "778899")
        self.assertEqual(calls[1]["afterEmailId"], 500)
        self.assertEqual(calls[2]["timeSort"], "asc")
        self.assertEqual(calls[2]["afterEmailId"], 500)

    def test_direct_fallback_triggers_even_when_mailbox_has_non_otp_mail(self):
        now = time.time()
        created = _utc_str(now)
        calls = []

        def fake_req(path, body):
            calls.append(dict(body))
            if body.get("toEmail") == "target@522eeff.tech":
                return [
                    {
                        "emailId": 900,
                        "toEmail": "target@522eeff.tech",
                        "sendEmail": "noreply@tm.openai.com",
                        "subject": "Your code is 654987",
                        "text": "654987",
                        "createTime": created,
                    }
                ]
            # 共享缓冲里只有一封非 OTP 邮件，且被大量其他邮件顶出窗口
            return [
                {
                    "emailId": 905,
                    "toEmail": "target@522eeff.tech",
                    "sendEmail": "other@example.com",
                    "subject": "Welcome",
                    "text": "hello",
                    "createTime": _utc_str(now + 10),
                },
                {
                    "emailId": 906,
                    "toEmail": "flood@522eeff.tech",
                    "sendEmail": "other@example.com",
                    "subject": "Flood",
                    "text": "flood",
                    "createTime": _utc_str(now + 12),
                },
            ]

        with patch.object(cloudmail_client, "_request", side_effect=fake_req), patch.object(
            cloudmail_pool_ext, "_MAX_BUFFER_MAILS", 1
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-fb", create=True
        ):
            code = cloudmail_client.fetch_latest_otp(
                "target@522eeff.tech",
                after_ts=now - 5,
                max_wait=3,
                poll_interval=1,
                settle_seconds=0,
            )

        self.assertEqual(code, "654987")
        self.assertTrue(any(c.get("toEmail") == "target@522eeff.tech" for c in calls))

    def test_historical_after_ts_zero_uses_direct_per_mailbox_query(self):
        calls = []

        def fake_req(path, body):
            calls.append(dict(body))
            return [
                {
                    "emailId": 42,
                    "toEmail": "old@522eeff.tech",
                    "sendEmail": "noreply@tm.openai.com",
                    "subject": "Your code is 445566",
                    "text": "445566",
                    "createTime": "2026-07-15 04:00:10",
                }
            ]

        with patch.object(cloudmail_client, "_request", side_effect=fake_req), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_API_BASE", "https://inbox.example.test", create=True
        ), patch.object(
            cloudmail_client._email_cfg, "CLOUDMAIL_AUTH_TOKEN", "tok-old", create=True
        ):
            code = cloudmail_client.fetch_latest_otp(
                "old@522eeff.tech",
                after_ts=0.0,
                max_wait=1,
                poll_interval=1,
                settle_seconds=0,
            )

        self.assertEqual(code, "445566")
        self.assertEqual(calls[0]["toEmail"], "old@522eeff.tech")


if __name__ == "__main__":
    unittest.main()
