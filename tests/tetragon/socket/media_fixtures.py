"""Media coverage fixtures for the rendered Prometheus rules."""

ALERT = "TetragonMediaRuntimeCoverageMissing"


def samples(fault):
    rows = []

    def add(series, values="1x22"):
        rows.append(dict(series=series, values=values))

    add('kube_deployment_status_replicas_available{deployment="sonarr",namespace="media"}')
    add('kube_pod_status_phase{namespace="media",pod="sonarr-abcde-12345",uid="pilot",phase="Running"}')
    for policy in ("media-xmrig", "media-runtime-socket"):
        mode = "monitor" if fault == policy else "enforce"
        add(f'kube_tetragon_policy_info{{policy_namespace="media",policy="{policy}",policy_mode="{mode}"}}')
    if fault == "duplicate":
        add('kube_tetragon_policy_info{policy_namespace="other",policy="media-xmrig"}')
    if fault == "empty":
        return rows
    for node in ("old", "new"):
        problem = fault if node == "new" else None
        add(f'up{{job="tetragon",node="{node}"}}', "0x22" if problem == "agent" else "1x22")
        add(f'kube_node_status_condition{{node="{node}",condition="Ready",status="true"}}')
        if problem == "control":
            add(f'kube_node_role{{node="{node}",role="master"}}')
        if problem == "collision":
            add(f'tetragon_tracingpolicy_kernel_memory_bytes{{job="tetragon",node="{node}",policy="media-xmrig"}}')
        for policy in ("media-xmrig", "media-runtime-socket"):
            base = f'job="tetragon",node="{node}",policy="{policy}"'
            add(f'tetragon_tracingpolicy_kernel_memory_bytes{{{base},policy_namespace="media"}}',
                "0x22" if problem == "missing-" + policy else "1x22")
            if policy == "media-xmrig":
                probes = ["syscalls/sys_enter_execve", "syscalls/sys_exit_execve", "__x64_sys_execve"]
            else:
                probes = ["security_socket_connect"]
                if problem != "link":
                    add(f'tetragon_missed_link_probes_total{{{base},attach="{probes[0]}"}}', "0x22")
            for probe in probes:
                if problem != probe:
                    add(f'tetragon_missed_prog_probes_total{{{base},attach="{probe}"}}',
                        "_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ 0x3"
                        if problem == "recovered" else "0x22")
    for name in ("radarr", "prowlarr"):
        other = fault == "partial" and name == "prowlarr"
        add(f'kube_deployment_status_replicas_available{{deployment="{name}",namespace="media"}}',
            "1x2 0x19" if other else "1x22")
        if fault != "owner" or name == "prowlarr":
            add(f'kube_replicaset_owner{{namespace="media",replicaset="{name}-abc",'
                f'owner_kind="Deployment",owner_name="{name}",owner_is_controller="true"}}')
        for node in ("old", "new"):
            old = node == "old"
            values = "1x2 stale" if old else "_ _ _ 1x19"
            if not old and (fault == "inventory" or (fault == "partial" and not other)):
                continue
            pod = f'namespace="media",pod="{name}-abc-{node}",uid="{name}-{node}"'
            add(f'kube_pod_status_phase{{{pod},phase="Running"}}', values)
            if old or not other:
                add(f'kube_pod_status_ready{{{pod},condition="true"}}', values)
            add(f'kube_pod_info{{{pod},node="{node}",host_network="false",'
                f'created_by_kind="ReplicaSet",created_by_name="{name}-abc"}}', values)
            if old or fault != "label":
                add(f'kube_pod_labels{{{pod},label_app_kubernetes_io_name="{name}"}}', values)
            add(f'kube_pod_container_info{{{pod},container="app"}}', values)
            if not old and fault in ("sidecar", "init"):
                prefix = "init_" if fault == "init" else ""
                add(f'kube_pod_{prefix}container_info{{{pod},container="unknown"}}', values)
    return rows


def cases(rules):
    group = next(g for g in rules["groups"] if g["name"] == "media-runtime-coverage")
    levels = {r["labels"]["severity"]: r for r in group["rules"] if r.get("alert") == ALERT}
    expected = []
    for severity in ("warning", "critical"):
        labels = dict(namespace="media", component="tetragon", severity=severity)
        if severity == "critical":
            labels["pager"] = "true"
        expected.append(dict(exp_labels=labels, exp_annotations=levels[severity]["annotations"]))
    tests = []
    for fault in (None, "empty", "inventory", "partial", "owner", "agent", "duplicate", "control", "collision", "label",
                  "sidecar", "init", "media-xmrig", "media-runtime-socket", "missing-media-xmrig",
                  "missing-media-runtime-socket", "link", "security_socket_connect", "__x64_sys_execve",
                  "syscalls/sys_enter_execve", "syscalls/sys_exit_execve", "recovered"):
        checks = []
        start = 0 if fault in ("owner", "duplicate", "media-xmrig", "media-runtime-socket") else 3
        for minute in (4, 5, 7, 8, 14, 15, 17, 18, 20):
            count = int(minute >= start + 5) + int(minute >= start + 15)
            if fault in (None, "empty") or (fault == "recovered" and minute >= 19):
                count = 0
            checks.append(dict(eval_time=f"{minute}m", alertname=ALERT, exp_alerts=expected[:count]))
        tests.append(dict(name=f"two media pods / {fault}", interval="1m", input_series=samples(fault),
                          alert_rule_test=checks))
    moving = samples("link")
    for row in moving.copy():
        if 'uid="radarr-new"' in row["series"] or 'uid="prowlarr-new"' in row["series"]:
            row["values"] = "_ _ _ 1x6 stale"
            moving.append(dict(series=row["series"].replace("new", "third"),
                               values="_ _ _ _ _ _ _ _ _ _ 1x12"))
    tests.append(dict(name="media gap through repeated moves", interval="1m", input_series=moving,
                      alert_rule_test=[dict(eval_time="18m", alertname=ALERT, exp_alerts=expected)]))
    # A covered Job must never compensate for a missing ReplicaSet pod.
    for fault in (None, "inventory"):
        inputs = samples(fault)
        for app, container, init in (("bookstack-mariadb-dbdump", "backup", "dump"),
                                     ("tautulli-newsletter-sync", "sync", "copy-script")):
            pod = f'namespace="media",pod="{app}-test",uid="{app}"'
            for sample in (
                f'kube_pod_status_phase{{{pod},phase="Running"}}',
                f'kube_pod_info{{{pod},node="old",host_network="false",created_by_kind="Job"}}',
                f'kube_pod_labels{{{pod},label_app_kubernetes_io_name="{app}"}}',
                f'kube_pod_container_info{{{pod},container="{container}"}}',
                f'kube_pod_init_container_info{{{pod},container="{init}"}}',
            ):
                inputs.append(dict(series=sample, values="1x22"))
        tests.append(dict(name=f"job and deployment / {fault}", interval="1m", input_series=inputs,
                          alert_rule_test=[dict(eval_time="18m", alertname=ALERT,
                                                 exp_alerts=expected if fault else [])]))
    return tests, expected
