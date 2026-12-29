#!/usr/bin/env bash
# Sets up OpenBao after init: the admin and reader policies, OIDC login
# through authentik (groups openbao-admins / openbao-readers), the
# Kubernetes auth method, the snapshot job's role, the database engine with the
# Zabbix login, the Kubernetes secrets engine for the merge gate, KV and a
# login for Warpgate's secret backend, the root CA for SPIRE at pki-spire/ with
# the SPIRE server's login, and agent PAM (scripts/pam): the agent
# login on jwt/, the approver login on pam-oidc/, the audit tune and rate limit
# on kv/pam, and the throwaway secret kv/pam/live/poc-canary. Safe to run
# again: every step is an upsert. Only the first run writes the Zabbix static role, and that rotates
# Zabbix's password at once.
#
# Needs the 1Password item Automation/openbao-oidc (field oidc-client-secret,
# the same value authentik's OpenBao provider uses) and the authentik
# blueprint "OpenBao" applied, and the field OPENBAO_PASSWORD on
# Automation/postgres-cluster (the same password CNPG gives the openbao role).
#
# Rotating the client secret: authentik picks up a new 1Password value by
# itself, but OpenBao only when this script runs again. Until then new OIDC
# logins fail (existing tokens keep working), so run it with --token-stdin and
# a current admin token right after changing the field. Without one, a new
# root token takes the recovery key (bao operator generate-root).
#
# Token: the initial root token from Private/openbao-init, or, once that is
# revoked, an admin token pasted on stdin with --token-stdin (copy it from the
# web UI's user menu after an OIDC login).
#
# Run it yourself, signed in to 1Password as yourself, with kubectl access.
# --spire needs neither: it talks to https://bao.homelab0.org with a local bao
# and an admin token from the web UI, and touches nothing but SPIRE's setup:
#   mise x github:openbao/openbao@2.7.2 -- scripts/openbao-configure.sh --spire --check
#
# Usage:
#   scripts/openbao-configure.sh                 configure (root token from 1Password)
#   scripts/openbao-configure.sh --token-stdin   configure with a token read from stdin
#   scripts/openbao-configure.sh --revoke-root   revoke the initial root token, once an
#                                                admin has logged in through OIDC
#   scripts/openbao-configure.sh --spire         only the SPIRE root CA, policy and login,
#                                                over HTTPS; always reads the token from stdin
#   scripts/openbao-configure.sh --check         show the policy diff and run the agent PAM
#                                                guard, then stop; can follow --token-stdin
#                                                or --spire
set -euo pipefail
umask 077

NS=openbao
POD=openbao-0
CONTAINER=openbao
OPENBAO_URL=https://bao.homelab0.org
ROOT_REF=op://Private/openbao-init/root-token
OIDC_REF=op://Automation/openbao-oidc/oidc-client-secret
DB_REF=op://Automation/postgres-cluster/OPENBAO_PASSWORD
# OpenBao's templates, filled in with the username and password it stores.
DB_LOGIN='{{username}}:{{password}}'
DB_URL="postgresql://$DB_LOGIN@postgres-rw.database.svc:5432/postgres?sslmode=require"
REPO_DIR=$(cd "$(dirname "$0")/.." && pwd)
POLICY_DIR=$REPO_DIR/kubernetes/apps/openbao/openbao/config
POLICIES=(openbao-admin openbao-reader openbao-snapshot openbao-zabbix-db openbao-gate openbao-warpgate openbao-warpgate-tokens
  openbao-spire pam-agent pam-sync pam-approver)
AUTHENTIK=https://authentik.homelab0.org
DISCOVERY_URL=$AUTHENTIK/application/o/openbao/
# The harness tokens warpgate-kube-exec already gets: client_credentials on this
# provider, audience warpgate-agents, five minutes.
AGENT_DISCOVERY_URL=$AUTHENTIK/application/o/warpgate-agents/
# One harness for the proof of concept. codex and opencode join once it passes.
PAM_HARNESSES=(claude)

mode=configure
scope=all
token_source=root
for arg in "$@"; do
  case "$arg" in
    --token-stdin) token_source=stdin ;;
    --revoke-root) mode=revoke ;;
    --check) mode=check ;;
    --spire) scope=spire token_source=stdin ;;
    -h | --help) sed -n '2,/^set -euo/{/^set -euo/d;s/^# \{0,1\}//;p}' "$0"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

log() { printf '==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

unset OP_SERVICE_ACCOUNT_TOKEN OP_CONNECT_HOST OP_CONNECT_TOKEN
tools=(jq shred python3 git timeout)
target="the cluster pod $NS/$POD"
if [[ $scope == spire ]]; then
  [[ $mode != revoke ]] || die "--spire and --revoke-root can't be combined"
  POLICIES=(openbao-spire)
  target="OpenBao at $OPENBAO_URL"
  tools+=(bao)
  # Nothing from the caller's environment may point bao somewhere else or turn
  # off certificate checks: an admin token goes to this address.
  for name in $(compgen -e); do
    case $name in BAO_* | VAULT_*) unset "$name" ;; esac
  done
  export BAO_ADDR=$OPENBAO_URL
