import threading
import time
import unittest
from unittest.mock import patch

from config import email as email_cfg
from config import env_loader
from config import icloud as icloud_cfg
from core import cloudmail_client
from core import icloud_cloudmail_ext as ext
from core import icloud_mail_client as icloud_client
from webui import config_editor


REAL_BARE_HEADERS = (
    "Received-SPF: pass (spf.icloud.com: domain of "
    "bounces+20216706-11dc-lattes_swath5g=icloud.com@em7877.tm.openai.com "
    "designates 159.183.12.231 as permitted sender) receiver=spf.icloud.com; "
    "envelope-from=bounces+20216706-11dc-lattes_swath5g=icloud.com@em7877.tm.openai.com\n"
    "Authentication-Results: spf.icloud.com; spf=pass "
    "smtp.mailfrom=bounces+20216706-11dc-lattes_swath5g=icloud.com@em7877.tm.openai.com\n"
    "To: Hide My Email <lattes_swath5g@icloud.com>\n"
    "X-ICLOUD-HME: p=lattes_swath5g@icloud.com; d=; f=icloud-515137599@zhiaojiyun.com; r=to; s=noreply@tm.openai.com"
)

REAL_PLUS_HEADERS = (
    "Received-SPF: pass (spf.icloud.com: domain of "
    "bounces+20216706-199f-lattes_swath5g+wuhek0yem=icloud.com@em7877.tm.openai.com "
    "designates 134.128.98.111 as permitted sender) receiver=spf.icloud.com; "
    "envelope-from=bounces+20216706-199f-lattes_swath5g+wuhek0yem=icloud.com@em7877.tm.openai.com\n"
    "Authentication-Results: spf.icloud.com; spf=pass "
    "smtp.mailfrom=bounces+20216706-199f-lattes_swath5g+wuhek0yem=icloud.com@em7877.tm.openai.com\n"
    "To: Hide My Email <lattes_swath5g@icloud.com>\n"
    "X-ICLOUD-HME: p=lattes_swath5g@icloud.com; d=; f=icloud-515137599@zhiaojiyun.com; s=noreply@tm.openai.com"
)


def _sample_mail(*, email_id: int, code: str, create_time: str, headers: str, to_email: str = "icloud-515137599@zhiaojiyun.com"):
    return {
        "emailId": email_id,
        "sendEmail": "noreply_at_tm_openai_com_tdgcb90c425ga7_c5q85291@icloud.com",
        "sendName": "OpenAI",
        "subject": "Your temporary ChatGPT login code",
        "toEmail": to_email,
        "toName": "Hide My Email",
        "recipient": '[{"address":"lattes_swath5g@icloud.com","name":"Hide My Email"}]',
        "recipientHeaders": headers,
        "type": 0,
        "createTime": create_time,
        "content": f"<p>Your temporary verification code is <b>{code}</b></p>",
        "text": "",
        "isDel": 0,
    }


