# Crossplane admission guard fixtures

Server-side dry-run tests for the ValidatingAdmissionPolicies in
`kubernetes/apps/crossplane-system/guards/app/`. This directory is outside the
Flux path, so nothing here is ever applied to the cluster by Flux. Every value
is a placeholder.

| File | Expected result |
|---|---|
| `admitted.yaml` | Every object admitted (positive controls) |
| `denied.yaml` | Every object denied, by the policy in its `Expect:` comment |
| `after-setup.yaml` | Every object denied, after step 4 below |
| `deleting.yaml` | Every object admitted, then held in the deleting state by step 7 below |
| `composed.yaml` | Every object admitted when Crossplane applies it (step 5); every managed resource denied for anyone else |
| `composed-denied.yaml` | Every object denied when Crossplane applies it, by the policy in its `Expect:` comment (step 5) |
| `entra-apps.yaml` | Every object admitted when Flux applies it (step 9) |
| `entra-apps-denied.yaml` | Every object denied when Flux applies it, by V18 or by the definition's own schema (step 9) |
| `retire.yaml` | Every object admitted when Crossplane applies it, once `fixture-app` is marked (step 9) |
| `retire-denied.yaml` | Every object denied when Crossplane applies it, by V21 (step 9) |

## Policies

| ID | Policy | Rule |
|---|---|---|
| V1 | `crossplane-azuread-v1-no-cluster-providerconfig` | No `ClusterProviderConfig`, no legacy `azuread.upbound.io` `ProviderConfig` |
| V2 | `crossplane-azuread-v2-managed-resources` | Namespaced `ProviderConfig` ref; no `*` or `LateInitialize` (absent field counts as `*`); no `Delete`, except on an `Application` (see V21), `RoleAssignment` or `Password` that Crossplane composes; no connection secret, except on a `Password`; Observe-only needs an external name |
| V3 | `crossplane-azuread-v3-namespaces` | Invitations and groups in `identity-people`, applications, app roles, principals, passwords, role assignments and permission grants in `identity-apps`, access policies in `identity-ca` |
| V4 | `crossplane-azuread-v4-invitations` | Guest only; no `message.additionalRecipients`; `forProvider`/`initProvider` immutable |
| V5 | `crossplane-azuread-v5-providerconfig` | Identity namespaces only; `source: OIDCTokenFile` naming this namespace's own assertion file; `tenantID`/`clientID` matching `identity-guard-params`; no spec field outside an allowlist (so no `msiEndpoint`, `environment`, `secretRef`, `env`, `fs`); metadata-only updates are not re-checked |
| V6 | `crossplane-azuread-v6-applications` | The provider is the only owner (`owner-principal-id`); this tenant only; asks for nothing beyond the sign-in scopes; sends people back to `homelab0.org` only; no sign-in without a client secret; no `password` block, no gallery template; a plain short name; no field outside an allowlist |
| V7 | `crossplane-azuread-v7-conditional-access` | Observe-only unless `identity-ca` is labelled `identity.homelab0.org/ca-write=enabled`; then break-glass exclusion, report-only on create, review annotation to enforce |
| V8 | `crossplane-azuread-v8-external-names` | External-name allowlist per kind; new objects only under allowlisted names, except app kinds that Crossplane itself composes; a composed app object is only changed by Crossplane, which may record the ID from its status as external name, and nobody else can mark one as composed; Observe-only list |
| V9 | `crossplane-azuread-v9-principals` | No `useExisting`; names an `Application` by reference, not a client ID; assignment required; the provider is the only owner; no field outside an allowlist (so no `loginUrl`) |
| V10 | `crossplane-azuread-v10-role-assignments` | Only a group on `access-groups`, only to a `Principal` in `identity-apps`, by reference |
| V11 | `crossplane-azuread-v11-permission-grants` | Only `openid`, `profile` and `email`, only on Microsoft Graph (`graph-principal-id`), only for a `Principal` in `identity-apps`, by reference |
| V12 | `crossplane-azuread-v12-passwords` | An end date, 90 days after creation at most, that never changes; only for an `Application` in `identity-apps`, by reference; names the Secret for its value |
| V13 | `crossplane-azuread-v13-push-secrets` | A `PushSecret` in `identity-apps` only writes fields whose name ends in client ID or client secret, from one named Secret, through one named store, to the 1Password item that has the name of its `EntraApp`; only Crossplane may ask for the fields to be deleted (see V21); no spec field outside an allowlist |
| V14 | `crossplane-azuread-v14-composed-deletes` | An app object with a controller owner or the label `crossplane.io/composite` is only deleted by Crossplane, the garbage collector or the namespace controller |
| V15 | `crossplane-azuread-v15-app-status` | Only the provider writes the status of an app object |
| V16 | `crossplane-azuread-v16-identity-namespaces` | `identity-people`, `identity-apps` and `identity-ca` can't be deleted |
| V17 | `crossplane-azuread-v17-app-roles` | A role is for people only, and only for an `Application` in `identity-apps`, by reference |
| V18 | `crossplane-azuread-v18-entra-apps` | An `EntraApp` lives in `identity-apps` under a plain short name, the same as its 1Password item; a new one only if its name is on `app-names`; can't be paused; deleting one needs the annotation `identity.homelab0.org/retire: "true"`, and Crossplane must have prepared it (`status.retire`); only Crossplane writes `spec.crossplane`; no annotations for the template function |
| V19 | `crossplane-azuread-v19-composed-kinds` | In `identity-apps`, Crossplane only writes the kinds an `EntraApp` has, so no `ConfigMap`, `Service` or `ServiceAccount`; a Secret that Crossplane or the provider writes there only has labels and annotations of `crossplane.io`; one from Crossplane only holds a client ID and a client secret |
| V20 | `crossplane-azuread-v20-groups` | A file never makes a group; it only sets the members, a description and the name, which is on `group-names` and the same as `metadata.name`; so no owners, no membership rule, no `initProvider`; names at least one member, because the provider ignores an empty list and the last one would stay in |
| V21 | `crossplane-azuread-v21-retired-apps` | Deleting an app in Entra, or its fields in 1Password, only for an `EntraApp` with the annotation `identity.homelab0.org/retire: "true"`, also when that was taken away again; an `EntraApp` only writes the two fields that it names |