else
  tools+=(op kubectl)
fi
for tool in "${tools[@]}"; do
  command -v "$tool" >/dev/null || die "$tool not found"
done

# Fetch main into its tracking ref explicitly; FETCH_HEAD or a stale cached ref
# is not enough to establish that this checkout includes the current main.
GIT_TERMINAL_PROMPT=0 timeout --kill-after=2s 30s git -C "$REPO_DIR" fetch --quiet --no-tags \
  origin +refs/heads/main:refs/remotes/origin/main >/dev/null 2>&1 ||
  die "could not refresh origin/main; nothing was changed"
git -C "$REPO_DIR" rev-parse --verify --quiet 'refs/remotes/origin/main^{commit}' >/dev/null 2>&1 ||
  die "origin/main is missing; nothing was changed"
git -C "$REPO_DIR" merge-base --is-ancestor refs/remotes/origin/main HEAD >/dev/null 2>&1 ||
  die "this checkout is behind origin/main; update it before configuring"

cluster_reachable() {
  if [[ $scope == spire ]]; then
    # shellcheck disable=SC2033 # timeout runs the bao binary, not the function below
    timeout --kill-after=2s 20s bao status >/dev/null 2>&1
    return
  fi
  timeout --kill-after=2s 20s kubectl --request-timeout=15s -n "$NS" \
    exec "$POD" -c "$CONTAINER" -- true >/dev/null 2>&1
}
cluster_reachable || die "can't reach $target; nothing was changed"

work=$(mktemp -d -p "${XDG_RUNTIME_DIR:-/dev/shm}")
cleanup() {
  find "$work" -type f -exec shred -u {} + 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
case $(stat -f -c %T "$work") in
  tmpfs | ramfs) ;;
  *) die "$work is not RAM-backed; set XDG_RUNTIME_DIR to a tmpfs directory" ;;
esac

# bao inside the pod. The token goes in as the first line of stdin, never on a
# command line; after it comes the file named by $payload, if set (a JSON body
# or policy for a trailing "-"). With --spire, bao runs here instead and gets
# the token through its environment.
payload=""
bao() { # <args...>
  if [[ $scope == spire ]]; then
    # shellcheck disable=SC2033 # the bao binary again
    BAO_TOKEN=$(<"$work/token") timeout --kill-after=2s 20s bao "$@" <"${payload:-/dev/null}"
    return
  fi
  {
    cat "$work/token"
    printf '\n'
    if [[ -n $payload ]]; then cat "$payload"; fi
  } | timeout --kill-after=2s 20s kubectl --request-timeout=15s -n "$NS" \
    exec -i "$POD" -c "$CONTAINER" -- \
    sh -c 'read -r t; BAO_TOKEN=$t exec bao "$@"' bao "$@"
}
bao_json() { bao "$@" -format=json; }
bao_write_json() { # <path> <json-file>
  payload=$2 bao write "$1" - >/dev/null
}

# A full run reads from 1Password, so fail here, not halfway through.
if [[ $scope == all ]]; then
  op whoami --format json >"$work/whoami" 2>/dev/null || die "sign in to 1Password first: eval \"\$(op signin)\""
  [[ $(jq -r '.user_type // empty' "$work/whoami") != SERVICE_ACCOUNT ]] ||
    die "1Password is signed in as a service account; sign in as yourself"
fi

if [[ $token_source == stdin ]]; then
  log "Reading the token from stdin"
  # -s: at a terminal the token would otherwise echo, and end up in scrollback.
  if [[ -t 0 ]]; then
    IFS= read -rs -p "OpenBao token: " t || true
    echo
  else
    IFS= read -r t || true
  fi
  [[ -n ${t:-} ]] || die "no token on stdin"
  printf '%s' "$t" >"$work/token"
  unset t
else
  op read -n "$ROOT_REF" >"$work/token" 2>/dev/null || die "could not read $ROOT_REF"
fi

if ! bao_json token lookup >"$work/self" 2>"$work/token-error"; then
  cluster_reachable || die "can't reach $target; token lookup did not complete"
  # Only the API status and its error messages are shown. The CLI's full stderr
  # can include request details; keep it in tmpfs and redact the token itself.
  python3 -I - "$work/token-error" "$work/token" <<'PY' >&2
import pathlib
import re
import sys

