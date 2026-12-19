"""Correlate only verified, fixed-format VM outcomes in isolated test services."""
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "wazuh"))
import krt_groups
from test_pilot import Pilot


def timeline():
    apps = HERE.parents[2] / "kubernetes/apps"
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        for name, path in (
            ("delivery", apps / "siem/wazuh/app/krt-feed.yaml"),
            ("runtime", apps / "observability/kube-prometheus-stack/app/alerts/security-alerts.yaml"),
        ):
            rule, = [d for d in yaml.safe_load_all(path.read_text()) if d["kind"] == "PrometheusRule"]
            (work / (name + ".yml")).write_text(yaml.safe_dump(rule["spec"]))
        (work / "timeline.test.yaml").write_bytes((HERE / "timeline.test.yaml").read_bytes())
        subprocess.run(["promtool", "test", "rules", "timeline.test.yaml"], cwd=work, check=True)


def replay(records):
    Pilot.setUpClass()
    cmd = Pilot().manager_command("exec bin/wazuh-logtest -l /lab/krt05.json 2>&1")
    cmd[2:2] = ["-v", f"{HERE}/rule.xml:/wazuh-config-mount/etc/rules/krt05_lab.xml:ro"]
    # Neither a successful read nor a monitor notification is a denial.
    controls = [records[0] | change for change in (
        {"result": "allowed"}, {"phase": "monitor"}, {"result": "NotifyEnforcer"}, {"policy": "other"}
    )]
    data = "".join(json.dumps({"drill": record}) + "\n" for record in records + controls)
    # The manager drops privileges. Stage its read-only fixtures inside a
    # private directory so restrictive checkout modes do not hide a rule.
    with TemporaryDirectory() as tmp:
        for i, arg in enumerate(cmd):
            if arg != "-v":
                continue
            source, target, mode = cmd[i + 1].rsplit(":", 2)
            if mode != "ro" or not Path(source).is_file():
                raise RuntimeError("expected a read-only manager fixture")
            fixture = Path(tmp) / str(i)
            fixture.write_bytes(Path(source).read_bytes())
            fixture.chmod(0o444)
            cmd[i + 1] = f"{fixture}:{target}:ro"
        result = subprocess.check_output(cmd, input=data, text=True, timeout=90)
    parts = result.split("**Phase 1:")[1:]
    if len(parts) != len(records + controls):
        raise RuntimeError("incomplete Wazuh replay")
    detections = []
    for phase, row in zip(parts, records + controls):
        if re.search(r"(?m)^\s*id: '100419'", phase):
            if any(f"drill.{key}: '{value}'" not in phase for key, value in row.items()):
                raise RuntimeError("Wazuh correlation fields missing")
            detections.append(row)
    if records != detections:
        raise RuntimeError("Wazuh verdict mismatch")
    print("Isolated Wazuh rule 100419 matched three denials and rejected four controls")
    return detections


if __name__ == "__main__":
    timeline()
    outcomes = Path(sys.argv[1]).read_text().splitlines()
    trials = [line.removeprefix("LAB EACCES ") for line in outcomes if line.startswith("LAB EACCES ")]
    if trials != ["1", "2", "3"] or outcomes[-1] != "LAB recovered":
        raise RuntimeError("expected a complete denial and rollback exercise")
    records = [dict(policy="krt05-openat", phase="enforce", trial=n, result="EACCES") for n in trials]
    # The manager is deliberately absent until the independent notification succeeds.
    krt_groups.run(records, replay)