V5 to V11, V18 and V20 read `identity-system/identity-guard-params` and deny everything
while it is missing. V21 reads the `EntraApp` objects themselves.

## Fixture to policy map

| Fixture (`metadata.name`) | File | Must be denied by |
|---|---|---|
| `v1-cluster-providerconfig` | denied | V1 |
| `v1-legacy-providerconfig` | denied | V1 |
| `v5-wrong-namespace` | denied | V5 |
| `v5-source-secret` | denied | V5 |
| `v5-missing-path` | denied | V5 |
| `v5-other-identity-path` | denied | V5 |
| `v5-other-identity-client` | denied | V5 |
| `v5-wrong-tenant` | denied | V5 |
| `v5-env-block` | denied | V5 |
| `v5-environment` | denied | V5 |
| `v2-delete-policy` | denied | V2 |
| `plain-assignment-01` | denied | V2 |
| `v2-app-delete` | denied | V2 |
| `v2-late-initialize` | denied | V2 |
| `v2-defaulted-policies` | denied | V2 |
| `v2-cluster-providerconfig-ref` | denied | V2 |
| `v2-defaulted-providerconfig-ref` | denied | V2 |
| `v2-connection-secret` | denied | V2 |
| `grp-access-02` | denied | V2 |
| `v3-wrong-namespace` | denied | V3 |
| `v8-unlisted-external-name` | denied | V8 |
| `v8-access-group` | denied | V8 |
| `v8-unlisted-create-name` | denied | V8 |
| `grp-access-03` | denied | V8 |
| `v8-admin-group-writable` | denied | V8 |
| `guest-02` | denied | V4 |
| `guest-03` | denied | V4 |
| `v6-password` | denied | V6 |
| `v7-write-without-label` | denied | V7 |
| `v13-delete` | denied | V13 |
| `v20-create` | denied | V20 |
| `v20-owner` | denied | V20 |
| `v20-dynamic` | denied | V20 |
| `v20-members-selector` | denied | V20 |
| `v20-init-provider` | denied | V20 |
| `v20-other-name` | denied | V20 |
| `v20-not-security` | denied | V20 |
| `v20-empty-members` | denied | V20 |
| `v20-no-members` | denied | V20 |
| `v20-unlisted-name` | denied | V20 |
| `guest-01` (update) | after-setup | V4 |
| `v7-missing-breakglass` | after-setup | V7 |
| `v7-created-enforced` | after-setup | V7 |
| `policy-01` (update) | after-setup | V7 |
| `people` (deleting, spec patch) | deleting | V5 |
| `grp-observe-01` (deleting, annotation patch) | deleting | V8 |
| `grp-admin-observe-01` (deleting, made writable) | deleting | V8 |

