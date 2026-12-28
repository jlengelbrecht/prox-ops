# Open Approval inbox

This is an internal sign-in deployment of [v0.2.0](https://github.com/homelab-0/open-approval/releases/tag/v0.2.0). Existing Open Connector and Open Flow approvals continue to handle their own traffic. The Gate is off and Cilium admits only internal Envoy to the inbox. The Integration API has no ingress permission.

## Verify and enroll

1. Check the Authentik worker and the `open-approval-infra` and `open-approval` Flux Kustomizations. The migration hook must succeed before the service becomes ready. Verify the HTTPRoute is accepted and resolves the inbox Service.
2. Sign in at <https://approval.homelab0.org/> with the enrolled human Authentik administrator. Use a fresh sign-in to pick up the Authentik display name. Expect the homelab inbox with no requests. The enrolled operator should see both Admin and Reviewer and have access to the Policy page. The Policy has no Integrations, Runtimes or allow rules. Group membership alone cannot authorize an action.
3. For additional people, verify the issuer and subject shown on the non-member page privately. Never post a subject, cookie or callback code. Edit the encrypted `homelab.yaml` entry in `infra/policy.sops.yaml` with SOPS, preserving existing bindings. Give each Person a permanent handle. Follow the [operator guide](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/deployment.md#enroll-people-and-register-runtimes) for membership and identity recovery. Verify each new membership with a fresh sign-in.
4. Before enabling real approvals, establish tested off-cluster database backups, enroll each human separately, revise the Authentik access policy for the intended audience, and verify one credential per Runtime against independent inbox sessions. Register a new Integration and isolate its provider before routing any calls. Advance the Runtime revision when changing bindings. Never enable a fallback to an existing shared credential.

## Manage roles in Authentik

The Tenant uses `role_source: oidc`. In Authentik under **Directory → Groups**, add or remove the enrolled human directly in the appropriate groups.

| Group | ID token role | Access |
| --- | --- | --- |
| `open-approval-admins` | `OpenApproval.Admin` | Tenant oversight and the Policy page |
| `open-approval-reviewers` | `OpenApproval.Reviewer` | Decisions allowed by the request's action rules |

Assign both for an operator who needs both. Membership in `authentik Admins` allows sign-in but supplies neither application role. The issuer and subject determine which Person signs in. A display name change preserves the binding, audit trail and Runtime ownership.

Use a fresh sign-in after changing group membership. Verify the expected roles and Policy access. Removing a group alone leaves existing role sessions active for up to 15 minutes after token issuance.

### Urgent removal of a person's access

1. Remove the relevant Authentik memberships. If you cannot wait for session expiry, restrict inbox access while the change propagates. Keep operator access to GitOps and verify a second enrolled administrator if continued inbox administration is needed.
2. For an urgent removal without a sign-in replacement, suspend access by temporarily removing the Person from the encrypted Tenant Policy. Remove references to the handle and [update any affected Runtime registrations](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/runtime-registration.md#change-a-registration) together. There are currently no Runtimes. Check that Open Approval accepted the edit. [Membership removal](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/identity-recovery.md) ends the Person's sessions and unlinks their channel accounts. Confirm the old session fails. To restore access after the group change propagates, re-enroll only the same Person under the original handle and binding. Verify a fresh login and relink accounts as needed.
3. If the sign-in itself requires replacement, follow [Replace a sign-in](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/identity-recovery.md#replace-a-sign-in) instead of removing membership. The operator's `identity suspend` step blocks the Person's current sessions and channel decisions across replicas immediately on commit. Completing the recovery deletes the sessions. Suspension requires a verified replacement and a recovery operation. A Policy revert cannot lift it.

### Role mapping failure

Prefer repairing the Authentik mapping. The following fallback is limited to the current sign-in-only deployment with no Integrations, Runtimes, approval rules or outstanding work.

Before considering any switch to Policy roles, review every allow rule and referenced group. In Policy mode, a handle, named group or `represented_user` can independently allow a decision without the OIDC Reviewer role. Stop if any eligible Person would gain unintended permissions. If any rules or workloads exist, keep OIDC roles enabled and plan a separately reviewed migration.

For the empty workload configuration, edit the current encrypted Policy with SOPS. [Switch the role source](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/deployment.md#use-identity-provider-roles) to `policy` and set only `admins` and `groups.reviewers` to currently enrolled, authorized people. Preserve every other field including `runtimes` and `runtime_revision`. Deploy through GitOps, check the reload and verify access with a fresh sign-in.

While `role_source: policy` is active, Authentik group edits have no effect on Open Approval roles. Remove Admin and Reviewer assignments from `admins` and `groups.reviewers` in the encrypted Policy and verify the reload. To return to OIDC, confirm the intended group memberships first, remove both static lists in the same edit that restores `role_source: oidc`, and verify with a fresh sign-in.

## Operate

- Flux verified the retained `approval-db-pre-oidc-roles` VolumeSnapshot of the primary before migration 16. Its manifest was removed with prune protection. Keep it for recovery until the upgrade is accepted and durable backups are proven. Restore only into an isolated environment and invalidate restored sessions before serving traffic.

- Check [release evidence](https://github.com/homelab-0/open-approval/actions/runs/52229048086) and verify the chart and image as a pair. Update both digest pins together. Render the new version with the Flux post-render patches. The Job and service must still mount only the public database CA, use verified TLS and have the network policy labels. Only the Job receives the owner URL.
- Keep the OIDC client secret synchronized between the Authentik worker and service. Rotate the service login together with the service URL and the owner login together with the migration URL. Restart the service through GitOps after changing credentials. Policy is hot-reloaded.
- To withdraw the inbox, remove the HTTPRoute and HelmRelease through GitOps and retain the infrastructure and credentials. The database and namespace have prune protection. Replication and retained volumes do not provide point-in-time recovery. Follow the [upgrade and recovery procedure](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/deployment.md#upgrade-or-recover-an-installation) before changing schema versions.
