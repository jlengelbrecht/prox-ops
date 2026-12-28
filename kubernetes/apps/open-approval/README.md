# Open Approval inbox

This is an internal sign-in deployment of [v0.2.0](https://github.com/homelab-0/open-approval/releases/tag/v0.2.0). Existing Open Connector and Open Flow approvals continue to handle their own traffic. The Gate is off and Cilium admits only internal Envoy to the inbox. The Integration API has no ingress permission.

## Verify and enroll

1. Check the Authentik worker and the `open-approval-infra` and `open-approval` Flux Kustomizations. The migration hook must succeed before the service becomes ready. Verify the HTTPRoute is accepted and resolves the inbox Service.
2. Sign in at <https://approval.homelab0.org/> with the enrolled human Authentik administrator. Use a fresh sign-in to pick up the Authentik display name. Expect the homelab inbox with no requests. The first Person is a Tenant admin and belongs to the `reviewers` group. The Policy has no Integrations, Runtimes or allow rules. Group membership alone cannot authorize an action.
3. For additional people, verify the issuer and subject shown on the non-member page privately. Never post a subject, cookie or callback code. Edit the encrypted `homelab.yaml` entry in `infra/policy.sops.yaml` with SOPS, preserving existing bindings. Give each Person a permanent handle. Follow the [operator guide](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/deployment.md#enroll-people-and-register-runtimes) for membership and identity recovery. Verify each new membership with a fresh sign-in.
4. Before enabling real approvals, establish tested off-cluster database backups, enroll each human separately, revise the Authentik access policy for the intended audience, and verify one credential per Runtime against independent inbox sessions. Register a new Integration and isolate its provider before routing any calls. Advance the Runtime revision when changing bindings. Never enable a fallback to an existing shared credential.

## Delegate roles to Authentik

The encrypted Policy still supplies the initial roles during the upgrade. Add the enrolled human directly to `open-approval-admins` and `open-approval-reviewers` in Authentik before switching. The provider maps those memberships independently to `OpenApproval.Admin` and `OpenApproval.Reviewer`. Membership in `authentik Admins` permits sign-in but supplies neither application role.

After confirming the assignments and v0.2.0 rollout, follow the [role migration](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/deployment.md#use-identity-provider-roles). Set `role_source: oidc` in the encrypted Tenant file and remove static admins and the reviewers group in the same edit. Preserve the enrolled issuer, subject and handle. Verify the Policy reload and confirm the account label, both roles and Policy access in a new session. The sign-in provider cannot enroll people or change action rules.

## Operate

- Flux verified the retained `approval-db-pre-oidc-roles` VolumeSnapshot of the primary before migration 16. Its manifest was removed with prune protection. Keep it for recovery until the upgrade is accepted and durable backups are proven. Restore only into an isolated environment and invalidate restored sessions before serving traffic.

- Check [release evidence](https://github.com/homelab-0/open-approval/actions/runs/52229048086) and verify the chart and image as a pair. Update both digest pins together. Render the new version with the Flux post-render patches. The Job and service must still mount only the public database CA, use verified TLS and have the network policy labels. Only the Job receives the owner URL.
- Keep the OIDC client secret synchronized between the Authentik worker and service. Rotate the service login together with the service URL and the owner login together with the migration URL. Restart the service through GitOps after changing credentials. Policy is hot-reloaded.
- To withdraw the inbox, remove the HTTPRoute and HelmRelease through GitOps and retain the infrastructure and credentials. The database and namespace have prune protection. Replication and retained volumes do not provide point-in-time recovery. Follow the [upgrade and recovery procedure](https://github.com/homelab-0/open-approval/blob/v0.2.0/docs/deployment.md#upgrade-or-recover-an-installation) before changing schema versions.
