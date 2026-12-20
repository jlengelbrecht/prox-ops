"""Run the rendered Prometheus rules and Alertmanager route tree with synthetic data."""
from pathlib import Path
import subprocess
import tempfile

import yaml

import media_fixtures

STACK = Path(__file__).resolve().parents[3] / "kubernetes/apps/observability/kube-prometheus-stack/app"
ALERT = "TetragonSonarrSocketCoverageMissing"
POLICY = 'job="tetragon",policy="sonarr-runtime-socket"'
HOOK = POLICY + ',attach="security_socket_connect"'


def samples(fault=None):
    rows = []

    def add(series, values="1x25"):
        rows.append(dict(series=series, values=values))

    mode = "monitor" if fault == "monitor" else "enforce"
    controller = "other" if fault == "policy-selector" else "sonarr"
    if fault != "policy-missing":
        add(f'kube_tetragon_policy_info{{policy_namespace="media",policy="sonarr-runtime-socket",'
            f'policy_mode="{mode}",selector_name="sonarr",selector_instance="sonarr",'
            f'selector_controller="{controller}"}}')
    if fault == "duplicate":
        add('kube_tetragon_policy_info{policy_namespace="other",policy="sonarr-runtime-socket"}')
    # Move between two workers at minute 3. The old worker keeps its probe.
    add('kube_deployment_spec_replicas{namespace="media",deployment="sonarr"}')
    add('kube_deployment_status_replicas_available{namespace="media",deployment="sonarr"}')
    for node in ("old", "new"):
        problem = fault if node == "new" else None
        pod = f'namespace="media",pod="sonarr-abc123-{node}",uid="{node}"'
        running = "1x2 stale" if node == "old" else "_ _ _ 1x22"
        if problem != "inventory":
            if problem == "phase":
                add(f'kube_pod_container_status_running{{{pod},container="app"}}', running)
            else:
                add(f'kube_pod_status_phase{{{pod},phase="Running"}}', running)
            add(f'kube_pod_info{{{pod},node="{node}",host_network="false",'
                'created_by_kind="ReplicaSet",created_by_name="sonarr-abc123"}', running)
        instance = "other" if problem == "labels" else "sonarr"
        if problem != "labels-missing":
            add(f'kube_pod_labels{{{pod},label_app_kubernetes_io_name="sonarr",'
                f'label_app_kubernetes_io_instance="{instance}",label_app_kubernetes_io_controller="sonarr"}}', running)
        for c in ("app", "exportarr"):
            if problem != c:
                add(f'kube_pod_container_info{{{pod},container="{c}"}}', running)
        add(f'kube_node_status_condition{{node="{node}",condition="Ready",status="true"}}')
        add(f'up{{node="{node}",job="tetragon"}}', "0x25" if problem == "down" else "1x25")
        if problem == "control":
            add(f'kube_node_role{{node="{node}",role="control-plane"}}')
        amount = "0x25" if problem == "maps" else "1x25"
        if problem == "recovery":
            amount = "0x19 1x5"
        name = POLICY.replace('socket"', 'socket-preview"') if problem == "preview" else POLICY
        add(f'tetragon_tracingpolicy_kernel_memory_bytes{{{name},node="{node}",policy_namespace="media"}}', amount)
        # A foreign hook has identical labels even if the media hook is absent.
        if problem in ("foreign", "cluster"):
            suffix = ',policy_namespace="other"' if problem == "foreign" else ""
            add(f'tetragon_tracingpolicy_kernel_memory_bytes{{{POLICY},node="{node}"{suffix}}}')
        for kind in ("link", "prog"):
            if problem != kind:
                add(f'tetragon_missed_{kind}_probes_total{{{HOOK},node="{node}"}}', "0x25")
    return rows


