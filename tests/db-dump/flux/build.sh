#!/usr/bin/env bash
set -euo pipefail
dump=kubernetes/components/db-dump/cronjob.yaml
py=kubernetes/apps/access/warpgate/app/config-sync/cronjob.yaml
docker build --network=none --build-arg "PG=$(awk '/image: .*postgres/{print $2;exit}' "$dump")" \
    --build-arg "RESTIC=$(awk '/image: .*restic/{print $2;exit}' "$dump")" \
    --build-arg "PY=$(awk '/image: python:/{print $2;exit}' "$py")" \
    -t "$1" - < tests/db-dump/flux/Dockerfile
docker run --rm --network none "$1" -c 'import http.server, ssl, subprocess; subprocess.run(["restic","version"],check=True)'
