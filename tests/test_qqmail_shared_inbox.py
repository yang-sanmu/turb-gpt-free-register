# -*- coding: utf-8 -*-
import imaplib
import ssl
import tempfile
import threading
import time as py_time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from config import email as cfg
from core import db
from core import email_change_service
from core import qqmail_client as qqmail
from core import qqmail_shared_inbox as shared_inbox


def _raw_email(
    *,
    to_addr: str,
    subject: str,
    body: str = "",
    from_addr: str = "OpenAI <noreply@tm1.openai.com>",
    date_hdr: str = "Mon, 16 Nov 2026 00:55:00 +0000",
    delivered_to: str = "",
    x_original_to: str = "",
) -> bytes:
    lines = [
        f"From: {from_addr}",
        f"To: {to_addr}",
        f"Date: {date_hdr}",
        f"Subject: {subject}",
    ]
    if delivered_to:
        lines.append(f"Delivered-To: {delivered_to}")
    if x_original_to:
        lines.append(f"X-Original-To: {x_original_to}")
    return ("\r\n".join(lines) + "\r\n\r\n" + body).encode("utf-8")


class _FakeUidImap:
    """模拟支持 UID SEARCH / UID FETCH / BODY.PEEK[] 的 IMAP 服务器。"""

    def __init__(self, messages: list[tuple[int, str, bytes]], *, folder_junk: list[tuple[int, str, bytes]] | None = None):
        self.inbox = messages
        self.junk = folder_junk or []
        self.selected = "INBOX"
        self.sock = MagicMock()
        self.full_body_fetches: list[int] = []
        self.header_fetches: list[list[int]] = []

    def _current(self) -> list[tuple[int, str, bytes]]:
        return self.junk if self.selected == "Junk" else self.inbox

    def select(self, folder="INBOX", readonly=False):
        name = str(folder)
        if name == "Junk" and not self.junk:
            return "NO", [b"No such mailbox"]
        self.selected = name
        return "OK", [str(len(self._current())).encode("ascii")]

    def response(self, key: str):
        items = self._current()
        max_uid = max((u for u, _, _ in items), default=0)
        if key == "UIDVALIDITY":
            return "UIDVALIDITY", [b"1784190960" if self.selected == "INBOX" else b"1784190961"]
        if key == "UIDNEXT":
            return "UIDNEXT", [str(max_uid + 1).encode("ascii")]
        return None, [None]

    def uid(self, cmd: str, *args):
        items = self._current()
        cmd_u = cmd.upper()
        if cmd_u == "SEARCH":
            criteria = str(args[-1])
            if criteria.startswith("UID "):
                start_uid = int(criteria[4:].split(":")[0])
                matched = [u for u, _, _ in items if u >= start_uid]
                if not matched and items:
                    matched = [items[-1][0]]
            else:
                matched = [u for u, _, _ in items]
            return "OK", [b" ".join(str(u).encode("ascii") for u in sorted(matched))]

        if cmd_u == "FETCH":
            uid_spec = args[0].decode("ascii") if isinstance(args[0], bytes) else str(args[0])
            req_uids = [int(x) for x in uid_spec.split(",") if x]
            query = str(args[1])
            by_uid = {u: (idate, raw) for u, idate, raw in items}
            if "HEADER.FIELDS" in query:
                self.header_fetches.append(req_uids)
                out = []
                for idx, uid in enumerate(req_uids, 1):
                    if uid not in by_uid:
                        continue
                    idate, raw = by_uid[uid]
                    hdr_only = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                    meta = f'{idx} (UID {uid} INTERNALDATE "{idate}" BODY[HEADER.FIELDS (...)])'.encode("ascii")
                    out.append((meta, hdr_only))
                    out.append(b")")
                return "OK", out
            if "BODY.PEEK[]" in query:
                self.full_body_fetches.extend(req_uids)
                out = []
                for idx, uid in enumerate(req_uids, 1):
                    if uid not in by_uid:
                        continue
                    _, raw = by_uid[uid]
                    meta = f"{idx} (UID {uid} BODY[] {{{len(raw)}}})".encode("ascii")
                    out.append((meta, raw))
                    out.append(b")")
                return "OK", out
        return "NO", []

    def shutdown(self):
        return None


