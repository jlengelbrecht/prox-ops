#!/bin/bash
# Start a private, loopback-only indexer before any serving container runs.
set -euo pipefail
umask 077
work=$(mktemp -d)
export JAVA_HOME="$PWD/jdk" JAVA_OPTS="-Xms64m -Xmx256m"
sync_config() {
    "$JAVA_HOME/bin/java" -Xmx192m -cp "lib/*:plugins/opensearch-security/*" \
        /run/config/SecuritySync.java "$1" >"$work/prepare" 2>&1
}
echo "Preparing private indexer configuration"
sync_config prepare
cp /run/idp/authentik.xml config/authentik.xml
echo >> config/opensearch-security/roles.yml
cat /run/config/writer.yml >> config/opensearch-security/roles.yml
/entrypoint.sh opensearchwrapper >"$work/startup" 2>&1 &
pid=$!
cleanup() {
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" || true
    rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' TERM INT
echo "Waiting for private indexer"
for _ in {1..120}; do
    kill -0 "$pid"
    status=$(curl -s --max-time 3 --cacert config/certs/ca.crt -o /dev/null -w '%{http_code}' https://127.0.0.1:9200/ || true)
    if [[ "$status" == 401 ]]; then break; fi
    sleep 2
done
[[ "$status" == 401 ]]
securityadmin() {
    bash plugins/opensearch-security/tools/securityadmin.sh -h 127.0.0.1 -p 9200 -cn wazuh \
        -cacert config/certs/ca.crt -cert /run/sync/tls.crt -key /run/sync/tls.key "$@" >"$work/tool" 2>&1
}
echo "Reading security configuration"
securityadmin -backup "$work"
echo "Preparing scoped security updates"
sync_config "$work"
for type in roles rolesmapping config internalusers; do
    if [[ -f "$work/$type.new.yml" ]]; then
        echo "Updating $type"
        securityadmin -f "$work/$type.new.yml" -t "$type"
    fi
done
echo "Checking admin login"
python3 - <<'PY'
import base64
import ssl
from pathlib import Path
from urllib.request import Request, urlopen

auth = base64.b64encode(b"admin:" + Path("/run/admin/password").read_bytes()).decode()
req = Request("https://127.0.0.1:9200/", headers={"Authorization": "Basic " + auth})
with urlopen(req, context=ssl.create_default_context(cafile="config/certs/ca.crt"), timeout=10) as response:
    if response.status != 200:
        raise RuntimeError("Admin verification failed")
PY
echo "Indexer configuration verified"
# A backup failure must not block ingestion. The separate freshness alarm
# detects a missing or stalled native repository even if VolSync succeeds.
if python3 -IB /run/config/snapshots.py configure >"$work/snapshot" 2>&1; then
    echo "Native snapshot configuration verified"
else
    echo "Native snapshot configuration unavailable" >&2
fi
