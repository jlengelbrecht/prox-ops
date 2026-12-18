#!/bin/sh
set -eu
exec 2>/dev/null
# Require a real timeout, not a missing binary or immediate lookup error.
start=$(date +%s)
if busybox nslookup -type=a kubernetes.default.svc.cluster.local. >/dev/null 2>&1; then
    exit 1
fi
test "$(( $(date +%s) - start ))" -ge 3
echo 'DNS timeout passed'
# Same unauthenticated readiness endpoint as the connector's kubelet probe.
# No name resolution, redirects, PIN or device command.
ip=$(sed -n 's|^connector = http://\([0-9.]*\):12345$|\1|p' /openbao/userconfig/yubihsm/yubihsm_pkcs11.conf)
test -n "$ip"
printf 'GET /connector/status HTTP/1.0\r\nHost: localhost\r\n\r\n' |
    timeout 6 busybox nc -w 4 "$ip" 12345 | grep -q '^status=OK'
echo 'connector ready'
