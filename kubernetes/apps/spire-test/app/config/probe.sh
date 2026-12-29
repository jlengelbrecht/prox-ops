# Asks SPIRE's agent for this container's identity every minute. A new pod's
# registration takes a few seconds to arrive, so an early refusal says nothing.
sleep 30
while true; do
  reply=$(/spire-agent/opt/spire/bin/spire-agent api fetch x509 -timeout 5s -socketPath /spiffe-workload-api/spire-agent.sock 2>&1)
  status=$?
  ids=$(echo "$reply" | grep -o 'spiffe://.*' | tr '\n' ' ')
  if [ $status = 0 ] && [ -n "$ids" ]; then
    got=identity
    detail="$ids until $(echo "$reply" | sed -n 's/^SVID Valid Until:[[:space:]]*//p' | tr '\n' ' ')"
  else
    case $reply in
      *"no identity issued"*) got=refused ;;
      *) got=error ;;
    esac
    detail=$(echo "$reply" | tail -n 1)
  fi
  result=FAIL
  [ "$got" = "$EXPECT" ] && result=PASS
  echo "$(date -u +%FT%TZ) $result expected=$EXPECT got=$got $detail"
  sleep 60
done
