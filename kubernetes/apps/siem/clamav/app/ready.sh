#!/bin/sh
# Check the loaded daily database. An offline clamdscan -V has no DB date.
set -eu
export TZ=UTC LC_ALL=C
clamdscan --ping 1 >/dev/null
version=$(clamdscan --version)
case "$version" in
  ClamAV*/*/*) ;;
  *) exit 1 ;;
esac
built=$(date -u -D '%a %b %d %T %Y' -d "${version##*/}" +%s)
age=$(( $(date -u +%s) - built ))
[ "$age" -ge -300 ]
[ "$age" -lt 259200 ]
# A responsive control socket alone does not prove the engine can scan.
result=$(printf 'ClamAV readiness check\n' | clamdscan --stream --no-summary -)
[ "$result" = "stream: OK" ]
