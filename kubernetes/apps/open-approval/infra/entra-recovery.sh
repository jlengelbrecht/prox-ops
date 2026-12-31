#!/usr/bin/env bash
# Moves the one person in Open Approval's Policy from their Authentik sign-in to
# their Entra sign-in (an "identity recovery"). Prints no IDs. Safe to repeat.
#
# OPERATOR_URL_FILE  database URL of the named operator
# SERVICE_URL_FILE   database URL of the service
# /recovery          intent.json, issuer and the new Policy (../infra/entra.yaml)
set -euo pipefail

oa() {
  OA_DATABASE_URL_FILE=$SERVICE_URL_FILE OA_MIGRATION_DATABASE_URL_FILE=$OPERATOR_URL_FILE \
    OA_POLICY_DIR=/recovery/policy OA_OIDC_ISSUER=$(</recovery/issuer) /work/open-approval "$@"
}
handle=$(sed -n 's/.*"handle": *"\([^"]*\)".*/\1/p' /recovery/intent.json)

query() { psql "$(<"$OPERATOR_URL_FILE")" -XAtq -v ON_ERROR_STOP=1 "$@"; }

finished=$(query <<'SQL'
\set intent `cat /recovery/intent.json`
SELECT completed FROM identity_recoveries WHERE operation = (:'intent'::jsonb ->> 'operation')::uuid;
SQL
)
if [ "$finished" = t ]; then
  echo "PASS already moved to the Entra sign-in"
  exit
fi

# A repeat has to send the exact same document, so it uses the revision that the
# first attempt recorded.
query -o /work/intent.json <<'SQL'
\set intent `cat /recovery/intent.json`
SELECT :'intent'::jsonb || jsonb_build_object(
  'person_id', p.person_id, 'revision', coalesce(r.revision, p.revision))
FROM people p
LEFT JOIN identity_recoveries r
  ON r.person_id = p.person_id AND r.operation = (:'intent'::jsonb ->> 'operation')::uuid
WHERE p.tenant = :'intent'::jsonb ->> 'tenant' AND p.handle = :'intent'::jsonb ->> 'handle';
SQL
[ -s /work/intent.json ] || { echo "FAIL the person in the Policy is not in the database"; exit 1; }

oa identity suspend </work/intent.json
echo "PASS old sign-in suspended"
oa identity apply </work/intent.json
[[ $(oa identity status homelab "$handle") == *'"state":"active"'* ]] || { echo "FAIL not active"; exit 1; }
echo "PASS moved to the Entra sign-in"
