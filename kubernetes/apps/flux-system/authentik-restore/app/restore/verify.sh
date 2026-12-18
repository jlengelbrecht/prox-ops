#!/bin/sh
set -eu
umask 077
# Only fixed status lines and validated aggregate counts leave this container.
exec 2>/dev/null
export PGDATA=/work/data PGHOST=/work/socket PGUSER=postgres TMPDIR=/work
cd /work
mkdir -m 700 "$PGHOST"

start() {
    pg_ctl -w -l /work/postgres.log -o "-c listen_addresses='' -c unix_socket_directories=$PGHOST" start >/dev/null
}
stop() {
    pg_ctl -w -m fast stop >/dev/null
}
counts() {
    psql -XqAt -F ' ' -v ON_ERROR_STOP=1 -U authentik -d authentik <<'SQL'
SELECT (SELECT count(*) FROM public.authentik_core_user),
       (SELECT count(*) FROM public.authentik_core_group),
       (SELECT count(*) FROM public.authentik_core_application),
       (SELECT count(*) FROM public.authentik_core_provider),
       (SELECT count(*) FROM public.authentik_flows_flow),
       (SELECT count(*) FROM public.authentik_crypto_certificatekeypair),
       (SELECT count(*) FROM public.django_migrations);
SQL
}

pg_restore --list /dump/authentik.dump >/dev/null
echo 'archive passed'
initdb -U postgres --locale=C --encoding=UTF8 --locale-provider=builtin \
    --builtin-locale=C.UTF-8 --auth-local=trust --auth-host=reject >/dev/null
start
trap 'stop || true' EXIT
createuser --no-superuser --no-createdb --no-createrole authentik
createdb -O authentik authentik
echo 'database ready'
# Execute archive SQL as the unprivileged owner. Cluster roles and grants
# are provisioned separately by CNPG in a real recovery.
pg_restore --single-transaction --exit-on-error --no-owner --no-privileges \
    -U authentik -d authentik /dump/authentik.dump >/dev/null
echo 'restore passed'
before=$(counts)
printf '%s\n' "$before" | grep -Eq '^[1-9][0-9]*( [1-9][0-9]*){6}$'
echo 'population passed'
stop
start
after=$(counts)
test "$before" = "$after"
echo 'restart passed'
pg_amcheck --install-missing --heapallindexed --parent-check authentik >/dev/null
echo 'integrity passed'
stop
trap - EXIT
set -- $after
printf 'verified users=%s groups=%s applications=%s providers=%s flows=%s certificates=%s migrations=%s\n' "$@"
