from pathlib import Path
import runpy
import unittest
from unittest.mock import patch
from uuid import uuid4

SOURCE = Path(__file__).resolve().parents[2] / 'kubernetes/apps/mcp/open-flow/app/approval_broker.py'
Broker = runpy.run_path(str(SOURCE))['Broker']


class BrokerEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.broker = Broker('fixture', 'flow_1', 'publication_1', 'start_1', 'approval_1')
        self.request = {'request_id': 'request', 'operation': 'homelab_list_vaults_empty', 'target': 'homelab-ai-access', 'deadline': 1234.0}
        self.run = {'source': 'live', 'flowId': 'flow_1', 'publicationId': 'publication_1', 'runId': 'run_1',
                    'triggerNodeId': 'start_1', 'initiator': {'actorId': 'operator', 'channel': 'api'}, 'status': 'completed'}
        self.wait = {'kind': 'wait.created', 'payload': {'nodeId': 'approval_1', 'waitId': 'wait_1',
                                                          'waitingSince': '2026-01-01T00:00:00Z'}}
        self.resolution = {'kind': 'run.resolved', 'payload': {'waitId': 'wait_1', 'action': 'approve', 'source': 'manual',
                                                                'resolvedAt': '2026-01-01T00:00:01Z', 'comment': 'private'}}
        self.output = {'kind': 'node.completed', 'payload': {'flowId': 'flow_1', 'nodeId': 'approval_1',
                    'outputs': {'approve': {'action': 'approve', 'resolvedAt': '2026-01-01T00:00:01Z', 'inputs': self.request}}}}

    def observe(self, run, events):
        with patch.object(self.broker, 'upstream', side_effect=[run, {'historyComplete': True, 'runId': 'run_1', 'done': True, 'events': events}]):
            return self.broker.observe({'run_id': 'run_1', **self.request})

    def test_fast_manual_resolution_matches_persisted_wait_and_stays_private(self):
        evidence = self.observe(self.run, [self.wait, self.resolution, self.output])
        self.assertEqual(set(evidence), {'state', 'run_id', 'wait_id', 'waiting_since', 'resolved_at'})
        self.assertEqual(evidence['state'], 'approved')

    def test_start_admits_named_vault_only_for_the_fixed_homelab_target(self):
        request = {**self.request, 'request_id': str(uuid4()), 'deadline': 1100.0,
                   'operation': 'homelab_list_ai_access_vault'}
        self.broker.clock = lambda: 1000.0
        with patch.object(self.broker, 'check_publication') as check, patch.object(
                self.broker, 'upstream', return_value=self.run) as upstream:
            self.assertEqual(self.broker.start(request), {'run_id': 'run_1'})
            check.assert_called_once()
            self.assertEqual(upstream.call_args.args[1]['trigger']['outputs'], request)
            for override in ({'target': 'lumose-develop'}, {'operation': 'one_password.list_vaults'}):
                with self.subTest(override=override), self.assertRaises(ValueError):
                    self.broker.start({**request, **override})
            upstream.assert_called_once()

    def test_foreign_publication_and_non_manual_or_unmatched_decision_fail_closed(self):
        with self.assertRaises(ValueError):
            self.observe({**self.run, 'publicationId': 'publication_2'}, [self.wait, self.resolution, self.output])
        for delta in ({'source': 'automatic'}, {'waitId': 'wait_2'}, {'action': 'reject'}):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                modified = {**self.resolution, 'payload': {**self.resolution['payload'], **delta}}
                self.observe(self.run, [self.wait, modified, self.output])
        with self.assertRaises(ValueError):
            self.observe(self.run, [self.resolution, self.output])


    def test_incomplete_history_fails_closed(self):
        history = {'historyComplete': False, 'runId': 'run_1', 'done': True,
                   'events': [self.wait, self.resolution, self.output]}
        with patch.object(self.broker, 'upstream', side_effect=[self.run, history]):
            with self.assertRaises(ValueError):
                self.broker.observe({'run_id': 'run_1', **self.request})
