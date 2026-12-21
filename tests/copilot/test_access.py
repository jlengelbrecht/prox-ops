"""The only network path to the console must pass through the internal browser gate."""
from pathlib import Path
import subprocess
import unittest

import yaml

APPS = Path(__file__).resolve().parents[2] / "kubernetes/apps"
PILOT = APPS / "siem/copilot"
HOST = "copilot.homelab0.org"


class Loader(yaml.SafeLoader):
    pass


def tagged(loader, tag, node):
    if isinstance(node, yaml.SequenceNode):
        return tag, loader.construct_sequence(node)
    return tag, loader.construct_scalar(node)


Loader.add_multi_constructor("!", tagged)


class Access(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rendered = subprocess.check_output(["kustomize", "build", PILOT / "access"])
        cls.docs = {(doc["kind"], doc["metadata"]["name"]): doc
                    for doc in yaml.safe_load_all(rendered)}

    def test_gateway_omits_callback_queries(self):
        rendered = subprocess.check_output([
            "kustomize", "build", APPS / "network/envoy-gateway-config/app"])
        proxy, = [doc for doc in yaml.safe_load_all(rendered) if doc["kind"] == "EnvoyProxy"]
        log = proxy["spec"]["telemetry"]["accessLog"]
        self.assertFalse(log.get("disable"))
        setting, = log["settings"]
        self.assertEqual(setting["sinks"], [{"type": "File", "file": {"path": "/dev/stdout"}}])
        self.assertEqual(setting["format"]["type"], "JSON")
        fields = setting["format"]["json"]
        self.assertEqual(fields["x-envoy-origin-path"],
                         "%REQ_WITHOUT_QUERY(X-ENVOY-ORIGINAL-PATH?:PATH)%")
        self.assertTrue({"method", "response_code", "duration", "route_name"} <= fields.keys())
        for value in fields.values():
            self.assertNotRegex(value.upper(), r"%REQ\([^)]*(?:PATH|FORWARDED-URI|REFERER)")

    def test_internal_route(self):
        ks = yaml.safe_load((PILOT / "access-ks.yaml").read_text())
        self.assertIn(ks, list(yaml.safe_load_all(subprocess.check_output(
            ["kustomize", "build", PILOT.parent]))))
        self.assertEqual({d["name"] for d in ks["spec"]["dependsOn"]},
                         {"authentik", "soc-copilot-pilot"})
        for doc in self.docs.values():
            self.assertEqual(doc["metadata"]["namespace"], "soc-pilot")
        routes = [d["spec"] for (k, _), d in self.docs.items() if k == "HTTPRoute"]
        self.assertEqual(len(routes), 1)
        route, = routes
        self.assertEqual(route["hostnames"], [HOST])
        self.assertEqual(route["parentRefs"], [
            {"name": "envoy-internal", "namespace": "network", "sectionName": "https"}])
        rule, = route["rules"]
        self.assertEqual(rule["backendRefs"], [{"name": "copilot-access", "port": 8080}])
        spec = self.docs["Deployment", "copilot-access"]["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertTrue(spec["securityContext"]["runAsNonRoot"])
        self.assertFalse(spec["containers"][0].get("envFrom"))
        for service, port in [("copilot-access", 8080), ("copilot-web", 8081)]:
            s = self.docs["Service", service]["spec"]
            self.assertEqual(s.get("type", "ClusterIP"), "ClusterIP")
            self.assertEqual(s["ports"], [{"name": "http", "port": port, "targetPort": port}])

    def test_console_excluded_from_public_gateway(self):
        public = APPS / "network"
        dns = yaml.safe_load((public / "cloudflare-dns/app/helmrelease.yaml").read_text())
        values = dns["spec"]["values"]
        self.assertEqual([arg for arg in values["extraArgs"] if arg.startswith("--gateway-name")],
                         ["--gateway-name=envoy-external"])
        self.assertCountEqual(values["sources"], ["crd", "gateway-httproute"])
        tunnel = yaml.safe_load((public / "cloudflare-tunnel/app/helmrelease.yaml").read_text())
        config = tunnel["spec"]["values"]["configMaps"]["config"]["data"]["config.yaml"]
        rules = yaml.safe_load(config.replace("${SECRET_DOMAIN}", HOST.split(".", 1)[1]))["ingress"]
        self.assertEqual(rules[-1], {"service": "http_status:404"})
        for rule in rules[:-1]:
            pattern = rule.get("hostname", "*").lower().rstrip(".")
            self.assertNotEqual(pattern, HOST)
            self.assertNotEqual(pattern, "*")
            if pattern.startswith("*."):
                self.assertFalse(HOST.endswith(pattern[1:]))
            self.assertNotIn("copilot", rule["service"].lower())

    def test_access_policy(self):
        web = self.docs["NetworkPolicy", "copilot-web"]["spec"]
        access = self.docs["NetworkPolicy", "copilot-access"]["spec"]
        self.assertEqual(web["policyTypes"], ["Ingress"])
        self.assertNotIn("egress", web)
        self.assertEqual(web["podSelector"]["matchLabels"], {"app.kubernetes.io/name": "copilot-pilot"})
        self.assertEqual(access["podSelector"]["matchLabels"], {"app.kubernetes.io/name": "copilot-access"})
        self.assertEqual(web["ingress"], [{"from": [{"podSelector": access["podSelector"]}],
                                           "ports": [{"port": 8081, "protocol": "TCP"}]}])
        ingress, = access["ingress"]
        self.assertEqual(ingress["ports"], [{"port": 8080, "protocol": "TCP"}])
        self.assertEqual(ingress["from"], [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "network"}},
            "podSelector": {"matchLabels": {"gateway.envoyproxy.io/owning-gateway-name": "envoy-internal"}}}])
        app, auth, dns = access["egress"]
        self.assertEqual(app["to"], [{"podSelector": web["podSelector"]}])
        self.assertEqual(app["ports"], web["ingress"][0]["ports"])
        self.assertEqual(auth["ports"], [{"protocol": "TCP", "port": 9000}])
        self.assertEqual(dns["ports"], [{"protocol": p, "port": 53} for p in ("UDP", "TCP")])
        for rule, namespace, key, value in [(auth, "security", "app.kubernetes.io/instance", "authentik"),
                                            (dns, "kube-system", "k8s-app", "kube-dns")]:
            peer, = rule["to"]
            self.assertEqual(peer["namespaceSelector"]["matchLabels"],
                             {"kubernetes.io/metadata.name": namespace})
            self.assertEqual(peer["podSelector"]["matchLabels"][key], value)

    def test_admin_only(self):
        raw = (APPS / "security/authentik/app/configmap-blueprints.yaml").read_text()
        data = yaml.safe_load(raw)["data"]

        def entries(key):
            return yaml.load(data[key + ".yaml"], Loader=Loader)["entries"]

        provider, = [e["attrs"] for e in entries("providers-proxy") if e.get("id") == "proxy-copilot"]
        self.assertEqual(provider["mode"], "forward_single")
        self.assertEqual(provider["external_host"], "https://" + HOST)
        self.assertFalse(provider["intercept_header_auth"])
        ref = ("Find", ["authentik_providers_proxy.proxyprovider", ["name", "CoPilot"]])
        outpost, = [e["attrs"] for e in entries("outposts") if e.get("id") == "outpost-embedded"]
        for branch in outpost["providers"][1][1:]:
            self.assertEqual(branch.count(ref), 1)
        apps = entries("applications")
        dependency, = [e for e in apps if e.get("id") == "ensure-copilot-proxy"]
        self.assertEqual(dependency["model"], "authentik_blueprints.metaapplyblueprint")
        self.assertEqual(dependency["conditions"], [("If", [ref, False, True])])
        self.assertEqual(dependency["attrs"], {
            "identifiers": {"name": "Proxy Providers"}, "required": True})
        application, = [e for e in apps if e.get("id") == "app-copilot"]
        self.assertLess(apps.index(dependency), apps.index(application))
        app = application["attrs"]
        self.assertEqual(app["slug"], "copilot")
        self.assertEqual(app["provider"], ref)
        self.assertEqual(app["policy_engine_mode"], "all")
        target = ("Find", ["authentik_core.application", ["slug", "copilot"]])
        self.assertCountEqual([e["attrs"] for e in apps if e.get("identifiers", {}).get("target") == target], [
            {"group": ("Find", ["authentik_core.group", ["name", "authentik Admins"]]), "enabled": True},
            {"policy": ("KeyOf", "policy-deny-ungranted-ai-browser-test"), "enabled": True}])
