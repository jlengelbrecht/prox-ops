"""Check the entire guard before adapting its Kubernetes identity for a disposable VM."""
import os
from pathlib import Path
import subprocess
import sys

import yaml

app = Path(__file__).resolve().parents[3] / "kubernetes/apps/media/tetragon-policies/app"
name = "sonarr-runtime-socket"
rendered = list(yaml.safe_load_all(subprocess.check_output(["kustomize", "build", app])))
guard, = [p for p in rendered if p["metadata"]["name"] == name]
spec = guard["spec"]
mode = spec["options"][0]["value"]
worker = os.environ.get("EXPECTED_SOCKET_WORKER")
if not worker:
    raise SystemExit("Supply the independently verified EXPECTED_SOCKET_WORKER")
expected = {
    "nodeSelector": {
        "matchLabels": {"kubernetes.io/hostname": worker},
        "matchExpressions": [
            {"key": "node-role.kubernetes.io/" + role, "operator": "DoesNotExist"}
            for role in ("control-plane", "master")
        ],
    },
    "podSelector": {"matchLabels": {
        "app.kubernetes.io/" + key: "sonarr" for key in ("name", "instance", "controller")
    }},
    "containerSelector": {"matchExpressions": [
        {"key": "name", "operator": "In", "values": ["app", "exportarr"]}
    ]},
    "options": [{"name": "policy-mode", "value": mode},
                {"name": "disable-kprobe-multi", "value": "true"}],
    "kprobes": [{
        "call": "security_socket_connect", "syscall": False,
        "args": [{"index": 1, "type": "sockaddr_un"}],
        "selectors": [{
            "matchArgs": [
                {"index": 1, "operator": "Family", "values": ["AF_UNIX"]},
                {"index": 1, "operator": "Equal", "values": [
                    "/run/containerd/containerd.sock", "/var/run/containerd/containerd.sock"
                ]},
            ],
            "matchNamespaces": [
                {"namespace": ns, "operator": "NotIn", "values": ["host_ns"]}
                for ns in ("Mnt", "Net")
            ],
            "matchActions": [{"action": "Override", "argError": -13}],
        }],
    }],
}
if mode not in ("monitor", "enforce") or guard != {
    "apiVersion": "cilium.io/v1alpha1", "kind": "TracingPolicyNamespaced",
    "metadata": {"name": name, "namespace": "media"}, "spec": expected,
}:
    raise SystemExit("Unexpected socket guard scope, mode, hook or action")

# Only the guest sees the binary-scoped variant. Keep both host exclusions.
for field in ("nodeSelector", "podSelector", "containerSelector"):
    del spec[field]
spec["kprobes"][0]["selectors"][0]["matchBinaries"] = [{"operator": "In", "values": ["/probe"]}]
spec["options"][0]["value"] = "monitor"
guard["kind"] = "TracingPolicy"
del guard["metadata"]["namespace"]
(Path(sys.argv[1]) / "observe.yaml").write_text(yaml.safe_dump(guard))