class ICloudCloudMailExtTests(unittest.TestCase):
    def setUp(self):
        ext.clear_cache()

    def tearDown(self):
        ext.clear_cache()

    def test_parse_to_patterns(self):
        self.assertEqual(ext.parse_to_patterns(""), [None])
        self.assertEqual(ext.parse_to_patterns(None), [None])
        self.assertEqual(
            ext.parse_to_patterns("icloud-%@zhiaojiyun.com, icloud-%@522eeff.tech\nicloud-%@zhiaojiyun.com"),
            ["icloud-%@zhiaojiyun.com", "icloud-%@522eeff.tech"],
        )

    def test_distinguishes_real_bare_and_plus_icloud_mails_without_crosstalk(self):
        mails = [
            _sample_mail(email_id=10, code="654321", create_time="2026-12-11 06:30:14", headers=REAL_PLUS_HEADERS),
            _sample_mail(email_id=9, code="123456", create_time="2026-12-11 06:30:08", headers=REAL_BARE_HEADERS),
        ]
        after_ts = cloudmail_client._parse_time("2026-12-11 06:30:00")

        with patch.multiple(
            email_cfg,
            CLOUDMAIL_API_BASE="https://mail.zhiaojiyun.com",
            CLOUDMAIL_AUTH_TOKEN="tok-test",
            OTP_POLL_INTERVAL=1,
            OTP_SETTLE_SECONDS=0,
        ), patch.multiple(
            icloud_cfg,
            ICLOUD_INBOX_BACKEND="cloudmail",
            ICLOUD_CLOUDMAIL_TO_PATTERN="icloud-%@zhiaojiyun.com",
        ), patch.object(cloudmail_client, "_request", return_value=mails) as mock_req:
            otp_plus = icloud_client.fetch_latest_otp(
                "lattes_swath5g+wuhek0yem@icloud.com",
                after_ts=after_ts,
                max_wait=5,
                poll_interval=1,
                settle_seconds=0,
            )
            otp_bare = icloud_client.fetch_latest_otp(
                "lattes_swath5g@icloud.com",
                after_ts=after_ts,
                max_wait=5,
                poll_interval=1,
                settle_seconds=0,
            )

        self.assertEqual(otp_plus, "654321")
        self.assertEqual(otp_bare, "123456")
        # Both calls ran within cache TTL for the same pattern, so only 1 HTTP request was issued.
        self.assertEqual(mock_req.call_count, 1)
        path, body = mock_req.call_args.args
        self.assertEqual(path, "/api/public/emailList")
        self.assertEqual(body["toEmail"], "icloud-%@zhiaojiyun.com")
        self.assertEqual(body["startTime"], "2026-12-11 06:28:00")
        self.assertEqual(body["type"], 0)
        self.assertEqual(body["isDel"], 0)

    def test_prefers_newer_email_id_within_same_second_and_ignores_stale_mails(self):
        mails = [
            _sample_mail(email_id=12, code="999888", create_time="2026-12-11 06:31:00", headers=REAL_PLUS_HEADERS),
            _sample_mail(email_id=11, code="111222", create_time="2026-12-11 06:31:00", headers=REAL_PLUS_HEADERS),
            _sample_mail(email_id=8, code="000111", create_time="2026-12-11 06:20:00", headers=REAL_PLUS_HEADERS),
        ]
        after_ts = cloudmail_client._parse_time("2026-12-11 06:30:50")

        with patch.multiple(
            email_cfg,
            CLOUDMAIL_API_BASE="https://mail.zhiaojiyun.com",
            CLOUDMAIL_AUTH_TOKEN="tok-test",
        ), patch.multiple(
            icloud_cfg,
            ICLOUD_INBOX_BACKEND="cloudmail",
            ICLOUD_CLOUDMAIL_TO_PATTERN="",
        ), patch.object(cloudmail_client, "_request", return_value=mails) as mock_req:
            otp = icloud_client.fetch_latest_otp(
                "lattes_swath5g+wuhek0yem@icloud.com",
                after_ts=after_ts,
                max_wait=5,
                poll_interval=1,
                settle_seconds=0,
            )

        self.assertEqual(otp, "999888")
        # Empty pattern omits toEmail so all received messages are searched.
        self.assertNotIn("toEmail", mock_req.call_args.args[1])
        self.assertEqual(mock_req.call_args.args[1]["startTime"], "2026-12-11 06:28:00")

    def test_cached_time_range_must_cover_requested_start(self):
        with patch.multiple(email_cfg, CLOUDMAIL_API_BASE="https://mail.example.test", CLOUDMAIL_AUTH_TOKEN="test"), \
                patch.object(cloudmail_client, "_request", side_effect=[[], [{"emailId": 1}], []]) as request:
            def fetch(start_time):
                return ext._fetch_mails_for_pattern("icloud-%@example.test", start_time=start_time, cache_ttl=2)

            self.assertEqual(fetch("2026-12-11 06:30:00"), [])
            self.assertEqual(fetch("2026-12-11 06:29:00"), [{"emailId": 1}])
            self.assertEqual(fetch("2026-12-11 06:29:01"), [{"emailId": 1}])
            self.assertEqual(fetch(""), [])
            self.assertEqual(request.call_count, 3)
            self.assertNotIn("startTime", request.call_args.args[1])

    def test_single_flight_coalesces_concurrent_requests(self):
        mails = [_sample_mail(email_id=10, code="654321", create_time="2026-12-11 06:30:14", headers=REAL_PLUS_HEADERS)]
        calls = 0

        def slow_request(path, body):
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return mails

        results = []
        with patch.multiple(
            email_cfg,
            CLOUDMAIL_API_BASE="https://mail.zhiaojiyun.com",
            CLOUDMAIL_AUTH_TOKEN="tok-test",
        ), patch.object(cloudmail_client, "_request", side_effect=slow_request):
            threads = [
                threading.Thread(
                    target=lambda: results.append(
                        ext._fetch_mails_for_pattern("icloud-%@zhiaojiyun.com", size=50, cache_ttl=2.0)
                    )
                )
                for _ in range(5)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(len(results), 5)
        self.assertEqual(calls, 1)

    def test_invalid_inbox_backend_raises(self):
        with patch.object(icloud_cfg, "ICLOUD_INBOX_BACKEND", "unknown_backend"):
            with self.assertRaisesRegex(icloud_client.ICloudMailError, "ICLOUD_INBOX_BACKEND"):
                icloud_client.fetch_latest_otp("lattes_swath5g@icloud.com", after_ts=1.0, max_wait=2)

    def test_config_editor_exposes_backend_and_pattern(self):
        backend_field = next(f for f in config_editor.EDITABLE_FIELDS if f["key"] == "ICLOUD_INBOX_BACKEND")
        pattern_field = next(f for f in config_editor.EDITABLE_FIELDS if f["key"] == "ICLOUD_CLOUDMAIL_TO_PATTERN")
        self.assertEqual([c["value"] for c in backend_field["choices"]], ["qq", "cloudmail"])
        self.assertEqual(pattern_field["file"], "icloud.py")

        with patch.object(env_loader, "load_env"), \
                patch.object(env_loader, "read_env_file", return_value={"ICLOUD_INBOX_BACKEND": "cloud-mail"}):
            loaded = {item["key"]: item["value"] for item in config_editor.get_config()}
        self.assertEqual(loaded["ICLOUD_INBOX_BACKEND"], "cloudmail")

        with patch.object(env_loader, "load_env"), \
                patch.object(env_loader, "read_env_file", return_value={}), \
                patch.object(env_loader, "write_env_values", return_value=["ICLOUD_INBOX_BACKEND", "ICLOUD_CLOUDMAIL_TO_PATTERN"]) as writer:
            res = config_editor.update_config({
                "ICLOUD_INBOX_BACKEND": "cloud_mail",
                "ICLOUD_CLOUDMAIL_TO_PATTERN": "icloud-%@zhiaojiyun.com",
            })
        self.assertEqual(res["updated"], ["ICLOUD_INBOX_BACKEND", "ICLOUD_CLOUDMAIL_TO_PATTERN"])
        self.assertEqual(writer.call_args.args[0]["ICLOUD_INBOX_BACKEND"], "cloudmail")
        self.assertEqual(writer.call_args.args[0]["ICLOUD_CLOUDMAIL_TO_PATTERN"], "icloud-%@zhiaojiyun.com")

    def test_incremental_after_email_id_polling_and_gap_fill_never_misses_otp(self):
        # First poll returns emailId=10 (bare), second poll after TTL expires sends afterEmailId=10
        # and returns a burst (size=2) with IDs [14, 13] leaving a gap (11, 12); gap-fill fetches asc [11, 12]
        # where 12 is the target +suffix OTP!
        m10 = _sample_mail(email_id=10, code="111111", create_time="2026-12-11 06:30:05", headers=REAL_BARE_HEADERS)
        m11 = _sample_mail(email_id=11, code="222222", create_time="2026-12-11 06:30:06", headers=REAL_BARE_HEADERS)
        m12 = _sample_mail(email_id=12, code="778899", create_time="2026-12-11 06:30:07", headers=REAL_PLUS_HEADERS)
        m13 = _sample_mail(email_id=13, code="333333", create_time="2026-12-11 06:30:08", headers=REAL_BARE_HEADERS)
        m14 = _sample_mail(email_id=14, code="444444", create_time="2026-12-11 06:30:09", headers=REAL_BARE_HEADERS)

        calls = []

        def fake_request(path, body):
            calls.append(dict(body))
            if len(calls) == 1:
                return [m10]
            if len(calls) == 2:
                # desc burst truncated at size=2 -> missing 11, 12
                return [m14, m13]
            if len(calls) == 3:
                # asc gap fill from afterEmailId=10
                return [m11, m12]
            return []

        fake_now = [100.0]

        with patch.multiple(
            email_cfg,
            CLOUDMAIL_API_BASE="https://mail.zhiaojiyun.com",
            CLOUDMAIL_AUTH_TOKEN="tok-test",
        ), patch.object(cloudmail_client, "_request", side_effect=fake_request), patch.object(
            ext.time, "monotonic", side_effect=lambda: fake_now[0]
        ):
            r1 = ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com",
                start_time="2026-12-11 06:29:00",
                size=2,
                cache_ttl=2.0,
            )
            self.assertEqual([m["emailId"] for m in r1], [10])
            self.assertNotIn("afterEmailId", calls[0])

            fake_now[0] = 103.0
            r2 = ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com",
                start_time="2026-12-11 06:29:00",
                size=2,
                cache_ttl=2.0,
            )
            self.assertEqual(calls[1]["afterEmailId"], 10)
            self.assertEqual(calls[1]["timeSort"], "desc")
            self.assertEqual(calls[2]["afterEmailId"], 10)
            self.assertEqual(calls[2]["timeSort"], "asc")
            self.assertEqual(sorted(m["emailId"] for m in r2), [10, 11, 12, 13, 14])

    def test_incremental_fallback_safe_when_legacy_worker_ignores_after_email_id(self):
        # Legacy worker ignores afterEmailId and returns all recent rows including <= last_id
        m10 = _sample_mail(email_id=10, code="111111", create_time="2026-12-11 06:30:05", headers=REAL_BARE_HEADERS)
        m11 = _sample_mail(email_id=11, code="654321", create_time="2026-12-11 06:30:10", headers=REAL_PLUS_HEADERS)
        calls = []

        def legacy_request(path, body):
            calls.append(dict(body))
            if len(calls) == 1:
                return [m10]
            # Legacy ignores afterEmailId and returns both m11 and m10 (size=2)
            return [m11, m10]

        fake_now = [100.0]
        with patch.multiple(
            email_cfg,
            CLOUDMAIL_API_BASE="https://mail.zhiaojiyun.com",
            CLOUDMAIL_AUTH_TOKEN="tok-test",
        ), patch.object(cloudmail_client, "_request", side_effect=legacy_request), patch.object(
            ext.time, "monotonic", side_effect=lambda: fake_now[0]
        ):
            ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com",
                start_time="2026-12-11 06:29:00",
                size=2,
                cache_ttl=2.0,
            )
            fake_now[0] = 103.0
            r2 = ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com",
                start_time="2026-12-11 06:29:00",
                size=2,
                cache_ttl=2.0,
            )
        # Should NOT loop gap-fill when legacy worker returns ID <= prev_last_id
        self.assertEqual(len(calls), 2)
        self.assertIn("startTime", calls[1])
        self.assertEqual(sorted(m["emailId"] for m in r2), [10, 11])

    def test_buffer_eviction_advances_covered_start_so_older_queries_refetch(self):
        m1 = _sample_mail(email_id=1, code="111111", create_time="2026-12-11 06:30:01", headers=REAL_BARE_HEADERS)
        m2 = _sample_mail(email_id=2, code="222222", create_time="2026-12-11 06:30:05", headers=REAL_BARE_HEADERS)
        m3 = _sample_mail(email_id=3, code="333333", create_time="2026-12-11 06:30:10", headers=REAL_PLUS_HEADERS)
        calls = []

        def fake_request(path, body):
            calls.append(dict(body))
            if len(calls) == 1:
                return [m2, m1]
            if len(calls) == 2:
                return [m3]
            return [m3, m2, m1]

        fake_now = [100.0]
        with patch.multiple(
            email_cfg,
            CLOUDMAIL_API_BASE="https://mail.zhiaojiyun.com",
            CLOUDMAIL_AUTH_TOKEN="tok-test",
        ), patch.object(ext, "_MAX_BUFFER_MAILS", 2), patch.object(
            cloudmail_client, "_request", side_effect=fake_request
        ), patch.object(ext.time, "monotonic", side_effect=lambda: fake_now[0]):
            ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com", start_time="2026-12-11 06:29:00", size=50, cache_ttl=2.0
            )
            fake_now[0] = 103.0
            # Adding m3 evicts m1 (06:30:01) -> covered_start advances to 06:30:05
            ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com", start_time="2026-12-11 06:29:00", size=50, cache_ttl=2.0
            )
            # Immediate query asking for 06:30:00 (< 06:30:05) must NOT blindly trust evicted buffer
            ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com", start_time="2026-12-11 06:30:00", size=50, cache_ttl=2.0
            )
        self.assertEqual(len(calls), 3)
        self.assertNotIn("afterEmailId", calls[2])

    def test_staggered_after_ts_within_bucket_shares_cache_without_cache_bust(self):
        # Thread 1 starts later (06:30:55) and populates cache; Thread 2 starts earlier (06:30:10)
        # within the same 120s bucket (after_ts - 60 -> 06:29:55 / 06:29:10, both aligned to 06:28:00).
        mails = [
            _sample_mail(email_id=21, code="654321", create_time="2026-12-11 06:31:00", headers=REAL_PLUS_HEADERS),
            _sample_mail(email_id=20, code="123456", create_time="2026-12-11 06:30:20", headers=REAL_BARE_HEADERS),
        ]
        ts_later = cloudmail_client._parse_time("2026-12-11 06:30:55")
        ts_earlier = cloudmail_client._parse_time("2026-12-11 06:30:10")

        with patch.multiple(
            email_cfg,
            CLOUDMAIL_API_BASE="https://mail.zhiaojiyun.com",
            CLOUDMAIL_AUTH_TOKEN="tok-test",
            OTP_POLL_INTERVAL=2,
            OTP_SETTLE_SECONDS=0,
        ), patch.multiple(
            icloud_cfg,
            ICLOUD_INBOX_BACKEND="cloudmail",
            ICLOUD_CLOUDMAIL_TO_PATTERN="icloud-%@zhiaojiyun.com",
        ), patch.object(cloudmail_client, "_request", return_value=mails) as mock_req:
            otp_plus = icloud_client.fetch_latest_otp(
                "lattes_swath5g+wuhek0yem@icloud.com",
                after_ts=ts_later,
                max_wait=5,
                poll_interval=2,
                settle_seconds=0,
            )
            otp_bare = icloud_client.fetch_latest_otp(
                "lattes_swath5g@icloud.com",
                after_ts=ts_earlier,
                max_wait=5,
                poll_interval=2,
                settle_seconds=0,
            )

        self.assertEqual(otp_plus, "654321")
        self.assertEqual(otp_bare, "123456")
        self.assertEqual(mock_req.call_count, 1)
        self.assertEqual(mock_req.call_args.args[1]["startTime"], "2026-12-11 06:28:00")

    def test_earlier_bucket_refetch_preserves_higher_last_id(self):
        m50 = _sample_mail(email_id=50, code="555555", create_time="2026-12-11 06:30:30", headers=REAL_BARE_HEADERS)
        m40 = _sample_mail(email_id=40, code="444444", create_time="2026-12-11 06:28:30", headers=REAL_PLUS_HEADERS)
        calls = []

        def fake_request(path, body):
            calls.append(dict(body))
            if len(calls) == 1:
                return [m50]
            if len(calls) == 2:
                # Earlier bucket refetch returns only older mail (or empty); last_id must not regress below 50
                return [m40]
            return []

        fake_now = [100.0]
        with patch.multiple(
            email_cfg,
            CLOUDMAIL_API_BASE="https://mail.zhiaojiyun.com",
            CLOUDMAIL_AUTH_TOKEN="tok-test",
        ), patch.object(cloudmail_client, "_request", side_effect=fake_request), patch.object(
            ext.time, "monotonic", side_effect=lambda: fake_now[0]
        ):
            ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com", start_time="2026-12-11 06:30:00", size=50, cache_ttl=2.0
            )
            # Earlier bucket triggers full refetch
            ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com", start_time="2026-12-11 06:28:00", size=50, cache_ttl=2.0
            )
            fake_now[0] = 103.0
            # Next incremental poll must still send afterEmailId=50 (not 40)
            ext._fetch_mails_for_pattern(
                "icloud-%@zhiaojiyun.com", start_time="2026-12-11 06:28:00", size=50, cache_ttl=2.0
            )

        self.assertEqual(len(calls), 3)
        self.assertNotIn("afterEmailId", calls[1])
        self.assertEqual(calls[2]["afterEmailId"], 50)


if __name__ == "__main__":
    unittest.main()