raw = pathlib.Path(sys.argv[1]).read_text(errors="replace")[:16384]
token = pathlib.Path(sys.argv[2]).read_text(errors="replace")
status = re.search(r"(?m)^Code: ([0-9]{3})\. Errors:", raw)
section = raw[status.end():] if status else ""
messages = []
for line in section.splitlines():
    if not line.startswith("* "):
        continue
    message = line[2:].replace(token, "[redacted]") if token else line[2:]
    message = re.sub(r"[\x00-\x1f\x7f]", "", message)
    message = re.sub(r"\S{64,}", "[redacted]", message)[:300]
    messages.append(message)
    if len(messages) == 3:
        break
detail = "; ".join(messages) if messages else "no API error text returned"
code = f" (HTTP {status.group(1)})" if status else ""
print(f"error: OpenBao token lookup failed{code}: {detail}")
PY
  exit 1
fi
policies=$(jq -r '.data.policies | join(",")' "$work/self")
log "Token accepted (policies: $policies)"

oidc_accessor() { bao_json auth list | jq -r '."oidc/".accessor // empty'; }

if [[ $mode == revoke ]]; then
  [[ $policies == root ]] || die "this is not the root token; nothing was revoked"
  acc=$(oidc_accessor)
  [[ -n $acc ]] || die "OIDC login is not set up yet; run this script without --revoke-root first"
  members=$(bao_json read identity/group/name/openbao-admins 2>/dev/null |
    jq -r '.data.member_entity_ids // [] | length')
  [[ ${members:-0} -gt 0 ]] ||
    die "no one has logged in as an OpenBao admin yet. Log in at https://bao.homelab0.org (method OIDC) as a member of openbao-admins, then run this again"
  bao token revoke -self >/dev/null
  log "Root token revoked. A new one can only be made with the recovery key (bao operator generate-root)."
  log "Delete the now-useless root-token field from Private/openbao-init."
  exit 0
fi

# --- agent PAM gate ---------------------------------------------------------
# Before anything is written: a plain grant that overlaps a gated path removes
# the gate without an error, so refuse to run. See scripts/pam/policy_guard.py.
bao_list() { # <path> <file>: an empty list is exit 2 with {}, anything else stops the run
  local status=0
  bao list -format=json "$1" >"$2" 2>"$work/list-error" || status=$?
  if [[ $status != 0 ]]; then
    # kubectl exec reports the exit code on stderr; that line isn't an error of its own.
    sed -i '/^command terminated with exit code 2$/d' "$work/list-error"
    [[ $status == 2 && $(<"$2") == "{}" && ! -s "$work/list-error" ]] || die "could not list $1"
    echo '[]' >"$2"
  fi
}

read_each() { # <path> <jq for each entry> <jq for the whole list> [name to leave out]
  local name names
  bao_list "$1" "$work/gate-names"
  mapfile -t names < <(jq -r --arg skip "${4:-}" '.[] | select($skip == "" or . != $skip)' "$work/gate-names")
  for name in "${names[@]}"; do
    bao_json read "$1/$name" | jq --arg name "$name" "$2"
  done | jq -s "$3"
}

read_gate_state() {
  # The root policy has no text. Only this list may leave out a name: an entity, group or role
  # can be called root too.
  read_each sys/policies/acl '{($name): .data.policy}' 'add // {}' root >"$work/gate-policies.json"
  read_each identity/entity/name .data . >"$work/gate-entities.json"
  read_each identity/group/name .data . >"$work/gate-groups.json"
  local jwt_accessor pam_oidc_accessor
  bao_json auth list >"$work/gate-auth.json"
  jwt_accessor=$(jq -r '."jwt/".accessor // empty' "$work/gate-auth.json")
  pam_oidc_accessor=$(jq -r '."pam-oidc/".accessor // empty' "$work/gate-auth.json")
  echo '{}' >"$work/gate-roles.json"
  echo '{}' >"$work/gate-pam-oidc-roles.json"
  if [[ -n $jwt_accessor ]]; then
    read_each auth/jwt/role '{($name): .data}' 'add // {}' >"$work/gate-roles.json"
  fi
  if [[ -n $pam_oidc_accessor ]]; then
    read_each auth/pam-oidc/role '{($name): .data}' 'add // {}' >"$work/gate-pam-oidc-roles.json"
  fi
  jq -n --arg accessor "$jwt_accessor" --arg pam_oidc "$pam_oidc_accessor" \
    --slurpfile pam_oidc_roles "$work/gate-pam-oidc-roles.json" \
    --slurpfile policies "$work/gate-policies.json" --slurpfile entities "$work/gate-entities.json" \
    --slurpfile groups "$work/gate-groups.json" --slurpfile roles "$work/gate-roles.json" \
    '{jwt_accessor: $accessor, pam_oidc_accessor: $pam_oidc, pam_oidc_roles: $pam_oidc_roles[0],
      policies: $policies[0], entities: $entities[0], groups: $groups[0], roles: $roles[0]}' \
    >"$work/gate-state.json"
}

