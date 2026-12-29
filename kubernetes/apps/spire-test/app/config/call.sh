# Calls the gate through the local Envoy every 15 seconds and logs who saw whom.
# A refusal only counts if TLS got as far as the gate reading this pod's
# certificate and then hanging up. The gate's own log says why.
before=0
while true; do
  own=$(curl -s -m 3 http://127.0.0.1:9901/certs | grep -o 'spiffe://[^"]*/sa/[^"]*' | sort -u | tr '\n' ' ')
  reply=$(curl -s -i -m 8 http://127.0.0.1:8080/ | tr -d '\r')
  case $reply in
    "HTTP/1.1 200"*) got=allowed detail=$(echo "$reply" | grep '^x-.*sees\|^x-gate' | sed 's/: /=/' | tr '\n' ' ') ;;
    *) got=error detail=$(echo "$reply" | tail -n 1) ;;
  esac
  handshakes=$(curl -s -m 3 http://127.0.0.1:9901/stats | sed -n 's/^cluster.gate.ssl.handshake: //p')
  case $reply in
    *"connection termination"*) [ "${handshakes:-0}" -gt "$before" ] && got=refused ;;
  esac
  before=${handshakes:-0}
  result=FAIL
  [ "$got" = "$EXPECT" ] && [ -n "$own" ] && result=PASS
  echo "$(date -u +%FT%TZ) $result expected=$EXPECT got=$got me=${own:-none }$detail"
  sleep 15
done
