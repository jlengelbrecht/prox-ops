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


def check_agent():
    docs = render(APPS / "kube-system/tetragon/app/helmrelease.yaml",
                  "TETRAGON_CHART", "https://helm.cilium.io")
    config = next(d["data"] for d in docs if "export-filename" in d.get("data", {}))
    pod = next(d for d in docs if d["kind"] == "DaemonSet")["spec"]["template"]["spec"]
    containers = {c["name"]: c for c in pod["containers"]}
    writer = Path(config["export-filename"])
    assert writer.name == "tetragon.log" and containers["export-stdout"]["args"] == [str(writer)]
    for name in ("tetragon", "export-stdout"):
        mounts = containers[name]["volumeMounts"]
        assert any(m["name"] == "export-logs" and m["mountPath"] == str(writer.parent) for m in mounts)
    assert config["export-file-perm"] == "600"
    assert 0 < int(config["export-rate-limit"]) <= 3000
    assert all(int(config[key]) > 0 for key in ("export-file-max-size-mb", "export-file-max-backups"))
    mask = json.loads(config["field-filters"])
    assert set(mask) == {"action", "fields"} and mask["action"] == "INCLUDE"
    assert set(mask["fields"].split(",")) == {
        "process.binary", "process.pod.namespace", "process.pod.name", "process.pod.workload",
        "process.pod.container.name", "policy_name", "action",
    }
    monitor = next(d for d in docs if d["kind"] == "ServiceMonitor" and d["metadata"]["name"] == "tetragon")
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