log "Reading live policies and identities"
read_gate_state
for p in "${POLICIES[@]}"; do
  log "Policy diff for $p (live, then repo)"
  jq -rj --arg p "$p" '.policies[$p] // ""' "$work/gate-state.json" >"$work/live-policy"
  python3 -I - "$work/live-policy" "$work/live-policy-normalized" \
    "$POLICY_DIR/$p.hcl" "$work/repo-policy-normalized" <<'PY'
import pathlib
import sys

for source, target in zip(sys.argv[1::2], sys.argv[2::2]):
    content = pathlib.Path(source).read_bytes()
    pathlib.Path(target).write_bytes(content.rstrip(b"\n") + b"\n" if content else b"")
PY
  diff -u --label "live/$p" --label "repo/$p" \
    "$work/live-policy-normalized" "$work/repo-policy-normalized" || true
done
python3 -I "$REPO_DIR/scripts/pam/policy_guard.py" "$POLICY_DIR" --live "$work/gate-state.json" ||
  die "the agent PAM guard refused this policy set; nothing was written"
log "The agent PAM guard passed"
if [[ $mode == check ]]; then
  log "--check: nothing was written"
  exit 0
fi

mount_type() { # <auth|secrets> <path/>
  bao_json "$1" list | jq -r --arg p "$2" '.[$p].type // empty'
}

# --- SPIRE root CA ----------------------------------------------------------
# The root every SPIRE identity in homelab0.org chains to. Its key is generated
# here and never leaves OpenBao except inside Raft snapshots. Replacing it
# means restarting every workload that has an identity, so it is created once
# and a later run leaves it alone.
configure_spire_root() {
  case $(mount_type secrets pki-spire/) in
    "")
      log "Enabling the PKI secrets engine at pki-spire/"
      bao secrets enable -path=pki-spire -description="root CA for SPIRE (homelab0.org)" pki >/dev/null ;;
    pki) ;;
    *) die "pki-spire/ is mounted, but it is not a PKI secrets engine" ;;
  esac
  bao_list pki-spire/issuers "$work/spire-issuers.json"
  if [[ $(jq length "$work/spire-issuers.json") == 0 ]]; then
    log "Generating the SPIRE root CA (10 years)"
    # The mount's limit applies to the root too, so raise it for this one call.
    jq -n '{max_lease_ttl: "87600h"}' >"$work/spire-tune.json"
    bao_write_json sys/mounts/pki-spire/tune "$work/spire-tune.json"
    jq -n '{
        common_name: "homelab0.org SPIRE root",
        organization: "homelab0",
        country: "US",
        issuer_name: "spire-root",
        key_type: "ec",
        key_bits: 384,
        ttl: "87600h"}' >"$work/spire-root.json"
    bao_write_json pki-spire/root/generate/internal "$work/spire-root.json"
  else
    log "The SPIRE root CA exists; leaving it alone"
  fi
  # On every run, in case an earlier one stopped with the limit still raised.
  log "Capping what pki-spire/ signs at 7 days"
  jq -n '{default_lease_ttl: "168h", max_lease_ttl: "168h"}' >"$work/spire-tune.json"
  bao_write_json sys/mounts/pki-spire/tune "$work/spire-tune.json"
}

# The SPIRE server: its service account only. A batch token can't be renewed,
# so SPIRE logs in again each time it needs a new CA, every few days.
write_spire_role() {
  log "Writing the Kubernetes auth role spire-server"
  jq -n '{
      bound_service_account_names: ["spire-server"],
      bound_service_account_namespaces: ["spire-server"],
      audience: "openbao",
      token_type: "batch",
      token_policies: ["openbao-spire"],
      token_ttl: "10m",
      token_max_ttl: "10m",
      token_no_default_policy: true}' >"$work/spire-role.json"
  bao_write_json auth/kubernetes/role/spire-server "$work/spire-role.json"
}

if [[ $scope == spire && $(mount_type auth kubernetes/) != kubernetes ]]; then
  die "Kubernetes auth isn't set up at kubernetes/; run this script without --spire first"
fi

# --- policies -------------------------------------------------------------
for p in "${POLICIES[@]}"; do
  log "Writing policy $p"
  payload=$POLICY_DIR/$p.hcl bao policy write "$p" - >/dev/null
done

if [[ $scope == spire ]]; then
  configure_spire_root
  write_spire_role
  log "Done. The SPIRE root CA is at $OPENBAO_URL/v1/pki-spire/ca/pem"
  exit 0
fi

# --- OIDC login through authentik ------------------------------------------
if [[ -z $(oidc_accessor) ]]; then
  log "Enabling the OIDC auth method at oidc/"
  bao auth enable -path=oidc -description="authentik (openbao-admins, openbao-readers)" oidc >/dev/null
