"""Render the Flux values and exercise the actual PrometheusRule offline."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import yaml

HERE = Path(__file__).resolve().parent
APPS = HERE.parents[1] / "kubernetes/apps"
STACK = APPS / "observability/kube-prometheus-stack/app"


def render(path, archive, repo):
    hr = yaml.safe_load(path.read_text())
    chart = hr["spec"]["chart"]["spec"]
    version = chart["version"]
    source = [os.environ[archive]] if archive in os.environ else [
        chart["chart"], "--version", version, "--repo", repo
    ]
    actual = subprocess.check_output(["helm", "show", "chart", *source], text=True)
    meta = yaml.safe_load(actual)
    assert (meta["name"], meta["version"]) == (chart["chart"], version)
    output = subprocess.check_output(
        ["helm", "template", hr["metadata"]["name"], *source,
         "-n", hr["metadata"]["namespace"], "-f", "-"],
        input=json.dumps(hr["spec"]["values"]), text=True,
    )
    return [item for item in yaml.safe_load_all(output) if item]


def check_export_budget(config):
    # Tetragon refills the bucket over one minute. Replay rounded
    # one-minute rates (successful and failed exports plus drops) at even spacing within
    # each sample. This cannot model sub-scrape bursts or downstream loss.
    samples = (
        (4, 4, 11, 16, 137, 162, 173, 161, 8, 4),
        (4, 4, 5, 21, 124, 172, 166, 163, 18, 4),
        (5, 7, 5, 15, 132, 175, 171, 160, 11, 4),
    )

    def loss(limit, rates):
        tokens = limit
        dropped = 0
        for rate in rates:
            for _ in range(60):
                tokens = min(limit, tokens + limit / 60)
                dropped += max(0, rate - tokens)
                tokens = max(0, tokens - rate)
        return dropped

    budget = int(config["export-rate-limit"])
    assert 0 < budget <= 12000
    for rates in samples:
        assert loss(3000, rates) > 0
        assert loss(budget, rates) == 0
    assert loss(budget, [500] * 3) > 0
    assert int(config["export-file-max-size-mb"]) == 10
    assert int(config["export-file-max-backups"]) == 5
    allowed = json.loads(config["export-allowlist"])["event_set"]
    assert set(allowed) == {"PROCESS_EXEC", "PROCESS_EXIT", "PROCESS_KPROBE",
                            "PROCESS_UPROBE", "PROCESS_TRACEPOINT", "PROCESS_LSM"}
    denied = [json.loads(line) for line in config["export-denylist"].splitlines() if line.strip()]
    assert denied == [{"health_check": True}, {"namespace": ["", "cilium", "kube-system"]}]


def check_agent():
    release = APPS / "kube-system/tetragon/app/helmrelease.yaml"
    docs = render(release, "TETRAGON_CHART", "https://helm.cilium.io")
    config = next(d["data"] for d in docs if "export-filename" in d.get("data", {}))
    pod = next(d for d in docs if d["kind"] == "DaemonSet")["spec"]["template"]["spec"]
    containers = {c["name"]: c for c in pod["containers"]}
    version = yaml.safe_load(release.read_text())["spec"]["chart"]["spec"]["version"]
    operator = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "tetragon-operator")
    operator_pod = operator["spec"]["template"]["spec"]
    agent = containers["tetragon"]
    assert agent["image"] == f"quay.io/cilium/tetragon:v{version}"
    assert next(c for c in operator_pod["containers"] if c["name"] == "tetragon-operator")["image"] == (
        f"quay.io/cilium/tetragon-operator:v{version}"
    )
    assert {d["metadata"]["name"] for d in docs if d["kind"] == "DaemonSet"} == {"tetragon"}
    assert agent["securityContext"]["privileged"] is False
    assert agent["securityContext"]["allowPrivilegeEscalation"] is False
    assert agent["resources"]["requests"]["memory"] == "512Mi"
    assert agent["resources"]["limits"]["memory"] == "1Gi"
    startup = agent["startupProbe"]
    assert startup["grpc"] == {"service": "startup", "port": 6789}
    assert startup["failureThreshold"] * startup["periodSeconds"] == 120
    assert config["enable-policy-filter"] == config["enable-k8s-api"] == "true"
    assert config["server-address"] == "localhost:54321"
    writer = Path(config["export-filename"])
    assert str(writer.parent) == "/var/run/cilium/tetragon"
    assert any(v["name"] == "export-logs" and v["hostPath"]["path"] == str(writer.parent)
               for v in pod["volumes"])
    assert writer.name == "tetragon.log" and containers["export-stdout"]["args"] == [str(writer)]
    for name in ("tetragon", "export-stdout"):
        mounts = containers[name]["volumeMounts"]
        assert any(m["name"] == "export-logs" and m["mountPath"] == str(writer.parent) for m in mounts)
    assert config["export-file-perm"] == "600"
    check_export_budget(config)
    mask = json.loads(config["field-filters"])
    assert set(mask) == {"action", "fields"} and mask["action"] == "INCLUDE"
    assert set(mask["fields"].split(",")) == {
        "process.binary", "process.pod.namespace", "process.pod.name", "process.pod.workload",
        "process.pod.container.name", "policy_name", "action",
    }
    monitor = next(d for d in docs if d["kind"] == "ServiceMonitor" and d["metadata"]["name"] == "tetragon")
    service = next(d for d in docs if d["kind"] == "Service" and d["metadata"]["name"] == "tetragon")
    assert monitor["spec"]["selector"]["matchLabels"].items() <= service["metadata"]["labels"].items()
    selector = service["spec"]["selector"]
    assert selector["app.kubernetes.io/component"] == "agent"
    assert selector["app.kubernetes.io/name"] == selector["app.kubernetes.io/instance"] == "tetragon"
    assert not ({"helm.sh/chart", "app.kubernetes.io/version"} & selector.keys())
    for kind, matches in (("DaemonSet", True), ("Deployment", False)):
        labels = next(d for d in docs if d["kind"] == kind)["spec"]["template"]["metadata"]["labels"]
        assert (selector.items() <= labels.items()) == matches
    endpoint = monitor["spec"]["endpoints"][0]
    assert endpoint["honorLabels"] and any(r["targetLabel"] == "node" for r in endpoint["relabelings"])
    print("Shared path, rotation, field allowlist and scrape labels OK", writer, flush=True)


def check_rules():
    docs = render(STACK / "helmrelease.yaml", "KPS_CHART", "https://prometheus-community.github.io/helm-charts")
    spec = next(d for d in docs if d["kind"] == "Prometheus")["spec"]
    for key in ("ruleSelector", "ruleNamespaceSelector", "serviceMonitorSelector", "serviceMonitorNamespaceSelector"):
        assert spec[key] == {}, key
    assert not spec.get("overrideHonorLabels")
    rendered = subprocess.check_output(["kustomize", "build", STACK], text=True)
    rules = next(d for d in yaml.safe_load_all(rendered) if d and d["metadata"]["name"] == "tetragon-security-alerts")
    assert rules["kind"] == "PrometheusRule" and rules["metadata"]["namespace"] == "observability"
    dashboard = yaml.safe_load((STACK / "dashboards/security-dashboard.yaml").read_text())
    panels = json.loads(dashboard["data"]["security-monitoring.json"])["panels"]
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "rules.yml").write_text(yaml.safe_dump(rules["spec"]))
        shutil.copy(HERE / "fixtures.yaml", work)
        subprocess.run(["promtool", "check", "rules", "rules.yml"], cwd=work, check=True)
        subprocess.run(["promtool", "test", "rules", "fixtures.yaml"], cwd=work, check=True)
        for panel in panels:
            for target in panel["targets"]:
                subprocess.run(["promtool", "--experimental", "promql", "format", target["expr"]],
                               stdout=subprocess.DEVNULL, check=True)


if __name__ == "__main__":
    check_agent()
    check_rules()
