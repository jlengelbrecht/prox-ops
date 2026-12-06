#!/usr/bin/env bash
# Fail a PR that changes a Talos installer or a version to one the
# cluster cannot safely move to. Patch updates of both auto-merge, so this is
# what stands between a Renovate PR and tuppr rolling it out.
#
# Checks, comparing talos/topf.yaml on the base branch with the PR:
#   - neither version goes down (tuppr would downgrade every node)
#   - Kubernetes moves at most one minor (Kubernetes cannot skip a minor)
#   - Talos's own compatibility tables, taken from the target Talos release,
#     allow upgrading from the current Talos and running the target Kubernetes
#   - the Kubernetes release is at least MIN_K8S_AGE_DAYS old; the kubelet
#     image comes from ghcr.io, which carries no release date, so Renovate's
#     minimumReleaseAge cannot soak it
#   - new or changed Talos installer manifests declared in Topf are available
#   - the kubelet image tuppr will pull exists
#
# Usage: scripts/check-upgrade-path.sh <base-ref> [repo-root]
# In CI the base is HEAD^1, the first parent of the PR merge commit.
set -euo pipefail

BASE="${1:?usage: check-upgrade-path.sh <base-ref> [repo-root]}"
ROOT="${2:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
MIN_K8S_AGE_DAYS="${MIN_K8S_AGE_DAYS:-3}"
cd "$ROOT"

# version <talosVersion|kubernetesVersion> <file contents>: X.Y.Z without the v,
# or nothing if the key is missing, malformed or appears more than once.
version() {
  [[ "$(grep -c "^$1:" <<<"$2")" == 1 ]] || return 0
  sed -nE "s/^$1:[[:space:]]*\"?v([0-9]+\.[0-9]+\.[0-9]+)\"?[[:space:]]*(#.*)?$/\1/p" <<<"$2"
}

base_topf="$(git show "${BASE}:talos/topf.yaml")"
head_topf="$(cat talos/topf.yaml)"
from_talos="$(version talosVersion "$base_topf")"
to_talos="$(version talosVersion "$head_topf")"
from_k8s="$(version kubernetesVersion "$base_topf")"
to_k8s="$(version kubernetesVersion "$head_topf")"

for v in from_talos to_talos from_k8s to_k8s; do
  [[ -n "${!v}" ]] || { echo "::error file=talos/topf.yaml::Could not read ${v//_/ } from talos/topf.yaml"; exit 1; }
done

fail=0
error() { echo "::error file=talos/topf.yaml::$*"; fail=1; }

