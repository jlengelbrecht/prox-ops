#!/usr/bin/env bash
# Rehearses the switch to Entra on a copy of the live database. The copy lives in
# this pod's memory. The live database is only read. Prints no IDs.
set -euo pipefail
step=start
trap '[ "$step" = "done" ] || echo "FAIL at: $step"' EXIT

step="copy the live database"
# A retry gets the same volume again.
rm -rf /work/{*,.s.*}
export OPERATOR_URL_FILE=/work/operator SERVICE_URL_FILE=/work/service
echo "postgresql:///open_approval?host=/work&user=jlengelbrecht" >$OPERATOR_URL_FILE
echo "postgresql:///open_approval?host=/work&user=oa_service" >$SERVICE_URL_FILE
initdb -D /work/pg -U postgres -A trust -E UTF8 --locale=C >/dev/null
pg_ctl -D /work/pg -l /work/pg.log -w start >/dev/null \
  -o "-k /work -c listen_addresses= -c shared_buffers=16MB -c min_wal_size=32MB -c max_wal_size=64MB"
copy() { psql -h /work -U postgres -Xq -v ON_ERROR_STOP=1 "$@"; }
copy <<'SQL'
CREATE ROLE oa_owner LOGIN;
CREATE ROLE oa_service LOGIN NOINHERIT;
CREATE ROLE jlengelbrecht LOGIN IN ROLE oa_owner;
CREATE DATABASE open_approval OWNER oa_owner;
SQL
PGOPTIONS="-c default_transaction_read_only=on" pg_dump "$(</operator/database-url)" >/work/dump
copy -d open_approval -o /dev/null -f /work/dump
rm /work/dump
echo "PASS copied the live database"

step="recovery"
install -m 0555 /app/usr/local/bin/open-approval /work/open-approval
bash /scripts/entra-recovery.sh
[ "$(bash /scripts/entra-recovery.sh)" = "PASS already moved to the Entra sign-in" ]
echo "PASS repeating the recovery changes nothing"

step="audit trail"
OA_DATABASE_URL_FILE=$SERVICE_URL_FILE /work/open-approval audit verify >/dev/null
echo "PASS audit trail still verifies"

step="start the service with Entra"
OA_DATABASE_URL_FILE=$SERVICE_URL_FILE OA_AUTO_MIGRATE=false OA_POLICY_DIR=/recovery/policy \
  OA_PUBLIC_URL=https://approval.homelab0.org OA_OIDC_ISSUER=$(</recovery/issuer) \
  OA_OIDC_CLIENT_ID=$(</recovery/client-id) OA_OIDC_CLIENT_SECRET_FILE=/recovery/oidc-client-secret \
  SSL_CERT_DIR=/app/etc/ssl/certs /work/open-approval serve >/work/service.log 2>&1 &
get() {
  exec 3<>"/dev/tcp/127.0.0.1/$1" || return 1
  printf 'GET %s HTTP/1.1\r\nHost: approval.homelab0.org\r\nConnection: close\r\n\r\n' "$2" >&3
  cat <&3
}
ready=
for _ in {1..30}; do
  if [[ $(get 9090 /readyz 2>/dev/null) == "HTTP/1.1 200"* ]]; then
    ready=yes
    break
  fi
  sleep 1
done
[ "$ready" ]
get 8080 /login >/work/login
issuer=$(</recovery/issuer)
grep -qi "^location: ${issuer%/v2.0}/oauth2/v2.0/authorize?" /work/login
grep -qi '^location: .*redirect_uri=https%3A%2F%2Fapproval.homelab0.org%2Fauth%2Fcallback' /work/login
echo "PASS the service starts with the new Policy and sends sign-ins to Entra"
step="done"
