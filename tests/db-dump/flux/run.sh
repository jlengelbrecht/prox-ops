#!/usr/bin/env bash
# No arguments or pre-existing Kubernetes credentials are required.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
fixtures=tests/db-dump/flux
LAB=$(mktemp -d /tmp/pgflux.XXXXXXXX)
KIND_CLUSTER_NAME=$(basename "$LAB" | tr '[:upper:].' '[:lower:]-')
export LAB KIND_CLUSTER_NAME KUBECONFIG="$LAB/config"
image="$KIND_CLUSTER_NAME:v1"
[[ "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" == unix://* ]]
[[ -z "${DOCKER_HOST:-}" || "$DOCKER_HOST" == unix://* ]]
cleanup() {
    kind delete cluster --kubeconfig "$KUBECONFIG" --name "$KIND_CLUSTER_NAME"
    docker image rm "$image" >/dev/null 2>&1 || true
    rm -rf -- "$LAB"
}
trap cleanup EXIT
kind create cluster --kubeconfig "$KUBECONFIG" --name "$KIND_CLUSTER_NAME" --wait 120s
[[ "$(kubectl config current-context)" == "kind-$KIND_CLUSTER_NAME" ]]
flux install --export --components=source-controller,kustomize-controller --network-policy=false > "$LAB/flux.yaml"
mapfile -t controllers < <(awk '/image: ghcr.io\/fluxcd\//{print $2}' "$LAB/flux.yaml")
[[ "${#controllers[@]}" == 2 ]]
for ref in registry:2.8.3 "${controllers[@]}"; do docker pull "$ref" >/dev/null; done
bash "$fixtures/build.sh" "$image"
bash "$fixtures/load.sh" registry:2.8.3 "${controllers[@]}" "$image"
kubectl apply -f "$LAB/flux.yaml" >/dev/null
for component in source-controller kustomize-controller; do
    kubectl -n flux-system rollout status "deployment/$component" --timeout=100s
done
python3 -B -u "$fixtures/lab.py" suite
python3 -B "$fixtures/check_events.py" "$LAB/events.jsonl"