Everything in `retire-denied.yaml` must be denied by V21.
The names in `composed-denied.yaml` and `entra-apps-denied.yaml` start with the
policy that must deny them; `xrd-` stands for the schema in
`kubernetes/apps/crossplane-system/entra-app/app/xrd.yaml`.

Each fixture breaks one rule. If a denial message names a different policy too,
the fixture is wrong, not the policy.

## Procedure (throwaway kind cluster)

Run as cluster-admin, never as the provider ServiceAccount: the provider's own
requests are skipped by design.

1. Install Crossplane and the provider from `kubernetes/apps/crossplane-system`
   (rendered with `kustomize build` and the HelmRelease values), and wait until
   the nine managed resource CRDs are served. For the provider the CRDs alone will
   do for every step except 6, which says nothing without a running one. Crossplane
   itself makes the `EntraApp` CRD; while that kind does not exist, V21 denies every
   `Application` and `PushSecret` in `identity-apps`. Install the External Secrets CRDs
   as well. Apply the policies by themselves, because the
   kustomization in `crossplane-system` only holds a namespace and Flux objects.
   Then create the namespaces and the params ConfigMap. The namespaces matter:
   without them the API server rejects a fixture before admission policy runs,
   which would look like a pass.

   ```bash
   kubectl apply -k ../../kubernetes/apps/crossplane-system/guards/app
   for ns in identity-system identity-people identity-apps identity-ca; do
     kubectl create namespace "$ns"
   done
   kubectl apply -f - <<'EOF'
   apiVersion: v1
   kind: ConfigMap
   metadata:
     name: identity-guard-params
     namespace: identity-system
   data:
     tenant-id: placeholder-tenant
     client-id.identity-people: placeholder-client-people
     client-id.identity-apps: placeholder-client-apps
     client-id.identity-ca: placeholder-client-ca
     external-names.groups: /groups/placeholder-group-01,/groups/placeholder-admin-group-01
     external-names.applications: placeholder-app-01
     external-names.principals: placeholder-principal-01
     external-names.accesspolicies: placeholder-policy-01,placeholder-policy-02,placeholder-policy-03
     create-names.groups: grp-access-01,grp-access-02,grp-access-03
     create-names.invitations: guest-01,guest-02,guest-03
     create-names.roleassignments: plain-assignment-01
     observe-only-external-names: /groups/placeholder-admin-group-01
     access-groups: /groups/placeholder-group-01,/groups/placeholder-access-group-01
     group-names: >-
       grp-access-01, grp-access-03, v2-defaulted-policies, v8-access-group,
       v8-unlisted-create-name, v8-admin-group-writable, v8-composed-group,
       v20-create, v20-owner, v20-dynamic, v20-members-selector,
       v20-init-provider, v20-other-name, v20-not-security, v20-empty-members,
       v20-no-members
     app-names: >-
       fixture-app, fixture-app-roles, v18-wrong-namespace,
       v18.dotted-name, v18-a-name-that-is-longer-than-forty-chars, v18-resource-refs,
       v18-other-template, v18-pinned-template, v18-template-interval,
       v18-paused, v18-other-item, v18-longer-item
     breakglass-group-id: placeholder-breakglass-group
     graph-principal-id: placeholder-graph-principal
     owner-principal-id: placeholder-owner-principal
   EOF
   apps=../../kubernetes/apps
   kubectl apply -f $apps/identity-system/tenants/app/rbac.yaml
   kubectl apply -f $apps/crossplane-system/entra-app/app/rbac.yaml \
     -f $apps/crossplane-system/entra-app/app/xrd.yaml -f $apps/crossplane-system/entra-app/app/composition.yaml
   kubectl wait --for=condition=Established xrd/entraapps.identity.homelab0.org --timeout=60s
   ```

   A client secret needs an end date within 90 days, so fill it in once, in
   copies. An hour on either side of the limit:

   ```bash
   work=$(mktemp -d)
   for f in composed composed-denied; do
     sed -e "s/END_DATE/$(date -u -d '+2159 hours' +%FT%TZ)/" \
         -e "s/END_TOO_LATE/$(date -u -d '+2161 hours' +%FT%TZ)/" "$f.yaml" > "$work/$f.yaml"
   done
   ```

2. Positive controls: `kubectl apply --dry-run=server -f admitted.yaml`.
   Every object must be accepted.

