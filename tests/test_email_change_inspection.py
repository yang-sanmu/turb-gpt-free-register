import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from unittest.mock import patch

import test_account_inspection as fixtures
from core import account_inspection_service as service, db, email_change_service
from core import email_change_options as options
from webui.app import create_app


class EmailChangeInspectionTests(unittest.TestCase):
    setUp = fixtures.AccountInspectionTests.setUp

    def update(self, account_id, **values):
        rows = db._load_accounts()
        next(row for row in rows if row['id'] == account_id).update(values)
        db._save_accounts(rows)

    def selection(self, **values):
        return service._validate_selection(mode='email_change', email_source='cloudflare_domain', **values)[3]

    def preview(self, **values):
        return service.preview_inspection(mode='email_change', email_source='cloudflare_domain', **values)

    def test_configured_domains_match_exactly_and_ignore_case(self):
        self.update(1, email='One@ZHIAOJIYUN.COM')
        self.update(2, email='two@sub.zhiaojiyun.com')
        self.update(3, email='three@notzhiaojiyun.com')
        self.update(4, email='four@zhiaojiyun.com')
        with patch.object(options.email_config, 'EMAIL_DOMAIN', 'zhiaojiyun.com'):
            self.assertEqual(self.preview(skip_same_domain=True), {'total_count': 2, 'same_domain_excluded_count': 2})
            self.assertEqual(self.preview(skip_same_domain=False)['total_count'], 4)
            selection = self.selection(skip_same_domain=True)
        # 运行时不跟随配置变更，使用启动时持久化的域名。
        run, _ = db.create_account_inspection(mode='email_change', selection=selection)
        self.assertEqual(run['account_ids'], [3, 2])
        self.assertEqual(run['same_domain_excluded_count'], 2)
        self.assertEqual(run['selection']['email_domains'], ['zhiaojiyun.com'])

    def test_latest_failures_are_email_specific_and_respect_archive_and_skip(self):
        self.update(1, email_change_status='failed', live_check_status='live')
        self.update(2, email_change_status='success', live_check_status='failed')
        self.update(3, email_change_status='failed', email='skip@zhiaojiyun.com')
        self.update(4, email_change_status='running')
        self.update(5, email_change_status='failed')
        self.assertEqual(self.preview(scope='failed')['total_count'], 2)
        self.assertEqual(self.preview(scope='failed', archived='all')['total_count'], 3)
        self.assertEqual(self.preview(scope='failed', skip_same_domain=True, email_domains=['@ZHIAOJIYUN.COM.']),
                         {'total_count': 1, 'same_domain_excluded_count': 1})
        self.assertEqual(self.preview(scope='selected', account_ids=[1, 1, 5])['total_count'], 1)
        self.assertEqual(self.preview(scope='filtered', filters={'q': 'skip@'})['total_count'], 1)

    def test_disabled_domain_skip_does_not_validate_unused_domain_input(self):
        self.assertEqual(self.preview(skip_same_domain=False, email_domains=['unfinished-domain']),
                         {'total_count': 4, 'same_domain_excluded_count': 0})
        with self.assertRaises(ValueError):
            self.preview(skip_same_domain=True, email_domains=['unfinished-domain'])

    def test_queue_full_failure_can_be_selected_for_latest_failed_retry(self):
        self.update(1, email_change_status='success')
        run, _ = db.create_account_inspection(mode='email_change', selection=self.selection(
            scope='selected', account_ids=[1]))
        with patch.object(email_change_service, '_SLOTS', threading.BoundedSemaphore(0)), \
             patch.object(email_change_service, 'acquire_email_from_source') as allocate:
            service._run(run)
        allocate.assert_not_called()
        self.assertEqual(run['email_change_failed_count'], 1)
        self.assertEqual(self.preview(scope='failed')['total_count'], 1)
        self.assertEqual(db.get_account(1)['email_change_error'], '邮箱换绑队列已满')

    def test_full_queue_does_not_overwrite_an_existing_email_change(self):
        self.update(1, email_change_status='running')
        with patch.object(email_change_service, '_SLOTS', threading.BoundedSemaphore(0)):
            result = email_change_service.enqueue(1, 'cloudflare_domain')
        self.assertFalse(result['accepted'])
        self.assertTrue(result.get('busy'))
        self.assertEqual(db.get_account(1)['email_change_status'], 'running')

    def test_history_retry_excludes_later_success_changed_email_and_other_stages(self):
        run, _ = db.create_account_inspection(mode='email_change', selection=self.selection())
        for account_id, status in [(1, 'email_change_failed'), (2, 'email_change_failed'),
                                   (3, 'email_change_failed'), (4, 'plan_failed')]:
            db.save_account_inspection(run, failure={'account_id': account_id,
                'email': db.get_account(account_id)['email'], 'status': status,
                'error': 'fixture', 'failed_at': '2026-11-01T10:00:00'})
        run['status'] = 'completed'
        db.save_account_inspection(run)
        self.update(1, email_change_status='success', email_change_completed_at='2026-11-02T10:00:00')
        self.update(2, email='changed@example.test')
        self.assertEqual(self.preview(scope='history_failed', source_inspection_id=run['id'])['total_count'], 1)
        db.delete_account(3)
        self.assertEqual(self.preview(scope='history_failed', source_inspection_id=run['id'])['total_count'], 0)

    def test_runtime_rechecks_domain_busy_and_latest_failure_before_allocating(self):
        for account_id in range(1, 5):
            self.update(account_id, email_change_status='failed')
        selection = self.selection(scope='failed', skip_same_domain=True, email_domains=['zhiaojiyun.com'])
        run, _ = db.create_account_inspection(mode='email_change', selection=selection)
        self.update(1, email_change_status='success')
        self.update(2, email_change_status='running')
        self.update(3, email='now@zhiaojiyun.com')
        with patch.object(service, '_change_email', return_value={'ok': True}) as change:
            service._run(run)
        self.assertEqual([call.args[0]['id'] for call in change.call_args_list], [4])
        self.assertEqual(run['skipped_count'], 3)
        self.assertEqual(run['processed_count'], 4)

    def test_all_scope_rechecks_domain_after_snapshot(self):
        run, _ = db.create_account_inspection(mode='email_change', selection=self.selection(
            scope='selected', account_ids=[1], skip_same_domain=True, email_domains=['zhiaojiyun.com']))
        self.update(1, email='changed@zhiaojiyun.com')
        with patch.object(service, '_change_email') as change:
            service._run(run)
        change.assert_not_called()
        self.assertEqual(run['skipped_count'], 1)

    def test_progress_is_persisted_before_task_finishes_and_failure_details_survive(self):
        run, _ = db.create_account_inspection(workers=1, mode='email_change', selection=self.selection(
            scope='selected', account_ids=[1, 2]))
        entered, release = threading.Event(), threading.Event()
        def change(account, selection, executor):
            if account['id'] == 1:
                entered.set()
                if not release.wait(5):
                    raise AssertionError('test worker timed out')
                return {'ok': False, 'error': 'OTP timeout'}
            return {'ok': True}
        with patch.object(service, '_change_email', side_effect=change), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(service._run, run)
            try:
                self.assertTrue(entered.wait(5))
                active = db.list_account_inspections()['active']
                self.assertEqual(active['processed_count'], 1)
                self.assertEqual(active['email_change_success_count'], 1)
            finally:
                release.set()
            future.result(timeout=5)
        saved = db.list_account_inspections()['items'][0]
        self.assertEqual(saved['status'], 'completed')
        self.assertEqual(saved['processed_count'], 2)
        self.assertEqual(saved['email_change_failed_count'], 1)
        self.assertEqual(saved['live_success_count'], 0)
        details = db.list_account_inspection_failures(run['id'])
        self.assertEqual(details['items'][0]['status'], 'email_change_failed')
        self.assertEqual(details['items'][0]['error'], 'OTP timeout')
        self.assertNotIn('account_ids', saved)

    def test_unfinished_registration_is_retryable_without_allocating_mail(self):
        self.update(3, extra_json='{"registration_stage": "password_registered"}')
        run, _ = db.create_account_inspection(mode='email_change', selection=self.selection(
            scope='selected', account_ids=[3]))
        with patch.object(email_change_service, '_append_log'), \
             patch.object(email_change_service, 'acquire_email_from_source') as allocate:
            service._run(run)
        allocate.assert_not_called()
        self.assertEqual(run['email_change_failed_count'], 1)
        self.assertEqual(db.get_account(3)['email_change_status'], 'failed')
        self.assertEqual(self.preview(scope='failed')['total_count'], 1)
        self.assertIn('注册未完成', db.list_account_inspection_failures(run['id'])['items'][0]['error'])

    def test_missing_at_reauthenticates_instead_of_failing_early(self):
        from unittest.mock import MagicMock

        session = MagicMock()
        run, _ = db.create_account_inspection(mode='email_change', selection=self.selection(
            scope='selected', account_ids=[3]))
        with patch.object(email_change_service, '_append_log'), \
             patch.object(email_change_service, '_new_session', return_value=session), \
             patch.object(email_change_service, 'acquire_email_from_source', return_value='new@zhiaojiyun.com'), \
             patch.object(email_change_service, '_refresh_recent_login', return_value=(session, 'fresh-token')) as refresh, \
             patch.object(email_change_service, '_post_with_network_retry', return_value=({'success': True}, session)) as post, \
             patch.object(email_change_service, 'wait_for_otp', return_value='123456'), \
             patch.object(email_change_service, 'email_material_line', return_value=''), \
             patch.object(email_change_service, '_check_live_in_current_session', return_value={'ok': True}):
            service._run(run)
        self.assertEqual(run['email_change_success_count'], 1)
        self.assertEqual(run['email_change_failed_count'], 0)
        refresh.assert_called_once()
        # begin 1 次 + verify 1 次，均使用重登后的新鲜 AT，不先发空 AT 探测。
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs['path'], '/backend-api/accounts/change_email/begin')
        self.assertEqual(post.call_args_list[0].kwargs['token'], 'fresh-token')
        self.assertEqual(db.get_account(3)['email'], 'new@zhiaojiyun.com')

    def test_change_uses_task_executor_and_waits_for_result(self):
        future = Future()
        future.set_result({'ok': True, 'email': 'new@example.test'})
        executor = object()
        with patch.object(email_change_service, 'enqueue', return_value={'accepted': True, 'future': future}) as enqueue:
            result = service._change_email({'id': 7}, {'email_source': 'imap'}, executor)
        self.assertTrue(result['ok'])
        enqueue.assert_called_once_with(7, 'imap', trigger='one_click_email_change', executor=executor)

    def test_post_change_refresh_exception_does_not_retry_successful_email_change(self):
        from unittest.mock import MagicMock

        session = MagicMock()
        with patch.object(email_change_service, '_append_log'), \
             patch.object(email_change_service, '_new_session', return_value=session), \
             patch.object(email_change_service, 'acquire_email_from_source', return_value='new@zhiaojiyun.com'), \
             patch.object(email_change_service, '_begin_change_with_optional_reauth', return_value=(session, 'token', 0, False)), \
             patch.object(email_change_service, 'wait_for_otp', return_value='123456'), \
             patch.object(email_change_service, '_post_with_network_retry', return_value=({}, session)), \
             patch.object(email_change_service, 'email_material_line', return_value=''), \
             patch.object(email_change_service, '_check_live_in_current_session', side_effect=RuntimeError('login failed')), \
             patch.object(email_change_service, '_enqueue_live_check_after_change', side_effect=RuntimeError('queue failed')), \
             patch.object(email_change_service, 'release_email_if_unconsumed') as release:
            queued = email_change_service.enqueue(1, 'cloudflare_domain')
            result = queued['future'].result(timeout=5)
        self.assertTrue(result['ok'])
        self.assertEqual(db.get_account(1)['email_change_status'], 'success')
        self.assertEqual(db.get_account(1)['email'], 'new@zhiaojiyun.com')
        self.assertEqual(self.preview(scope='failed')['total_count'], 0)
        release.assert_not_called()

    def test_api_validation_preview_start_and_public_defaults(self):
        client = create_app(auth_code='email-test').test_client()
        headers = {'X-Auth-Code': 'email-test'}
        self.assertEqual(client.get('/api/accounts/email-change-options').status_code, 401)
        with patch.object(options.email_config, 'EMAIL_DOMAIN', 'zhiaojiyun.com'), \
             patch.object(options.email_config, 'EMAIL_SOURCE', 'cloudflare_domain'), \
             patch.object(service._EXECUTOR, 'submit') as submit:
            defaults = client.get('/api/accounts/email-change-options', headers=headers).get_json()
            self.assertEqual(defaults['default_source'], 'cloudflare_domain')
            self.assertEqual(next(s['domains'] for s in defaults['sources'] if s['value'] == 'cloudflare_domain'), ['zhiaojiyun.com'])
            self.assertNotIn('PASSWORD', str(defaults))
            body = {'mode': 'email_change', 'email_source': 'cloudflare_domain', 'skip_same_domain': True,
                    'email_domains': ['zhiaojiyun.com'], 'scope': 'selected', 'account_ids': [1, 2]}
            invalid = [{'email_source': 'unknown'}, {'skip_same_domain': 'false'}, {'email_domains': 'x.test'},
                       {'email_domains': []}, {'email_domains': ['https://zhiaojiyun.com']}, {'mode': 'live'}]
            for overrides in invalid:
                for route in ('/api/accounts/inspections/preview', '/api/accounts/inspections'):
                    response = client.post(route, json={**body, **overrides}, headers=headers)
                    self.assertEqual(response.status_code, 400, response.get_json())
            submit.assert_not_called()
            response = client.post('/api/accounts/inspections/preview', json=body, headers=headers)
            self.assertEqual(response.get_json()['total_count'], 2)
            response = client.post('/api/accounts/inspections', json=body, headers=headers)
            self.assertEqual(response.status_code, 202, response.get_json())
            queued = submit.call_args.args[1]
            self.assertEqual(queued['account_ids'], [2, 1])
            self.assertEqual(queued['selection']['email_domains'], ['zhiaojiyun.com'])
            self.assertEqual(client.post('/api/accounts/inspections', json=body, headers=headers).status_code, 409)


if __name__ == '__main__':
    unittest.main()