fi
acc=$(oidc_accessor)

log "Configuring OIDC against authentik"
op read -n "$OIDC_REF" >"$work/oidc-secret" 2>/dev/null || die "could not read $OIDC_REF; does the item exist?"
jq -n --arg url "$DISCOVERY_URL" --rawfile secret "$work/oidc-secret" '{
    oidc_discovery_url: $url,
    oidc_client_id: "openbao",
    oidc_client_secret: $secret,
    default_role: "default"}' >"$work/oidc-config.json"
bao_write_json auth/oidc/config "$work/oidc-config.json" ||
  die "OpenBao refused the OIDC config. Check that authentik's OpenBao provider exists ($DISCOVERY_URL)"

# Only the two role groups may log in at all (bound_claims matches any listed
# value); the groups claim then decides the policies. Entities are keyed on
# authentik's sub (a stable hashed user id), not the username, which can be
# renamed or reused; the username is kept as alias metadata for display.
log "Writing the OIDC role default"
jq -n '{
    role_type: "oidc",
    user_claim: "sub",
    claim_mappings: {preferred_username: "username"},
    groups_claim: "groups",
    oidc_scopes: ["profile", "groups"],
    bound_claims: {groups: ["openbao-admins", "openbao-readers"]},
    allowed_redirect_uris: [
      "https://bao.homelab0.org/ui/vault/auth/oidc/oidc/callback",
      "http://localhost:8250/oidc/callback"],
    token_policies: ["default"],
    token_ttl: "1h",
    token_max_ttl: "8h"}' >"$work/role.json"
bao_write_json auth/oidc/role/default "$work/role.json"

# External identity groups: authentik group name -> OpenBao policy.
for pair in openbao-admins:openbao-admin openbao-readers:openbao-reader; do
  group=${pair%%:*} policy=${pair#*:}
  log "Mapping authentik group $group to policy $policy"
  jq -n --arg p "$policy" '{type: "external", policies: [$p]}' >"$work/group.json"
  bao_write_json "identity/group/name/$group" "$work/group.json"
  bao_json read "identity/group/name/$group" >"$work/group-read.json"
  id=$(jq -r '.data.id' "$work/group-read.json")
  if [[ $(jq -r '.data.alias.name // empty' "$work/group-read.json") != "$group" ]]; then
    jq -n --arg n "$group" --arg a "$acc" --arg id "$id" \
      '{name: $n, mount_accessor: $a, canonical_id: $id}' >"$work/alias.json"
    bao_write_json identity/group-alias "$work/alias.json"
  fi
done

# --- KV ------------------------------------------------------------------------
# Static credentials, read per path: Warpgate's target credentials and agent PAM.
kv_mount=$(bao_json secrets list | jq -c '."kv/" // empty')
if [[ -z $kv_mount ]]; then
  log "Enabling the KV v2 secrets engine at kv/"
  bao secrets enable -path=kv -version=2 -description="static credentials, read per path" kv >/dev/null
elif [[ $(jq -r '"\(.type) \(.options.version // "1")"' <<<"$kv_mount") != "kv 2" ]]; then
  die "kv/ is mounted, but it is not KV version 2; Warpgate can't read it"
fi

# --- agent PAM ----------------------------------------------------------------
# The policies are in kubernetes/apps/openbao/openbao/config/pam-*.hcl. The
# order matters because the guard above runs before anything is written: an
# agent identity must never exist without its role, and pam-oidc gets its role
# only after the pam-approvers group and alias exist. A run that stops before
# the role leaves nothing anyone can log in with, and the next run finishes it.
accessor_of() { # <path/>
  bao_json auth list | jq -r --arg p "$1" '.[$p].accessor // empty'
}

# reason and delivery reach the audit log in clear, so a request shows why an
# agent asked. Nested keys too: never name a secret's field reason or delivery.
log "Logging reason and delivery in clear on kv/"
jq -n '{audit_non_hmac_request_keys: ["reason", "delivery"]}' >"$work/kv-tune.json"
bao_write_json sys/mounts/kv/tune "$work/kv-tune.json"

log "Writing the rate limit pam-requests"
bao_write_json sys/quotas/rate-limit/pam-requests "$REPO_DIR/scripts/pam/pam-quota.json"

# Agent logins: the harness's Authentik ID token, one role per harness, bound
# on the username Authentik sends. No groups_claim and no default policy, so a
# claim can never add a policy; the guard refuses either.
case $(mount_type auth jwt/) in
  "")
    log "Enabling the JWT auth method at jwt/"
    bao auth enable -path=jwt -description="agent harnesses (authentik warpgate-agents)" jwt >/dev/null ;;
  jwt) ;;
  *) die "jwt/ is mounted, but it is not a JWT auth method" ;;
