"""Check Loki's complete pod ingress matrix without cluster access."""
import unittest
from pathlib import Path

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/observability/loki/app"
NAME = "app.kubernetes.io/name"
INSTANCE = "app.kubernetes.io/instance"
COMPONENT = "app.kubernetes.io/component"
NS = "io.kubernetes.pod.namespace"
SA = "io.cilium.k8s.policy.serviceaccount"
PROM = "kube-prometheus-stack-prometheus"


def peer(name, account, instance=None, component=None, namespace="observability"):
    labels = {NAME: name, NS: namespace, SA: account}
    if instance:
        labels[INSTANCE] = instance
    if component:
        labels[COMPONENT] = component
    return labels


def matches(selector, labels):
    if any(labels.get(k) != v for k, v in selector.get("matchLabels", {}).items()):
        return False
    return all(labels.get(e["key"]) in e["values"] for e in selector.get("matchExpressions", []))


class LokiIngress(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policies = list(yaml.safe_load_all((APP / "ingress.yaml").read_text()))

    def test_ingress_only(self):
        self.assertIn("./ingress.yaml", yaml.safe_load((APP / "kustomization.yaml").read_text())["resources"])
        self.assertEqual(len(self.policies), 3)
        self.assertEqual(len({p["metadata"]["name"] for p in self.policies}), 3)
        for policy in self.policies:
            self.assertEqual(policy["kind"], "CiliumNetworkPolicy")
            self.assertEqual(policy["metadata"]["namespace"], "observability")
            self.assertEqual(set(policy["spec"]), {"endpointSelector", "ingress"})
            selectors = [policy["spec"]["endpointSelector"]]
            for rule in policy["spec"]["ingress"]:
                self.assertEqual(set(rule), {"fromEndpoints", "toPorts"})
                for source in rule["fromEndpoints"]:
                    self.assertTrue({NS, SA} <= source["matchLabels"].keys())
                    selectors.append(source)
                for group in rule["toPorts"]:
                    self.assertEqual(set(group), {"ports"})
                    for port in group["ports"]:
                        self.assertEqual(set(port), {"port", "protocol"})
            for selector in selectors:
                self.assertTrue(set(selector) <= {"matchLabels", "matchExpressions"})
                for expr in selector.get("matchExpressions", []):
                    self.assertEqual(expr["operator"], "In")

    def test_access(self):
        backend = peer("loki", "loki", "loki", "single-binary")
        prom = peer("prometheus", PROM, PROM)
        canary = peer("loki", "loki-canary", "loki", "canary")
        http = [
            peer("alloy", "alloy", "alloy"),
            peer("alloy", "alloy-audit", "alloy-audit"),
            peer("grafana", "kube-prometheus-stack-grafana", "kube-prometheus-stack"),
            peer("grafana-upgrade-rehearsal", "default"),
            prom, canary, backend,
            *(peer(f"wazuh-{kind}-reader", "default", namespace="siem")
              for kind in ("audit", "identity", "krt")),
        ]
        denied = [
            peer("loki-ingress-check", "default"),
            peer("wazuh-core", "default", namespace="siem"),
            peer("alloy", "alloy", "alloy-audit"),
            peer("grafana", "kube-prometheus-stack-grafana", "other"),
            *({**p, NS: "default"} for p in http),
            *({**p, SA: "other"} for p in http),
            *({**p, NAME: "other"} for p in http),
        ]
        for component in ("single-binary", "canary", "memcached-chunks-cache", "memcached-results-cache"):
            destination = {NAME: "loki", INSTANCE: "loki", COMPONENT: component}
            selectors = [p["spec"] for p in self.policies]
            chosen = [s for s in selectors if matches(s["endpointSelector"], destination)]
            self.assertEqual(len(chosen), 1, component)
            for key in destination:
                self.assertFalse(any(matches(s["endpointSelector"], {**destination, key: "other"})
                                     for s in selectors))
            for client in http + denied:
                actual = {(int(port["port"]), port["protocol"])
                          for rule in chosen[0]["ingress"]
                          if any(matches(src, client) for src in rule["fromEndpoints"])
                          for group in rule["toPorts"] for port in group["ports"]}
                expected = set()
                if component == "single-binary" and client in http:
                    expected.add((3100, "TCP"))
                    if client == backend:
                        expected.update({(9095, "TCP"), (9096, "TCP"), (7946, "TCP"), (7946, "UDP")})
                elif component == "canary" and client == prom:
                    expected.add((3500, "TCP"))
                elif component.startswith("memcached"):
                    if client == backend:
                        expected.add((11211, "TCP"))
                    if client == prom:
                        expected.add((9150, "TCP"))
                self.assertEqual(actual, expected, (component, client))