class QQMailSharedInboxTests(unittest.TestCase):
    def setUp(self):
        shared_inbox.clear_shared_caches()

    def tearDown(self):
        shared_inbox.clear_shared_caches()

    def test_finds_otp_even_when_pushed_beyond_last_15_emails(self):
        # 5 号位放置目标验证码，其后塞入 35 封无关 blocked purchase 通知（远超上游 ids[-15:] 窗口）
        messages: list[tuple[int, str, bytes]] = [
            (
                105,
                "16-Nov-2026 08:54:40 +0800",
                _raw_email(
                    to_addr="target@zhiaojiyun.com",
                    subject="Je OpenAI-code is 485290",
                    body="Code: 485290",
                ),
            ),
        ]
        for i in range(35):
            messages.append((
                106 + i,
                "16-Nov-2026 08:55:00 +0800",
                _raw_email(
                    to_addr=f"other-{i}@zhiaojiyun.com",
                    subject="A purchase on your ChatGPT account was blocked",
                    body="No code here",
                ),
            ))

        fake_mail = _FakeUidImap(messages)
        now_ts = 1794790450.0  # 2026-11-16 00:54:10 UTC
        with ExitStack() as stack:
            stack.enter_context(patch.multiple(
                cfg, QQ_EMAIL="pool@qq.com", QQ_IMAP_PASSWORD="pw",
                QQ_IMAP_SERVER="imap.example.com", QQ_IMAP_PORT=993,
                IMAP_SOCKET_TIMEOUT=10, OTP_POLL_INTERVAL=1, OTP_SETTLE_SECONDS=0,
            ))
            stack.enter_context(patch.object(qqmail, "_connect_imap", return_value=fake_mail))
            stack.enter_context(patch.object(qqmail, "_disconnect_imap"))
            stack.enter_context(patch.object(qqmail, "_set_imap_timeout"))
            otp = qqmail.fetch_latest_otp("target@zhiaojiyun.com", after_ts=now_ts, max_wait=5, settle_seconds=0)

        self.assertEqual(otp, "485290")
        # 主题已命中验证码且发件人明确为 OpenAI，不需要触发额外的全正文 BODY.PEEK[] 下载
        self.assertEqual(fake_mail.full_body_fetches, [])

    def test_header_without_subject_code_lazily_fetches_body_and_matches_envelope(self):
        messages = [
            (
                201,
                "16-Nov-2026 09:00:05 +0800",
                _raw_email(
                    to_addr="undisclosed@example.com",
                    delivered_to="envtarget@zhiaojiyun.com",
                    subject="Your temporary ChatGPT login code",
                    body="Use verification code 739104 to finish signing in.",
                ),
            ),
            (
                202,
                "16-Nov-2026 09:00:06 +0800",
                _raw_email(
                    to_addr="xenvtarget@zhiaojiyun.com",
                    subject="Your OpenAI code is 999999",
                    body="999999",
                ),
            ),
        ]
        fake_mail = _FakeUidImap(messages)
        now_ts = 1794790450.0
        with ExitStack() as stack:
            stack.enter_context(patch.multiple(
                cfg, QQ_EMAIL="pool@qq.com", QQ_IMAP_PASSWORD="pw",
                QQ_IMAP_SERVER="imap.example.com", QQ_IMAP_PORT=993,
                IMAP_SOCKET_TIMEOUT=10, OTP_POLL_INTERVAL=1, OTP_SETTLE_SECONDS=0,
            ))
            stack.enter_context(patch.object(qqmail, "_connect_imap", return_value=fake_mail))
            stack.enter_context(patch.object(qqmail, "_disconnect_imap"))
            stack.enter_context(patch.object(qqmail, "_set_imap_timeout"))
            otp = qqmail.fetch_latest_otp("envtarget@zhiaojiyun.com", after_ts=now_ts, max_wait=5, settle_seconds=0)

        self.assertEqual(otp, "739104")
        # 仅抓取目标邮件 201 的正文，不会抓不匹配地址或前缀撞名的 202
        self.assertEqual(fake_mail.full_body_fetches, [201])

    def test_concurrent_workers_coalesce_imap_polling_via_shared_inbox(self):
        targets = [f"w{i}@zhiaojiyun.com" for i in range(8)]
        messages = [
            (
                300 + i,
                "16-Nov-2026 09:00:10 +0800",
                _raw_email(to_addr=addr, subject=f"Your OpenAI code is {100000 + i}"),
            )
            for i, addr in enumerate(targets)
        ]

        connect_calls = 0
        connect_lock = threading.Lock()

        def fake_connect(*, deadline=None):
            nonlocal connect_calls
            with connect_lock:
                connect_calls += 1
            self.assertIsNotNone(deadline)
            py_time.sleep(0.05)
            return _FakeUidImap(messages)

        results: dict[str, str] = {}
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(targets))

        def run_worker(addr: str):
            try:
                barrier.wait(timeout=3)
                results[addr] = qqmail.fetch_latest_otp(addr, after_ts=1794790450.0, max_wait=5, poll_interval=2, settle_seconds=0)
            except BaseException as exc:
                errors.append(exc)

        with ExitStack() as stack:
            stack.enter_context(patch.multiple(
                cfg, QQ_EMAIL="shared@qq.com", QQ_IMAP_PASSWORD="pw",
                QQ_IMAP_SERVER="imap.example.com", QQ_IMAP_PORT=993,
                IMAP_SOCKET_TIMEOUT=10, OTP_POLL_INTERVAL=2, OTP_SETTLE_SECONDS=0,
            ))
            stack.enter_context(patch.object(qqmail, "_connect_imap", side_effect=fake_connect))
            stack.enter_context(patch.object(qqmail, "_disconnect_imap"))
            stack.enter_context(patch.object(qqmail, "_set_imap_timeout"))
            threads = [threading.Thread(target=run_worker, args=(addr,)) for addr in targets]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), len(targets))
        for i, addr in enumerate(targets):
            self.assertEqual(results[addr], str(100000 + i))
        # 8 路并发必须合并为单次 IMAP 连接，而不是 8 路各自连接
        self.assertLessEqual(connect_calls, 2)

    def test_max_wait_resolution_expands_90s_default_for_qq_delivery_lag(self):
        with patch.object(cfg, "OTP_MAX_WAIT", 90):
            with patch.dict("os.environ", {}, clear=False):
                self.assertEqual(shared_inbox._resolve_max_wait(None, cfg), 180)
                self.assertEqual(shared_inbox._resolve_max_wait(25, cfg), 25)
            with patch.dict("os.environ", {"QQMAIL_OTP_MAX_WAIT": "210"}):
                self.assertEqual(shared_inbox._resolve_max_wait(None, cfg), 210)
        with patch.object(cfg, "OTP_MAX_WAIT", 10):
            self.assertEqual(shared_inbox._resolve_max_wait(None, cfg), 10)

    def test_non_uid_sequence_fallback_scans_beyond_15_messages(self):
        mock_mail = MagicMock()
        mock_mail.response.return_value = (None, [None])
        mock_mail.uid.return_value = ("NO", [])
        mock_mail.search.return_value = ("OK", [b" ".join(str(i).encode("ascii") for i in range(1, 31))])

        def fake_fetch(mid, query):
            num = int(mid)
            if num == 3:
                raw = _raw_email(to_addr="early@zhiaojiyun.com", subject="Your OpenAI code is 654321")
            else:
                raw = _raw_email(to_addr=f"noise{num}@zhiaojiyun.com", subject="Blocked purchase")
            return "OK", [(b"1 (BODY[]", raw), b")"]

        mock_mail.fetch.side_effect = fake_fetch
        with ExitStack() as stack:
            stack.enter_context(patch.multiple(
                cfg, QQ_EMAIL="seq@qq.com", QQ_IMAP_PASSWORD="pw",
                QQ_IMAP_SERVER="imap.example.com", QQ_IMAP_PORT=993,
                IMAP_SOCKET_TIMEOUT=10, OTP_POLL_INTERVAL=1, OTP_SETTLE_SECONDS=0,
            ))
            stack.enter_context(patch.object(qqmail, "_connect_imap", return_value=mock_mail))
            stack.enter_context(patch.object(qqmail, "_disconnect_imap"))
            stack.enter_context(patch.object(qqmail, "_set_imap_timeout"))
            otp = qqmail.fetch_latest_otp("early@zhiaojiyun.com", after_ts=1794790450.0, max_wait=5, settle_seconds=0)

        self.assertEqual(otp, "654321")


