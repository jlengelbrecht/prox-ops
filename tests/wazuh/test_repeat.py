"""Run the read-only overview query against the pinned indexer on isolated loopback."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

SIEM = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem"
QUERY = SIEM / "wazuh/app/unifi-repeat.http"
PODMAN = ["podman", "run", "--rm", "--network=none", "--cap-drop=ALL",
          "--security-opt=no-new-privileges"]
START = """
printf '%s\\n' 'network.host: 127.0.0.1' 'discovery.type: single-node' \
 'path.data: /tmp/data' 'path.logs: /tmp/logs' 'plugins.security.disabled: true' > config/opensearch.yml
export OPENSEARCH_PATH_CONF="$PWD/config"
export OPENSEARCH_JAVA_OPTS="-Xms512m -Xmx512m -XX:ActiveProcessorCount=2"
bin/opensearch > /tmp/startup 2>&1 &
pid=$!
for i in {1..70}; do
    if curl -fsS http://127.0.0.1:9200/ >/dev/null 2>&1; then exec python3 -; fi
    kill -0 "$pid" || break
    sleep 1
done
tail -20 /tmp/startup
exit 1
"""


class RepeatQuery(unittest.TestCase):
    def test_synthetic_repeat_counts(self):
        stateful = yaml.safe_load((SIEM / "wazuh/app/statefulset.yaml").read_text())
        images = {c["name"]: c["image"] for c in stateful["spec"]["template"]["spec"]["containers"]}
        template = subprocess.check_output(PODMAN + [
            "--entrypoint=/bin/cat", images["manager"],
            "/var/ossec/data_tmp/exclusion/etc/filebeat/wazuh-template.json"])
        with tempfile.TemporaryDirectory() as directory:
            fixtures = Path(directory)
            (fixtures / "template.json").write_bytes(template)
            (fixtures / "query.http").write_bytes(QUERY.read_bytes())
            subprocess.run(PODMAN + ["-i", "--userns=keep-id:uid=1000,gid=1000",
                                     "-v", f"{fixtures}:/fixtures:ro",
                                     "--entrypoint=/bin/bash", images["indexer"], "-ec", START],
                           input=Path(__file__).with_name("repeat_probe.py").read_bytes(),
                           check=True, timeout=120)
