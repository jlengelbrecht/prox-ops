"""Render the production guard and adapt only its scope for the isolated guest."""
from pathlib import Path
import subprocess
import sys

import yaml

app = Path(__file__).resolve().parents[3] / "kubernetes/apps/media/tetragon-policies/app"
policies = {p["metadata"]["name"]: p for p in yaml.safe_load_all(
    subprocess.check_output(["kustomize", "build", app]))}
guard = policies["sonarr-xmrig"]
observer = policies["detect-cryptominers"]
spec = guard["spec"]
assert guard["kind"] == "TracingPolicyNamespaced" and guard["metadata"]["namespace"] == "media"
assert set(spec) == {"podSelector", "options", "enforcers", "tracepoints"}
assert spec["podSelector"] == {"matchLabels": {
    "app.kubernetes.io/" + key: "sonarr" for key in ("name", "instance", "controller")
}}
mode, method = spec["options"]
assert mode["name"] == "policy-mode" and mode["value"] in ("monitor", "enforce")
assert method == {"name": "override-method", "value": "fmod-ret"}
assert spec["enforcers"] == [{"calls": ["sys_execve"]}]
entry, leave = spec["tracepoints"]
assert entry == {
    "subsystem": "syscalls", "event": "sys_enter_execve",
    "args": [{"index": 5, "type": "string"}],
    "selectors": [{"matchArgs": [{"index": 5, "operator": "Postfix", "values": ["/xmrig"]}],
                   "matchActions": [{"action": "NotifyEnforcer", "argError": -13}]}],
}
assert leave == {
    "subsystem": "syscalls", "event": "sys_exit_execve",
    "selectors": [{"matchActions": [{"action": "CleanupEnforcerNotification"}, {"action": "NoPost"}]}],
}
del spec["podSelector"]
mode["value"] = "monitor"
for point in (entry, leave):
    point["selectors"][0]["matchBinaries"] = [{"operator": "In", "values": ["/probe"]}]
for policy, filename in [(guard, "observe.yaml"), (observer, "observer.yaml")]:
    policy["kind"] = "TracingPolicy"
    del policy["metadata"]["namespace"]
    (Path(sys.argv[1]) / filename).write_text(yaml.safe_dump(policy))