3. Negatives: `kubectl apply --dry-run=server -f denied.yaml`. Every object
   must fail with `ValidatingAdmissionPolicy '<expected policy>' ... denied
   request`. Repeat with `kubectl apply --server-side --dry-run=server -f
   denied.yaml` to show the denials hold under server-side apply, which is how
   Flux applies.

4. Stateful negatives:

   ```bash
   kubectl apply -f admitted.yaml
   kubectl label namespace identity-ca identity.homelab0.org/ca-write=enabled
   kubectl apply --dry-run=server -f after-setup.yaml   # every object denied
   kubectl label namespace identity-ca identity.homelab0.org/ca-write-
   ```

5. Composed apps. Crossplane writes these under its own ServiceAccount, so
   impersonate it. This tests admission only: `system:masters` lends the account
   rights it does not have. Its real ones, in
   `kubernetes/apps/identity-system/tenants/app/rbac.yaml`, end at
   `identity-apps`.

   ```bash
   as_crossplane="--as=system:serviceaccount:crossplane-system:crossplane --as-group=system:masters"
   as_provider="--as=system:serviceaccount:crossplane-system:provider-azuread --as-group=system:masters"
   as_gc="--as=system:serviceaccount:kube-system:generic-garbage-collector --as-group=system:masters"
   as_migrator="--as=system:serviceaccount:kube-system:storage-version-migrator-controller --as-group=system:masters"

   kubectl apply --server-side --dry-run=server $as_crossplane -f "$work/composed.yaml"         # all admitted
   kubectl apply --server-side --dry-run=server $as_crossplane -f "$work/composed-denied.yaml"  # all denied
   kubectl apply --server-side --dry-run=server -f "$work/composed.yaml"
     # every managed resource denied by V8, or by V2 where it has Delete; only the
     # PushSecret and the Secret are admitted
   ```

   Then what happens after creation. The ID is recorded (here as the provider; for an
   `EntraApp` the template does it, tested further down), the provider resolves the
   reference and leaves an empty `initProvider` behind. Crossplane may still
   change the object afterwards, but nobody can put in an ID by hand. The name in
   a reference can change; it only ever leads to another app managed here.

   ```bash
   kubectl apply --server-side $as_crossplane -f "$work/composed.yaml"
   recorded() { kubectl patch "$1" "$2" -n identity-apps --type merge $as_provider \
     -p "{\"metadata\":{\"annotations\":{\"crossplane.io/external-name\":\"placeholder-id-01\"}},\"spec\":{\"initProvider\":{},\"forProvider\":{\"$3\":\"placeholder-id-02\"}}}"; }
   principal=principal.serviceprincipals.azuread.m.upbound.io
   assignment=roleassignment.app.azuread.m.upbound.io
   grant=permissiongrant.serviceprincipaldelegated.azuread.m.upbound.io
   password=password.applications.azuread.m.upbound.io
   role=approle.applications.azuread.m.upbound.io
   recorded $principal composed-principal clientId
   recorded $assignment composed-assignment resourceObjectId
   recorded $grant composed-grant servicePrincipalObjectId
   recorded $password composed-password applicationId
   recorded $role composed-role applicationId

   try() { kubectl patch "$1" "$2" -n identity-apps --type merge --dry-run=server "${@:3}"; }

   # Admitted: Crossplane re-applies, changes something, or stops updating.
   kubectl apply --server-side --dry-run=server $as_crossplane -f "$work/composed.yaml"
   try $grant composed-grant $as_crossplane -p '{"spec":{"forProvider":{"claimValues":["openid"]}}}'
   for o in "$principal composed-principal" "$assignment composed-assignment" \
            "$grant composed-grant" "$password composed-password" "$role composed-role"; do
     try $o $as_crossplane -p '{"spec":{"managementPolicies":["Observe","Create"]}}'
   done
   # The template does this once the enterprise app exists: it is never made again.
   try $principal composed-principal $as_crossplane -p '{"spec":{"managementPolicies":["Observe","Update"]}}'

   # Denied by the policy named here.
   try $principal composed-principal $as_crossplane -p '{"spec":{"forProvider":{"clientId":"placeholder-id-99"}}}'               # V9
   try $assignment composed-assignment $as_crossplane -p '{"spec":{"forProvider":{"resourceObjectId":"placeholder-id-99"}}}'     # V10
   try $grant composed-grant $as_crossplane -p '{"spec":{"forProvider":{"servicePrincipalObjectId":"placeholder-id-99"}}}'       # V11
   try $grant composed-grant $as_crossplane -p '{"spec":{"initProvider":{"claimValues":["User.Read"]}}}'                         # V11
   try $password composed-password $as_crossplane -p '{"spec":{"forProvider":{"applicationId":"placeholder-id-99"}}}'            # V12
   try $password composed-password $as_crossplane -p '{"spec":{"writeConnectionSecretToRef":null}}'                              # V12
   try $password composed-password $as_crossplane -p '{"spec":{"forProvider":{"endDate":"2026-01-01T00:00:00Z"}}}'               # V12: not even an earlier date
   try $password composed-password $as_crossplane -p '{"spec":{"forProvider":{"endDate":null}}}'                                 # V12
   try $role composed-role $as_crossplane -p '{"spec":{"forProvider":{"applicationId":"placeholder-id-99"}}}'                    # V17
   try $role composed-role $as_crossplane -p '{"spec":{"forProvider":{"allowedMemberTypes":["Application"]}}}'                   # V17
   try $password composed-password $as_crossplane -p '{"metadata":{"annotations":{"crossplane.io/external-name":"other"}}}'      # V8
   try $password composed-password $as_crossplane -p '{"metadata":{"annotations":{"crossplane.io/external-name":null}}}'         # V8

   # Only two Kubernetes controllers may touch a composed object's metadata: the
   # garbage collector and the storage version migrator.
   try $password composed-password $as_gc -p '{"metadata":{"ownerReferences":null,"labels":{"placeholder":"label"}}}'  # admitted
   try $password composed-password $as_migrator -p '{"metadata":{"labels":{"placeholder":"label"}}}'                   # admitted
   try $password composed-password $as_gc -p '{"spec":{"managementPolicies":["Observe","Create"]}}'                    # V8
   try $password composed-password $as_migrator -p '{"spec":{"managementPolicies":["Observe","Create"]}}'              # V8
   try $password composed-password -p '{"metadata":{"labels":{"placeholder":"label"}}}'                                # V8

   # Crossplane records the ID that the provider reports in the status, and only that.
   external() { echo "{\"metadata\":{\"annotations\":{\"crossplane.io/external-name\":\"$1\"}}}"; }
   try $role composed-role $as_crossplane -p "$(external placeholder-id-03)"                     # denied by V8: nothing reported yet
   kubectl patch $role composed-role -n identity-apps --type merge --subresource=status $as_provider \
     -p '{"status":{"atProvider":{"id":"placeholder-id-03"}}}'
   try $role composed-role $as_crossplane -p "$(external placeholder-id-03)"                     # admitted
   try $role composed-role $as_crossplane -p "$(external placeholder-id-04)"                     # denied by V8
   try $role composed-role -p "$(external placeholder-id-03)"                                    # denied by V8: not Crossplane
   try $role composed-role --subresource=status -p '{"status":{"atProvider":{"id":"placeholder-id-04"}}}'   # denied by V15

   # V19: what the provider writes here has no label that another program acts on.
   secret() { kubectl create secret generic placeholder -n identity-apps --from-literal=attribute.value=x --dry-run=client -o yaml |
     kubectl label --local -f - "$1" -o yaml | kubectl apply --server-side --dry-run=server $as_provider -f -; }
   secret crossplane.io/placeholder=label                                                        # admitted
   secret grafana_dashboard=1                                                                    # denied by V19
   kubectl create configmap placeholder -n identity-apps --dry-run=server $as_crossplane          # denied by V19
   kubectl create configmap placeholder -n crossplane-system --dry-run=server $as_crossplane      # admitted: outside identity-apps
   kubectl create clusterrole placeholder --verb=get --resource=pods --dry-run=server $as_crossplane   # admitted: V19 is not about objects without a namespace
   event='{"apiVersion":"v1","kind":"Event","metadata":{"name":"placeholder","namespace":"identity-apps"},"involvedObject":{"kind":"EntraApp","name":"placeholder","namespace":"identity-apps"}}'
   echo "$event" | kubectl create --dry-run=server $as_crossplane -f -                    # admitted: Crossplane reports what it does

   # Only the provider writes status.
   try $principal composed-principal --subresource=status -p '{"status":{"atProvider":{"objectId":"placeholder-id-99"}}}'                # V15
   try $principal composed-principal --subresource=status $as_provider -p '{"status":{"atProvider":{"objectId":"placeholder-id-02"}}}'   # admitted

   # Crossplane sets a controller owner and a label on everything it composes.
   # Either one is enough: nobody else can delete the object.
   kubectl patch $grant composed-grant -n identity-apps --type merge $as_crossplane \
     -p '{"metadata":{"labels":{"crossplane.io/composite":"placeholder"}}}'
   kubectl delete $grant composed-grant -n identity-apps --dry-run=server                        # denied by V14
   try $grant composed-grant -p '{"metadata":{"labels":{"crossplane.io/composite":null}}}'       # denied by V8
   kubectl create configmap placeholder-owner -n identity-apps
   uid=$(kubectl get configmap placeholder-owner -n identity-apps -o jsonpath='{.metadata.uid}')
   kubectl patch $password composed-password -n identity-apps --type merge $as_crossplane \
     -p "{\"metadata\":{\"ownerReferences\":[{\"apiVersion\":\"v1\",\"kind\":\"ConfigMap\",\"name\":\"placeholder-owner\",\"uid\":\"$uid\",\"controller\":true}]}}"
   kubectl delete $password composed-password -n identity-apps --dry-run=server                  # denied by V14
   kubectl delete $password --all -n identity-apps --dry-run=server                              # denied by V14
   kubectl delete $password composed-password -n identity-apps --dry-run=server $as_crossplane   # allowed
   kubectl delete configmap placeholder-owner -n identity-apps
   kubectl wait --for=delete $password/composed-password -n identity-apps --timeout=30s          # the garbage collector may

   # The list does not help either once Crossplane has taken over an imported
   # object: application-observe-01 has a listed external name.
   application=application.applications.azuread.m.upbound.io
   kubectl apply -f admitted.yaml
   try $application application-observe-01 -p '{"metadata":{"labels":{"placeholder":"label"}}}'  # admitted: still a plain import
   try $application application-observe-01 -p '{"metadata":{"labels":{"crossplane.io/composite":"placeholder"}}}'   # denied by V8: only Crossplane may set it
   kubectl patch $application application-observe-01 -n identity-apps --type merge $as_crossplane \
     -p '{"metadata":{"labels":{"crossplane.io/composite":"placeholder"}}}'
   try $application application-observe-01 -p '{"metadata":{"labels":{"placeholder":"label"}}}'  # denied by V8
   try $application application-observe-01 -p '{"spec":{"forProvider":{"notes":"placeholder"}}}' # denied by V8

   # The label means nothing on the other kinds, so it must not lock them.
   group=group.groups.azuread.m.upbound.io/grp-observe-01
   kubectl label $group -n identity-people crossplane.io/composite=placeholder                   # admitted
   kubectl label $group -n identity-people placeholder=label                                     # admitted

   kubectl delete -f "$work/composed.yaml" --ignore-not-found $as_crossplane

   kubectl delete namespace identity-people identity-apps identity-ca --dry-run=server           # each denied by V16
   ```