esac
jwt_acc=$(accessor_of jwt/)
log "Configuring JWT auth against authentik's warpgate-agents provider"
jq -n --arg url "$AGENT_DISCOVERY_URL" '{oidc_discovery_url: $url, bound_issuer: $url}' >"$work/jwt-config.json"
bao_write_json auth/jwt/config "$work/jwt-config.json" ||
  die "OpenBao refused the JWT config. Check that authentik's Warpgate Agents provider exists ($AGENT_DISCOVERY_URL)"

for harness in "${PAM_HARNESSES[@]}"; do
  name=agent-$harness
  log "Writing the JWT role $name"
  jq -n --arg name "$name" '{
      role_type: "jwt",
      user_claim: "preferred_username",
      bound_audiences: ["warpgate-agents"],
      bound_claims: {preferred_username: $name},
      token_policies: ["pam-agent"],
      token_no_default_policy: true,
      token_ttl: "20m",
      token_max_ttl: "20m"}' >"$work/agent-role.json"
  bao_write_json "auth/jwt/role/$name" "$work/agent-role.json"
  # Created ahead of the first login, so the page shows the name and
  # {{identity.entity.name}} in pam-agent matches the inbox path.
  log "Writing the entity $name"
  echo '{}' >"$work/entity.json"
  bao_write_json "identity/entity/name/$name" "$work/entity.json"
  bao_json read "identity/entity/name/$name" >"$work/entity-read.json"
  if ! jq -e --arg a "$jwt_acc" '.data.aliases // [] | any(.mount_accessor == $a)' "$work/entity-read.json" >/dev/null; then
    jq -n --arg n "$name" --arg a "$jwt_acc" --arg id "$(jq -r '.data.id' "$work/entity-read.json")" \
      '{name: $n, mount_accessor: $a, canonical_id: $id}' >"$work/entity-alias.json"
    bao_write_json identity/entity-alias "$work/entity-alias.json" ||
      die "could not alias $name on jwt/; a login before this run may own the alias. Merge or delete that entity, then run again"
  fi
done

# The approver login. It has to be its own mount: identity policies follow the
# entity, so any login on oidc/ also carries openbao-admin. Same authentik
# client and group as oidc/; the group's alias on this mount gives pam-approver
# only.
log "Writing the group pam-approvers"
jq -n '{type: "external", policies: ["pam-approver"]}' >"$work/approvers.json"
bao_write_json identity/group/name/pam-approvers "$work/approvers.json"
case $(mount_type auth pam-oidc/) in
  "")
    log "Enabling the OIDC auth method at pam-oidc/"
    bao auth enable -path=pam-oidc -description="approval page (pam-approvers)" oidc >/dev/null ;;
  oidc) ;;
  *) die "pam-oidc/ is mounted, but it is not an OIDC auth method" ;;
esac
pam_acc=$(accessor_of pam-oidc/)
bao_json read identity/group/name/pam-approvers >"$work/approvers-read.json"
if [[ $(jq -r '"\(.data.alias.name // "") \(.data.alias.mount_accessor // "")"' "$work/approvers-read.json") != "openbao-admins $pam_acc" ]]; then
  log "Aliasing authentik group openbao-admins to pam-approvers on pam-oidc/"
  jq -n --arg a "$pam_acc" --arg id "$(jq -r '.data.id' "$work/approvers-read.json")" \
    '{name: "openbao-admins", mount_accessor: $a, canonical_id: $id}' >"$work/approvers-alias.json"
  bao_write_json identity/group-alias "$work/approvers-alias.json"
fi

log "Configuring pam-oidc against authentik"
jq '.default_role = "pam-approver"' "$work/oidc-config.json" >"$work/pam-oidc-config.json"
bao_write_json auth/pam-oidc/config "$work/pam-oidc-config.json" ||
  die "OpenBao refused the pam-oidc config. Check that authentik's OpenBao provider exists ($DISCOVERY_URL)"
log "Writing the pam-oidc role pam-approver"
bao_write_json auth/pam-oidc/role/pam-approver "$REPO_DIR/scripts/pam/pam-approver-role.json"

# A random value that protects nothing, for proving the gate on the live
# cluster. Created once; made here and sent to OpenBao without being printed.
if ! bao read -format=json kv/metadata/pam/live/poc-canary >/dev/null 2>&1; then
  log "Creating kv/pam/live/poc-canary"
  python3 -I -c 'import json, secrets; print(json.dumps({"options": {"cas": 0}, "data": {"value": secrets.token_urlsafe(32)}}))' \
    >"$work/canary.json"
  bao_write_json kv/data/pam/live/poc-canary "$work/canary.json" || die "could not create kv/pam/live/poc-canary"
fi

configure_spire_root

