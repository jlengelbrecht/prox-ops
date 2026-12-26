#!/usr/bin/env bash
set -euo pipefail
: "${KIND_CLUSTER_NAME:?test cluster required}"
[[ "$KIND_CLUSTER_NAME" == pgflux-* ]]
arch="$(docker version --format '{{.Server.Arch}}')"
docker save --platform "linux/$arch" "$@" |
    docker exec -i "$KIND_CLUSTER_NAME-control-plane" ctr -n k8s.io images import --platform "linux/$arch" -