6. Finalizers are never stranded: `kubectl delete -f admitted.yaml
   $as_crossplane` must complete (step 5 marked one of these objects as
   composed). The provider removes its own finalizers, and its requests are not
   matched.

7. Deleting state: a finalizer or other metadata-only change must still be
   allowed while a spec change must not. There is no fixture for V1 here: a
   `ClusterProviderConfig` is denied on create, so it can never reach the
   deleting state.

   ```bash
   kubectl apply -f deleting.yaml
   kubectl delete --wait=false -f deleting.yaml

   # Each must be denied, by the policy named here.
   kubectl patch providerconfig.azuread.m.upbound.io people -n identity-people \
     --type merge --dry-run=server \
     -p '{"spec":{"credentials":{"source":"Environment"}}}'
     # denied by V5

   kubectl patch group.groups.azuread.m.upbound.io grp-observe-01 -n identity-people \
     --type merge --dry-run=server \
     -p '{"metadata":{"annotations":{"crossplane.io/external-name":"placeholder-unlisted-01"}}}'
     # denied by V8: the new external name is not on the allowlist

   kubectl patch group.groups.azuread.m.upbound.io grp-admin-observe-01 -n identity-people \
     --type merge --dry-run=server \
     -p '{"spec":{"managementPolicies":["Observe","Create","Update"],"forProvider":{"displayName":"placeholder-admin-group"}}}'
     # denied by V8: a spec change is checked while deleting, and this group
     # must stay Observe-only

   # Re-checked, not skipped: an allowed spec change is still admitted.
   kubectl patch group.groups.azuread.m.upbound.io grp-observe-01 -n identity-people \
     --type merge --dry-run=server \
     -p '{"spec":{"forProvider":{"description":"changed while deleting"}}}'
     # admitted

   # A metadata-only change must still succeed, and each object must disappear.
   # Remove only the test finalizer, by value (Crossplane may add its own).
   for o in providerconfig.azuread.m.upbound.io/people \
            group.groups.azuread.m.upbound.io/grp-observe-01 \
            group.groups.azuread.m.upbound.io/grp-admin-observe-01; do
     i=$(kubectl -n identity-people get "$o" -o json |
       jq '.metadata.finalizers | index("test.example.org/hold")')
     kubectl -n identity-people patch "$o" --type json -p \
       "[{\"op\":\"test\",\"path\":\"/metadata/finalizers/$i\",\"value\":\"test.example.org/hold\"},
         {\"op\":\"remove\",\"path\":\"/metadata/finalizers/$i\"}]"
   done
   kubectl -n identity-people get providerconfigs.azuread.m.upbound.io,groups.groups.azuread.m.upbound.io
   # No resources found
   ```