# --- Kubernetes auth --------------------------------------------------------
# Roles are added with the workloads that use them. OpenBao reviews tokens
# with its own service account (system:auth-delegator, from the chart).
if [[ -z $(bao_json auth list | jq -r '."kubernetes/".accessor // empty') ]]; then
  log "Enabling the Kubernetes auth method at kubernetes/"
  bao auth enable -path=kubernetes -description="cluster service accounts" kubernetes >/dev/null
fi
log "Configuring Kubernetes auth"
jq -n '{kubernetes_host: "https://kubernetes.default.svc"}' >"$work/k8s.json"
bao_write_json auth/kubernetes/config "$work/k8s.json"

# The daily snapshot job (kubernetes/apps/openbao/snapshots): its service
# account only, a token that lives just long enough for one snapshot. The
# audience "openbao" must match the job's projected token: a token issued for
# the Kubernetes API is refused, and the job's token is useless anywhere else.
# Every future role sets the same audience.
log "Writing the Kubernetes auth role openbao-snapshot"
jq -n '{
    bound_service_account_names: ["openbao-snapshots"],
    bound_service_account_namespaces: ["openbao"],
    audience: "openbao",
    token_policies: ["openbao-snapshot"],
    token_ttl: "10m",
    token_max_ttl: "10m",
    token_no_default_policy: true}' >"$work/snapshot-role.json"
bao_write_json auth/kubernetes/role/openbao-snapshot "$work/snapshot-role.json"

# External Secrets, for Zabbix's namespace only. Same audience rule as above.
log "Writing the Kubernetes auth role zabbix-db"
jq -n '{
    bound_service_account_names: ["zabbix-openbao"],
    bound_service_account_namespaces: ["observability"],
    audience: "openbao",
    token_policies: ["openbao-zabbix-db"],
    token_ttl: "10m",
    token_max_ttl: "10m",
    token_no_default_policy: true}' >"$work/zabbix-role.json"
bao_write_json auth/kubernetes/role/zabbix-db "$work/zabbix-role.json"

# The merge gate's evidence worker (EPIC-051): its service account only.
log "Writing the Kubernetes auth role merge-evidence"
jq -n '{
    bound_service_account_names: ["merge-evidence"],
    bound_service_account_namespaces: ["steward"],
    audience: "openbao",
    token_policies: ["openbao-gate"],
    token_ttl: "10m",
    token_max_ttl: "10m",
    token_no_default_policy: true}' >"$work/gate-auth-role.json"
bao_write_json auth/kubernetes/role/merge-evidence "$work/gate-auth-role.json"

# Warpgate's secret backend: its service account only, target credentials
# under kv/warpgate. Warpgate's own secrets stay in 1Password. It renews this
# token itself, so the TTL is longer than the other roles'.
log "Writing the Kubernetes auth role warpgate"
jq -n '{
    bound_service_account_names: ["warpgate"],
    bound_service_account_namespaces: ["access"],
    audience: "openbao",
    token_policies: ["openbao-warpgate"],
    token_ttl: "1h",
    token_max_ttl: "24h",
    token_no_default_policy: true}' >"$work/warpgate-role.json"
bao_write_json auth/kubernetes/role/warpgate "$work/warpgate-role.json"

# The hourly job that rotates Warpgate's Kubernetes target token.
log "Writing the Kubernetes auth role warpgate-tokens"
jq -n '{
    bound_service_account_names: ["warpgate-tokens"],
    bound_service_account_namespaces: ["openbao"],
    audience: "openbao",
    token_policies: ["openbao-warpgate-tokens"],
    token_ttl: "10m",
    token_max_ttl: "10m",
    token_no_default_policy: true}' >"$work/warpgate-tokens-role.json"
bao_write_json auth/kubernetes/role/warpgate-tokens "$work/warpgate-tokens-role.json"

write_spire_role


# --- Kubernetes secrets engine ----------------------------------------------
# Short gate-reader tokens, one namespace per request. service_account_name mode
# creates nothing in the cluster, and "*" is safe here: a token can only exist
# where kubernetes/apps/openbao/gate-reader put an account, which is the
# allowlist. 10m is the shortest token Kubernetes issues. Revoking the lease
# doesn't revoke the token; to do that, delete the account and let Flux
# recreate it.
if [[ -z $(bao_json secrets list | jq -r '."kubernetes/".accessor // empty') ]]; then
  log "Enabling the Kubernetes secrets engine at kubernetes/"
  bao secrets enable -path=kubernetes -description="short tokens for gate-reader accounts" kubernetes >/dev/null
