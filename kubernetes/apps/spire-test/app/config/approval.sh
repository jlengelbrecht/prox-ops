# Calls Open Approval's protected Gate through the local Envoy and logs one line
# a minute. EXPECT=allowed or refused.
gate=http://127.0.0.1:8080
service=https://oa-approval-protected-api.open-approval.svc.cluster.local:8444/healthz

report() { echo "$(date -u +%FT%TZ) $*"; }
code() { curl -s -m 8 -o /dev/null -w '%{http_code}' "$@"; }
# Which certificate Envoy holds. Its own comes after the CA's.
me() {
  curl -s -m 3 http://127.0.0.1:9901/certs > /dev/shm/certs
  id=$(grep -o 'spiffe://[^"]*/sa/[^"]*' /dev/shm/certs | tail -n 1)
  [ -n "$id" ] && echo "me=$id expires=$(sed -n 's/.*"expiration_time": "\(.*\)".*/\1/p' /dev/shm/certs | tail -n 1)"
}
handshakes() { curl -s -m 3 http://127.0.0.1:9901/stats | sed -n 's/^cluster.gate.ssl.handshake: //p'; }

# The service must not be reachable except from the Gate. A network policy drops
# the packets, so the name resolves and connecting then times out (curl's 28). A
# refused connection means nothing was listening, which proves nothing.
direct() {
  times=$(curl -s -k -m 3 -o /dev/null -w '%{time_namelookup} %{time_connect}' "$service"); rc=$?
  set -- $times
  [ "$rc" = 28 ] && [ "$1" != 0.000000 ] && [ "$2" = 0.000000 ] && echo blocked || echo "unexpected(curl=$rc,$1,$2)"
}

# SPIRE takes a few seconds to issue a new pod's first certificate.
until me; do sleep 2; done

# A refusal only counts if TLS got as far as the Gate reading this certificate.
if [ "$EXPECT" = refused ]; then
  while true; do
    before=$(handshakes); got=$(code $gate/healthz); after=$(handshakes); own=$(me)
    result=FAIL
    [ "$got" = 000 ] && [ "${after:-0}" -gt "${before:-0}" ] && [ -n "$own" ] && result=PASS
    report "$result expected=refused http=$got handshakes=$before-$after $own"
    sleep 60
  done
fi

# One curl reuses its connection, as a real client does, with a call every 5
# seconds for an hour. So it crosses several 10-minute certificates.
while true; do
  awk -v u="$gate/healthz" 'BEGIN { for (i = 0; i < 720; i++) printf "url=%s\noutput=/dev/null\n", u }' > /dev/shm/calls
  ok=0 new=0 n=0
  curl -s -m 8 --rate 12/m -w '%{stderr}%{http_code} %{num_connects}\n' -K /dev/shm/calls 2>&1 | while read -r status opened; do
    n=$((n + 1)); new=$((new + ${opened:-0}))
    if [ "$status" = 204 ]; then ok=$((ok + 1)); else report "FAIL expected=204 got=$status"; fi
    [ "$n" = 12 ] || continue
    # No routes are configured, so tools stay closed. A token must not help.
    tool=$(code -X POST -H 'Content-Type: application/json' -d '{}' $gate/proxmox/mcp)
    token=$(code -H 'Authorization: Bearer x' $gate/healthz)
    way=$(direct); own=$(me)
    result=FAIL
    [ "$ok" = 12 ] && [ "$tool" = 503 ] && [ "$token" = 403 ] && [ "$way" = blocked ] && result=PASS
    report "$result calls=$ok/12 new_connections=$new tool=$tool token=$token direct=$way $own"
    ok=0 new=0 n=0
  done
done
