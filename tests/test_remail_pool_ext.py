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

        for name, value in (("_CLAIMS", {}), ("_CLAIM_CONTEXT", threading.local())):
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

    def _save_account(self, email: str) -> None:
        with closing(db._sqlite_conn()) as conn, conn:
            conn.execute(
                "INSERT INTO accounts(id, email, status, archived, created_at, updated_at, payload) "
                "VALUES((SELECT COALESCE(MAX(id), 0) + 1 FROM accounts), ?, 'active', 0, '', '', ?)",
                (email, json.dumps({"email": email, "email_source": "remail"})),
            )

    def _pool_row(self, email: str):
        with closing(db._sqlite_conn()) as conn:
            return conn.execute(
                f"SELECT email, service_token, order_no, project_id, email_suffix, api_base, status, note "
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

            # 下次领取会买新单 b，而不是复用 failed 的 a。
            b = email_provider.acquire_email()
            self.assertEqual(b, "b@icloud.com")

            # 3) 驱动先放回 available，外层判定需停用（如 /log-in/password）改为 disabled；
            #    即使 EMAIL_SOURCE 改为 outlook,remail，resolve_email_source 仍能识别为 remail。
            with patch.object(email_config, "EMAIL_SOURCE", "outlook,remail"):
                self.assertEqual(email_provider.release_email(b, status="available", note="驱动释放"), "remail")
                self.assertEqual(email_provider.release_email(b, status="disabled", note="自动停用"), "remail")
                self.assertFalse(email_provider.release_email_if_unconsumed(b, note="任务兜底"))
            self.assertEqual(self._pool_row(b)["status"], "disabled")

            # 下次领取买新单 c，不复用 disabled 的 b。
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
            with closing(db._sqlite_conn()) as conn, conn:
                conn.execute(f"UPDATE {remail_pool_ext._TABLE} SET status='available' WHERE email=?", (first,))

            second = email_provider.acquire_email()
            self.assertEqual(second, "fresh@icloud.com")
            self.assertEqual(self._pool_row(first)["status"], "used")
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
            a = remail_client.pick_account()
            b = remail_client.pick_account()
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
            # 先购买并回收 2 个邮箱
            e1 = remail_client.pick_account().email
            e2 = remail_client.pick_account().email
            remail_client.release_account(e1, status="available")
            remail_client.release_account(e2, status="available")
            self.assertEqual(order_seq["n"], 2)

            barrier = threading.Barrier(4)

            def worker():
                barrier.wait(timeout=5)
                return remail_client.pick_account().email

            with ThreadPoolExecutor(max_workers=4) as pool:
                picked = [f.result(timeout=10) for f in [pool.submit(worker) for _ in range(4)]]

            self.assertEqual(len(set(picked)), 4)
            self.assertTrue({e1, e2}.issubset(set(picked)))
            # 只额外下了 2 个新单（总共 4 单）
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


if __name__ == "__main__":
    unittest.main()