fi
log "Configuring the Kubernetes secrets engine"
jq -n '{kubernetes_host: "https://kubernetes.default.svc"}' >"$work/k8s-engine.json"
bao_write_json kubernetes/config "$work/k8s-engine.json"
log "Writing the Kubernetes secrets engine role gate-reader"
jq -n '{
    service_account_name: "gate-reader",
    allowed_kubernetes_namespaces: ["*"],
    token_default_ttl: "10m",
    token_max_ttl: "10m"}' >"$work/gate-role.json"
bao_write_json kubernetes/roles/gate-reader "$work/gate-role.json"

# Warpgate's k8s-read target. Rotated hourly and short, because a leaked token
# would skip Warpgate's approval; 4 hours survives 2 failed runs.
log "Writing the Kubernetes secrets engine role warpgate-k8s-read"
jq -n '{
    service_account_name: "warpgate-k8s-read",
    allowed_kubernetes_namespaces: ["access"],
    token_default_ttl: "4h",
    token_max_ttl: "4h"}' >"$work/warpgate-k8s-role.json"
bao_write_json kubernetes/roles/warpgate-k8s-read "$work/warpgate-k8s-role.json"

# Warpgate's k8s-admin target, role agent-write. Same short lifetime and hourly
# rotation as k8s-read, because a leaked token would skip Warpgate's approval.
log "Writing the Kubernetes secrets engine role warpgate-k8s-admin"
jq -n '{
    service_account_name: "warpgate-k8s-admin",
    allowed_kubernetes_namespaces: ["access"],
    token_default_ttl: "4h",
    token_max_ttl: "4h"}' >"$work/warpgate-k8s-admin-role.json"
bao_write_json kubernetes/roles/warpgate-k8s-admin "$work/warpgate-k8s-admin-role.json"

# --- database engine --------------------------------------------------------
# Writing the static role the first time rotates the password at once, so
# refuse unless both sides are ready: CNPG must have stopped managing the
# password, and External Secrets must be set up to fetch the new one.
log "Checking that Zabbix is ready to move to OpenBao"
kubectl -n database get cluster postgres -o json >"$work/cluster.json"
[[ $(jq -r '.spec.managed.roles[] | select(.name == "zabbix") | .passwordSecret // empty' "$work/cluster.json") == "" ]] ||
  die "CNPG still manages the zabbix password; merge the Zabbix change and let Flux apply it first"
kubectl -n observability get vaultdynamicsecret zabbix-db >/dev/null 2>&1 ||
  die "the External Secrets generator observability/zabbix-db is missing; merge the Zabbix change and let Flux apply it first"

# CNPG grants the membership, with Postgres' defaults. Changing the password
# also needs ADMIN OPTION, which CNPG can't set, and turning off INHERIT and SET
# means openbao can reset the password but not act as zabbix or read its data.
log "Giving the openbao Postgres role ADMIN OPTION on zabbix, without its privileges"
primary=$(jq -r '.status.currentPrimary // empty' "$work/cluster.json")
[[ -n $primary ]] || die "CNPG reports no primary for the postgres cluster"
kubectl -n database exec "$primary" -c postgres -- \
  psql -q -d postgres -v ON_ERROR_STOP=1 \
  -c 'GRANT zabbix TO openbao WITH ADMIN OPTION, INHERIT FALSE, SET FALSE' >/dev/null ||
  die "could not grant ADMIN OPTION; check that CNPG created the openbao role"

if [[ -z $(bao_json secrets list | jq -r '."database/".accessor // empty') ]]; then
  log "Enabling the database secrets engine at database/"
  bao secrets enable -path=database -description="CNPG roles rotated by OpenBao" database >/dev/null
fi

log "Configuring the connection to CNPG"
op read -n "$DB_REF" >"$work/db-password" 2>/dev/null || die "could not read $DB_REF; does the field exist?"
# sslmode=require, not verify-full: CNPG's CA renews every 90 days, and a copy
# here would expire and stop rotation.
jq -n --arg url "$DB_URL" --rawfile password "$work/db-password" '{
    plugin_name: "postgresql-database-plugin",
    allowed_roles: ["zabbix"],
    connection_url: $url,
    username: "openbao",
    password: $password}' >"$work/db-config.json"
bao_write_json database/config/cnpg "$work/db-config.json" ||
  die "OpenBao refused the database connection. Check that CNPG has reconciled the openbao role and the network policies are in place"

log "Writing the static role zabbix (rotates the password on first run)"
jq -n '{db_name: "cnpg", username: "zabbix", rotation_period: "720h"}' >"$work/zabbix-static.json"
bao_write_json database/static-roles/zabbix "$work/zabbix-static.json"

log "Done. Log in at https://bao.homelab0.org: method OIDC, role default (leave blank)."
log "Approve agent PAM requests at https://bao.homelab0.org/pam/"
if [[ $policies == root ]]; then
  log "Once that works as an admin, revoke the root token: scripts/openbao-configure.sh --revoke-root"
fi