def run():
    docs = yaml.safe_load_all(subprocess.check_output(["kustomize", "build", STACK]))
    rules = next(d["spec"] for d in docs if d and d["metadata"]["name"] == "tetragon-security-alerts")
    group = next(g for g in rules["groups"] if g["name"] == "sonarr-runtime-coverage")
    levels = {r["labels"]["severity"]: r for r in group["rules"] if r.get("alert") == ALERT}
    expected = []
    for severity in ("warning", "critical"):
        rule = levels[severity]
        labels = dict(namespace="media", component="tetragon", severity=severity)
        if severity == "critical":
            labels["pager"] = "true"
        expected.append(dict(exp_labels=labels, exp_annotations=rule["annotations"]))

    tests = []
    for fault in (None, "inventory", "maps", "link", "prog", "control", "app", "exportarr",
                  "down", "recovery", "preview", "phase", "monitor", "policy-selector",
                  "policy-missing", "labels", "labels-missing", "duplicate", "foreign", "cluster"):
        checks = []
        for minute, count in ((2, 0), (7, 0), (8, 1), (17, 1), (18, 2), (21, 2)):
            if fault in ("monitor", "policy-selector", "policy-missing", "duplicate"):
                count = int(minute >= 5) + int(minute >= 15)
            if fault in (None, "phase") or (fault == "recovery" and minute >= 20):
                count = 0
            checks.append(dict(eval_time=f"{minute}m", alertname=ALERT, exp_alerts=expected[:count]))
        tests.append(dict(name=f"reschedule / {fault}", interval="1m", input_series=samples(fault),
                          alert_rule_test=checks))
    tests.append(dict(name="scaled to zero", interval="1m", input_series=[
        dict(series=f'kube_deployment_{metric}{{namespace="media",deployment="sonarr"}}', values="0x20")
        for metric in ("spec_replicas", "status_replicas_available")
    ], alert_rule_test=[dict(eval_time="18m", alertname=ALERT, exp_alerts=[])]))
    inv = next(r for r in group["rules"] if r.get("alert") == "TetragonSonarrInventoryMissing")
    tests.append(dict(name="unknown inventory", interval="1m", input_series=[], alert_rule_test=[
        dict(alertname=inv["alert"], eval_time="4m", exp_alerts=[]),
        dict(alertname=inv["alert"], eval_time="6m", exp_alerts=[dict(
            exp_labels=dict(inv["labels"], namespace="media", deployment="sonarr"),
            exp_annotations=inv["annotations"])]),
    ]))
    inputs = samples("link")
    for row in inputs.copy():
        if 'uid="new"' in row["series"]:
            row["values"] = "_ _ _ 1x6 stale"
            inputs.append(dict(series=row["series"].replace("new", "third"), values="_ _ _ _ _ _ _ _ _ _ 1x12"))
    tests.append(dict(name="repeat move", interval="1m", input_series=inputs, alert_rule_test=[
        dict(alertname=ALERT, eval_time="18m", exp_alerts=expected)]))
    media_tests, media_expected = media_fixtures.cases(rules)
    tests.extend(media_tests)
    # Preserve the real routing and inhibition logic, replacing every destination with a sink.
    secret = yaml.safe_load((STACK / "alertmanager-externalsecret.yaml").read_text())
    config = secret["spec"]["target"]["template"]["data"]["alertmanager.yaml"]
    routes = yaml.safe_load(config.split("receivers:", 1)[0])
    names = {r["receiver"] for r in routes["route"]["routes"]}
    routes["receivers"] = [{"name": n} for n in sorted(names)]
    assert any(r["source_matchers"] == ['severity = "critical"']
               and r["target_matchers"] == ['severity = "warning"']
               and set(r["equal"]) == {"alertname", "namespace"} for r in routes["inhibit_rules"])
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        (work / "rules.yml").write_text(yaml.safe_dump(rules))
        (work / "fixtures.yml").write_text(yaml.safe_dump(dict(
            rule_files=["rules.yml"], evaluation_interval="1m", tests=tests)))
        subprocess.run(["promtool", "test", "rules", "fixtures.yml"], cwd=work, check=True)
        (work / "alertmanager.yml").write_text(yaml.safe_dump(routes))
        for alert, examples in ((ALERT, expected), (media_fixtures.ALERT, media_expected)):
            for example, receivers in zip(examples, ("discord", "pushover,discord"), strict=True):
                subprocess.run(["amtool", "config", "routes", "test", "--config.file=alertmanager.yml",
                                "--verify.receivers=" + receivers, "alertname=" + alert,
                                *(f"{k}={v}" for k, v in example["exp_labels"].items())],
                               cwd=work, check=True)


if __name__ == "__main__":
    run()
