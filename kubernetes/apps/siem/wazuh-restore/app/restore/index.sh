#!/bin/bash
set -euo pipefail
umask 077
cp /checks/opensearch.yml config/opensearch.yml
mkdir -p config/certs
cp /tls/{tls.key,tls.crt,ca.crt} config/certs/
jdk/bin/java -Xmx160m -cp 'lib/*:plugins/opensearch-security/*' /checks/Seed.java >/dev/null 2>&1
/entrypoint.sh opensearchwrapper >/dev/null 2>&1 &
pid=$!
cleanup() {
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" || true
}
trap cleanup EXIT
trap 'exit 1' INT TERM
for _ in {1..120}; do
    kill -0 "$pid"
    code=$(curl -s --max-time 3 --cacert config/certs/ca.crt -o /dev/null -w '%{http_code}' https://127.0.0.1:9200/ || true)
    if [[ "$code" == 401 ]]; then
        python3 -IB /checks/verify_index.py
        exit 0
    fi
    sleep 2
done
echo "loopback startup timed out" >&2
exit 1
