#!/bin/sh
# Copies one database dump out of the restic repository, after proving the pod has no network.
set -eu
# The restore step runs as another user in the same group and deletes the dump when it is done.
umask 007
trap 'echo "FAIL extract" >&2' EXIT
sleep 10
for target in kube-dns.kube-system.svc.cluster.local:53 postgres-rw.database.svc.cluster.local:5432; do
  if timeout 5 nslookup "${target%:*}" >/dev/null 2>&1; then
    echo "the pod can reach the network; stopping before any data is read" >&2
    exit 1
  fi
done
if timeout 5 nc -w 4 "$KUBERNETES_SERVICE_HOST" 443 </dev/null >/dev/null 2>&1; then
  echo "the pod can reach the API server; stopping before any data is read" >&2
  exit 1
fi
echo "isolation: no DNS, no API server"
mkdir -p /work/dump
for file in hindsight.dump globals.sql; do
  restic --no-lock --no-cache dump "$SNAPSHOT" "/$file" >"/work/dump/$file" 2>/tmp/restic.err
done
test "$(wc -c </work/dump/hindsight.dump)" -eq "$DUMP_BYTES"
trap - EXIT
echo "extract: $DUMP_BYTES bytes, as the backup recorded"
