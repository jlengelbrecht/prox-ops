#!/usr/bin/env bash
set -euo pipefail
mon="$PWD/kubernetes/components/pg-upgrade-guard/monitoring"
prom=prom/prometheus:v3.8.1@sha256:2b6f734e372c1b4717008f7d0a0152316aedd4d13ae17ef1e3268dbfaf68041b
docker run --rm --network none --entrypoint /bin/promtool \
    -v "$mon/rules.yaml:/checks/rules.yaml:ro" \
    -v "$PWD/tests/db-dump/flux/rules.test.yaml:/checks/rules.test.yaml:ro" \
    "$prom" test rules /checks/rules.test.yaml
manager=$(awk '/image: .*wazuh-manager:/{print $2;exit}' kubernetes/apps/siem/wazuh/app/statefulset.yaml)
docker run --rm -i --network none --entrypoint /bin/bash \
    -v "$mon/wazuh.xml:/guard.xml:ro" "$manager" -ec '
    bash /etc/cont-init.d/0-wazuh-init >/dev/null 2>&1
    cd /var/ossec
    cp /guard.xml etc/rules/pg_guard.xml
    bin/wazuh-db
    bin/wazuh-analysisd
    for i in {1..30}; do test -S queue/sockets/logtest && break; sleep 0.5; done
    exec bin/wazuh-logtest 2>&1'
