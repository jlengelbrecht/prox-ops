#!/bin/sh
# The verifier has no NFS mount, live API credentials or Kubernetes token.
set -eu
set -o pipefail
umask 077
ulimit -c 0
exec 2>/dev/null
export BAO_ADDR=http://127.0.0.1:8200 BAO_DISABLE_REDIRECTS=true
export HOME=/work TMPDIR=/work
unset BAO_TOKEN BAO_NAMESPACE HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
cd /work
mkdir data

start() {
    bao server -config=/checks/raft.hcl -config=/etc/openbao/plugin-kms.hcl \
        -config=/checks/seal.hcl > /work/server.log 2>&1 &
    server=$!
}
stop() {
    kill -TERM "$server"
    wait "$server"
}
trap 'kill -TERM "$server" 2>/dev/null || true' EXIT
start
i=0
until bao status >/dev/null || [ "$?" -eq 2 ]; do
    kill -0 "$server"
    i=$((i + 1))
    [ "$i" -lt 45 ]
    sleep 1
done

# Capture just the temporary cluster's bootstrap token in memory. No token
# is ever supplied to the server or used after the restore call.
token=$(bao operator init -recovery-shares=1 -recovery-threshold=1 -format=json |
    sed -n 's/^ *"root_token": *"\([^"]*\)".*$/\1/p')
test -n "$token"
echo 'bootstrap passed'

active_id() {
    bao status -format=json > /work/status || return 1
    grep -Eq '"is_self": *true' /work/status || return 1
    grep -Eq '"sealed": *false' /work/status || return 1
    sed -n 's/^ *"cluster_id": *"\([0-9a-f-]*\)".*$/\1/p' /work/status
}
wait_active() {
    i=0
    while [ "$i" -lt 90 ]; do
        kill -0 "$server" || return 1
        if id=$(active_id) && [ "${#id}" -eq 36 ] && [ "$id" != "$1" ]; then
            return 0
        fi
        i=$((i + 1))
        sleep 1
    done
    return 1
}
wait_active ""
initial=$id
echo 'temporary leader ready'
# Do not bypass snapshot seal consistency checks. The API can acknowledge
# before installation, so wait for a different active identity.
BAO_TOKEN="$token" bao operator raft snapshot restore /snapshot/backup.snap >/dev/null
unset token
echo 'snapshot accepted'
wait_active "$initial"
restored=$id
echo 'restored leader ready'
stop
start
wait_active "$initial"
test "$id" = "$restored"
grep -q 'unsealed with stored key' /work/server.log
echo 'restart and automatic unseal passed'
stop
trap - EXIT
echo 'shutdown passed'
