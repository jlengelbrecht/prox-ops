from pathlib import Path
import re
import runpy
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / 'kubernetes/apps/mcp/open-flow-approval'


class ContractTests(unittest.TestCase):
    def test_expired_workbench_api_calls_do_not_start_oidc_flows(self):
        policy = yaml.safe_load((APP.parent / 'open-flow/app/securitypolicy.yaml').read_text())
        matcher, = policy['spec']['oidc']['denyRedirect']['headers']
        self.assertEqual((matcher['name'], matcher['type']), (':path', 'RegularExpression'))
        api_paths = ('/v1', '/v1/flows/notifications', '/v1/flows/flow_1/notifications?source=live',
                     '/v1/runs/run_1', '/auth/session', '/auth/session?refresh=true')
        for path in api_paths:
            with self.subTest(path=path):
                self.assertIsNotNone(re.fullmatch(matcher['value'], path))
        browser_paths = ('/', '/flows/flow_1/runs?source=live', '/settings',
                         '/oauth2/callback?state=fixture', '/oauth2/logout', '/v10', '/auth/sessions')
        for path in browser_paths:
            with self.subTest(path=path):
                self.assertIsNone(re.fullmatch(matcher['value'], path))

    def test_native_template_has_only_human_approval(self):
        template = yaml.safe_load((APP / 'workflow-template.yaml').read_text())
        self.assertEqual(template['runtime']['max_wait_seconds'], 600)
        self.assertEqual(template['runtime']['on_timeout'], 'cancel_run')
        self.assertFalse(template['decision']['auto_continue'])
        renderer = runpy.run_path(str(APP / 'render_workflow.py'))
        edits = renderer['approval_edits']()
        self.assertEqual([edit['type'] for edit in edits if edit['op'] == 'node.add'], ['start', 'approval'])
        self.assertEqual(edits[-1], {'op': 'edge.connect', 'source': '$start', 'target': '$review'})
        self.assertEqual(set(edits[1]['inputs']), set(template['inputs']))
        pilot = yaml.safe_load((APP / 'pilot-operation.yaml').read_text())
        self.assertEqual(pilot['operation'], 'homelab_list_vaults_empty')
        self.assertEqual(pilot['output'], {'vaults': []})
        relay = runpy.run_path(str(APP / 'app/relay.py'))
        broker = runpy.run_path(str(APP.parent / 'open-flow/app/approval_broker.py'))
        probe = pilot['positive_probe']
        self.assertEqual(set(relay['OPERATIONS']), set(broker['OPERATIONS']))
        operation = relay['OPERATIONS'][probe['operation']]
        self.assertEqual(probe['arguments'], operation['arguments'])
        response = {'success': True, 'data': {'vaults': [{'id': 'a' * 26, 'name': operation['expected_vault']}]}}
        self.assertEqual(probe['output'], relay['approved_vault_result'](response, operation['expected_vault']))

    def test_broker_credentials_and_route_are_separate(self):
        flow = APP.parent / 'open-flow/app'
        deployment = yaml.safe_load((flow / 'deployment.yaml').read_text())
        main, broker = deployment['spec']['template']['spec']['containers']
        self.assertEqual(broker['envFrom'], [{'secretRef': {'name': 'open-flow-approval-broker', 'optional': True}}])
        self.assertNotIn('envFrom', main)
        self.assertEqual([mount['name'] for mount in broker['volumeMounts']], ['approval-broker-code'])
        broker_secret = list(yaml.safe_load_all((flow / 'externalsecret.yaml').read_text()))[-1]
        self.assertEqual({entry['secretKey'] for entry in broker_secret['spec']['data']}, {
            'APPROVAL_BROKER_TOKEN', 'REVIEW_FLOW_ID', 'REVIEW_PUBLICATION_ID',
            'REVIEW_START_NODE_ID', 'REVIEW_APPROVAL_NODE_ID',
        })
        for route in yaml.safe_load_all((flow / 'httproute.yaml').read_text()):
            self.assertNotIn('8081', str(route))
        relay = (APP / 'app/deployment.yaml').read_text()
        self.assertNotIn('OPEN_FLOW_TOKEN', relay)
        self.assertNotIn('CALLBACK_TOKEN', relay)

    def test_notification_is_one_per_request_without_secrets(self):
        rule = yaml.safe_load((ROOT / 'kubernetes/apps/observability/kube-prometheus-stack/app/alerts/open-flow-approval-alerts.yaml').read_text())
        alert = rule['spec']['groups'][0]['rules'][0]
        self.assertEqual(alert['alert'], 'OpenFlowApprovalPending')
        self.assertIn('request_id', alert['annotations']['description'])
        self.assertIn('https://open-flow.homelab0.org', alert['annotations']['description'])
        for forbidden in ('receipt', 'token', 'credential'):
            self.assertNotIn(forbidden, str(alert).lower())
        routes = yaml.safe_load((ROOT / 'kubernetes/apps/observability/kube-prometheus-stack/app/alertmanager-externalsecret.yaml').read_text())['spec']['target']['template']['data']['alertmanager.yaml']
        self.assertIn('alertname =~ "OpenFlowApprovalPending|OpenFlowApprovalStalled|OpenFlowApprovalRelayUnavailable"', routes)
        self.assertIn('group_by: [alertname, namespace, request_id]', routes)
        self.assertIn('receiver: discord', routes)

    def test_timed_review_provider_is_resolved_across_blueprints(self):
        path = ROOT / 'kubernetes/apps/security/authentik/app/configmap-blueprints.yaml'
        blueprints = yaml.safe_load(path.read_text())['data']
        self.assertIn('id: proxy-mcp-timed-access', blueprints['providers-proxy.yaml'])
        lookup = '!Find [authentik_providers_proxy.proxyprovider, [name, "MCP Timed Access"]]'
        self.assertEqual(blueprints['outposts.yaml'].count(lookup), 2)
        self.assertNotIn('!KeyOf proxy-mcp-timed-access', blueprints['outposts.yaml'])


if __name__ == '__main__':
    unittest.main()