# Resolve each host's installer and effective version with the same override
# precedence as Topf. Both sides are needed to catch changes to a single node.
resolve_talos_nodes() {
  yq -o=json '.' - | jq -ec '
    . as $cluster
    | [.nodes[] | . as $node
       | ($node.factory // $cluster.factory // "factory.talos.dev") as $factory
       | ($node.platform // $cluster.platform // "metal") as $platform
       | ($node.schematicId // $cluster.schematicId) as $schematic
       | (($node.talosVersion // $cluster.talosVersion) | ltrimstr("v")) as $version
       | (if $node.secureboot == true or $cluster.secureboot == true then "-secureboot" else "" end) as $suffix
       | if (($factory | test("^[A-Za-z0-9.-]+(:[0-9]+)?$")) and
             ($platform | test("^[a-z0-9-]+$")) and
             (($schematic // "") | test("^[0-9a-f]{64}$")) and
             ($version | test("^[0-9]+\\.[0-9]+\\.[0-9]+$")))
         then {key: $node.host, value: {version: $version, image: "\($factory)/\($platform)-installer\($suffix)/\($schematic):v\($version)"}}
         else error("Invalid installer configuration for " + $node.host)
         end]
    | if length == 0 or (map(.key) | length) != (map(.key) | unique | length)
      then error("Expected a nonempty node list with unique host names")
      else from_entries end
  '
}

base_nodes=$(resolve_talos_nodes <<<"$base_topf") ||
  { error "Could not resolve the base Talos node configurations"; exit 1; }
head_nodes=$(resolve_talos_nodes <<<"$head_topf") ||
  { error "Could not resolve the proposed Talos node configurations"; exit 1; }
transitions=$(jq -cn --argjson base "$base_nodes" --argjson head "$head_nodes" '
  [$head | to_entries[] | .key as $host | .value as $target
   | {host: $host, before: $base[$host], after: $target}]
')
installers=$(jq -r '
  [.[] | select(.before.image != .after.image) | .after.image] | unique[]
' <<<"$transitions")

if [[ "$from_talos" == "$to_talos" && "$from_k8s" == "$to_k8s" && -z $installers ]]; then
  echo "No Talos installer or Kubernetes version change (Talos ${to_talos}, Kubernetes ${to_k8s})."
  exit 0
fi
echo "Default Talos ${from_talos} -> ${to_talos}, Kubernetes ${from_k8s} -> ${to_k8s}"

# older <a> <b>: true when version a sorts before version b.
older() { [[ "$1" != "$2" && "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n1)" == "$1" ]]; }

older "$to_talos" "$from_talos" && error "Talos goes down from ${from_talos} to ${to_talos}"
older "$to_k8s" "$from_k8s" && error "Kubernetes goes down from ${from_k8s} to ${to_k8s}"

while IFS=$'\t' read -r host before after; do
  if older "$after" "$before"; then
    error "Talos goes down on $host from $before to $after"
  fi
done < <(jq -r '.[] | select(.before != null) | [.host, .before.version, .after.version] | @tsv' <<<"$transitions")

from_minor="$(cut -d. -f2 <<<"$from_k8s")"
to_minor="$(cut -d. -f2 <<<"$to_k8s")"
if [[ "$(cut -d. -f1 <<<"$from_k8s")" != "$(cut -d. -f1 <<<"$to_k8s")" ]] || (( to_minor - from_minor > 1 )); then
  error "Kubernetes ${from_k8s} -> ${to_k8s} skips a minor; upgrade one minor per PR"
fi

# Build once per target release so each version pair uses its own Talos
# compatibility tables. Keep the GitHub token out of the build and checker.
compat="$(mktemp -d)"
trap 'rm -rf "$compat"' EXIT
check_compatibility() {
  local before=$1 after=$2 target="$compat/$2"
  if [[ ! -x $target/talos-compat ]]; then
    if ! (
      unset GH_TOKEN GITHUB_TOKEN
      mkdir -p "$target" &&
        cp -r scripts/talos-compat/. "$target" &&
        cd "$target" &&
        go get "github.com/siderolabs/talos/pkg/machinery@v${after}" >/dev/null &&
        go build -o talos-compat .
    ); then
      error "Could not build scripts/talos-compat for Talos v${after}"
      return
    fi
  fi
  env -u GH_TOKEN -u GITHUB_TOKEN "$target/talos-compat" "v${before}" "v${after}" "$to_k8s" ||
    error "Talos ${before} -> ${after} is incompatible with Kubernetes ${to_k8s} (see above)"
}

pairs=$(jq -r --arg from "$from_talos" --arg to "$to_talos" \
  --arg from_k8s "$from_k8s" --arg to_k8s "$to_k8s" '
  ([.[] | select(.before.version != .after.version or $from_k8s != $to_k8s)
    | [(.before.version // .after.version), .after.version]]
    + (if $from != $to then [[$from, $to]] else [] end))
  | unique[] | @tsv
' <<<"$transitions")
while IFS=$'\t' read -r before after; do
  [[ -n $before ]] && check_compatibility "$before" "$after"
done <<<"$pairs"

# Tuppr still checks full layer pulls from the nodes.
check_talos_installers() {
  local installer pid
  local -a pids=()
  while IFS= read -r installer; do
    probe_talos_installer "$installer" &
    pids+=("$!")
  done <<<"$installers"

  for pid in "${pids[@]}"; do
    wait "$pid" || error "Talos installer registry preflight failed (see image above)"
  done
}

probe_talos_installer() {
  local ref=$1 host image tag base_url manifest digest
  local accept='application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json'
  local -a fetch=(curl --fail --silent --show-error --location --proto "=https"
    --proto-redir "=https" --connect-timeout 10
    --max-time 100 --retry 1 --retry-all-errors --retry-max-time 150 -H "Accept: $accept")
  host=${ref%%/*}
  image=${ref#*/}
  tag=${image##*:}
  base_url="https://$host/v2/${image%:*}/manifests"
  if ! manifest=$("${fetch[@]}" "$base_url/$tag"); then
    echo "Unavailable Talos installer manifest: $ref" >&2
    return 1
  fi
  if jq -e '.manifests | type == "array"' <<<"$manifest" >/dev/null; then
    if ! digest=$(jq -er '
      [.manifests[] | select(.platform.os == "linux" and .platform.architecture == "amd64") | .digest]
      | first | strings | select(test("^sha256:[0-9a-f]{64}$"))
    ' <<<"$manifest") || ! manifest=$("${fetch[@]}" "$base_url/$digest"); then
      echo "Unavailable linux/amd64 Talos installer manifest: $ref" >&2
      return 1
    fi
  fi
  if ! jq -e '.schemaVersion == 2 and (.layers | type == "array" and length > 0)' <<<"$manifest" >/dev/null; then
    echo "Invalid Talos installer manifest: $ref" >&2
    return 1
  fi
  echo "Talos installer manifest is available: $ref"
}

if [[ -n $installers ]]; then
  check_talos_installers
fi

if [[ "$from_k8s" != "$to_k8s" ]]; then
  auth=()
  [[ -n "${GH_TOKEN:-}" ]] && auth=(-H "Authorization: Bearer ${GH_TOKEN}")
  published="$(curl -fsSL "${auth[@]}" "https://api.github.com/repos/kubernetes/kubernetes/releases/tags/v${to_k8s}" | jq -r '.published_at // empty')" || true
  if [[ -z "$published" ]]; then
    error "No kubernetes/kubernetes release v${to_k8s} found"
  else
    age_days=$(( ($(date -u +%s) - $(date -u -d "$published" +%s)) / 86400 ))
    if (( age_days < MIN_K8S_AGE_DAYS )); then
      error "Kubernetes v${to_k8s} was released ${age_days} day(s) ago; wait until it is ${MIN_K8S_AGE_DAYS} days old (re-run this check then)"
    else
      echo "Kubernetes v${to_k8s} released ${age_days} days ago"
    fi
  fi

  docker manifest inspect "ghcr.io/siderolabs/kubelet:v${to_k8s}" >/dev/null 2>&1 \
    || error "ghcr.io/siderolabs/kubelet:v${to_k8s} does not exist"
fi

if [[ "$fail" != 0 ]]; then
  echo "Upgrade path check failed." >&2
  exit 1
fi
echo "Upgrade path is supported."
