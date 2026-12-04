import copy
from pathlib import Path
import runpy
import tempfile
import unittest

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'kubernetes/apps/mcp/open-flow-approval/cutover.py'))


class CutoverTests(unittest.TestCase):
    def setUp(self):
        self.ids = ['token-id', 'homelab-id', 'lumose-id', 'relay-id']
        self.record = {'id': 'token-id', 'name': 'omarchy-ai-access',
                       'allowedConnections': ['homelab-id', 'lumose-id', 'existing-id'],
                       'allowedActions': ['one_password.*'], 'blockedActions': ['one_password.get_item'],
                       'allowedProxies': ['one_password'], 'allowedTriggers': ['n8n.event']}
        self.connections = [
            {'id': identifier, 'service': service, 'connectionName': name, 'configured': True}
            for identifier, service, name in [('homelab-id', 'one_password', 'homelab-ai-access'),
                                              ('lumose-id', 'one_password', 'lumose-develop'),
                                              ('relay-id', MODULE['SERVICE'], 'default')]
        ]
        self.catalog = {'service': MODULE['SERVICE'], 'endpoint': MODULE['ENDPOINT'], 'syncConnectionId': 'relay-id',
                        'enabled': True, 'actions': [{'id': action} for action in MODULE['ACTIONS']]}
        self.other = {**copy.deepcopy(self.record), 'name': 'unrelated', 'id': 'other-id',
                      'allowedConnections': ['other-connection-id']}
        self.writes = []

    def api(self, path, body=None):
        if path == 'runtime-tokens':
            return [copy.deepcopy(self.record), copy.deepcopy(self.other)]
        if path == 'connections':
            return self.connections
        if path == 'custom-mcp/approval_relay':
            return self.catalog
        self.assertEqual(path, 'runtime-tokens/token-id')
        self.writes.append(copy.deepcopy(body))
        self.record.update(body)
        return copy.deepcopy(self.record)

    def test_exact_policy_preview_apply_and_restore(self):
        before = copy.deepcopy(self.record)
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / 'snapshot.json'
            MODULE['run'](self.api, 'preview', self.ids, snapshot)
            self.assertEqual(self.writes, [])
            self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
            MODULE['run'](self.api, 'apply', self.ids, snapshot)
            self.assertEqual(self.writes[0], {
                'allowedConnections': ['lumose-id', 'existing-id', 'relay-id'],
                'allowedActions': ['one_password.*', *MODULE['ACTIONS']],
                'blockedActions': before['blockedActions'], 'allowedProxies': before['allowedProxies'],
                'allowedTriggers': before['allowedTriggers'],
            })
            MODULE['run'](self.api, 'restore', self.ids, snapshot)
            self.assertEqual(self.record, before)

    def test_fails_closed_if_unrestricted_missing_or_catalog_drift(self):
        planner = MODULE['plan']
        for grants in ([], ['homelab-id'], ['lumose-id'], ['homelab-id', 'lumose-id', 'relay-id']):
            with self.subTest(grants=grants), self.assertRaises(MODULE['CutoverError']):
                planner({**self.record, 'allowedConnections': grants}, self.connections, self.catalog, self.ids)
        with self.assertRaises(MODULE['CutoverError']):
            planner(self.record, self.connections, {**self.catalog, 'syncConnectionId': 'other'}, self.ids)
        with self.assertRaises(MODULE['CutoverError']):
            planner({**self.record, 'blockedActions': ['approval_relay.*']}, self.connections, self.catalog, self.ids)

    def test_detects_drift_and_preserves_action_wildcard_and_empty_list(self):
        for allowed in ([], ['*']):
            result = MODULE['plan']({**self.record, 'allowedActions': allowed}, self.connections, self.catalog, self.ids)
            self.assertEqual(result['after']['allowedActions'], allowed)
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / 'snapshot.json'
            MODULE['run'](self.api, 'preview', self.ids, snapshot)
            self.record['allowedTriggers'].append('other.trigger')
            with self.assertRaises(MODULE['CutoverError']):
                MODULE['run'](self.api, 'apply', self.ids, snapshot)
        self.assertEqual(self.writes, [])


    def test_unrestricted_same_scope_is_detected_before_registration(self):
        self.other.update(allowedActions=[], allowedConnections=[])
        with self.assertRaisesRegex(MODULE['CutoverError'], 'another same-scope'):
            MODULE['run'](self.api, 'check-clients', [self.ids[0]], None)
        self.other['scope'] = 'isolated'
        MODULE['run'](self.api, 'check-clients', [self.ids[0]], None)
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / 'snapshot.json'
            MODULE['run'](self.api, 'preview', self.ids, snapshot)
            self.other.pop('scope')
            self.other['allowedConnections'] = ['relay-id']
            with self.assertRaisesRegex(MODULE['CutoverError'], 'another same-scope'):
                MODULE['run'](self.api, 'apply', self.ids, snapshot)
        self.assertEqual(self.writes, [])

    def test_timed_only_grant_is_detected_before_resync(self):
        self.record['allowedConnections'] = ['lumose-id', 'relay-id']
        self.other.update(allowedActions=[MODULE['TIMED_ACTIONS'][0]], allowedConnections=['relay-id'])
        MODULE['run'](self.api, 'check-clients', [self.ids[0]], None)
        with self.assertRaisesRegex(MODULE['CutoverError'], 'another same-scope'):
            MODULE['run'](self.api, 'check-timed-clients', ['token-id', 'relay-id'], None)
        self.other['allowedConnections'] = ['other-connection-id']
        MODULE['run'](self.api, 'check-timed-clients', ['token-id', 'relay-id'], None)
        self.assertEqual(self.writes, [])
