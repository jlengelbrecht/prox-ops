"""Verify the rendered internal route, TLS, network boundary and Authentik grants."""
import subprocess
import unittest
from pathlib import Path

import yaml

APPS = Path(__file__).resolve().parents[2] / "kubernetes/apps"
HOST = "wazuh.homelab0.org"
NAME = "wazuh-dashboard"


def render(path):
    raw = subprocess.check_output(["kustomize", "build", APPS / path])
    return {(o["kind"], o["metadata"]["name"]): o for o in yaml.safe_load_all(raw)}


class BlueprintLoader(yaml.SafeLoader):
    pass


def tagged(loader, tag, node):
    value = (loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
             else loader.construct_scalar(node))
    return tag, value


BlueprintLoader.add_multi_constructor("!", tagged)


class Dashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.access = render("siem/dashboard/app")
        cls.core = render("siem/wazuh/app")
        cls.auth = render("security/authentik/app")

    def test_lan_only_and_fail_closed(self):
        route = self.access["HTTPRoute", NAME]
        self.assertEqual(route["metadata"]["annotations"]["external-dns.alpha.kubernetes.io/hostname"], HOST)
        self.assertEqual(route["spec"]["hostnames"], [HOST])
        self.assertEqual(route["spec"]["parentRefs"], [
            {"name": "envoy-internal", "namespace": "network", "sectionName": "https"}])
        deny, callback, ui = route["spec"]["rules"]
        self.assertNotIn("backendRefs", deny)
        self.assertEqual(deny["matches"], [
            {"path": {"type": "PathPrefix", "value": path},
             "headers": [{"name": "Authorization", "type": "RegularExpression", "value": ".+"}]}
            for path in ("/outpost.goauthentik.io/", "/")])
        ref = deny["filters"][0]["extensionRef"]
        self.assertEqual(self.access[ref["kind"], ref["name"]]["spec"]["directResponse"]["statusCode"], 403)
        self.assertEqual(callback["matches"], [
            {"path": {"type": "PathPrefix", "value": "/outpost.goauthentik.io/"}}])
        auth_backend = [{"name": "authentik-server", "namespace": "security", "port": 80}]
        self.assertEqual(callback["backendRefs"], auth_backend)
        self.assertEqual(ui["backendRefs"], [{"name": NAME, "port": 5601}])
        policy = self.access["SecurityPolicy", NAME]["spec"]
        self.assertEqual(policy["targetRefs"], [{"group": "gateway.networking.k8s.io",
                         "kind": "HTTPRoute", "name": NAME, "sectionName": ui["name"]}])
        self.assertIs(policy["extAuth"]["failOpen"], False)
        self.assertEqual(policy["extAuth"]["http"]["backendRefs"], auth_backend)
        self.assertEqual(policy["extAuth"]["http"]["path"], "/outpost.goauthentik.io/auth/envoy")
        grant = self.auth["ReferenceGrant", "allow-siem-namespace-extauth"]["spec"]
        self.assertEqual(grant["to"], [{"group": "", "kind": "Service", "name": "authentik-server"}])
        self.assertCountEqual(grant["from"], [{"group": group, "kind": kind, "namespace": "siem"}
            for group, kind in (("gateway.envoyproxy.io", "SecurityPolicy"),
                                ("gateway.networking.k8s.io", "HTTPRoute"))])

    def test_only_dashboard_port_and_verified_tls(self):
        policy = self.access["NetworkPolicy", NAME]["spec"]
        service = self.access["Service", NAME]["spec"]
        self.assertEqual(service.get("type", "ClusterIP"), "ClusterIP")
        self.assertEqual(service["selector"], {"app.kubernetes.io/name": "wazuh-core"})
        self.assertEqual(service["ports"], [
            {"name": "https", "port": 5601, "targetPort": 5601, "protocol": "TCP"}])
        self.assertEqual(policy["podSelector"], {"matchLabels": service["selector"]})
        self.assertEqual(policy["policyTypes"], ["Ingress"])
        self.assertEqual(policy["ingress"], [{
            "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "network"}},
                      "podSelector": {"matchLabels": {"gateway.envoyproxy.io/owning-gateway-name": "envoy-internal"}}}],
            "ports": [{"port": 5601, "protocol": "TCP"}]}])
        tls = self.access["BackendTLSPolicy", NAME]["spec"]
        cert = self.core["Certificate", "wazuh-core-dashboard"]["spec"]
        self.assertEqual(tls["targetRefs"], [{"group": "", "kind": "Service", "name": NAME}])
        self.assertEqual(tls["validation"]["caCertificateRefs"], [
            {"group": "", "kind": "Secret", "name": cert["secretName"]}])
        self.assertEqual(tls["validation"]["hostname"], "wazuh-dashboard.siem.svc")
        self.assertIn(tls["validation"]["hostname"], cert["dnsNames"])
        cfg = next(o["data"] for (k, _), o in self.core.items() if k == "ConfigMap" and "opensearch.yml" in o["data"])
        dashboard = yaml.safe_load(cfg["opensearch_dashboards.yml"])
        self.assertEqual(dashboard["server.host"], "0.0.0.0")
        self.assertTrue(dashboard["server.ssl.enabled"])
        self.assertEqual(yaml.safe_load(cfg["opensearch.yml"])["network.host"], "127.0.0.1")
        self.assertEqual(yaml.safe_load(cfg["api.yml"])["host"], ["127.0.0.1"])

    def test_admin_only_outpost(self):
        data = next(o["data"] for (k, _), o in self.auth.items()
                    if k == "ConfigMap" and "providers-proxy.yaml" in o.get("data", {}))

        def entries(key):
            return yaml.load(data[key + ".yaml"], Loader=BlueprintLoader)["entries"]

        provider = next(e["attrs"] for e in entries("providers-proxy") if e.get("id") == "proxy-wazuh")
        self.assertEqual(provider["external_host"], "https://" + HOST)
        self.assertEqual(provider["mode"], "forward_single")
        self.assertFalse(provider["intercept_header_auth"])
        ref = ("Find", ["authentik_providers_proxy.proxyprovider", ["name", "Wazuh"]])
        outpost = next(e["attrs"] for e in entries("outposts") if e.get("id") == "outpost-embedded")
        for branch in outpost["providers"][1][1:]:
            self.assertEqual(branch.count(ref), 1)
        apps = entries("applications")
        app = next(e["attrs"] for e in apps if e.get("id") == "app-wazuh")
        self.assertEqual(app["provider"], ref)
        self.assertEqual(app["policy_engine_mode"], "all")
        target = ("Find", ["authentik_core.application", ["slug", "wazuh"]])
        bindings = [e["attrs"] for e in apps if e.get("identifiers", {}).get("target") == target]
        self.assertCountEqual(bindings, [
            {"group": ("Find", ["authentik_core.group", ["name", "authentik Admins"]]), "enabled": True},
            {"policy": ("KeyOf", "policy-deny-ungranted-ai-browser-test"), "enabled": True}])

        blueprint = self.auth["ConfigMap", "authentik-wazuh"]["data"]["wazuh-saml.yaml"]
        entries_sso = yaml.load(blueprint, Loader=BlueprintLoader)["entries"]
        sso = {e["id"]: e["attrs"] for e in entries_sso if e.get("id") and "attrs" in e}
        self.assertEqual(sso["app-wazuh-sso"]["policy_engine_mode"], "all")
        self.assertEqual(sso["app-wazuh-sso"]["provider"], ("KeyOf", "provider-wazuh-sso"))
        saml_target = ("Find", ["authentik_core.application", ["slug", "wazuh-sso"]])
        self.assertCountEqual([e["attrs"] for e in entries_sso
                               if e.get("identifiers", {}).get("target") == saml_target], [
            {"group": ("Find", ["authentik_core.group", ["name", "authentik Admins"]]), "enabled": True},
            {"policy": ("Find", ["authentik_policies_expression.expressionpolicy",
                                 ["name", "deny-ungranted-ai-browser-test"]]), "enabled": True}])
        saml = sso["provider-wazuh-sso"]
        self.assertEqual(saml["audience"], "https://" + HOST + "/")
        self.assertEqual(saml["acs_url"], saml["audience"] + "_opendistro/_security/saml/acs")
        self.assertEqual(saml["signing_kp"], ("KeyOf", "wazuh-signer"))
        self.assertEqual(sso["wazuh-signer"]["key_data"], ("Env", "WAZUH_SAML_KEY"))
        self.assertEqual(sso["wazuh-signer"]["certificate_data"], ("Env", "WAZUH_SAML_CERT"))
        self.assertTrue(saml["sign_response"] and saml["sign_assertion"])
        self.assertEqual(saml["name_id_mapping"], ("KeyOf", "wazuh-subject"))
        self.assertEqual(saml["property_mappings"], [("KeyOf", "wazuh-roles")])
        self.assertEqual(sso["wazuh-roles"]["saml_name"], "Roles")

    def test_signing_key_stays_with_authentik_worker(self):
        release = self.auth["HelmRelease", "authentik"]["spec"]["values"]
        cert = self.auth["Certificate", "authentik-wazuh-signing"]["spec"]
        secret = cert["secretName"]
        self.assertEqual(cert["usages"], ["digital signature"])
        self.assertEqual(cert["privateKey"]["rotationPolicy"], "Always")
        self.assertIn("authentik-wazuh", release["blueprints"]["configMaps"])
        worker = release["worker"]
        env = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in worker["env"] if "valueFrom" in e}
        for name, key in (("WAZUH_SAML_KEY", "tls.key"), ("WAZUH_SAML_CERT", "tls.crt")):
            self.assertEqual(env[name], {"name": secret, "key": key, "optional": True})
        self.assertIn(secret, worker["deploymentAnnotations"]["secret.reloader.stakater.com/reload"].split(","))
        self.assertNotIn(secret, str(release["server"]))
        self.assertNotIn(secret, str(release["global"]))
        self.assertNotIn(secret, str(self.core))

    def test_saml_and_local_recovery(self):
        config = next(o["data"] for (k, _), o in self.core.items() if k == "ConfigMap" and "opensearch.yml" in o["data"])
        ui = yaml.safe_load(config["opensearch_dashboards.yml"])
        self.assertTrue(ui["opensearch_security.auth.multiple_auth_enabled"])
        self.assertCountEqual(ui["opensearch_security.auth.type"], ["basicauth", "saml"])
        blueprint = self.auth["ConfigMap", "authentik-wazuh"]["data"]["wazuh-saml.yaml"]
        entries = yaml.load(blueprint, Loader=BlueprintLoader)["entries"]
        provider = next(e["attrs"] for e in entries if e.get("id") == "provider-wazuh-sso")
        self.assertEqual(ui["server.xsrf.allowlist"], [provider["acs_url"].removeprefix("https://" + HOST)])
        settings = yaml.safe_load(config["saml.yml"])["http_authenticator"]["config"]
        self.assertEqual(settings["sp"]["entity_id"], provider["audience"])
        self.assertFalse(settings["sp"]["forceAuthn"])
        self.assertEqual(settings["idp"]["entity_id"], provider["issuer_override"])
        store = self.core["SecretStore", "wazuh-idp"]["spec"]["provider"]["webhook"]
        self.assertEqual(store["url"], settings["idp"]["entity_id"])
        self.assertNotIn("exchange_key", settings)
        mapping = next(e["attrs"] for e in entries if e.get("id") == "wazuh-roles")
        self.assertEqual(settings["roles_key"], mapping["saml_name"])
        for source in (mapping["expression"], config["manager-rbac.py"], config["SecuritySync.java"]):
            self.assertIn("wazuh-sso-operators", source)
