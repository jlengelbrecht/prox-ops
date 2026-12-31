import os
import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
APP = ROOT / 'kubernetes/apps/mcp/onepassword-connect-ai-access/app'


class FilterContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.release = yaml.safe_load((APP / 'helmrelease.yaml').read_text())
        cls.config = yaml.safe_load((APP / 'envoy-config.yaml').read_text())

    def test_filter_is_fail_closed(self):
        hcm = self.config['data']['envoy.yaml']
        envoy = yaml.safe_load(hcm)
        listener = envoy['static_resources']['listeners'][0]
        self.assertEqual(listener['address']['socket_address']['port_value'], 8443)
        manager = listener['filter_chains'][0]['filters'][0]['typed_config']
        self.assertTrue(manager['normalize_path'])
        self.assertEqual(manager['path_with_escaped_slashes_action'], 'REJECT_REQUEST')
        routes = manager['route_config']['virtual_hosts'][0]['routes']
        self.assertEqual(routes[-1]['direct_response']['status'], 403)
        allowed = [(r['match'].get('path') or r['match'].get('safe_regex', {}).get('regex'),
                    r['match']['headers']) for r in routes[:-1]]
        for route in routes[:-1]:
            self.assertEqual(route['route'], {'cluster': 'connect'})
            self.assertEqual(route['match']['headers'][0]['name'], ':method')
            self.assertEqual(len(route['match']['headers']), 1)
        allowed = [(path, headers[0]['string_match']['exact']) for path, headers in allowed]
        self.assertEqual(allowed, [('/v1/vaults', 'GET'),
                                   ('/v1/vaults/[a-z0-9]{26}/items', 'GET'),
                                   ('/v1/vaults/[a-z0-9]{26}/items', 'POST'),
                                   ('/v1/vaults/[a-z0-9]{26}/items/[a-z0-9]{26}', 'GET'),
                                   ('/v1/vaults/[a-z0-9]{26}/items/[a-z0-9]{26}', 'PUT'),
                                   ('/v1/vaults/[a-z0-9]{26}/items/[a-z0-9]{26}/files/[a-z0-9]{26}/content', 'GET')])
        log = manager['access_log'][0]['typed_config']['log_format']['json_format']
        self.assertEqual(log, {'operation': '%ROUTE_NAME%', 'status': '%RESPONSE_CODE%',
                               'duration_ms': '%DURATION%'})
        removed = manager['route_config']['virtual_hosts'][0]['request_headers_to_remove']
        self.assertIn('x-http-method-override', removed)
        self.assertIn('x-original-url', removed)
        self.assertIn('x-envoy-original-path', removed)
        self.assertFalse(any(method != 'GET' and '/files/' in path for path, method in allowed))
        for method, path in [('DELETE', '/v1/vaults/' + 'a'*26 + '/items/' + 'b'*26),
                             ('PUT', '/v1/vaults/' + 'a'*26 + '/items/' + 'b'*26 + '/extra'),
                             ('PATCH', '/v1/vaults/' + 'a'*26 + '/items/' + 'b'*26),
                             ('POST', '/v1/vaults/' + 'a'*26 + '/items/' + 'b'*26),
                             ('GET', '/v1/vaults/' + 'a'*26 + '/items/' + 'b'*26 + '/extra'),
                             ('GET', '/v1/vaults/' + 'a'*26 + '/items/' + 'b'*26 + '/')]:
            self.assertFalse(any((match == method and
                                  (route_path == path if route_path == '/v1/vaults'
                                   else re.fullmatch(route_path, path)))
                                 for route_path, match in allowed))

    def test_chart_ports_and_rollout(self):
        path = pathlib.Path(os.environ['FILTER_RENDERED_HELM'])
        resources = {r['kind']: r for r in yaml.safe_load_all(path.read_text())
                     if r and r['metadata']['name'] == 'onepassword-connect'}
        deployment = resources['Deployment']['spec']
        pod = deployment['template']
        service = resources['Service']['spec']
        connects = {c['name']: c for c in pod['spec']['containers']}
        self.assertEqual(
            deployment['strategy'],
            {'type': 'RollingUpdate', 'rollingUpdate': {'maxSurge': 0, 'maxUnavailable': 1}},
        )
        self.assertEqual(service['selector'], {'app': 'onepassword-connect'})
        ports = {port['name']: port for port in service['ports']}
        self.assertEqual(ports['connect-api-https']['port'], 8443)
        self.assertEqual(ports['connect-api-https']['targetPort'], 8443)
        self.assertEqual(connects['envoy']['ports'][0]['containerPort'], 8443)
        self.assertEqual(connects['envoy']['readinessProbe']['tcpSocket']['port'], 'filter-https')
        self.assertEqual(connects['connect-api']['readinessProbe']['httpGet']['port'], 9443)
        self.assertEqual(
            next(env['value'] for env in connects['connect-api']['env'] if env['name'] == 'OP_HTTPS_PORT'),
            '9443',
        )
        policy = yaml.safe_load((APP / 'networkpolicy.yaml').read_text())
        for key, value in policy['spec']['endpointSelector']['matchLabels'].items():
            self.assertEqual(pod['metadata']['labels'].get(key), value)

    def test_network_only_allows_filter(self):
        policy = yaml.safe_load((APP / 'networkpolicy.yaml').read_text())
        ports = [p['port'] for rule in policy['spec']['ingress']
                 for group in rule['toPorts'] for p in group['ports']]
        self.assertEqual(ports, ['8443'])

    def test_lumose_has_separate_connect_identity_and_no_replace_route(self):
        lumose = APP.parents[1] / 'onepassword-connect-lumose/app'
        name = 'onepassword-connect-lumose'
        release = yaml.safe_load((lumose / 'helmrelease.yaml').read_text())
        values = release['spec']['values']['connect']
        self.assertEqual(values['applicationName'], name)
        self.assertEqual(values['credentialsName'], f'{name}-credentials')
        self.assertEqual(values['tls']['secret'], f'{name}-tls')
        certificate = list(yaml.safe_load_all((lumose.parent / 'tls/certificates.yaml').read_text()))[1]
        self.assertEqual(certificate['spec']['dnsNames'], [name])
        self.assertEqual(certificate['spec']['secretName'], f'{name}-tls')

        config = yaml.safe_load((lumose / 'envoy-config.yaml').read_text())
        expected = yaml.safe_load(self.config['data']['envoy.yaml']
                                  .replace('stat_prefix: ai_access', 'stat_prefix: lumose')
                                  .replace('service_name: open-connector-homelab0',
                                           'service_name: open-connector-lumose')
                                  .replace('sni: onepassword-connect', f'sni: {name}')
                                  .replace('exact: onepassword-connect}', f'exact: {name}}}'))
        expected['layered_runtime']['layers'][0]['static_layer']['re2.max_program_size.error_level'] = 150
        listener = expected['static_resources']['listeners'][0]
        manager = listener['filter_chains'][0]['filters'][0]['typed_config']
        routes = manager['route_config']['virtual_hosts'][0]['routes']
        routes[:] = [route for route in routes if route['name'] != 'get_item_file']
        routes = expected['static_resources']['listeners'][0]['filter_chains'][0]['filters'][0][
            'typed_config']['route_config']['virtual_hosts'][0]['routes']
        routes[:] = [route for route in routes if route['name'] != 'replace_item']
        self.assertEqual(yaml.safe_load(config['data']['envoy.yaml']), expected)
        policy = yaml.safe_load((lumose / 'networkpolicy.yaml').read_text())['spec']
        self.assertEqual(policy['endpointSelector']['matchLabels'], {'homelab0.org/connect': 'lumose'})
        self.assertEqual(policy['ingress'], [{
            'fromEndpoints': [{'matchLabels': {'app.kubernetes.io/name': 'open-connector'}}],
            'toPorts': [{'ports': [{'port': '8443', 'protocol': 'TCP'}]}],
        }])
        connector = APP.parents[1] / 'open-connector'
        flux = next(yaml.safe_load_all((connector / 'ks.yaml').read_text()))
        self.assertIn({'name': f'{name}-tls'}, flux['spec']['dependsOn'])
        deployment = yaml.safe_load((connector / 'app/deployment.yaml').read_text())
        volumes = deployment['spec']['template']['spec']['volumes']
        sources = next(volume['projected']['sources'] for volume in volumes
                       if volume['name'] == 'connect-certs')
        self.assertEqual([(source['secret']['name'], source['secret']['optional'])
                          for source in sources],
                         [('onepassword-connect-ai-access-tls', True), (f'{name}-tls', True)])

    def test_open_connector_proxy_requires_runtime_auth(self):
        connector = ROOT / 'kubernetes/apps/mcp/open-connector/app'
        deployment = yaml.safe_load((connector / 'deployment.yaml').read_text())
        container = deployment['spec']['template']['spec']['containers'][0]
        env = {entry['name']: entry.get('value') for entry in container['env']}
        self.assertNotIn('envFrom', container)
        self.assertNotIn('OOMOL_CONNECT_RUNTIME_TOKEN', env)
        self.assertEqual(env['OOMOL_CONNECT_ALLOWED_PROXIES'], '*')
        self.assertEqual(env['OOMOL_CONNECT_OAUTH_ENABLED'], 'true')
        self.assertEqual(env['OOMOL_CONNECT_OAUTH_AUTH_MODE'], 'mixed')
        self.assertEqual(env['OOMOL_CONNECT_OAUTH_ALLOW_DCR'], 'false')
        self.assertEqual(env['OOMOL_CONNECT_OAUTH_ALLOW_CIMD'], 'false')
        route = yaml.safe_load((connector.parent / 'ai-access-route/httproute.yaml').read_text())
        self.assertEqual(route['spec']['rules'][0]['matches'], [
            {'method': 'POST', 'path': {'type': 'Exact', 'value': '/v1/proxy/one_password'}},
        ])
        flux = next(
            entry for entry in yaml.safe_load_all((connector.parent / 'ks.yaml').read_text())
            if entry['metadata']['name'] == 'open-connector-ai-access-route'
        )
        self.assertEqual(
            {dependency['name'] for dependency in flux['spec']['dependsOn']},
            {'onepassword-connect-ai-access', 'open-connector', 'agentgateway'},
        )


    def test_open_connector_runtime_route_and_provider_egress(self):
        connector = ROOT / 'kubernetes/apps/mcp/open-connector/app'
        route = yaml.safe_load((connector / 'httproute-mcp.yaml').read_text())['spec']
        self.assertEqual(route['parentRefs'], [
            {'name': 'envoy-internal', 'namespace': 'network', 'sectionName': 'https'},
        ])
        self.assertEqual(route['hostnames'], ['open-connector-mcp.homelab0.org'])
        self.assertEqual(route['rules'], [{
            'matches': [{'method': 'POST', 'path': {'type': 'Exact', 'value': '/mcp'}}],
            'backendRefs': [{'name': 'open-connector', 'port': 3000}],
        }])

        config = yaml.safe_load((connector / 'deployment.yaml').read_text())
        container = config['spec']['template']['spec']['containers'][0]
        env = {entry['name']: entry.get('value') for entry in container['env']}
        self.assertEqual(env['OOMOL_CONNECT_ALLOWED_ACTIONS'], '*')
        self.assertNotEqual(env.get('OOMOL_CONNECT_ALLOW_PRIVATE_NETWORK'), 'true')

        policy = yaml.safe_load((connector / 'networkpolicy.yaml').read_text())['spec']
        gateway = {'matchLabels': {
            'io.kubernetes.pod.namespace': 'network',
            'gateway.envoyproxy.io/owning-gateway-name': 'envoy-internal',
        }}
        self.assertEqual(policy['ingress'], [
            {
                'fromEndpoints': [gateway],
                'toPorts': [{'ports': [{'port': '3000', 'protocol': 'TCP'}]}],
            },
            {
                'fromEndpoints': [{'matchLabels': {
                    'io.kubernetes.pod.namespace': 'mcp',
                    'app.kubernetes.io/name': 'open-flow',
                }}],
                'toPorts': [{'ports': [{'port': '3000', 'protocol': 'TCP'}]}],
            },
            # kagent's agents leave through one gateway. kagent looks up their tools.
            {
                'fromEndpoints': [
                    {'matchLabels': {
                        'io.kubernetes.pod.namespace': 'ate-system',
                        'app': 'atenet-egress',
                    }},
                    {'matchLabels': {
                        'io.kubernetes.pod.namespace': 'kagent',
                        'app.kubernetes.io/name': 'kagent',
                        'app.kubernetes.io/component': 'controller',
                    }},
                ],
                'toPorts': [{'ports': [{'port': '3000', 'protocol': 'TCP'}]}],
            },
            {
                'fromEndpoints': [{'matchLabels': {
                    'io.kubernetes.pod.namespace': 'mcp',
                    'app.kubernetes.io/name': 'open-flow-approval',
                }}],
                'toPorts': [{
                    'ports': [{'port': '3000', 'protocol': 'TCP'}],
                    'rules': {'http': [{'method': 'POST', 'path': '^/v1/actions/one_password[.]list_vaults$'}]},
                }],
            },
        ])
        self.assertIn({
            'toEntities': ['world'],
            'toPorts': [{'ports': [{'port': '443', 'protocol': 'TCP'}]}],
        }, policy['egress'])
        gateway_egress = [rule for rule in policy['egress'] if gateway in rule.get('toEndpoints', [])]
        self.assertEqual(gateway_egress, [{
            'toEndpoints': [gateway],
            'toPorts': [{
                'ports': [{'port': '10443', 'protocol': 'TCP'}],
                'serverNames': ['hindsight-api.homelab0.org', 'obsidian-mcp.homelab0.org'],
            }],
        }])


if __name__ == '__main__':
    unittest.main()
