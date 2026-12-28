#!/bin/sh
# Restores the dump into a new server on the shared volume. The postgres sidecar then serves it.
set -eu
umask 027
export HOME=/tmp PGHOST=/tmp PGDATA=/work/pg
stage=initdb
log=/work/restore.log
finish() {
  rc=$?
  trap - EXIT
  [ "$rc" -eq 0 ] || echo "FAIL restore during $stage" >&2
  exit "$rc"
}
trap finish EXIT
initdb -D "$PGDATA" -U postgres --auth=trust -E UTF8 --no-locale >"$log" 2>&1
stage=start
pg_ctl -D "$PGDATA" -w -l /work/server.log start \
  -o "-c listen_addresses='' -k /tmp -c dynamic_shared_memory_type=mmap -c maintenance_work_mem=512MB -c max_wal_size=8GB" >>"$log" 2>&1
stage=roles
# The file also alters the postgres role that initdb just made, which is fine to repeat.
psql -X -q -U postgres -d postgres -f /work/dump/globals.sql >>"$log" 2>&1
psql -X -q -v ON_ERROR_STOP=1 -U postgres -d postgres -c 'CREATE DATABASE hindsight OWNER hindsight' >>"$log" 2>&1
stage=restore
start=$(date +%s)
pg_restore --exit-on-error --jobs=2 -U postgres -d hindsight /work/dump/hindsight.dump >>"$log" 2>&1
stage=analyze
vacuumdb -U postgres -d hindsight --analyze-only -q >>"$log" 2>&1
size=$(psql -XAtq -U postgres -d hindsight -c "SELECT pg_size_pretty(pg_database_size('hindsight'))")
stage=stop
pg_ctl -D "$PGDATA" -m fast -w stop >>"$log" 2>&1
rm -f /work/dump/hindsight.dump
echo "restore: $size in $(($(date +%s) - start)) s"