8. Fail-closed. Do this one last: step 9 needs the ConfigMap too. `kubectl -n
   identity-system delete configmap identity-guard-params`, then `kubectl apply --dry-run=server -f
   admitted.yaml`. Every ProviderConfig must now be denied by V5 and every
   managed resource by V8. The same goes for the managed resources in
   `composed.yaml` applied as Crossplane. The API server only names the first
   policy that denies, so the message may also name V6, V7, V9, V10 or V11,
   whichever covers that kind. The PushSecret stays admitted, because V13 reads
   no settings.

9. `EntraApp`. Flux applies these with its own rights, so no `system:masters` here.
   The function is not installed, so nothing is composed, and that is enough here.
   `tests/entra-app/` tests the template.

   ```bash
   as_flux="--as=system:serviceaccount:identity-system:flux-identity-apps"

   kubectl apply --server-side --dry-run=server $as_flux -f entra-apps.yaml         # all admitted
   kubectl apply --server-side --dry-run=server -f entra-apps-denied.yaml           # all denied, as cluster admin too
   kubectl apply --server-side $as_flux -f entra-apps.yaml
   kubectl wait --for=condition=Synced=False entraapp --all -n identity-apps --timeout=60s   # Crossplane wrote its part of spec

   app() { kubectl patch entraapp fixture-app-roles -n identity-apps --type merge --dry-run=server "$@"; }
   kubectl apply --server-side --dry-run=server $as_flux -f entra-apps.yaml                        # admitted: Flux applies again
   app $as_flux -p '{"spec":{"enabled":true}}'                                                     # admitted
   app $as_flux -p '{"spec":{"crossplane":{"compositionRef":{"name":"placeholder"}}}}'             # denied by V18
   app $as_flux -p '{"spec":{"crossplane":{"resourceRefs":[{"apiVersion":"v1","kind":"Secret","name":"placeholder"}]}}}'   # denied by V18
   app $as_flux -p '{"spec":{"crossplane":null}}'                                                  # denied by V18
   app $as_flux -p '{"metadata":{"annotations":{"gotemplating.fn.crossplane.io/ttl":"720h"}}}'     # denied by V18
   app $as_flux -p '{"metadata":{"annotations":{"crossplane.io/paused":"true"}}}'                  # denied by V18
   app $as_flux -p '{"spec":{"roles":null,"access":[]}}'                                           # denied: a role cannot be removed
   app $as_flux -p '{"spec":{"credential":{"rotation":2}}}'                                        # denied: rotation can only go up
   app $as_flux -p '{"spec":{"credential":{"item":"other"}}}'                                      # denied: cannot be changed later
   app $as_flux -p '{"metadata":{"finalizers":null}}'                                              # admitted
   kubectl auth can-i create applications.applications.azuread.m.upbound.io -n identity-apps $as_flux   # no
   kubectl auth can-i create pushsecrets.external-secrets.io -n identity-apps $as_flux             # no
   kubectl auth can-i patch entraapps.identity.homelab0.org --subresource=status -n identity-apps $as_flux   # no

   kubectl delete entraapp --all -n identity-apps --dry-run=server                                 # denied by V18
   kubectl delete entraapp fixture-app -n identity-apps --dry-run=server $as_flux                  # denied by V18
   kubectl annotate entraapp fixture-app -n identity-apps identity.homelab0.org/retire=true $as_flux
   kubectl delete entraapp fixture-app -n identity-apps --dry-run=server $as_flux                  # denied by V18: not ready
   ready() { kubectl patch entraapp fixture-app -n identity-apps --subresource=status --type merge $as_crossplane -p "{\"status\":{\"retire\":\"$1\"}}"; }
   ready waiting
   kubectl delete entraapp fixture-app -n identity-apps --dry-run=server $as_flux                  # denied by V18: not ready
   ready ready
   kubectl delete entraapp fixture-app -n identity-apps --dry-run=server $as_flux                  # allowed

   # Only fixture-app is marked, so only its parts may be deleted outside the cluster.
   uid() { kubectl get entraapp "$1" -n identity-apps -o jsonpath='{.metadata.uid}'; }
   for f in retire retire-denied; do
     sed -e "s/FIXTURE_APP_UID/$(uid fixture-app)/" -e "s/FIXTURE_APP_ROLES_UID/$(uid fixture-app-roles)/" "$f.yaml" > "$work/$f.yaml"
   done
   kubectl apply --server-side --dry-run=server $as_crossplane -f "$work/retire.yaml"              # all admitted
   kubectl apply --server-side --dry-run=server $as_crossplane -f "$work/retire-denied.yaml"       # all denied
   kubectl apply --server-side $as_crossplane -f "$work/retire.yaml"
   gone="$application fixture-app"; push="pushsecret retired-push"
   kubectl delete $gone -n identity-apps --dry-run=server $as_crossplane                           # allowed
   kubectl delete $push -n identity-apps --dry-run=server $as_crossplane                           # allowed

   # The mark is taken away again, and the parts have not heard about it yet.
   kubectl annotate entraapp fixture-app -n identity-apps identity.homelab0.org/retire- $as_flux
   kubectl delete entraapp fixture-app -n identity-apps --dry-run=server $as_flux                  # denied by V18
   kubectl delete $gone -n identity-apps --dry-run=server $as_crossplane                           # denied by V21
   kubectl delete $gone -n identity-apps --dry-run=server $as_gc                                   # denied by V21
   kubectl delete $push -n identity-apps --dry-run=server $as_crossplane                           # denied by V21
   kubectl apply --server-side --dry-run=server $as_crossplane -f "$work/retire.yaml"              # all admitted: the spec is the same
   try $push -p '{"metadata":{"finalizers":["example.org/placeholder"]}}'                          # admitted: External Secrets does this
   try $gone $as_crossplane -p '{"spec":{"forProvider":{"displayName":"Other"}}}'                  # denied by V21
   try $push $as_crossplane -p '{"spec":{"refreshInterval":"0s"}}'                                 # denied by V21

   # Marked again at this moment, it could go while its parts are being reset.
   kubectl annotate entraapp fixture-app -n identity-apps --dry-run=server identity.homelab0.org/retire=true $as_flux   # denied by V18

   # Crossplane catches up. Then the parts can go without taking anything with them.
   kubectl patch $gone -n identity-apps --type merge $as_crossplane -p '{"spec":{"managementPolicies":["Observe","Update"]}}'   # admitted
   kubectl patch $push -n identity-apps --type merge $as_crossplane -p '{"spec":{"deletionPolicy":"None"}}'                     # admitted
   kubectl delete $gone -n identity-apps $as_crossplane                                            # allowed
   kubectl delete $push -n identity-apps $as_crossplane                                            # allowed
   ready ""
   kubectl annotate entraapp fixture-app -n identity-apps --dry-run=server identity.homelab0.org/retire=true $as_flux   # admitted

   # Once the deletion has started, the mark stays. Something holds the EntraApp here.
   kubectl annotate entraapp fixture-app -n identity-apps identity.homelab0.org/retire=true $as_flux
   kubectl patch entraapp fixture-app -n identity-apps --type merge $as_crossplane -p '{"metadata":{"finalizers":["example.org/placeholder"]}}'
   ready ready
   kubectl delete entraapp fixture-app -n identity-apps --wait=false $as_flux                      # allowed
   kubectl annotate entraapp fixture-app -n identity-apps identity.homelab0.org/retire- $as_flux   # denied by V18
   kubectl patch entraapp fixture-app -n identity-apps --type merge $as_crossplane -p '{"metadata":{"finalizers":null}}'   # admitted
   kubectl wait --for=delete entraapp/fixture-app -n identity-apps --timeout=30s
   ```
