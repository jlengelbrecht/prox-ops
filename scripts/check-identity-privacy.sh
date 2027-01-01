#!/usr/bin/env bash
# This repository is public. Real Entra IDs, tenant names and email addresses are
# not credentials, but they help an attacker. They belong in 1Password or in the
# private identity repository. This check looks for them in the identity folders.
#
# It only counts the lines per file and never reads the value itself, because the CI
# log is public too. To see the lines, run the same git grep on your own machine.
# Run it before you push. With a range it also looks at every commit in there,
# because a value that a later commit removes stays public:
#
#   scripts/check-identity-privacy.sh [origin/main..HEAD]
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

folders=(
  kubernetes/apps/crossplane-system
  kubernetes/apps/identity-system
  tests/crossplane-guards
  tests/entra-app
)

# Allowed: placeholders that start with one repeated digit (11111111-...), and
# Microsoft's own IDs, which are the same in every tenant: Microsoft Graph and its
# openid, profile and email permissions.
id='(?i)\b(?!(\d)\1{7}-)'
id+='(?!00000003-0000-0000-c000-000000000000)'
id+='(?!37f7f235-527c-4136-accd-4a02d197296e)'
id+='(?!14dad69e-099b-42c9-810b-d002981feec1)'
id+='(?!64a6cdd6-aab1-4aaf-94b8-3cc8405e90d0)'
id+='[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b'
tenant='(?i)[\w-]+\.onmicrosoft\.com'
email='(?i)[\w.+-]+@(?!example\.(?:com|org|net)(?![.-]?\w))(?!github\.com/)[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}'
declare -A patterns=([id]=$id [tenant]=$tenant [email]=$email)

commits=()
if [[ -n ${1:-} ]]; then
  list=$(git rev-list "$1") # fails on a range that does not exist
  mapfile -t commits < <(printf '%s' "$list")
fi

status=0
for kind in "${!patterns[@]}"; do
  for commit in "" "${commits[@]}"; do
    where=(--untracked)
    [[ -z $commit ]] || where=("$commit")
    # git grep: 0 = found, 1 = nothing found, anything else = the check itself failed.
    # -c gives [commit:]file:count.
    rc=0
    found=$(git grep -cIP -e "${patterns[$kind]}" "${where[@]}" -- "${folders[@]}") || rc=$?
    ((rc <= 1)) || { echo "The check for '$kind' did not run." >&2; exit 2; }
    ((rc == 0)) || continue
    status=1
    while read -r file; do
      echo "${file%:*}: ${file##*:} line(s) with what looks like a real $kind; keep it in 1Password or the private repository"
    done <<<"$found"
  done
done
((status)) || echo "No real IDs, tenant names or email addresses in the identity folders."
exit "$status"
