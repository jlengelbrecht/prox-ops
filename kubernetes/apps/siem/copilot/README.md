# CoPilot console pilot

**Enabled through Flux.** The [SIEM parent](../kustomization.yaml) references [soc-copilot-pilot](ks.yaml), which waits for External Secrets, Cilium, Rook and the Ceph CSI drivers. There is no sample-data Job. This is a single-user, synthetic CoPilot console for checking the investigation workflow. No cloud AI, Talon, LiteLLM, Wazuh credentials, notifications, agent actions, scanners or Docker socket. No change to current SIEM sources or paging.

## Internal browser access

**Transition.** The [Entra overlay](entra/) takes over from one-time admin commissioning. It replaces the single pod and briefly interrupts service. Verify a private local admin login and recovery credentials before merging. Keep the existing database, files, objects and service credentials. No Microsoft secret is provisioned by Flux.

Open [CoPilot](https://copilot.homelab0.org) from the internal network. Keep its only route on `envoy-internal`. Do not add public DNS, a Cloudflare tunnel rule or an external gateway binding. The browser returns to the private callback and must stay on the LAN. Authentik gates the whole console, including the API, with the `authentik Admins` binding and the existing agent exclusion. CoPilot still requires its own login. Sign out of CoPilot and then visit [outpost sign-out](https://copilot.homelab0.org/outpost.goauthentik.io/sign_out). An existing Authentik session can authorize a new visit.

The separate [access reconciliation](access-ks.yaml) depends on Authentik and the pilot. The internal HTTPS listener routes every request to a small proxy. Its [Authentik forward auth](https://docs.goauthentik.io/add-secure-apps/providers/proxy/server_nginx/) subrequest sends the session cookie and a fixed return URL. The CoPilot bearer and login body stay out of the check. Only outpost paths go directly to Authentik. The native Microsoft callback stays behind the cookie check and goes to CoPilot. A failed check denies access. After sign-in the browser lands at the console root. No deep links are sent to the identity provider.

### Offline console icons

The stock frontend tries to fetch missing icons from Iconify. Keep the browser policy at `connect-src 'self'`. The internal access proxy inserts one same-origin script into console HTML before Vue starts. It serves a small [preload](access/copilot-icons.js) from the existing ConfigMap behind the Authentik check. API and outpost responses skip the filter. The maintenance port bypasses this proxy and can still lack icons.

Renovate tracks both upstream image digests and the [icon data](../../../../tests/copilot/icons/package.json) separately. Icon data updates are reviewed monthly. Flux Local copies the frontend files from the pinned image without starting it and checks the generated file against the lockfile. A change to the loader, the literal icon names or their SVG data can require review. Runtime names supplied by connectors are outside this check.

From the repository root, with Python, PyYAML, npm and rootless Podman available, refresh only when required.

```sh
npm ci --prefix tests/copilot/icons --ignore-scripts --no-audit --no-fund
python3 tests/copilot/icons/generate.py --write
python3 tests/copilot/icons/generate.py
python3 -B tests/copilot/access_smoke.py
```

Review the SVG diff and [notices](../../../../tests/copilot/icons/NOTICES.txt) together. Only the access Deployment rolls for this change. After Flux reconciles, reload Users on the LAN and visually verify the sidebar, Add Email and both the presence and alignment of the trash icons without clicking them. Check that an unauthenticated asset request receives the Authentik redirect. Revert the proxy change through Git to roll back. Keep the browser policy and private route intact.

## Native Microsoft Entra sign-in

This change prepares connectivity only. Keep the Authentik gate and local recovery account. The [upstream SSO settings](https://github.com/socfortress/CoPilot/blob/v0.2.07/docs/user/ui/sso.md) add a Microsoft button to the login page. Expect an account chooser even with an existing Microsoft session. This is for the operator console only.

1. Review the single-tenant web registration and assignment-required enterprise application separately. The only redirect URI is `https://copilot.homelab0.org/api/auth/sso/azure/callback`. Assign the pilot operator individually. Confirm applicable MFA policy and restrict consent to delegated `openid profile email`. No application roles, monitoring permissions or Graph API access are needed for the backend.
2. Verify the replacement as described under [removing the overlay](#remove-the-temporary-overlay). Check Cilium policy import. From the backend verify tenant discovery, the expected issuer, token URL and signing keys over validated HTTPS at `login.microsoftonline.com`. Use public metadata only. Verify that DNS lookups for Graph and an unrelated domain fail. Keep native login off on failure.
3. Before real sign-in, exercise the callback with a harmless query marker. Check for the marker at the gateway, pod logs, audit trail and Loki without collecting real URLs. The [shared Envoy format](../../network/envoy-gateway-config/app/envoy.yaml) removes the query before stdout on both gateways. Confirm the callback path and status appear without the marker, including after upgrades. Alloy filters downstream only. Sanitized requests may now reach Loki, so monitor ingestion volume. If reverting to the default format, disable native SSO first and repeat the privacy check before re-enabling it. Keep access logs off in both Nginx layers.
4. In a private administrator session, create a dedicated expiring client secret and save it directly in 1Password. Record the expiry and rotation owner.
   In **Platform → Access → SSO**, enter tenant ID, application client ID, secret value and the exact redirect URI. Keep unrelated providers off. The [application model](https://github.com/socfortress/CoPilot/blob/v0.2.07/backend/app/auth/models/sso.py) stores the secret in the database. Restrict database access, snapshots and backups accordingly. Never put values in Git, commands, logs, PRs or chat.
5. Check for an existing user with the same email. [Existing accounts](https://github.com/socfortress/CoPilot/blob/v0.2.07/backend/app/auth/routes/sso.py) can sign in without a new allowlist check. Use a unique assigned operator address, start with the least privileged appropriate SOC role and verify role and customer scope. Keep the local recovery identity separate. Enable global SSO and Azure only.
6. In a fresh browser verify the Authentik challenge, Microsoft sign-in, return to the internal host and expected identity. Test cancellation, an unassigned user, an expired outpost session and separate logout from each layer. Recheck local login. When revoking access, remove the Entra assignment and CoPilot access, invalidate sessions and verify denial. Removing an allowlist entry alone is insufficient.

### Scope of outbound access

The [pilot policy](entra/networkpolicy.yaml) permits the exact Microsoft login name through cluster DNS and TCP 443 to the [addresses Cilium learns](https://docs.cilium.io/en/stable/security/policy/layer3/#dns-based). All four containers share this network namespace. The [CoPilot client](https://github.com/socfortress/CoPilot/blob/v0.2.07/backend/app/auth/services/sso.py) uses HTTPS with [certificate verification](https://www.python-httpx.org/advanced/ssl/). The network cannot distinguish tenant paths, other names sharing an allowed address, or non-TLS traffic to those IPs on port 443. Keep this exception limited to the pilot and reassess before adding live security data.

The [same-worker comparison](https://github.com/jlengelbrecht/prox-ops/pull/2489) reached discovery and signing keys three times over TLS 1.3. All three connections with Cilium `serverNames` timed out before TLS. The node proxy path needs separate diagnosis. Re-test it before restoring network-level SNI filtering. Do not open the node firewall or grant unrestricted HTTPS to resolve an identity failure.

**Rollback.** Disable Azure SSO in CoPilot, revoke the Entra credential and assignment, and check local recovery. Disabling the provider can leave its old secret in the database. Revoke it at Microsoft. To withdraw network access remove the policy from the overlay via GitOps and verify denial. Keep the comparison Jobs retired during rollback. For failed pod recovery use the isolated `app` base, verify the desired revision and follow the OnDelete procedure below. Preserve the Authentik route, claims and bootstrap Secret.

## What runs

```mermaid
flowchart LR
  H[Internal browser] -->|HTTPS| G[envoy-internal]
  G -->|8080| P[Access proxy]
  P -->|Cookie check and callbacks| O[Authentik embedded outpost]
  P -->|Authorized requests on 8081| UI
  subgraph pilot[CoPilot pod · restricted egress]
    UI[Static UI and Nginx] -->|loopback| A[CoPilot API 5000]
    A -->|schema user| DB[(MySQL 8.4)]
    A -->|private bucket store| M[(MinIO)]
    A --> F[(Application files)]
  end
  A -->|Code exchange and signing keys| MS[login.microsoftonline.com]
  E[External Secrets generator] -->|immutable Secret| pilot
```

The pod has no API token. Restricted Pod Security, non-root users, read-only roots, no added capabilities and no host mounts. The headless Service is for StatefulSet identity and publishes no ports. Only the access proxy can reach frontend port 8081. The API, database, object store and maintenance listener on 8080 use loopback. The access pod has no API token and can only reach cluster DNS, Authentik server and the frontend. The pod shares one trust boundary. An operator with port-forward rights can reach **any** listening port in the pod. Grant that permission only to a trusted operator. Do not grant general user access or expose the backend through ingress.

| Component | CPU request / limit | Memory request / limit | Ceph RBD |
|---|---|---|---|
| Frontend | 50m / 500m | 64 MiB / 256 MiB | None |
| Backend | 500m / 2 | 1 GiB / 3 GiB | 2 GiB |
| MySQL | 250m / 2 | 1 GiB / 2 GiB | 10 GiB |
| Object storage | 100m / 1 | 256 MiB / 1 GiB | 10 GiB |
| Access proxy | 10m / 500m | 32 MiB / 128 MiB | None |
| Total | 910m / 6 | 2400 MiB / 6528 MiB | 22 GiB logical |

Planning limits only. Include replication, filesystem overhead, scratch, image pulls and reserve separately. Physical storage headroom and utilization remain unverified. The single-instance pilot has no HA. Keep this pilot disposable and limit it to synthetic data until coordinated backup, isolated restore and controlled retirement have been rehearsed.

## Differences from the upstream installation

- See [upstream Compose](https://github.com/socfortress/CoPilot/blob/v0.2.07/docker-compose.yml) and [DB bootstrap](https://github.com/socfortress/CoPilot/blob/v0.2.07/backend/copilot.py#L160-L174). This is a reduced Kubernetes adaptation. The published frontend and backend were resolved by digest from latest. Do not infer a release version from those tags. Review both digests together with database migrations. All four images are pinned and the Renovate path requires manual review.
- MySQL provisions the schema and its user. The tested non-production environment value skips CoPilot's server-level root provisioning. Its mandatory root setting is an unused placeholder. Retain both compatibility flags from the upstream recipe for this rehearsal. Verify vendor support and re-evaluate compatibility flags before production.
- This MinIO build follows the upstream stack and is old. The backend has full access to its isolated object store. Review support, advisories and narrower bucket grants before broader use. Do not attach an existing bucket.
- [Upstream first-user creation](https://github.com/socfortress/CoPilot/blob/v0.2.07/backend/app/auth/services/universal.py) emits generated credentials. The private output consumer extracts only the first admin password into a mode-0600 file on a backend-only memory volume. It discards other backend stdout and stderr, which limits diagnostics. No raw startup output should reach log aggregation. Resolve safe operational logging and audit coverage before production.
- Remote catalogs and connector health checks may fail. Do not enable broad egress to clear these warnings. This console uses the local incident database. Native Wazuh intake, live cases, AI and external reporting require separate decisions.

## Review without cluster access

From the repository root, use Python with PyYAML, Kustomize and kubeconform. The schema command reads public schema definitions and never contacts Kubernetes.

```sh
pilot=kubernetes/apps/siem/copilot
python3 -B -m unittest discover -s tests/copilot -v
{ cat "$pilot/ks.yaml" "$pilot/admin-ks.yaml" "$pilot/access-ks.yaml"; echo "---"; kustomize build "$pilot/commission/secret"; echo "---"; kustomize build "$pilot/entra"; echo "---"; kustomize build "$pilot/access"; } | kubeconform -strict -summary -schema-location default \
  -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
```

Run `python3 -B tests/copilot/access_smoke.py` with the pinned Nginx, CoPilot frontend and Python images cached in rootless Podman. This exercises both Nginx configurations against synthetic HTTP servers in a networkless pod. Verify the actual outpost separately.

For an optional local rehearsal, preload the pinned Linux amd64 images into rootless Podman. Run `python3 -B tests/copilot/smoke.py` from the root. It uses a network-disabled pod, no published ports, ephemeral storage, synthetic credentials and a synthetic customer with three alerts. It runs the rendered probes, checks static HTML, rejects a foreign origin, authenticates through Nginx, checks a synthetic Entra redirect and cancellation without contacting Microsoft, disables SSO, checks local login, restarts the backend, verifies the three records again and checks container logs for generated values. It removes the pod on exit. Fixtures cannot enroll live customers or send notifications outside the isolated pod. No browser rendering, cluster scheduling, Kubernetes policy enforcement, ESO generation, Ceph remount or restore is proven by that exercise.

## Commissioning

### Adopting the original unused admin

The [previous overlay](commission/) was for the original, unclaimed SOC-06 admin only. Do not reapply it for SSO or recovery. A fresh installation or restore uses [app](app/) and the original OnDelete strategy. The temporary [preflight](admin-ks.yaml) waits for the ExternalSecret Ready condition before replacing the existing pod. External Secrets reads `copilot-admin/password` from the Automation store once, validates the generated format and publishes only a bcrypt hash. No other password is synchronized or changed.

The pinned application generates an admin credential on first creation and has no configured environment override for existing accounts. Before starting the API, the backend takes a database row lock, verifies one enabled factory admin with the default email, no recorded login and no pending password change, and updates only its password hash. This is a direct maintenance change outside CoPilot's application audit log. The field checks cannot establish that the account is unused by themselves. Require operator confirmation that the bootstrap credential has never been claimed. A completion marker on the retained files volume prevents reapplying the hash after a subsequent rotation. Never delete that marker as a password reset procedure.

Run `python3 -B tests/copilot/commission_smoke.py` to exercise the temporary overlay against an initialized network-disabled test database, including retained alerts, API password rotation and restart. If the preflight fails, check the item title and field metadata. A commissioning refusal stops the backend before serving traffic. Return to the base pod template and investigate privately. After Flux reconciles the base template, verify the desired StatefulSet revision and the identity of the failed pod. With OnDelete, an authorized operator must explicitly delete only the failed pod (`kubectl -n soc-pilot delete pod copilot-0`). Verify a replacement with a new UID at the desired revision, four ready containers and the original three claims bound. Preserve all claims and service credentials. A rollout rollback does not restore a previous password.

### Operator checks

1. Verify amd64 capacity, ceph-block health, the ESO generator and controller, namespace policy, network isolation, image provenance and operator access. Review whether an isolated excluded-from-aggregation environment is needed for first login. Reject activation if the backend cannot keep bootstrap material private. The bootstrap password must stay out of recorded sessions.
2. Check that the Flux Kustomization in `flux-system` reports Ready at the expected revision. Confirm the namespace and deny policy, three Bound claims, immutable Secret and four Ready containers. Verify denied connections and DNS outside the approved scope without exposing logs.
3. For the first transition, confirm the Automation item and unused account before merge. The commissioning overlay performs one controlled replacement for the new listener. Follow the removal procedure below after the initial login. Confirm the running revision matches the desired revision, all four containers are ready and the proxy is ready. Check the HTTPS route, certificate, anonymous redirect, non-admin denial, admin login and Authentik logout. Verify API requests without the outpost cookie are denied even with a bearer. Use a trusted operator's localhost-only tunnel to pod port 8080 on local port 18080 for maintenance only. Open `http://127.0.0.1:18080` exactly.
4. For this transition sign in as `admin` using the staged Login item. Rotate in CoPilot, save the final value in 1Password and verify a second login. Later edits in 1Password do not rotate CoPilot. On a fresh installation, a human operator should retrieve `/run/first-login/admin` from the backend through a private, approved channel without a session transcript or terminal logging. Sign in as admin, rotate immediately, store the new credential in the approved vault, verify a second login and remove the initial file. Never paste the value into chat or an issue. If the pod disappears before rotation the memory file is lost. Stop and review recovery or an explicitly approved reset of the disposable pilot. Never re-enable raw startup logs.
5. Create only a synthetic unprovisioned customer. Check a three-alert exercise, ownership, case linkage, duplicate handling, browser navigation and logout. Verify absence of real connectors, new paging, privileged workflows and unexpected traffic. Stop forwarding when finished.

### Remove the temporary overlay

The Entra overlay uses the clean base pod with RollingUpdate for one replacement. Verify a new pod UID, four ready containers, three original claims, no commissioning mounts and successful admin login. Then remove the strategy override in [transition.yaml](entra/transition.yaml) to restore OnDelete through reviewed GitOps. Remove the temporary preflight, dependency and hash Secret after the clean pod is running. Keep the ordinary immutable service credentials and all three claims. Keep other changes to image pins, schema or the pod template on hold until OnDelete is restored.

## Withdrawal and recovery

For browser-only withdrawal, remove the access Kustomization reference through GitOps. Verify removal of the route, DNS record, proxy, services and both allow policies. Keep the namespace default denial and local maintenance listener. Remove the provider from both outpost lists and retire the application and provider using explicit Authentik blueprint tombstones. Removing blueprint entries alone leaves the live objects behind.

To retire the whole pilot, withdraw browser access first and close any port forward. Use a reviewed GitOps change to scale the StatefulSet to zero and verify it has stopped **before** removing its parent reference. Suspension alone does not stop a running workload. Verify that both the namespace and its default-deny NetworkPolicy remain after pruning. Both have pruning disabled. The immutable orphan Secret and retained volumes form a matched set. Do not regenerate credentials for retained data, delete the namespace or remove claims automatically. Require explicit approval for final disposal.

Before any upgrade, preserve matching database, object, file and secret recovery points. OnDelete avoids automatic rolling replacement on a template edit. A rescheduled pod can still start the new image. Rehearse every migration before changing the desired digests. Recover a prior schema using matching snapshots and images in isolation. A Git revert cannot undo database migrations.
