import importlib.util
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import threading
import unittest
import uuid
from io import BytesIO
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'kubernetes/apps/mcp/open-flow-approval/app/relay.py'
spec = importlib.util.spec_from_file_location('approval_relay', SOURCE)
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class ApprovalStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.store = self.reopen(str(Path(self.tmp.name) / 'approvals.db'))

    def reopen(self, path):
        return relay.Store(path, self.clock, connection_id='synthetic-homelab-connection-id',
                           receipt_key='synthetic-receipt-key')

    def admit(self, idem='6ec4c110-948c-4a1f-8015-2d0afe94c333'):
        return self.store.submit('omarchy', 'homelab_list_vaults_empty', idem)

    def observe(self, request_id, state, *, store=None, run_id=None):
        store = self.store if store is None else store
        run_id = run_id or 'run_' + request_id
        store.record_run(request_id, run_id)
        store.observe(request_id, {
            'state': state, 'run_id': run_id, 'wait_id': 'saved_wait',
            'waiting_since': self.clock.now, 'resolved_at': self.clock.now,
        })

    def test_fixed_scope_and_conflicting_retry(self):
        admitted = self.admit()
        self.assertEqual(self.admit(), {**admitted, 'retry': True})
        with self.assertRaises(relay.RequestError):
            self.store.submit('other-key', 'homelab_list_vaults_empty', 'other_0001')
        with self.assertRaises(relay.RequestError):
            self.store.submit('omarchy', 'arbitrary_action', 'other_0001')
        with patch.dict(relay.OPERATIONS, {'homelab_list_vaults_empty': {
                **relay.OPERATIONS['homelab_list_vaults_empty'], 'target': 'different'}}):
            with self.assertRaises(relay.RequestError):
                self.admit()
        self.assertEqual(len(self.store.runnable()), 1)

    def test_wrong_service_bearer_is_denied(self):
        handler = object.__new__(relay.Handler)
        handler.headers = {'Authorization': 'Bearer other-runtime-key'}
        with patch.dict(os.environ, {'MCP_TOKEN': 'synthetic-service-token'}):
            self.assertFalse(handler.authorized('MCP_TOKEN'))
            handler.headers = {'Authorization': 'Bearer synthetic-service-token'}
            self.assertTrue(handler.authorized('MCP_TOKEN'))

    def test_pending_queue_is_bounded_and_existing_receipts_still_work(self):
        with patch.object(relay, 'MAX_PENDING', 1):
            first = self.admit()
            with self.assertRaisesRegex(relay.RequestError, 'queue is full'):
                self.admit('6ec4c110-948c-4a1f-8015-2d0afe94c334')
            self.observe(first['request_id'], 'rejected')
            self.assertEqual(self.admit(), {**first, 'retry': True})
            self.assertEqual(self.store.get(first['request_id'], first['receipt_token'])['decision'], 'rejected')
            self.assertNotEqual(self.admit('6ec4c110-948c-4a1f-8015-2d0afe94c334')['request_id'], first['request_id'])

    def test_private_receipt_and_restart(self):
        admitted = self.admit()
        with self.assertRaises(relay.RequestError):
            self.store.get(admitted['request_id'], 'wrong')
        with self.assertRaises(relay.RequestError):
            self.store.get('00000000-0000-0000-0000-000000000000', admitted['receipt_token'])
        self.observe(admitted['request_id'], 'rejected')
        restarted = self.reopen(self.store.path)
        state = restarted.get(admitted['request_id'], admitted['receipt_token'])
        self.assertEqual((state['decision'], state['execution']), ('rejected', 'not_started'))
        self.assertIsNone(restarted.claim(admitted['request_id']))

    def test_pending_metric_recovers_and_clears_on_rejection(self):
        admitted = self.admit()
        self.observe(admitted['request_id'], 'waiting')
        restarted = self.reopen(self.store.path)
        metric = restarted.metrics()
        self.assertIn(admitted['request_id'], metric)
        self.assertNotIn(admitted['receipt_token'], metric)
        self.observe(admitted['request_id'], 'rejected')
        self.assertNotIn(admitted['request_id'], restarted.metrics())

    def test_evidence_requires_pinned_run_and_saved_wait(self):
        request = self.admit()
        request_id = request['request_id']
        approved = {'state': 'approved', 'run_id': 'run_valid', 'wait_id': 'wait_valid',
                    'waiting_since': self.clock.now, 'resolved_at': self.clock.now}
        with self.assertRaises(relay.RequestError):
            self.store.observe(request_id, approved)
        self.store.record_run(request_id, 'run_valid')
        with self.assertRaises(relay.RequestError):
            self.store.record_run(request_id, 'different_run')
        with self.assertRaises(relay.RequestError):
            self.store.observe(request_id, {**approved, 'run_id': 'different_run'})
        with self.assertRaises(relay.RequestError):
            self.store.observe(request_id, {**approved, 'state': 'waiting', 'waiting_since': float('nan')})
        self.store.observe(request_id, {**approved, 'state': 'waiting'})
        with self.assertRaises(relay.RequestError):
            self.store.observe(request_id, {**approved, 'wait_id': 'different_wait'})
        with self.assertRaises(relay.RequestError):
            self.store.observe(request_id, {**approved, 'resolved_at': self.clock.now - 1})
        self.store.observe(request_id, approved)
        self.assertEqual(self.store.get(request_id, request['receipt_token'])['decision'], 'approved')

    def test_stalled_admission_and_missing_observations_alert_and_recover(self):
        request = self.admit()
        self.clock.now += relay.STALL_SECONDS
        self.assertIn('open_flow_approval_stalled{', self.store.metrics())
        self.observe(request['request_id'], 'waiting')
        self.assertNotIn('open_flow_approval_stalled{', self.store.metrics())
        self.assertIn('open_flow_approval_pending{', self.store.metrics())
        self.clock.now += relay.STALL_SECONDS
        self.assertIn('open_flow_approval_stalled{', self.store.metrics())
        self.assertNotIn('open_flow_approval_pending{', self.store.metrics())

    def test_changed_executable_spec_fails_without_call_after_restart(self):
        worker = relay.Relay(self.store, 'http://flow.invalid', 'synthetic',
                             'http://connector.invalid', 'synthetic')
        for changed in ({'tool': 'one_password.get_item'},
                        {'arguments': {'filter': 'name ne ""'}}, None):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                separate = relay.Store(str(Path(directory) / 'approvals.db'), self.clock,
                                       connection_id='synthetic-homelab-connection-id',
                                       receipt_key='synthetic-receipt-key')
                fresh = separate.submit('omarchy', 'homelab_list_vaults_empty', str(uuid.uuid4()))
                self.observe(fresh['request_id'], 'approved', store=separate)
                changed_registry = ({'homelab_list_vaults_empty': {
                    **relay.OPERATIONS['homelab_list_vaults_empty'], **changed}} if changed else {})
                with patch.dict(relay.OPERATIONS, changed_registry, clear=True):
                    changed_worker = relay.Relay(self.reopen(separate.path), worker.flow_url,
                                                 worker.flow_token, worker.connector_url, worker.connector_token)
                    with patch.object(relay, 'post_json') as posted:
                        changed_worker.execute(fresh['request_id'])
                        posted.assert_not_called()
                    state = separate.get(fresh['request_id'], fresh['receipt_token'])
                    self.assertEqual((state['decision'], state['execution']), ('approved', 'failed'))

    def test_deadline_cannot_be_released_by_late_approval(self):
        admitted = self.admit()
        self.observe(admitted['request_id'], 'waiting')
        self.clock.now += 601
        self.assertNotIn('open_flow_approval_pending{', self.store.metrics())
        self.assertIn(admitted['request_id'], self.store.metrics())
        self.observe(admitted['request_id'], 'approved')
        self.assertEqual(self.store.get(admitted['request_id'], admitted['receipt_token'])['decision'], 'timed_out')
        self.assertIsNone(self.reopen(self.store.path).claim(admitted['request_id']))

    def test_approval_not_claimed_before_deadline_expires_closed(self):
        admitted = self.admit()
        self.observe(admitted['request_id'], 'approved')
        self.clock.now += 600
        self.assertIsNone(self.store.claim(admitted['request_id']))
        self.assertEqual(self.store.get(admitted['request_id'], admitted['receipt_token'])['decision'], 'timed_out')

    def test_approval_claim_is_at_most_once_across_threads_and_restart(self):
        admitted = self.admit()
        self.observe(admitted['request_id'], 'approved')
        claimed = []
        threads = [threading.Thread(target=lambda: claimed.append(self.store.claim(admitted['request_id'])))
                   for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(row is not None for row in claimed), 1)
        self.assertIsNone(self.reopen(self.store.path).claim(admitted['request_id']))
        self.store.finish(admitted['request_id'], 'succeeded', {'vaults': []})
        state = self.store.get(admitted['request_id'], admitted['receipt_token'])
        self.assertEqual((state['decision'], state['execution'], state['result']),
                         ('approved', 'succeeded', {'vaults': []}))

    def test_lost_upstream_response_is_indeterminate_and_never_retried(self):
        admitted = self.admit()
        worker = relay.Relay(self.store, 'http://flow.invalid', 'synthetic',
                             'http://connector.invalid', 'synthetic')
        self.observe(admitted['request_id'], 'approved')
        with patch.object(relay, 'post_json', side_effect=OSError('synthetic outage')):
            worker.execute(admitted['request_id'])
        state = self.store.get(admitted['request_id'], admitted['receipt_token'])
        self.assertEqual((state['decision'], state['execution'], state['result']),
                         ('approved', 'indeterminate', {}))
        with patch.object(relay, 'post_json') as mocked:
            worker.execute(admitted['request_id'])
            mocked.assert_not_called()

    def test_protected_response_is_discarded(self):
        admitted = self.admit()
        self.observe(admitted['request_id'], 'approved')
        worker = relay.Relay(self.store, 'http://flow.invalid', 'synthetic',
                             'http://connector.invalid', 'synthetic')
        with patch.object(relay, 'post_json', return_value={
                'success': True, 'data': {'vaults': [{'name': 'PRIVATE_VAULT_DATA'}]}}) as mocked:
            worker.execute(admitted['request_id'])
        self.assertEqual(mocked.call_args.kwargs['connection_id'], 'synthetic-homelab-connection-id')
        self.assertTrue(mocked.call_args.args[0].endswith('/v1/actions/one_password.list_vaults'))
        self.assertEqual(mocked.call_args.args[2], {'input': {'filter': f'name eq "{relay.FILTER_NAME}"'}})
        state = self.store.get(admitted['request_id'], admitted['receipt_token'])
        self.assertEqual((state['execution'], state['result']), ('failed', {}))
        self.assertNotIn('PRIVATE_VAULT_DATA', Path(self.store.path).read_bytes().decode('utf-8', errors='ignore'))

    def test_empty_filtered_response_succeeds(self):
        admitted = self.admit()
        self.observe(admitted['request_id'], 'approved')
        worker = relay.Relay(self.store, 'http://flow.invalid', 'synthetic', 'http://connector.invalid', 'synthetic')
        with patch.object(relay, 'post_json', return_value={'success': True, 'data': {'vaults': []}}):
            worker.execute(admitted['request_id'])
        state = self.store.get(admitted['request_id'], admitted['receipt_token'])
        self.assertEqual((state['execution'], state['result']), ('succeeded', {'vaults': []}))

    def test_named_vault_is_read_once_after_approval_and_projected_to_name(self):
        admitted = self.store.submit('omarchy', 'homelab_list_ai_access_vault', str(uuid.uuid4()))
        request_id = admitted['request_id']
        worker = relay.Relay(self.store, 'http://flow.invalid', 'synthetic',
                             'http://connector.invalid', 'synthetic')
        upstream = {'success': True, 'data': {'vaults': [{
            'id': 'abcdefghijklmnopqrstuvwx12', 'name': 'AI-Access', 'description': 'private fixture description',
        }]}}
        with patch.object(relay, 'post_json', return_value=upstream) as mocked:
            worker.execute(request_id)
            mocked.assert_not_called()
            self.observe(request_id, 'approved')
            worker.execute(request_id)
            worker.execute(request_id)
        mocked.assert_called_once()
        self.assertEqual(mocked.call_args.args[2], {'input': {'filter': 'name eq "AI-Access"'}})
        self.assertEqual(mocked.call_args.kwargs['connection_id'], self.store.connection_id)
        state = self.store.get(request_id, admitted['receipt_token'])
        self.assertEqual((state['decision'], state['execution'], state['result']),
                         ('approved', 'succeeded', {'vaults': [{'name': 'AI-Access'}]}))
        with self.store.connect() as db:
            payload = db.execute('SELECT result FROM requests WHERE id=?', (request_id,)).fetchone()['result']
        self.assertEqual(json.loads(payload), {'vaults': [{'name': 'AI-Access'}]})

    def test_named_vault_probe_fails_closed_on_unexpected_provider_output(self):
        valid_vault = {'id': 'abcdefghijklmnopqrstuvwx12', 'name': 'AI-Access'}
        cases = ([], [valid_vault, valid_vault], [{**valid_vault, 'name': 'Unrelated'}],
                 [{'name': 'AI-Access'}], ['AI-Access'])
        for vaults in cases:
            with self.subTest(vaults=vaults), self.assertRaises(ValueError):
                relay.approved_vault_result({'success': True, 'data': {'vaults': vaults}}, 'AI-Access')

    def test_interrupted_approval_is_not_executed_again(self):
        admitted = self.admit()
        self.observe(admitted['request_id'], 'approved')
        self.store.claim(admitted['request_id'])
        restarted = self.reopen(self.store.path)
        restarted.mark_interrupted_claims()
        self.assertIsNone(restarted.claim(admitted['request_id']))
        self.assertEqual(restarted.get(admitted['request_id'], admitted['receipt_token'])['execution'], 'indeterminate')

    def test_dispatch_retry_uses_same_request_id_and_cancel_survives_restart(self):
        admitted = self.admit()
        worker = relay.Relay(self.store, 'http://flow.invalid', 'synthetic',
                             'http://connector.invalid', 'synthetic')
        seen = []

        def send(url, _token, payload, *, idempotency_key, timeout):
            seen.append((url, payload['request_id'], idempotency_key))
            if len(seen) == 1:
                raise OSError('lost acknowledgement')
            return {'run_id': 'run_one'}

        with patch.object(relay, 'post_json', side_effect=send):
            worker.reconcile()
            worker.reconcile()
        self.assertEqual(seen, [('http://flow.invalid/start', admitted['request_id'], admitted['request_id'])] * 2)
        self.assertEqual(self.store.runnable()[0]['run_id'], 'run_one')
        self.clock.now += 601
        restarted = self.reopen(self.store.path)
        worker = relay.Relay(restarted, 'http://flow.invalid', 'synthetic',
                             'http://connector.invalid', 'synthetic')
        with patch.object(relay, 'post_json', return_value={'run_id': 'run_one', 'state': 'closed'}) as send:
            worker.reconcile()
        self.assertEqual(send.call_args.args[:3], ('http://flow.invalid/cancel', 'synthetic', {'run_id': 'run_one'}))
        self.assertEqual(restarted.cleanup_batch(), [])

    def test_lost_admission_acknowledgement_is_replayed_for_expiry_cleanup(self):
        request = self.admit()
        worker = relay.Relay(self.store, 'http://flow.invalid', 'synthetic',
                             'http://connector.invalid', 'synthetic')
        with patch.object(relay, 'post_json', side_effect=OSError('lost response')):
            worker.reconcile()
        self.clock.now += 601
        with patch.object(relay, 'post_json', return_value={'run_id': 'run_recovered', 'state': 'closed'}) as send:
            worker.reconcile()
        self.assertEqual(send.call_args.args[0], 'http://flow.invalid/expire')
        self.assertEqual(send.call_args.args[2]['deadline'], request['deadline'])
        self.assertEqual(self.store.get(request['request_id'], request['receipt_token'])['decision'], 'timed_out')
        self.assertEqual(self.store.cleanup_batch(), [])

    def test_stalled_cleanup_remains_visible_during_extended_outage(self):
        request = self.admit()
        self.store.mark_start_attempt(request['request_id'])
        self.clock.now += 2 * 24 * 60 * 60
        self.assertIn(request['request_id'], self.store.metrics())
        self.assertEqual(self.store.cleanup_batch()[0]['id'], request['request_id'])
        self.assertFalse(self.store.acknowledge_expired(request['request_id']))
        self.clock.now += relay.RECOVERY_SECONDS
        self.assertIn(request['request_id'], self.store.metrics())
        self.assertEqual(self.store.cleanup_batch(), [])
        self.assertTrue(self.store.acknowledge_expired(request['request_id']))
        self.assertNotIn(request['request_id'], self.store.metrics())
        self.assertFalse(self.store.acknowledge_expired(request['request_id']))

    def test_failed_finish_does_not_leave_an_execution_claimed(self):
        request = self.admit()
        self.observe(request['request_id'], 'approved')
        worker = relay.Relay(self.store, 'http://flow.invalid', 'synthetic',
                             'http://connector.invalid', 'synthetic')
        with patch.object(relay, 'post_json', return_value={'success': True, 'data': {'vaults': []}}):
            with patch.object(self.store, 'finish', side_effect=sqlite3.OperationalError('fixture outage')):
                with self.assertRaises(sqlite3.OperationalError):
                    worker.reconcile()
        with patch.object(relay, 'post_json') as unexpected:
            worker.reconcile()
            unexpected.assert_not_called()
        state = self.store.get(request['request_id'], request['receipt_token'])
        self.assertEqual(state['execution'], 'indeterminate')

    def test_connector_call_has_exact_target_and_blocks_redirects(self):
        class Response:
            status = 200
            body = BytesIO(b'{"success":true,"data":{"vaults":[]}}')
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                self.body.close()
            def read(self, size):
                return self.body.read(size)
        requests = []
        class Opener:
            def open(self, request, *, timeout):
                requests.append((request, timeout))
                return Response()
        with patch.object(relay.urllib.request, 'build_opener', return_value=Opener()) as build:
            result = relay.post_json('http://connector.invalid/v1/actions/one_password.list_vaults',
                                     'synthetic-token', {'input': {}},
                                     idempotency_key='approval:fixture', connection_id='exact-id')
        self.assertTrue(result['success'])
        headers = {k.lower(): v for k,v in requests[0][0].header_items()}
        self.assertEqual(headers['x-oo-connector-app-id'], 'exact-id')
        self.assertEqual(headers['idempotency-key'], 'approval:fixture')
        self.assertIsNone(build.call_args.args[0].redirect_request(None, None, None, None, None, None))


if __name__ == '__main__':
    unittest.main()
