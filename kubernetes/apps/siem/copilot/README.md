# CoPilot console pilot

**Enabled through Flux.** The [SIEM parent](../kustomization.yaml) references [soc-copilot-pilot](ks.yaml), which waits for External Secrets, Cilium, Rook and the Ceph CSI drivers. There is no sample-data Job. This is a single-user, synthetic CoPilot console for checking the investigation workflow. No cloud AI, Talon, LiteLLM, Wazuh credentials, notifications, agent actions, scanners or Docker socket. No change to current SIEM sources or paging.

## Internal browser access

**Before changing the running pod**, save the current admin credential privately and verify it. Its initial copy lives on a memory volume. Replacing the pod removes the file, while the database keeps the original password hash. Never print it into chat, logs, tickets or recorded terminal sessions. Stop if the file is missing and login is unverified.

Open [CoPilot](https://copilot.homelab0.org) from the internal network. Authentik gates the whole console, including the API, with the `authentik Admins` binding and the existing agent exclusion. CoPilot still requires its own login. Sign out of CoPilot and then visit [outpost sign-out](https://copilot.homelab0.org/outpost.goauthentik.io/sign_out). An existing Authentik session can authorize a new visit.

The separate [access reconciliation](access-ks.yaml) depends on Authentik and the pilot. The internal HTTPS listener routes every request to a small proxy. Its [Authentik forward auth](https://docs.goauthentik.io/add-secure-apps/providers/proxy/server_nginx/) subrequest sends the session cookie and a fixed return URL. The CoPilot bearer and login body stay out of the check. Only outpost paths go directly to Authentik. A failed check denies access. After sign-in the browser lands at the console root. No deep links are sent to the identity provider.

## What runs

```mermaid
flowchart LR
  H[Internal browser] -->|HTTPS| G[envoy-internal]
  G -->|8080| P[Access proxy]
  P -->|Cookie check and callbacks| O[Authentik embedded outpost]
  P -->|Authorized requests on 8081| UI
  subgraph pilot[CoPilot pod · no egress]
    UI[Static UI and Nginx] -->|loopback| A[CoPilot API 5000]
    A -->|schema user| DB[(MySQL 8.4)]
    A -->|private bucket store| M[(MinIO)]
    A --> F[(Application files)]
    A --> K[Initial admin credential in memory]
  end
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
- Without external access, remote catalogs and connector health checks may fail. Do not enable broad egress to clear these warnings. This console uses the local incident database. Native Wazuh intake, native CoPilot SSO, live cases, AI and external reporting require separate decisions.

## Review without cluster access

From the repository root, use Python with PyYAML, Kustomize and kubeconform. The schema command reads public schema definitions and never contacts Kubernetes.

```sh
pilot=kubernetes/apps/siem/copilot
python3 -B -m unittest discover -s tests/copilot -v
{ cat "$pilot/ks.yaml" "$pilot/access-ks.yaml"; echo "---"; kustomize build "$pilot/app"; echo "---"; kustomize build "$pilot/access"; } | kubeconform -strict -summary -schema-location default \
  -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
```

Run `python3 -B tests/copilot/access_smoke.py` with the pinned Nginx and Python images cached in rootless Podman. This exercises both Nginx configurations against synthetic HTTP servers in a networkless pod. Verify the actual outpost separately.

For an optional local rehearsal, preload the pinned Linux amd64 images into rootless Podman. Run `python3 -B tests/copilot/smoke.py` from the root. It uses a network-disabled pod, no published ports, ephemeral storage, synthetic credentials and a synthetic customer with three alerts. It runs the rendered probes, checks static HTML, rejects a foreign origin, authenticates through Nginx, restarts the backend, verifies the three records again and checks container logs for generated values. It removes the pod on exit. Fixtures cannot enroll live customers or send notifications outside the isolated pod. No browser rendering, cluster scheduling, Kubernetes policy enforcement, ESO generation, Ceph remount or restore is proven by that exercise.

## Commissioning

1. Verify amd64 capacity, ceph-block health, the ESO generator and controller, namespace policy, network isolation, image provenance and operator access. Review whether an isolated excluded-from-aggregation environment is needed for first login. Reject activation if the backend cannot keep bootstrap material private. The bootstrap password must stay out of recorded sessions.
2. Check that the Flux Kustomization in `flux-system` reports Ready at the expected revision. Confirm the namespace and deny policy, three Bound claims, immutable Secret and four Ready containers. Verify failed external connections, including DNS, from the application pod without exposing logs.
3. For the first transition, verify the private credential before merge. The existing OnDelete workload requires one controlled replacement for the new listener. A GitOps-only rollout can use a temporary reviewed RollingUpdate override after the credential is secured. Restore OnDelete once ready. A merge with OnDelete alone leaves the old pod serving loopback only. Confirm the running revision matches the desired revision, all four containers are ready and the proxy is ready. Check the HTTPS route, certificate, anonymous redirect, non-admin denial, admin login and Authentik logout. Verify API requests without the outpost cookie are denied even with a bearer. Use a trusted operator's localhost-only tunnel to pod port 8080 on local port 18080 for maintenance only. Open `http://127.0.0.1:18080` exactly.
4. On a fresh installation, a human operator should retrieve `/run/first-login/admin` from the backend through a private, approved channel without a session transcript or terminal logging. Sign in as admin, rotate immediately, store the new credential in the approved vault, verify a second login and remove the initial file. Never paste the value into chat or an issue. If the pod disappears before rotation the memory file is lost. Stop and review recovery or an explicitly approved reset of the disposable pilot. Never re-enable raw startup logs.
5. Create only a synthetic unprovisioned customer. Check a three-alert exercise, ownership, case linkage, duplicate handling, browser navigation and logout. Verify absence of real connectors, new paging, privileged workflows and unexpected traffic. Stop forwarding when finished.

## Withdrawal and recovery

For browser-only withdrawal, remove the access Kustomization reference through GitOps. Verify removal of the route, DNS record, proxy, services and both allow policies. Keep the namespace default denial and local maintenance listener. Remove the provider from both outpost lists and retire the application and provider using explicit Authentik blueprint tombstones. Removing blueprint entries alone leaves the live objects behind.

To retire the whole pilot, withdraw browser access first and close any port forward. Use a reviewed GitOps change to scale the StatefulSet to zero and verify it has stopped **before** removing its parent reference. Suspension alone does not stop a running workload. Verify that both the namespace and its default-deny NetworkPolicy remain after pruning. Both have pruning disabled. The immutable orphan Secret and retained volumes form a matched set. Do not regenerate credentials for retained data, delete the namespace or remove claims automatically. Require explicit approval for final disposal.

Before any upgrade, preserve matching database, object, file and secret recovery points. OnDelete avoids automatic rolling replacement on a template edit. A rescheduled pod can still start the new image. Rehearse every migration before changing the desired digests. Recover a prior schema using matching snapshots and images in isolation. A Git revert cannot undo database migrations.
