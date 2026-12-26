"""Validate only the bounded synthetic job summaries against the real Wazuh rules."""

import json
import re
import subprocess
import sys
from pathlib import Path

events = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()]
if [e["result"] for e in events] != [
    "promoted",
    "current",
    "quarantined",
    "quarantined",
    "quarantined",
    "quarantined",
    "promoted",
    "capacity",
]:
    raise RuntimeError("incomplete event history")
for event in events:
    if (
        set(event) != {"component", "result", "release", "correlation"}
        or event["component"] != "pg_upgrade_guard"
        or not re.fullmatch("[a-f0-9]{64}", event["release"])
        or not re.fullmatch("[a-f0-9]{32}", event["correlation"])
    ):
        raise RuntimeError("unexpected event fields")
events.extend([events[0] | {"result": "hold"}, events[0] | {"release": "invalid"}])
verification = subprocess.run(
    ["bash", str(Path(__file__).with_name("monitor.sh"))],
    input="".join(json.dumps(e) + "\n" for e in events),
    stdout=subprocess.PIPE,
    text=True,
    check=True,
    timeout=240,
)
matches = re.findall(r"id: '(10058[123])'", verification.stdout)
if matches != ["100581"] * 2 + ["100582"] * 4 + ["100581", "100582", "100583"]:
    raise RuntimeError(f"unexpected guard rule matches: {matches}")
print("Prometheus rule tests and Wazuh log tests passed")
