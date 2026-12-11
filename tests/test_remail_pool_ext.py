# -*- coding: utf-8 -*-
import importlib
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from config import email as email_config
from core import db, email_provider, remail_client, remail_pool_ext


def _make_order_response(order_no: str, email: str, token: str, *, status: str = "active") -> Mock:
    response = Mock(status_code=201)
    response.json.return_value = {
        "orderNo": order_no,
        "status": status,
        "deliveryEmail": email,
        "serviceToken": token,
    }
    return response


class RemailPoolExtTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db_path = Path(temp.name) / "remail_pool.sqlite3"

        p_path = patch("core.db._active_sqlite_path", return_value=self.db_path)
        p_path.start()
        self.addCleanup(p_path.stop)

        p_ready = patch.object(db, "_SQLITE_READY", False)
        p_ready.start()
        self.addCleanup(p_ready.stop)

        p_ready_path = patch.object(db, "_SQLITE_READY_PATH", None)
        p_ready_path.start()
        self.addCleanup(p_ready_path.stop)

        for name, value in (
            ("_CLAIMS", {}),
            ("_CLAIMED_JOBS", {}),
            ("_CLAIMED_EMAIL_CHANGES", {}),
            ("_ACTIVE_PICKUPS", {}),
            ("_CLAIM_CONTEXT", threading.local()),
        ):
            p = patch.object(remail_pool_ext, name, value)
            p.start()
            self.addCleanup(p.stop)

        remail_client._CONTEXT_CACHE.clear()
        self.addCleanup(remail_client._CONTEXT_CACHE.clear)

        db._ensure_sqlite()

    def _purchase_config(self, **overrides):
        defaults = {
            "EMAIL_SOURCE": "remail",
            "USE_EMAIL_SERVICE": True,
            "REMAIL_API_BASE": "https://remail.example.test",
            "REMAIL_API_KEY": "rk-test-key",
            "REMAIL_PROJECT_ID": 2,
            "REMAIL_EMAIL_SUFFIX": "icloud.com",
            "REMAIL_SERVICE_MODE": "purchase",
            "REMAIL_SUPPLY_POLICY": "public_only",
        }
        defaults.update(overrides)
        return patch.multiple(email_config, create=True, **defaults)

    def _save_account(self, email: str, *, access_token: str = "tok-valid", extra: dict | None = None) -> None:
        payload = {"email": email, "email_source": "remail", "access_token": access_token}
        if extra is not None:
            payload["extra_json"] = json.dumps(extra, ensure_ascii=False)
        with closing(db._sqlite_conn()) as conn, conn:
            conn.execute(
                "INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload) "
                "VALUES((SELECT COALESCE(MAX(id), 0) + 1 FROM accounts), ?, 'active', 0, '', '', ?)",
                (email, json.dumps(payload)),
            )

    def _pool_row(self, email: str):
        with closing(db._sqlite_conn()) as conn:
            return conn.execute(
                f"SELECT email, delivery_email, service_token, order_no, project_id, email_suffix, api_base, status, note "
                f"FROM {remail_pool_ext._TABLE} WHERE email=?",
                (email,),
            ).fetchone()

    @patch("core.remail_client.requests.request")
    def test_purchase_recycled_email_is_reused_without_new_order_and_picks_up_otp(self, request):
        request.side_effect = [
            _make_order_response("ORD-1", "ReuseOne@iCloud.com", "st-token-1"),
            Mock(
                status_code=200,
                json=Mock(return_value={
                    "items": [{
                        "id": 1,
                        "receivedAt": "2026-12-03T06:01:00Z",
                        "subject": "OpenAI verification",
                        "verificationCode": "654321",
                    }]
                }),
            ),
        ]

        with self._purchase_config():
            first = email_provider.acquire_email()
            self.assertEqual(first, "ReuseOne@iCloud.com")
            self.assertEqual(request.call_count, 1)
            self.assertEqual(self._pool_row(first)["status"], "used")

            # 驱动在未消耗前失败，回收为 available；后续外层兜底应幂等返回 False。
            self.assertEqual(email_provider.release_email(first, status="available", note="注册失败"), "remail")
            self.assertIsNone(remail_client.get_account_context(first))
            self.assertEqual(self._pool_row(first)["status"], "available")
            self.assertFalse(email_provider.release_email_if_unconsumed(first, note="外层重复兜底"))

            # 下次继续执行注册直接复用，不再调用 POST /v1/open/orders。
            second = email_provider.acquire_email()
            self.assertEqual(second, first)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(self._pool_row(second)["status"], "used")

            ctx = remail_client.get_account_context(second)
            self.assertIsNotNone(ctx)
            self.assertEqual(ctx.service_token, "st-token-1")
            self.assertEqual(ctx.order_no, "ORD-1")

            code = email_provider.wait_for_otp(
                second,
                after_ts=remail_client._parse_timestamp("2026-12-03T06:00:30Z"),
                max_wait=1,
                poll_interval=1,
                settle_seconds=0,
            )
            self.assertEqual(code, "654321")
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args.args[:2], ("GET", "https://remail.example.test/v1/pickup"))
            self.assertEqual(
                request.call_args.kwargs["params"],
                {"email": "ReuseOne@iCloud.com", "token": "st-token-1"},
            )

    @patch("core.remail_client.requests.request")
    def test_release_email_if_unconsumed_recycles_used_and_never_overwrites_failed_or_disabled(self, request):
        request.side_effect = [
            _make_order_response("ORD-A", "a@icloud.com", "st-a"),
            _make_order_response("ORD-B", "b@icloud.com", "st-b"),
            _make_order_response("ORD-C", "c@icloud.com", "st-c"),
        ]

        with self._purchase_config():
            # 1) 仍为 used 且未落库（如手动停止或换绑失败）：兜底回收成功，下次复用。
            a = email_provider.acquire_email()
            self.assertTrue(email_provider.release_email_if_unconsumed(a, note="用户手动停止"))
            self.assertEqual(self._pool_row(a)["status"], "available")
            self.assertEqual(email_provider.acquire_email(), a)

            # 2) 已标记 failed（例如 create_acknowledged 后失败）：兜底绝不能改回 available。
            email_provider.release_email(a, status="failed", note="创建已通过")
            self.assertFalse(email_provider.release_email_if_unconsumed(a, note="任务兜底"))
            self.assertEqual(self._pool_row(a)["status"], "failed")

            # 下次领取会买新单 b，而不是复用 failed 的 a（但 failed 的裸单允许分裂一次 +后缀）。
            b_alias = email_provider.acquire_email()
            self.assertRegex(b_alias, r"^a\+[a-z0-9]{7}@icloud\.com$")
            self.assertEqual(request.call_count, 1)
            # 标废 a 的分裂别名后，下次领取才会买新单 b。
            email_provider.release_email(b_alias, status="failed", note="分裂别名已消耗")
            b = email_provider.acquire_email()
            self.assertEqual(b, "b@icloud.com")

            # 3) 驱动先放回 available，外层判定需停用（如 /log-in/password）改为 disabled；
            #    即使 EMAIL_SOURCE 改为 outlook,remail，resolve_email_source 仍能识别为 remail。
            with patch.object(email_config, "EMAIL_SOURCE", "outlook,remail"):
                self.assertEqual(email_provider.release_email(b, status="available", note="驱动释放"), "remail")
                self.assertEqual(email_provider.release_email(b, status="disabled", note="自动停用"), "remail")
                self.assertFalse(email_provider.release_email_if_unconsumed(b, note="任务兜底"))
            self.assertEqual(self._pool_row(b)["status"], "disabled")

            # b 的 +后缀 别名同样只可分裂一次，标废后再领就会买新单 c。
            b_split = email_provider.acquire_email()
            self.assertRegex(b_split, r"^b\+[a-z0-9]{7}@icloud\.com$")
            email_provider.release_email(b_split, status="disabled", note="分裂别名停用")
            c = email_provider.acquire_email()
            self.assertEqual(c, "c@icloud.com")
            self.assertEqual(request.call_count, 3)

    @patch("core.remail_client.requests.request")
    def test_saved_account_is_never_recycled_or_reallocated(self, request):
        request.side_effect = [
            _make_order_response("ORD-1", "saved@icloud.com", "st-1"),
            _make_order_response("ORD-2", "fresh@icloud.com", "st-2"),
        ]

        with self._purchase_config():
            first = email_provider.acquire_email()
            self._save_account(first)

            self.assertFalse(email_provider.release_email_if_unconsumed(first, note="不应回收"))
            self.assertIsNotNone(remail_client.get_account_context(first))
            self.assertEqual(self._pool_row(first)["status"], "used")

            # 即使错误调用 release_email(status="available")，已落库账号也不允许回到 available。
            email_provider.release_email(first, status="available", note="误回收")
            self.assertEqual(self._pool_row(first)["status"], "used")

            # 即使数据库被人工改成了 available，pick_account 也必须跳过已存在的本地账号。
            # 同时验证已落库完整账号会分裂出一次 +随机后缀 别名，不再复用裸邮箱。
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute(f"UPDATE {remail_pool_ext._TABLE} SET status='available' WHERE email=?", (first,))

            second = email_provider.acquire_email()
            self.assertRegex(second, r"^saved\+[a-z0-9]{7}@icloud\.com$")
            self.assertEqual(self._pool_row(first)["status"], "used")
            self.assertEqual(request.call_count, 1)

            # 分裂出的 +后缀 邮箱落库后，该订单 2 次名额用完，第三次才会下新单。
            self._save_account(second)
            third = email_provider.acquire_email()
            self.assertEqual(third, "fresh@icloud.com")
            self.assertEqual(request.call_count, 2)

    @patch("core.remail_client.requests.request")
    def test_recycled_email_survives_process_restart_and_module_reload(self, request):
        request.return_value = _make_order_response("ORD-PERSIST", "persist@icloud.com", "st-persist")

        with self._purchase_config():
            first = remail_client.pick_account()
            remail_client.release_account(first.email, status="available", note="网络失败")

        # 模拟进程重启：清空内存缓存、归属记录并重载 remail_client。
        remail_client._CONTEXT_CACHE.clear()
        remail_pool_ext._CLAIMS.clear()
        remail_pool_ext._CLAIM_CONTEXT = threading.local()
        importlib.reload(remail_client)

        with self._purchase_config(), patch(
            "core.remail_client.requests.request",
            side_effect=AssertionError("复用已持久化的回收邮箱不应发起新订单请求"),
        ):
            reused = remail_client.pick_account()
            self.assertEqual(reused.email, "persist@icloud.com")
            self.assertEqual(reused.service_token, "st-persist")
            self.assertEqual(reused.order_no, "ORD-PERSIST")
            self.assertEqual(email_provider.resolve_email_source(reused.email), "remail")

    @patch("core.remail_client.requests.request")
    def test_isolation_by_gateway_project_suffix_and_fifo_rotation(self, request):
        request.side_effect = [
            _make_order_response("ORD-1", "first@icloud.com", "st-1"),
            _make_order_response("ORD-2", "second@icloud.com", "st-2"),
            _make_order_response("ORD-3", "other-proj@icloud.com", "st-3"),
            _make_order_response("ORD-4", "other-suffix@outlook.com", "st-4"),
            _make_order_response("ORD-5", "other-gw@icloud.com", "st-5"),
        ]

        with self._purchase_config():
            # 通过各自活跃任务购买两单，避免第 2 次直接分裂第 1 单，再全部释放回 available 验证 FIFO。
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute(
                    "INSERT INTO registration_jobs(id, email, status, archived, created_at, updated_at, payload) "
                    "VALUES(1, 'first@icloud.com', 'running', 0, '', '', '{}')"
                )
            a = remail_client.pick_account()
            b = remail_client.pick_account()
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute("UPDATE registration_jobs SET status='failed' WHERE id=1")
            remail_client.release_account(a.email, status="available")
            time.sleep(0.002)
            remail_client.release_account(b.email, status="available")

            # 不同项目 ID / 不同后缀 / 不同网关不会误用已有回收池邮箱。
            with self._purchase_config(REMAIL_PROJECT_ID=99):
                self.assertEqual(remail_client.pick_account().email, "other-proj@icloud.com")
            with self._purchase_config(REMAIL_EMAIL_SUFFIX="outlook.com"):
                self.assertEqual(remail_client.pick_account().email, "other-suffix@outlook.com")
            with self._purchase_config(REMAIL_API_BASE="https://other.remail.test"):
                self.assertEqual(remail_client.pick_account().email, "other-gw@icloud.com")

            # 后缀大小写不敏感，并按 FIFO 先复用更早回收的 first，再复用 second。
            with self._purchase_config(REMAIL_EMAIL_SUFFIX="iCloud.com"):
                self.assertEqual(remail_client.pick_account().email, "first@icloud.com")
                self.assertEqual(remail_client.pick_account().email, "second@icloud.com")

    @patch("core.remail_client.requests.request")
    def test_stale_worker_cannot_release_or_disable_reclaimed_email(self, request):
        request.return_value = _make_order_response("ORD-RACE", "race@icloud.com", "st-race")

        with self._purchase_config(), \
                ThreadPoolExecutor(max_workers=1) as old_worker, \
                ThreadPoolExecutor(max_workers=1) as new_worker:
            first = old_worker.submit(remail_client.pick_account).result(timeout=10)
            old_worker.submit(remail_client.release_account, first.email, "available").result(timeout=10)
            second = new_worker.submit(remail_client.pick_account).result(timeout=10)
            self.assertEqual(second.email, first.email)

            # 旧工作线程的迟到兜底和停用均不得影响新工作线程的领取与内存上下文。
            stale_email = f" {first.email.upper()} "
            self.assertFalse(
                old_worker.submit(email_provider.release_email_if_unconsumed, stale_email, "旧任务兜底").result(timeout=10)
            )
            for status in ("available", "failed", "disabled"):
                old_worker.submit(remail_client.release_account, stale_email, status, "旧任务状态写入").result(timeout=10)
                self.assertEqual(self._pool_row(second.email)["status"], "used")
                self.assertIsNotNone(remail_client.get_account_context(second.email))

            # 新工作线程仍可正常回收；旧线程重新领取后也可正常回收。
            self.assertTrue(
                new_worker.submit(email_provider.release_email_if_unconsumed, second.email, "新任务停止").result(timeout=10)
            )
            self.assertEqual(self._pool_row(second.email)["status"], "available")
            reclaimed = old_worker.submit(remail_client.pick_account).result(timeout=10)
            self.assertEqual(reclaimed.email, first.email)
            self.assertTrue(
                old_worker.submit(email_provider.release_email_if_unconsumed, reclaimed.email, "再次回收").result(timeout=10)
            )

    @patch("core.remail_client.requests.request")
    def test_concurrent_pick_claims_each_recycled_email_once_and_orders_rest(self, request):
        order_seq = {"n": 0}
        seq_lock = threading.Lock()

        def fake_request(method, url, **kwargs):
            with seq_lock:
                order_seq["n"] += 1
                idx = order_seq["n"]
            return _make_order_response(f"ORD-{idx}", f"u{idx}@icloud.com", f"st-{idx}")

        request.side_effect = fake_request

        with self._purchase_config():
            # 先购买并回收 2 个邮箱（第 1 单购买期间标记为活跃任务以买出第 2 单）
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute(
                    "INSERT INTO registration_jobs(id, email, status, archived, created_at, updated_at, payload) "
                    "VALUES(1, 'u1@icloud.com', 'running', 0, '', '', '{}')"
                )
            e1 = remail_client.pick_account().email
            e2 = remail_client.pick_account().email
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute("UPDATE registration_jobs SET status='failed' WHERE id=1")
            remail_client.release_account(e1, status="available")
            remail_client.release_account(e2, status="available")
            self.assertEqual(order_seq["n"], 2)

            # 4 个并发活跃任务同时领取：前 2 个复用回收裸邮箱，后 2 个因母任务在途不并发串码而买新单。
            from core import registration_service as service

            with closing(db._sqlite_conn()) as conn, conn:
                for jid in range(11, 15):
                    conn.execute(
                        "INSERT INTO registration_jobs(id, email, status, archived, created_at, updated_at, payload) "
                        "VALUES(?, '', 'running', 0, '', '', '{}')",
                        (jid,),
                    )

            barrier = threading.Barrier(4)

            def worker(jid):
                service._THREAD_CTX.job_id = jid
                try:
                    barrier.wait(timeout=5)
                    return remail_client.pick_account().email
                finally:
                    del service._THREAD_CTX.job_id

            with patch.object(service, "_THREAD_CTX", threading.local()), ThreadPoolExecutor(max_workers=4) as pool:
                picked = [f.result(timeout=10) for f in [pool.submit(worker, jid) for jid in range(11, 15)]]

            self.assertEqual(len(set(picked)), 4)
            self.assertTrue({e1, e2}.issubset(set(picked)))
            # 2 个活跃母任务尚未结束，不能并发分裂，因此额外下了 2 个新单（总共 4 单）。
            self.assertEqual(order_seq["n"], 4)

    @patch("core.remail_client.requests.request")
    def test_code_mode_does_not_use_local_reuse_pool(self, request):
        request.side_effect = [
            _make_order_response("ORD-CODE-1", "code1@outlook.com", "st-c1"),
            _make_order_response("ORD-CODE-2", "code2@outlook.com", "st-c2"),
        ]

        with self._purchase_config(REMAIL_SERVICE_MODE="code", REMAIL_EMAIL_SUFFIX="outlook.com"):
            first = email_provider.acquire_email()
            self.assertEqual(first, "code1@outlook.com")
            self.assertFalse(remail_pool_ext.is_known_email(first))

            self.assertTrue(email_provider.release_email_if_unconsumed(first, note="短效接码失败"))
            self.assertFalse(email_provider.release_email_if_unconsumed(first, note="重复兜底"))
            self.assertIsNone(remail_client.get_account_context(first))

            second = email_provider.acquire_email()
            self.assertEqual(second, "code2@outlook.com")
            self.assertEqual(request.call_count, 2)

    @patch("core.remail_client.requests.request")
    def test_reused_worker_thread_job_id_isolation_and_disable_after_release(self, request):
        from core import registration_service as service

        request.return_value = _make_order_response("ORD-JOB", "job-race@icloud.com", "st-job")

        def in_job(job_id, action):
            service._THREAD_CTX.job_id = job_id
            try:
                return action()
            finally:
                del service._THREAD_CTX.job_id

        with self._purchase_config(), \
                patch.object(service, "_THREAD_CTX", threading.local()), \
                ThreadPoolExecutor(max_workers=1) as worker_a, \
                ThreadPoolExecutor(max_workers=1) as worker_b:
            def claim_and_release():
                acc = remail_client.pick_account()
                remail_client.release_account(acc.email, status="available")
                return acc.email

            email = worker_a.submit(in_job, 101, claim_and_release).result(timeout=10)
            reclaimed = worker_b.submit(in_job, 102, lambda: remail_client.pick_account().email).result(timeout=10)
            self.assertEqual(reclaimed, email)

            # 任务 101 的迟到回收必须被拒绝，不能影响任务 102。
            self.assertFalse(
                worker_a.submit(in_job, 101, lambda: email_provider.release_email_if_unconsumed(email)).result(timeout=10)
            )
            self.assertEqual(self._pool_row(email)["status"], "used")

            # 任务 102 正常回收后，同一线程 worker_a 跑新任务 103 手动停用该邮箱应生效。
            self.assertTrue(
                worker_b.submit(in_job, 102, lambda: email_provider.release_email_if_unconsumed(email)).result(timeout=10)
            )
            self.assertTrue(
                worker_a.submit(in_job, 103, lambda: service._disable_job_email(email, "手动任务停用")).result(timeout=10)
            )
            self.assertEqual(self._pool_row(email)["status"], "disabled")

    @patch("core.remail_client.requests.request")
    def test_split_once_uses_base_delivery_email_for_pickup_and_reuses_fixed_suffix(self, request):
        otp_response = Mock(
            status_code=200,
            json=Mock(return_value={
                "items": [{
                    "id": 10,
                    "receivedAt": "2026-12-03T07:01:00Z",
                    "subject": "Your ChatGPT code",
                    "verificationCode": "987654",
                }]
            }),
        )
        request.side_effect = [
            _make_order_response("ORD-SPLIT", "hunches_deserts_6p@icloud.com", "st-split"),
            otp_response,
            otp_response,
            _make_order_response("ORD-NEXT", "next@icloud.com", "st-next"),
        ]

        with self._purchase_config():
            base = email_provider.acquire_email()
            self.assertEqual(base, "hunches_deserts_6p@icloud.com")

            # 主账号即使仅为半成品（无 access_token），只要没有活跃在途任务，也直接允许分裂一次。
            self._save_account(base, access_token="", extra={"registration_stage": "password_registered"})
            with closing(db._sqlite_conn()) as conn:
                self.assertTrue(remail_pool_ext._base_ready_for_split(conn, base, "used"))

            alias = email_provider.acquire_email()
            self.assertRegex(alias, r"^hunches_deserts_6p\+[a-z0-9]{7}@icloud\.com$")
            self.assertEqual(self._pool_row(alias)["delivery_email"], base)
            self.assertEqual(request.call_count, 1)

            # 取码时必须向 Remail /v1/pickup 传原交付邮箱 base，而不是 +后缀别名。
            code = email_provider.wait_for_otp(
                alias,
                after_ts=remail_client._parse_timestamp("2026-12-03T07:00:30Z"),
                max_wait=1,
                poll_interval=1,
                settle_seconds=0,
            )
            self.assertEqual(code, "987654")
            self.assertEqual(request.call_args.args[:2], ("GET", "https://remail.example.test/v1/pickup"))
            self.assertEqual(
                request.call_args.kwargs["params"],
                {"email": base, "token": "st-split"},
            )

            # 分裂别名失败回收后，下次沿用同一后缀，不生成第 3 个地址。
            email_provider.release_email(alias, status="available", note="网络失败")
            reused_alias = email_provider.acquire_email()
            self.assertEqual(reused_alias, alias)

            # 模拟重启清空内存缓存，已保存的 +后缀账号仍能通过原交付邮箱取码。
            self._save_account(
                alias,
                access_token="alias-at",
                extra={"email_service": {"source": "remail", "email": alias, "service_token": "st-split", "order_no": "ORD-SPLIT"}},
            )
            remail_client._CONTEXT_CACHE.clear()
            code2 = email_provider.wait_for_otp(
                alias,
                after_ts=remail_client._parse_timestamp("2026-12-03T07:00:30Z"),
                max_wait=1,
                poll_interval=1,
                settle_seconds=0,
                email_source="remail",
            )
            self.assertEqual(code2, "987654")
            self.assertEqual(request.call_args.kwargs["params"]["email"], base)

            # 裸邮箱和 +后缀别名都已落库后，再领才会下新单。
            nxt = email_provider.acquire_email()
            self.assertEqual(nxt, "next@icloud.com")

    @patch("core.remail_client.requests.request")
    def test_concurrent_split_creates_only_one_alias_per_order(self, request):
        seq = {"n": 0}
        lock = threading.Lock()

        def fake_request(method, url, **kwargs):
            with lock:
                seq["n"] += 1
                idx = seq["n"]
            return _make_order_response(f"ORD-{idx}", f"base{idx}@icloud.com", f"st-{idx}")

        request.side_effect = fake_request

        with self._purchase_config():
            base = remail_client.pick_account().email
            self._save_account(base, access_token="done-at")
            self.assertEqual(seq["n"], 1)

            barrier = threading.Barrier(4)

            def worker():
                barrier.wait(timeout=5)
                return remail_client.pick_account().email

            with ThreadPoolExecutor(max_workers=4) as pool:
                picked = [f.result(timeout=10) for f in [pool.submit(worker) for _ in range(4)]]

            splits = [e for e in picked if e.startswith("base1+")]
            self.assertEqual(len(splits), 1)
            self.assertEqual(len(set(picked)), 4)
            # 1 次原单 + 3 次新单 = 4 次下单（1 个线程命中分裂复用）。
            self.assertEqual(seq["n"], 4)

    @patch("core.remail_client.requests.request")
    def test_split_independent_of_mother_success_but_guards_active_job_and_live_check(self, request):
        from core import registration_service as service

        request.side_effect = [
            _make_order_response("ORD-M1", "mother1@icloud.com", "st-m1"),
            _make_order_response("ORD-M2", "mother2@icloud.com", "st-m2"),
            _make_order_response("ORD-M3", "fresh@icloud.com", "st-m3"),
        ]

        with self._purchase_config(), patch.object(service, "_THREAD_CTX", threading.local()):
            with closing(db._sqlite_conn()) as conn, conn:
                for jid in (1, 2, 3, 4):
                    conn.execute(
                        "INSERT INTO registration_jobs(id, email, status, archived, created_at, updated_at, payload) "
                        "VALUES(?, '', 'running', 0, '', '', '{}')",
                        (jid,),
                    )

            # 1) 任务 1 刚领出 mother1（尚未写回 registration_jobs.email），任务 2 并发领取时不能同秒分裂串码，应下新单 mother2。
            service._THREAD_CTX.job_id = 1
            m1 = email_provider.acquire_email()
            self.assertEqual(m1, "mother1@icloud.com")

            service._THREAD_CTX.job_id = 2
            m2 = email_provider.acquire_email()
            self.assertEqual(m2, "mother2@icloud.com")

            # 2) 任务 1 结束（哪怕仅停留在半成品、未成功或账号已删除），任务 3 立刻可分裂 mother1+后缀。
            self._save_account(m1, access_token="", extra={"registration_stage": "password_registered"})
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute("UPDATE registration_jobs SET status='failed', email=? WHERE id=1", (m1,))

            service._THREAD_CTX.job_id = 3
            c1 = email_provider.acquire_email()
            self.assertRegex(c1, r"^mother1\+[a-z0-9]{7}@icloud\.com$")
            self.assertEqual(request.call_count, 2)

            # 3) 任务 2 结束但 mother2 正在查活（live_check_status='running'）时，避免 /v1/pickup 串码先下新单 fresh。
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute("UPDATE registration_jobs SET status='success', email=? WHERE id=2", (m2,))
                conn.execute(
                    "INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload) "
                    "VALUES((SELECT COALESCE(MAX(id), 0) + 1 FROM accounts), ?, 'active', 0, '', '', ?)",
                    (m2, json.dumps({"email": m2, "email_source": "remail", "live_check_status": "running"})),
                )

            service._THREAD_CTX.job_id = 4
            m3 = email_provider.acquire_email()
            self.assertEqual(m3, "fresh@icloud.com")

            # mother2 查活结束且账号被删后（池中永久 used），仍可正常分裂一次 mother2+后缀。
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute("DELETE FROM accounts WHERE account_email_lower(email)=?", (m2.lower(),))
            del service._THREAD_CTX.job_id
            c2 = email_provider.acquire_email()
            self.assertRegex(c2, r"^mother2\+[a-z0-9]{7}@icloud\.com$")
            self.assertEqual(request.call_count, 3)

    @patch("core.remail_client.requests.request")
    def test_code_order_with_native_plus_address_is_not_rewritten_on_pickup(self, request):
        request.side_effect = [
            _make_order_response("ORD-PLUS-CODE", "native+tag@outlook.com", "st-native"),
            Mock(
                status_code=200,
                json=Mock(return_value={
                    "items": [{
                        "id": 1,
                        "receivedAt": "2026-12-03T07:01:00Z",
                        "subject": "OpenAI verification",
                        "verificationCode": "123456",
                    }]
                }),
            ),
        ]

        with self._purchase_config(REMAIL_SERVICE_MODE="code", REMAIL_EMAIL_SUFFIX="outlook.com"):
            addr = email_provider.acquire_email()
            self.assertEqual(addr, "native+tag@outlook.com")
            code = email_provider.wait_for_otp(
                addr,
                after_ts=remail_client._parse_timestamp("2026-12-03T07:00:30Z"),
                max_wait=1,
                poll_interval=1,
                settle_seconds=0,
            )
            self.assertEqual(code, "123456")
            self.assertEqual(
                request.call_args.kwargs["params"],
                {"email": "native+tag@outlook.com", "token": "st-native"},
            )
            self.assertIsNone(remail_client.get_account_context("native@outlook.com"))

    @patch("core.remail_client.requests.request")
    def test_email_change_never_recycles_registered_remail_slot(self, request):
        from unittest.mock import MagicMock
        from core import email_change_service

        self.assertFalse(hasattr(remail_pool_ext, "recycle_after_email_change"))
        request.side_effect = [
            _make_order_response("ORD-EC1", "ec1@icloud.com", "st-ec1"),
            _make_order_response("ORD-EC2", "ec2@icloud.com", "st-ec2"),
        ]

        with self._purchase_config():
            base = email_provider.acquire_email()
            acc_id = db.insert_account(email=base, access_token="at-old", email_source="remail")
            self.assertTrue(db.claim_account_email_change(acc_id, "cloudflare_domain", "manual"))
            fake_session = MagicMock()
            fake_session.proxy = ""
            fake_session.fingerprint_summary_text.return_value = "fp"
            with patch.object(email_change_service, "_new_session", return_value=fake_session), \
                 patch.object(email_change_service, "acquire_email_from_source", return_value="bound@domain.test"), \
                 patch.object(email_change_service, "_begin_change_with_optional_reauth", return_value=(fake_session, "at-old", 100.0, False)), \
                 patch.object(email_change_service, "wait_for_otp", return_value="654321"), \
                 patch.object(email_change_service, "_post_with_network_retry", return_value=({"success": True}, fake_session)), \
                 patch.object(email_change_service, "_check_live_in_current_session", return_value={"ok": True}), \
                 patch.object(email_change_service, "_append_log"), \
                 patch.object(email_change_service, "close_browser_session"):
                email_change_service._SLOTS.acquire()
                res = email_change_service._run(acc_id, "cloudflare_domain")

            self.assertTrue(res["ok"])
            # 换绑成功后原邮箱永久保持 used，不再回收到 available。
            self.assertEqual(self._pool_row(base)["status"], "used")

            # 下次领取会使用该订单剩余的 1 次分裂名额，而非复用已注册过的裸邮箱。
            child = email_provider.acquire_email()
            self.assertRegex(child, r"^ec1\+[a-z0-9]{7}@icloud\.com$")
            # 2 次名额全部用完后，第 3 次必须下新单。
            self.assertEqual(email_provider.acquire_email(), "ec2@icloud.com")
            self.assertEqual(request.call_count, 2)

    @patch("core.remail_client.requests.request")
    def test_active_email_change_target_and_active_pickup_guard_concurrent_split(self, request):
        from core import email_change_service

        request.side_effect = [
            _make_order_response("ORD-EC-A", "eca@icloud.com", "st-eca"),
            _make_order_response("ORD-EC-B", "ecb@icloud.com", "st-ecb"),
            _make_order_response("ORD-EC-C", "ecc@icloud.com", "st-ecc"),
        ]

        with self._purchase_config():
            acc1 = db.insert_account(email="old1@example.test", access_token="at-1", email_source="outlook")
            acc2 = db.insert_account(email="old2@example.test", access_token="at-2", email_source="outlook")
            self.assertTrue(db.claim_account_email_change(acc1, "remail", "manual"))
            self.assertTrue(db.claim_account_email_change(acc2, "remail", "manual"))

            # 1) 换绑线程池并发领取目标新邮箱：acc1 刚领出 eca（尚未写回 email_change_new_email）时，
            #    acc2 不得同秒分裂 eca+xxx，应买新单 ecb。
            with patch.object(email_change_service, "_RUNNING", {acc1, acc2}), \
                    ThreadPoolExecutor(max_workers=1, thread_name_prefix="email-change") as ec_pool:
                target1 = ec_pool.submit(email_provider.acquire_email_from_source, "remail").result(timeout=10)
                self.assertEqual(target1, "eca@icloud.com")
                target2 = ec_pool.submit(email_provider.acquire_email_from_source, "remail").result(timeout=10)
                self.assertEqual(target2, "ecb@icloud.com")

                # 写回 email_change_new_email 后，即使不再处于快照窗口，换绑进行期间仍阻止并发分裂。
                self.assertTrue(db.mark_account_email_change_running(acc1, target1))
                self.assertTrue(db.mark_account_email_change_running(acc2, target2))
                third = email_provider.acquire_email()
                self.assertEqual(third, "ecc@icloud.com")

            # 换绑结束后，eca 立刻可分裂出唯一一次 +后缀别名。
            db.finish_account_email_change(acc1, ok=True, new_email="eca@icloud.com", source="remail")
            split_a = email_provider.acquire_email()
            self.assertRegex(split_a, r"^eca\+[a-z0-9]{7}@icloud\.com$")

            # 2) 某线程正在通过 /v1/pickup 拉取 ecb 验证码期间，不得并发分裂 ecb+xxx。
            in_pickup = threading.Event()
            release_pickup = threading.Event()
            orig_fetch = remail_client.fetch_latest_otp

            def blocking_request(method, url, **kwargs):
                if "/v1/pickup" in url:
                    in_pickup.set()
                    release_pickup.wait(timeout=5)
                    return Mock(
                        status_code=200,
                        json=Mock(return_value={
                            "items": [{
                                "id": 1,
                                "receivedAt": "2026-12-03T07:01:00Z",
                                "subject": "OpenAI verification",
                                "verificationCode": "112233",
                            }]
                        }),
                    )
                return _make_order_response("ORD-EC-D", "ecd@icloud.com", "st-ecd")

            request.side_effect = blocking_request
            with ThreadPoolExecutor(max_workers=1) as pickup_pool:
                fut = pickup_pool.submit(
                    orig_fetch,
                    "ecb@icloud.com",
                    remail_client._parse_timestamp("2026-12-03T07:00:30Z"),
                    5,
                    1,
                    0,
                )
                self.assertTrue(in_pickup.wait(timeout=5))
                with closing(db._sqlite_conn()) as conn:
                    self.assertFalse(remail_pool_ext._base_ready_for_split(conn, "ecb@icloud.com", "used"))
                release_pickup.set()
                self.assertEqual(fut.result(timeout=5), "112233")

            # pickup 结束后立即恢复可分裂。
            with closing(db._sqlite_conn()) as conn:
                self.assertTrue(remail_pool_ext._base_ready_for_split(conn, "ecb@icloud.com", "used"))

    @patch("core.remail_client.requests.request")
    def test_retried_email_change_with_stale_new_email_still_guards_new_target(self, request):
        from core import email_change_service

        request.side_effect = [
            _make_order_response("ORD-STALE", "stale@icloud.com", "st-stale"),
            _make_order_response("ORD-NEW1", "new1@icloud.com", "st-new1"),
            _make_order_response("ORD-NEW2", "new2@icloud.com", "st-new2"),
        ]

        with self._purchase_config():
            # 模拟账号上次换绑目标 stale@icloud.com 失败并标废，accounts 中仍残留 email_change_new_email=stale@icloud.com。
            stale = email_provider.acquire_email()
            email_provider.release_email(stale, status="failed", note="上次换绑失败")
            acc1 = db.insert_account(email="retry1@example.test", access_token="at-1", email_source="outlook")
            acc2 = db.insert_account(email="retry2@example.test", access_token="at-2", email_source="outlook")
            self.assertTrue(db.claim_account_email_change(acc1, "remail", "manual"))
            self.assertTrue(db.mark_account_email_change_running(acc1, stale))
            db.finish_account_email_change(acc1, ok=False, new_email=stale, source="remail", error="timeout")

            # 重新排队换绑（status='queued'，但 email_change_new_email 仍残留 stale@icloud.com）。
            self.assertTrue(db.claim_account_email_change(acc1, "remail", "manual"))
            self.assertTrue(db.claim_account_email_change(acc2, "remail", "manual"))

            with patch.object(email_change_service, "_RUNNING", {acc1, acc2}), \
                    ThreadPoolExecutor(max_workers=1, thread_name_prefix="email-change") as ec_pool:
                # 1) 残留的 queued 旧目标 stale 不应被误判为正在换绑，可直接分裂出 stale+xxx。
                split_stale = ec_pool.submit(email_provider.acquire_email_from_source, "remail").result(timeout=10)
                self.assertRegex(split_stale, r"^stale\+[a-z0-9]{7}@icloud\.com$")
                # 2) acc1 刚领出新单 new1（acc1 仍为 queued 且残留非空 email_change_new_email）时，
                #    acc2 不得同秒分裂 new1+xxx，必须下新单 new2。
                t1 = ec_pool.submit(email_provider.acquire_email_from_source, "remail").result(timeout=10)
                self.assertEqual(t1, "new1@icloud.com")
                t2 = ec_pool.submit(email_provider.acquire_email_from_source, "remail").result(timeout=10)
                self.assertEqual(t2, "new2@icloud.com")


if __name__ == "__main__":
    unittest.main()
