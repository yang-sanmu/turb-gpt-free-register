# -*- coding: utf-8 -*-
"""Cloud Mail 多语言 ChatGPT Plus 订阅确认邮件增量识别与本地缓存模块测试。"""
from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from config import email as email_cfg
from core import cloudmail_client, db
from core import plan_confirm_email_ext as pce


def _utc_str(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _make_auth_jwt(account_uuid: str, exp_offset_sec: int = 3600) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    payload = {
        "exp": int(time.time()) + exp_offset_sec,
        "https://api.openai.com/auth": {"chatgpt_account_id": account_uuid},
    }
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


def _make_plus_mail(
    email_id: int,
    *,
    subject: str = "ChatGPT - Your new plan",
    send_email: str = "noreply@tm.openai.com",
    to_email: str = "buyer@domain.test",
    recipient: str | None = None,
    headers: str = "Received: from mail.mandrillapp.com (mail.mandrillapp.com [198.2.128.1])",
    account_uuid: str = "11111111-2222-3333-4444-555555555555",
    sub_id: str = "sub_1TTestPlusSub123456",
    payment_method: str = "UPI",
    create_ts: int | None = None,
    include_body: bool = True,
) -> dict:
    ts = int(create_ts if create_ts is not None else time.time())
    rec = recipient if recipient is not None else json.dumps([{"address": to_email, "name": ""}])
    mail = {
        "emailId": email_id,
        "sendEmail": send_email,
        "toEmail": to_email,
        "recipient": rec,
        "recipientHeaders": headers,
        "subject": subject,
        "createTime": _utc_str(ts),
    }
    if include_body:
        mail["text"] = (
            f"Subscription Details\nChatGPT Plus Subscription\n"
            f"Payment method: {payment_method}\nSubscription ID: {sub_id}\n"
            f"Manage: https://chatgpt.com/account/subscription?account_id={account_uuid}\n"
        )
        mail["content"] = (
            f"<html><body><p>ChatGPT Plus Subscription</p>"
            f"<p>{sub_id}</p>"
            f"<a href=\"https://chatgpt.com/account/subscription?account_id={account_uuid}\">Manage</a>"
            f"</body></html>"
        )
    return mail


class PlanConfirmEmailExtTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._root = Path(self._tmp.name)
        accounts_json = self._root / "accounts.json"
        accounts_json.write_text("[]", encoding="utf-8")
        missing = self._root / "missing.json"

        self._patches = [
            patch.multiple(
                db,
                _ACCOUNTS_JSON=accounts_json,
                _LEGACY_ACCOUNTS_JSON=missing,
                _OUTLOOK_JSON=missing,
                _GENERIC_API_EMAIL_JSON=missing,
                _JOBS_JSON=missing,
                _DOMAIN_EMAIL_JSON=missing,
            ),
            patch.object(db, "_SQLITE_READY", False),
            patch.object(db, "_SQLITE_READY_PATH", None),
            patch.object(pce, "SYNC_MIN_COOLDOWN_SEC", 0.0),
            patch.multiple(
                email_cfg,
                CLOUDMAIL_API_BASE="https://mail.example.test",
                CLOUDMAIL_AUTH_TOKEN="test-token",
            ),
        ]
        for p in self._patches:
            p.start()

        self.assertEqual(db._active_sqlite_path(), self._root / "turb.sqlite3")
        pce._reset_state_for_tests()
        db._ensure_sqlite()
        pce.ensure_schema(db)

    def tearDown(self):
        pce._reset_state_for_tests()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_multilingual_subjects_and_icloud_hme_sender(self):
        """覆盖英/日/阿/韩/西/葡/法/瑞典/马来全语种主题及 iCloud HME 发件人改写。"""
        cases = [
            ("ChatGPT - Your new plan", "noreply@tm.openai.com", "Received: from mail.mandrillapp.com", "PIX"),
            ("ChatGPT - 新しいプラン", "noreply@tm.openai.com", "Received: from mail.mandrillapp.com", "UPI"),
            ("ChatGPT - خطتك الجديدة", "noreply@tm.openai.com", "Received: from mail.mandrillapp.com", "UPI"),
            ("ChatGPT - 새 플랜", "noreply@tm.openai.com", "Received: from mail.mandrillapp.com", "UPI"),
            ("ChatGPT: tu nuevo plan", "noreply@tm.openai.com", "Received: from mail.mandrillapp.com", "PIX"),
            ("ChatGPT: seu novo plano", "noreply@tm.openai.com", "Received: from mail.mandrillapp.com", "PIX"),
            ("ChatGPT – Ditt nya abonnemang", "noreply@tm.openai.com", "Received: from mail.mandrillapp.com", "Card"),
            ("ChatGPT - Pelan baharu anda", "noreply@tm.openai.com", "Received: from mail.mandrillapp.com", "UPI"),
            (
                "ChatGPT - Votre nouveau forfait",
                "noreply_at_tm_openai_com_xyz123@icloud.com",
                "X-ICLOUD-HME: d=icloud.com p=alice@icloud.com s=noreply@tm.openai.com\nReceived: from mail.mandrillapp.com",
                "UPI",
            ),
        ]
        for idx, (subj, sender, hdrs, pm) in enumerate(cases, start=1):
            uid = f"00000000-0000-0000-0000-{idx:012d}"
            sub_id = f"sub_1TMultiLang{idx:06d}"
            meta_only = _make_plus_mail(
                idx,
                subject=subj,
                send_email=sender,
                headers=hdrs,
                account_uuid=uid,
                sub_id=sub_id,
                payment_method=pm,
                include_body=False,
            )
            self.assertTrue(pce.is_plan_confirm_email_candidate(meta_only), f"metadata candidate failed: {subj}")
            full = _make_plus_mail(
                idx,
                subject=subj,
                send_email=sender,
                headers=hdrs,
                account_uuid=uid,
                sub_id=sub_id,
                payment_method=pm,
                include_body=True,
            )
            parsed = pce.parse_plan_confirm_email_body(full)
            self.assertIsNotNone(parsed, f"body parse failed: {subj}")
            self.assertEqual(parsed["account_uuid"], uid)
            self.assertEqual(parsed["sub_id"], sub_id)
            self.assertEqual(parsed["payment_method"], pm.upper())

    def test_rejects_non_plus_and_noise_emails(self):
        """排除 OTP 验证码、封号通知、Task Update、非 Plus 订阅及非 OpenAI 发件人。"""
        noise_mails = [
            {
                "emailId": 1,
                "sendEmail": "noreply@tm.openai.com",
                "recipientHeaders": "Received: from mail.mandrillapp.com",
                "subject": "ChatGPT - Your code is 482913",
            },
            {
                "emailId": 2,
                "sendEmail": "noreply@tm.openai.com",
                "recipientHeaders": "Received: from mail.mandrillapp.com",
                "subject": "[C-982341] Your OpenAI account has been deactivated",
            },
            {
                "emailId": 3,
                "sendEmail": "noreply@tm.openai.com",
                "recipientHeaders": "Received: from mail.mandrillapp.com",
                "subject": "[Task Update] ChatGPT - Ready",
            },
            {
                "emailId": 4,
                "sendEmail": "noreply@evil.example.com",
                "recipientHeaders": "Received: from mail.mandrillapp.com",
                "subject": "ChatGPT - Your new plan",
            },
        ]
        for m in noise_mails:
            self.assertFalse(pce.is_plan_confirm_email_candidate(m), f"should reject noise: {m['subject']}")

        # Go / Team 套餐正文不含 ChatGPT Plus Subscription -> 正文硬核验拒绝
        go_mail = _make_plus_mail(5, subject="ChatGPT - Your new plan")
        go_mail["text"] = go_mail["text"].replace("ChatGPT Plus Subscription", "ChatGPT Go Subscription")
        go_mail["content"] = go_mail["content"].replace("ChatGPT Plus Subscription", "ChatGPT Go Subscription")
        self.assertIsNone(pce.parse_plan_confirm_email_body(go_mail))

        # 缺 Stripe sub_ 订阅号 -> 拒绝
        no_sub = _make_plus_mail(6, subject="ChatGPT - Your new plan")
        no_sub["text"] = no_sub["text"].replace("sub_1TTestPlusSub123456", "inv_999")
        no_sub["content"] = no_sub["content"].replace("sub_1TTestPlusSub123456", "inv_999")
        self.assertIsNone(pce.parse_plan_confirm_email_body(no_sub))

        # 取消/退款/扣款失败/过期类邮件即使正文含 ChatGPT Plus Subscription + sub_ 也必须拒绝
        for idx, bad_subj in enumerate([
            "ChatGPT - Your subscription has been canceled",
            "ChatGPT - Refund confirmation",
            "ChatGPT - Payment failed",
            "ChatGPT: tu suscripción ha sido cancelada",
            "ChatGPT - 订阅已取消",
            "ChatGPT - サブスクリプションのキャンセル",
        ], start=10):
            bad_mail = _make_plus_mail(idx, subject=bad_subj, include_body=True)
            self.assertFalse(pce.is_plan_confirm_email_candidate(bad_mail), f"should reject negative subject: {bad_subj}")
            self.assertIsNone(pce.parse_plan_confirm_email_body(bad_mail), f"body parse should reject negative subject: {bad_subj}")

    def test_icloud_plus_suffix_disambiguated_by_account_uuid_and_jwt_fallback(self):
        """iCloud 转发剥离 +后缀时，通过正文 account_id UUID 精准一对一匹配，绝不串号。"""
        now_ts = int(time.time())
        uuid_a = "aaaaaaaa-1111-2222-3333-444444444444"
        uuid_b = "bbbbbbbb-1111-2222-3333-444444444444"
        uuid_c = "cccccccc-1111-2222-3333-444444444444"

        # 只有 B 与 C 收到 Plus 确认邮件；To/X-ICLOUD-HME 中仅含裸地址 shared@icloud.com
        mails = [
            _make_plus_mail(
                101,
                subject="ChatGPT - خطتك الجديدة",
                send_email="noreply_at_tm_openai_com_abc@icloud.com",
                to_email="icloud-fwd@domain.test",
                recipient=json.dumps([{"address": "shared@icloud.com", "name": ""}]),
                headers="X-ICLOUD-HME: d=icloud.com p=shared@icloud.com s=noreply@tm.openai.com\nReceived: from mail.mandrillapp.com",
                account_uuid=uuid_b,
                sub_id="sub_1TiCloudB123456",
                create_ts=now_ts,
            ),
            _make_plus_mail(
                102,
                subject="ChatGPT: tu nuevo plan",
                send_email="noreply_at_tm_openai_com_def@icloud.com",
                to_email="icloud-fwd@domain.test",
                recipient=json.dumps([{"address": "shared@icloud.com", "name": ""}]),
                headers="X-ICLOUD-HME: d=icloud.com p=shared@icloud.com s=noreply@tm.openai.com\nReceived: from mail.mandrillapp.com",
                account_uuid=uuid_c,
                sub_id="sub_1TiCloudC123456",
                create_ts=now_ts,
            ),
        ]

        pce.sync_plan_confirm_emails(
            min_needed_ts=now_ts - 60,
            db_module=db,
            fetch_emails_fn=lambda body: mails if int(body.get("afterEmailId") or 0) < 101 else [],
        )

        acc_a = {"email": "shared+01@icloud.com", "account_id": uuid_a}
        acc_b = {"email": "shared+02@icloud.com", "account_id": uuid_b}
        acc_c_jwt_only = {"email": "shared+03@icloud.com", "access_token": _make_auth_jwt(uuid_c)}

        self.assertIsNone(pce.find_matching_plan_confirm_email(acc_a, confirm_since_ts=now_ts - 30, db_module=db))

        hit_b = pce.find_matching_plan_confirm_email(acc_b, confirm_since_ts=now_ts - 30, db_module=db)
        self.assertIsNotNone(hit_b)
        self.assertEqual(hit_b["sub_id"], "sub_1TiCloudB123456")

        hit_c = pce.find_matching_plan_confirm_email(acc_c_jwt_only, confirm_since_ts=now_ts - 30, db_module=db)
        self.assertIsNotNone(hit_c)
        self.assertEqual(hit_c["sub_id"], "sub_1TiCloudC123456")

    def test_dual_worker_legacy_to_new_6349513_upgrade_and_failure_watermark_guard(self):
        """验证兼容旧版 Worker（内联正文）无缝升级到新版 6349513（includeBody=false），及拉正文失败保护水位。"""
        now_ts = int(time.time())
        uuid_1 = "11111111-aaaa-bbbb-cccc-000000000001"
        uuid_2 = "22222222-aaaa-bbbb-cccc-000000000002"
        uuid_3 = "33333333-aaaa-bbbb-cccc-000000000003"

        # 阶段 1：旧版 Cloud Mail Worker（忽略 includeBody，直接返回 text/content）
        legacy_calls: list[dict] = []
        legacy_store = [
            {
                "emailId": 500,
                "sendEmail": "noreply@tm.openai.com",
                "toEmail": "otp@domain.test",
                "recipientHeaders": "Received: from sendgrid.net",
                "subject": "Your ChatGPT code is 998877",
                "createTime": _utc_str(now_ts - 20),
                "text": "Your code is 998877",
                "content": "<p>998877</p>",
            },
            _make_plus_mail(501, to_email="u1@domain.test", account_uuid=uuid_1, sub_id="sub_1TLegacy0001", create_ts=now_ts - 10),
        ]

        def legacy_fetcher(body: dict) -> list[dict]:
            legacy_calls.append(dict(body))
            start_t = str(body.get("startTime") or "")
            return [m for m in legacy_store if (not start_t or m["createTime"] >= start_t)]

        res1 = pce.sync_plan_confirm_emails(min_needed_ts=now_ts - 60, db_module=db, fetch_emails_fn=legacy_fetcher)
        self.assertEqual(res1["meta_mode"], "0")
        self.assertEqual(res1["matched_inserted"], 1)
        self.assertEqual(res1["highest_email_id"], 501)
        self.assertEqual(len(legacy_calls), 1)  # 旧版零二次请求
        self.assertIsNotNone(
            pce.find_matching_plan_confirm_email({"email": "u1@domain.test", "account_id": uuid_1}, confirm_since_ts=now_ts - 60, db_module=db)
        )

        # 阶段 2：用户部署新版 Cloud Mail 6349513（支持 afterEmailId + includeBody=false）
        new_store = [
            {
                "emailId": 502,
                "sendEmail": "noreply@tm.openai.com",
                "toEmail": "noise@domain.test",
                "recipientHeaders": "Received: from sendgrid.net",
                "subject": "Your ChatGPT code is 123456",
                "createTime": _utc_str(now_ts - 5),
                "text": "123456",
                "content": "<p>123456</p>",
            },
            _make_plus_mail(503, subject="ChatGPT – Ditt nya abonnemang", to_email="u2@domain.test", account_uuid=uuid_2, sub_id="sub_1TNew6349513", create_ts=now_ts),
        ]
        new_calls: list[dict] = []

        def new_worker_fetcher(body: dict) -> list[dict]:
            new_calls.append(dict(body))
            after_id = int(body.get("afterEmailId") or 0)
            to_em = str(body.get("toEmail") or "").strip().lower()
            inc_body = body.get("includeBody", True)
            out = []
            for m in new_store:
                if int(m["emailId"]) <= after_id:
                    continue
                if to_em and str(m["toEmail"]).lower() != to_em:
                    continue
                row = dict(m)
                if inc_body is False:
                    row.pop("text", None)
                    row.pop("content", None)
                out.append(row)
            return out[: int(body.get("size") or 100)]

        res2 = pce.sync_plan_confirm_emails(min_needed_ts=now_ts - 60, db_module=db, fetch_emails_fn=new_worker_fetcher)
        self.assertEqual(res2["meta_mode"], "1")
        self.assertEqual(res2["matched_inserted"], 1)
        self.assertEqual(res2["highest_email_id"], 503)
        # 1 次全量元数据增量 + 仅 1 次候选正文精准单查（噪音邮件 502 未触发正文拉取）
        self.assertEqual(len(new_calls), 2)
        self.assertIs(new_calls[0]["includeBody"], False)
        self.assertEqual(new_calls[1]["toEmail"], "u2@domain.test")
        self.assertEqual(new_calls[1]["afterEmailId"], 502)
        self.assertIs(new_calls[1]["includeBody"], True)
        hit2 = pce.find_matching_plan_confirm_email({"email": "u2@domain.test", "account_id": uuid_2}, confirm_since_ts=now_ts - 60, db_module=db)
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2["sub_id"], "sub_1TNew6349513")

        # 阶段 3：候选邮件 505 拉正文失败 -> 水位绝不越过 504，下次同步自动补拉成功
        new_store.extend([
            _make_plus_mail(505, to_email="u3@domain.test", account_uuid=uuid_3, sub_id="sub_1TRetryOk003", create_ts=now_ts + 5),
            {
                "emailId": 506,
                "sendEmail": "other@example.test",
                "toEmail": "other@domain.test",
                "recipientHeaders": "",
                "subject": "Hello",
                "createTime": _utc_str(now_ts + 6),
                "text": "hi",
                "content": "<p>hi</p>",
            },
        ])
        fail_body_once = {"fail": True}

        def flaky_new_fetcher(body: dict) -> list[dict]:
            if body.get("includeBody") is True and fail_body_once["fail"]:
                fail_body_once["fail"] = False
                raise cloudmail_client.CloudMailError("temporary 502")
            return new_worker_fetcher(body)

        res3 = pce.sync_plan_confirm_emails(min_needed_ts=now_ts - 60, db_module=db, fetch_emails_fn=flaky_new_fetcher)
        self.assertEqual(res3["matched_inserted"], 0)
        self.assertEqual(res3["highest_email_id"], 504)  # 严格停在 505 之前，未跳到 506

        res4 = pce.sync_plan_confirm_emails(min_needed_ts=now_ts - 60, db_module=db, fetch_emails_fn=flaky_new_fetcher)
        self.assertEqual(res4["matched_inserted"], 1)
        self.assertEqual(res4["highest_email_id"], 506)
        hit3 = pce.find_matching_plan_confirm_email({"email": "u3@domain.test", "account_id": uuid_3}, confirm_since_ts=now_ts - 60, db_module=db)
        self.assertIsNotNone(hit3)
        self.assertEqual(hit3["sub_id"], "sub_1TRetryOk003")

    def test_bounded_backfill_and_clock_skew_window(self):
        """有界回补触达 first_seen_email_id 即止不重复扫后续页，且严格遵守时间窗口防旧邮件误命中。"""
        now_ts = int(time.time())
        uuid_old = "aaaaaaaa-0000-0000-0000-000000000010"
        uuid_new = "bbbbbbbb-0000-0000-0000-000000000020"

        store = [
            _make_plus_mail(160, to_email="old@domain.test", account_uuid=uuid_old, sub_id="sub_1TOldBackfill", create_ts=now_ts - 3500),
            _make_plus_mail(200, to_email="new@domain.test", account_uuid=uuid_new, sub_id="sub_1TNewFirst00", create_ts=now_ts - 10),
        ]
        # 补充 120 封比 200 更新的噪音邮件，验证回补不会翻页继续扫 200 之后的已扫区间
        for eid in range(201, 321):
            store.append({
                "emailId": eid,
                "sendEmail": "other@example.test",
                "toEmail": f"n{eid}@domain.test",
                "recipientHeaders": "",
                "subject": "Noise",
                "createTime": _utc_str(now_ts - 5),
                "text": "noise",
                "content": "<p>noise</p>",
            })

        bf_calls = 0

        def fetcher(body: dict) -> list[dict]:
            nonlocal bf_calls
            bf_calls += 1
            after_id = int(body.get("afterEmailId") or 0)
            start_t = str(body.get("startTime") or "")
            size = int(body.get("size") or 100)
            out = [
                m for m in store
                if int(m["emailId"]) > after_id and (not start_t or m["createTime"] >= start_t)
            ]
            return out[:size]

        # 首次同步仅覆盖最近 10 分钟（200..320）
        pce.sync_plan_confirm_emails(min_needed_ts=now_ts - 60, db_module=db, fetch_emails_fn=fetcher)
        self.assertIsNone(
            pce.find_matching_plan_confirm_email({"email": "old@domain.test", "account_id": uuid_old}, confirm_since_ts=now_ts - 3600, db_module=db)
        )

        # 触发更早批次的有界回补（160 命中并在触达 200 时立刻止步，不再重扫 201..320）
        bf_calls = 0
        res_bf = pce.sync_plan_confirm_emails(min_needed_ts=now_ts - 3600, db_module=db, fetch_emails_fn=fetcher)
        self.assertEqual(res_bf["matched_inserted"], 1)
        self.assertLessEqual(bf_calls, 2)  # 1 次回补页（触达 200 截断即停） + 1 次主增量空页

        # 窗口校验：confirm_since_ts 在旧邮件之后超过 180s 时必须拒绝误命中；在误差内则命中
        self.assertIsNone(
            pce.find_matching_plan_confirm_email(
                {"email": "old@domain.test", "account_id": uuid_old},
                confirm_since_ts=now_ts - 3500 + pce.EMAIL_MATCH_CLOCK_SKEW_SEC + 30,
                db_module=db,
            )
        )
        hit_ok = pce.find_matching_plan_confirm_email(
            {"email": "old@domain.test", "account_id": uuid_old},
            confirm_since_ts=now_ts - 3500 + pce.EMAIL_MATCH_CLOCK_SKEW_SEC - 30,
            db_module=db,
        )
        self.assertIsNotNone(hit_ok)
        self.assertEqual(hit_ok["sub_id"], "sub_1TOldBackfill")


if __name__ == "__main__":
    unittest.main()