class DomainPoolFastSqlTests(unittest.TestCase):
    def _storage_patches(self, root: Path) -> dict:
        return {
            "_ACCOUNTS_JSON": root / "accounts.json",
            "_OUTLOOK_JSON": root / "outlook.json",
            "_GENERIC_API_EMAIL_JSON": root / "generic.json",
            "_DOMAIN_EMAIL_JSON": root / "domain.json",
            "_JOBS_JSON": root / "jobs.json",
            "_LEGACY_ACCOUNTS_JSON": root / "legacy-accounts.json",
            "_LEGACY_OUTLOOK_JSON": root / "legacy-outlook.json",
            "_LEGACY_JOBS_JSON": root / "legacy-jobs.json",
            "_LEGACY_SQLITE": root / "legacy.db",
            "_CODEX_DIR": root / "codex_accounts",
            "_CODEX_AGENT_DIR": root / "codex_agent_accounts",
            "_LEGACY_CODEX_EXPORT_STATE": root / "codex-export.json",
            "_SQLITE_READY": False,
            "_SQLITE_READY_PATH": None,
        }

    def test_domain_pool_ops_never_load_all_accounts_or_rewrite_whole_pool(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.multiple(db, **self._storage_patches(root)):
                db._ensure_sqlite()
                db.insert_account(email="consumed@zhiaojiyun.com", access_token="at-test")

                with patch.object(db, "_load_accounts", side_effect=AssertionError("must not deserialize accounts")), \
                     patch.object(db, "_load_domain_pool", side_effect=AssertionError("must not load full domain pool")), \
                     patch.object(db, "_save_domain_pool", side_effect=AssertionError("must not rewrite domain pool")):
                    claimed = db.claim_next_domain_email("FreeMail@zhiaojiyun.com")
                    self.assertEqual(claimed["status"], "available")

                    db.release_domain_email("freemail@zhiaojiyun.com", status="used", note="in progress")
                    got = db.get_domain_email_by_email("FREEMAIL@zhiaojiyun.com")
                    self.assertIsNotNone(got)
                    self.assertEqual(got["status"], "used")

                    self.assertTrue(db.release_unconsumed_domain_email("freemail@zhiaojiyun.com", note="reclaimed"))
                    after_release = db.get_domain_email_by_email("freemail@zhiaojiyun.com")
                    self.assertEqual(after_release["status"], "available")
                    self.assertIsNone(after_release["used_at"])
                    self.assertEqual(after_release["note"], "reclaimed")

                    db.claim_next_domain_email("consumed@zhiaojiyun.com")
                    db.release_domain_email("consumed@zhiaojiyun.com", status="used")
                    self.assertFalse(db.release_unconsumed_domain_email("consumed@zhiaojiyun.com"))
                    self.assertEqual(db.get_domain_email_by_email("consumed@zhiaojiyun.com")["status"], "used")


class RecentLoginTransportFallbackTests(unittest.TestCase):
    def test_recent_login_ssl_error_on_proxy_falls_back_to_direct_session(self):
        session = MagicMock()
        session.proxy = "http://127.0.0.1:18026"
        proxy_session = MagicMock()
        direct_session = MagicMock()
        with patch("core.account_liveness._network_preflight_with_retry", side_effect=[
                 (proxy_session, "https://auth.example/proxy"),
                 (direct_session, "https://auth.example/direct"),
             ]) as preflight, \
             patch("core.openai_auth.follow_authorize", side_effect=[
                 ssl.SSLError("Failed to perform, curl: (35) BoringSSL SSL_connect"),
                 "https://auth.openai.com/log-in/password",
             ]), \
             patch("core.account_liveness._login_via_password_or_otp", return_value={
                 "accessToken": "direct-token",
             }), \
             patch.object(email_change_service, "_append_log") as append_log:
            used_session, token = email_change_service._refresh_recent_login(
                session,
                account_id=88,
                email="old@example.com",
                email_source="imap",
            )

        self.assertIs(used_session, direct_session)
        self.assertEqual(token, "direct-token")
        self.assertEqual(preflight.call_args_list[1].args[:2], ("old@example.com", ""))
        proxy_session.session.close.assert_called_once_with()
        self.assertTrue(any("独立直连兜底" in call.args[1] for call in append_log.call_args_list))


if __name__ == "__main__":
    unittest.main()
