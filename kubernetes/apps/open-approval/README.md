# Open Approval inbox

[Open Approval v0.3.1](https://github.com/homelab-0/open-approval/releases/tag/v0.3.1) serves the internal inbox and a single read-only Proxmox pilot. Production clients still use their existing Open Connector and Discord approval paths.

## Proxmox status pilot

An isolated Open Connector client uses its own Runtime credential to reach `https://approval.homelab0.org/proxmox/mcp` through internal Envoy. Only the Gate can reach the pilot MCP listener, and only the Gate can reach the Integration API. The pilot listener uses the existing Proxmox backend account, its own transport secret and a one-tool allowlist. The ordinary relay cannot select it.

Envoy verifies the Gate with a BackendTLSPolicy. The Gate verifies the API and MCP DNS names over HTTPS. Each Service targets a TLS proxy on 8443 that forwards to loopback. cert-manager renews the leaf certificates. Check reloader rollouts after renewals. Rotate the dedicated MCP signing root before December 2028 by staging the new public CA alongside the old one in the Gate trust mount, rotating the issuer key pair in the 1Password item `proxmox-approval-ca` and reissuing the leaf. Confirm discovery before removing old trust. Never copy the signing key to the Gate.

The homelab Policy, in the 1Password item `open-approval-policy`, registers `proxmox-pilot` under `mcp-gate` at Runtime revision 2. Only the represented operator with a current Reviewer role can decide `proxmox.get_cluster_status`. Each approval covers one exact read. Requests expire after one hour. A grant lasts at most 15 minutes. There is no Discord vote, reusable access or write rule for the pilot.

1. Check Flux readiness for `proxmox-mcp`, `open-approval-infra` and `open-approval`. Confirm the new Policy was accepted. Missing bearer authentication on the pilot path should return 401.
2. Use the dedicated client's restricted connection to call `get_cluster_status` with empty arguments. Expect a pending request. Inspect the Runtime, represented person, action and scope in the inbox. After an approval, retry the identical call once and verify a live status response and a consumed grant. Stop on refusal or ambiguous errors. Keep tokens and raw infrastructure output private.
3. To retire the pilot, stop the client, [disable its Runtime](https://github.com/homelab-0/open-approval/blob/v0.3.1/docs/runtime-registration.md#emergency-containment) and remove the rule and registration at a higher Runtime revision. Remove the pilot HTTP route, Gate, dedicated listener, credentials and their network permissions through GitOps. Preserve the existing relay and database.

## Protected transport (SPIFFE)

A second Gate, `oa-approval-protected-gate`, runs next to the pilot's credential Gate. Callers and the service prove who they are with short-lived certificates from SPIRE instead of tokens. **It has no routes yet, so it can't call any tool.** The pilot doesn't use it.

| From | To | Port |
| --- | --- | --- |
| Pods in `spire-test` labelled `homelab0.org/open-approval: client`, with the identity `approval-client` | Protected Gate | 8443 |
| Protected Gate | Service | 8444 |

- The identities are in [`spire-server/identities`](../spire-server/identities/app/open-approval.yaml) and pin the image digest. **Change the digest there, in the HelmRelease and in the chart reference in one PR.** Otherwise the new protected Gate gets no identity and the upgrade fails.
- **If an image update fails, revert its whole PR.** Helm puts the old image back, but not the old identities. Until they're back too, the protected route stays closed and Helm reports the rollback as failed. The inbox and the pilot keep running.
- Never put a TLS proxy in front of these two ports. The Gate has to see the caller's own certificate.
- `approval-client` in `spire-test` logs `PASS` or `FAIL` once a minute: `kubectl -n spire-test logs deploy/approval-client -c caller`. It checks the authenticated health endpoint over a reused connection, that tools are closed, that a token is refused and that the service can't be reached directly. `approval-outsider` holds another valid identity and must be refused.
- The Gate's own `/readyz/identity` returns 200. `/readyz/workload` returns 503 until routes exist.
- Without SPIRE's agent on a node, the protected route there stops after about 5 minutes, or at once if a pod restarts. The inbox and the pilot keep running.
- Registering the first protected Policy is the point of no return for v0.2.0. Take a new snapshot first.

## Verify and enroll

1. Check the `open-approval-infra` and `open-approval` Flux Kustomizations. The migration hook must succeed before the service becomes ready. Verify the HTTPRoute is accepted and resolves the inbox Service.
2. Sign in at <https://approval.homelab0.org/> with the enrolled person's Entra account. Expect the homelab inbox. The enrolled operator should see both Admin and Reviewer and have access to the Policy page. Group membership alone cannot authorize an action.
3. For additional people, verify the issuer and subject shown on the non-member page privately. Never post a subject, cookie or callback code. Edit the `homelab.yaml` field of the 1Password item `open-approval-policy`, preserving existing bindings. The cluster picks it up within about 5 minutes. Give each Person a permanent handle. Follow the [operator guide](https://github.com/homelab-0/open-approval/blob/v0.3.1/docs/deployment.md#enroll-people-and-register-runtimes) for membership and identity recovery. Verify each new membership with a fresh sign-in.
4. Before moving production approval traffic, establish tested off-cluster database backups, enroll each human separately, review who is assigned to the Entra app, and verify one credential per Runtime against independent inbox sessions. Register a new Integration and isolate its provider before routing any calls. Advance the Runtime revision when changing bindings. Never enable a fallback to an existing shared credential.

## Manage roles in Entra

The Tenant uses `role_source: oidc`. Group membership is managed in the homelab-identity repo.

| Entra group | App role | Access |
| --- | --- | --- |
| `open-approval-admins` | `OpenApproval.Admin` | Tenant oversight and the Policy page |
| `open-approval-reviewers` | `OpenApproval.Reviewer` | Decisions allowed by the request's action rules |

Assign both for an operator who needs both. The issuer and subject determine which Person signs in. A display name change preserves the binding, audit trail and Runtime ownership.

Use a fresh sign-in after changing group membership. Verify the expected roles and Policy access. Removing a group alone leaves existing role sessions active for up to 15 minutes after token issuance.

### Urgent removal of a person's access

1. Remove the person from the Entra groups. If you cannot wait for session expiry, restrict inbox access while the change propagates. Keep operator access to GitOps and verify a second enrolled administrator if continued inbox administration is needed.
2. For an urgent removal without a sign-in replacement, suspend access by temporarily removing the Person from the Tenant Policy in 1Password. It takes about 5 minutes to reach the cluster. Remove references to the handle and [update any affected Runtime registrations](https://github.com/homelab-0/open-approval/blob/v0.3.1/docs/runtime-registration.md#change-a-registration) together. Check that Open Approval accepted the edit. [Membership removal](https://github.com/homelab-0/open-approval/blob/v0.3.1/docs/identity-recovery.md) ends the Person's sessions and unlinks their channel accounts. Confirm the old session fails. To restore access after the group change propagates, re-enroll only the same Person under the original handle and binding. Verify a fresh login and relink accounts as needed.
3. If the sign-in itself requires replacement, follow [Replace a sign-in](https://github.com/homelab-0/open-approval/blob/v0.3.1/docs/identity-recovery.md#replace-a-sign-in) instead of removing membership. The operator's `identity suspend` step blocks the Person's current sessions and channel decisions across replicas immediately on commit. Completing the recovery deletes the sessions. Suspension requires a verified replacement and a recovery operation. A Policy revert cannot lift it.

### Role mapping failure

Repair the Entra app role assignment with OIDC roles enabled. The previous sign-in-only Policy predates the pilot and cannot restore access. Reverting it would also roll back the Runtime revision. Any role-source migration needs a separate review of every action rule, including explicit self-review.

## Entra sign-in

People sign in to the inbox through the Entra app registration `open-approval`, managed in the homelab-identity repo.

- `open-approval-entra` holds the issuer, client ID, client secret and database URL for the service. The Entra values come from 1Password, where `scripts/open-approval-setup.sh` in the homelab-identity repo puts them. **The client secret lasts one year.** Rotate it with that script before `secretExpires`, or sign-in stops. The service restarts by itself when the Secret changes.
- `open-approval-policy-entra` is the Policy from 1Password with the Entra subject filled in. Removing the person in 1Password still gets through. **With more than one person, no Policy change gets through.** Before adding a second one, put the Entra subjects in the 1Password item and use that Policy directly.
- Never recreate the app registration. That changes everyone's subject.
- The service needs `dnsConfig` with `ndots: 1`. Without it, CoreDNS `autopath` answers a search-path name first. The Cilium rule for `login.microsoftonline.com` then often doesn't match, and sign-in times out.
- Sessions last about 10 minutes, not 15, because Entra backdates its tokens by 5 minutes.
- `jlengelbrecht` is a database login with the owner role, for identity recovery only. Its password is generated in the cluster. The audit trail records its name. Never give it to the service.

**Reverting doesn't bring Authentik back.** The old sign-in can't be reused. Going back needs a new Authentik subject and another recovery, or a restore of the snapshot `approval-db-pre-entra` with the Authentik app put back from git history (#2683) and the operator added to its two groups again. Keep the 1Password item `authentik-open-approval` as long as that snapshot.

## Operate

- **Daily backup:** `approval-db-dbdump` dumps the database at 07:27 UTC into an encrypted restic repository on the UNAS, outside Ceph. It keeps 7 daily, 5 weekly and 3 monthly copies, and an alert fires when none has succeeded for 26 hours. The restic password is the 1Password item `volsync-restic`.
- Its login `approval_dump` can read every table, bypasses row-level security and can't change any table. Without the bypass, the dump fails as a whole.
- The job fails, and keeps the older copies, if the database is missing or has lost its tables.
- The dump holds no login passwords. On a restore, CloudNativePG sets them again from the Secrets.
- When the protected Gate can't reach the service, look for `protected service call failed` in its log. `reason` says whether DNS, the connection, TLS, the identity or a timeout failed. An agent that gets `result_unavailable` must not retry: the tool may already have run, so check the provider first.
- To go back to v0.3.0, revert the whole upgrade PR. The image digest in the SPIRE identities has to match, and the older chart rejects the `dnsConfig` values.
- Four VolumeSnapshots of the primary are kept as a way back: `approval-db-pre-oidc-roles` (before migration 16), `approval-db-pre-0-3` (before migrations 17 to 21, restored and migrated on a copy before the upgrade), `approval-db-pre-entra` (before the move from Authentik to Entra) and `approval-db-pre-protected` (on v0.3.1, before the first protected Policy; restored and checked on a copy). Their manifests were removed with prune protection. Keep them until the upgrade is accepted and durable backups are proven. Restore only into an isolated environment and invalidate restored sessions before serving traffic. A restore loses every decision, spent grant and revocation made since.
- All four snapshots are older than the dump login's access. After restoring one, run `GRANT CONNECT ON DATABASE open_approval TO approval_dump` as the owner, or the nightly dump fails.
- v0.2.0 still runs on the current schema (v0.3.1 adds no migration), so Helm can roll back until the first protected Policy registration. After that, only roll forward. See the [upgrade guide](https://github.com/homelab-0/open-approval/blob/v0.3.1/docs/upgrade-recovery.md).

- Check [release evidence](https://github.com/homelab-0/open-approval/actions/runs/53080854546) and verify the chart and image as a pair. Update both digest pins together. Render the new version with the Flux post-render patches. The Job and service must still mount only the public database CA, use verified TLS and have the network policy labels. Only the Job receives the owner URL.
- Each Secret in `infra/externalsecret.yaml` is read from the 1Password item of the same name. Changes there reach the cluster within an hour. Rotate the service login together with the service URL and the owner login together with the migration URL. The service restarts by itself when `open-approval-entra` changes. Policy is hot-reloaded.
- To withdraw the inbox, remove the HTTPRoute and HelmRelease through GitOps and retain the infrastructure and credentials. The database and namespace have prune protection. Replication and retained volumes do not provide point-in-time recovery. Follow the [upgrade and recovery procedure](https://github.com/homelab-0/open-approval/blob/v0.3.1/docs/deployment.md#upgrade-or-recover-an-installation) before changing schema versions.
