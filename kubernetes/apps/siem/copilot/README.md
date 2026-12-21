# CoPilot console pilot · review only

**Dormant.** The SIEM parent omits this directory and [the child Flux Kustomization](ks.yaml) is suspended. There is no automatic activation or sample-data Job. The first proposed release is a single-user, synthetic CoPilot console for checking the investigation workflow. No cloud AI, Talon, LiteLLM, Wazuh credentials, notifications, agent actions, scanners or Docker socket. No change to current SIEM sources or paging.

## What would run

```mermaid
flowchart LR
  H[Authorized workstation] -->|localhost port forward| UI
  subgraph pilot[Dedicated soc-pilot namespace · one pod · deny ingress and egress]
    UI[CoPilot static UI and Nginx 8080] -->|loopback| A[CoPilot API 5000]
    A -->|schema user| DB[(MySQL 8.4)]
    A -->|private bucket store| M[(MinIO)]
    A --> F[(Application files)]
    A --> K[Initial admin credential in memory]
  end
  E[External Secrets generator] -->|immutable Secret| pilot
```

The pod has no API token. Restricted Pod Security, non-root users, read-only roots, no added capabilities and no host mounts. The headless Service is for StatefulSet identity and publishes no ports. Every intended application listener uses loopback. The pod shares one trust boundary. An operator with port-forward rights can reach **any** listening port in the pod. Grant that permission only to a trusted operator. Do not grant general user access or expose the backend through ingress.

| Component | CPU request / limit | Memory request / limit | Ceph RBD |
|---|---|---|---|
| Frontend | 50m / 500m | 64 MiB / 256 MiB | None |
| Backend | 500m / 2 | 1 GiB / 3 GiB | 2 GiB |
| MySQL | 250m / 2 | 1 GiB / 2 GiB | 10 GiB |
| Object storage | 100m / 1 | 256 MiB / 1 GiB | 10 GiB |
| Total | 900m / 5.5 | 2368 MiB / 6400 MiB | 22 GiB logical |

Planning limits only. Include replication, filesystem overhead, scratch, image pulls and reserve separately. Capacity and placement have not been verified. One pod provides no HA. Keep this pilot disposable and limit it to synthetic data until coordinated backup, isolated restore and controlled retirement have been rehearsed.

## Differences from the upstream installation

- See [upstream Compose](https://github.com/socfortress/CoPilot/blob/v0.2.07/docker-compose.yml) and [DB bootstrap](https://github.com/socfortress/CoPilot/blob/v0.2.07/backend/copilot.py#L160-L174). This is a reduced Kubernetes adaptation. The published frontend and backend were resolved by digest from latest. Do not infer a release version from those tags. Review both digests together with database migrations. All four images are pinned and the Renovate path requires manual review.
- MySQL provisions the schema and its user. The tested non-production environment value skips CoPilot's server-level root provisioning. Its mandatory root setting is an unused placeholder. Retain both compatibility flags from the upstream recipe for this rehearsal. Verify vendor support and re-evaluate compatibility flags before production.
- This MinIO build follows the upstream stack and is old. The backend has full access to its isolated object store. Review support, advisories and narrower bucket grants before broader use. Do not attach an existing bucket.
- [Upstream first-user creation](https://github.com/socfortress/CoPilot/blob/v0.2.07/backend/app/auth/services/universal.py) emits generated credentials. The private output consumer extracts only the first admin password into a mode-0600 file on a backend-only memory volume. It discards other backend stdout and stderr, which limits diagnostics. No raw startup output should reach log aggregation. Resolve safe operational logging and audit coverage before production.
- Without external access, remote catalogs and connector health checks may fail. Do not enable broad egress to clear these warnings. This console uses the local incident database. Native Wazuh intake, SSO, live cases, AI and external reporting require separate decisions.

## Review without cluster access

From the repository root, use Python with PyYAML, Kustomize and kubeconform. The schema command reads public schema definitions and never contacts Kubernetes.

```sh
pilot=kubernetes/apps/siem/copilot
python3 -B -m unittest discover -s tests/copilot -v
{ cat "$pilot/ks.yaml"; echo "---"; kustomize build "$pilot/app"; } | kubeconform -strict -summary -schema-location default \
  -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
```

For an optional local rehearsal, preload the pinned Linux amd64 images into rootless Podman. Run `python3 -B tests/copilot/smoke.py` from the root. It uses a network-disabled pod, no published ports, ephemeral storage, synthetic credentials and a synthetic customer with three alerts. It runs the rendered probes, checks static HTML, rejects a foreign origin, authenticates through Nginx, restarts the backend, verifies the three records again and checks container logs for generated values. It removes the pod on exit. Fixtures cannot enroll live customers or send notifications outside the isolated pod. No browser rendering, cluster scheduling, Kubernetes policy enforcement, ESO generation, Ceph remount or restore is proven by that exercise.

## Proposed commissioning after separate approval

1. Verify amd64 capacity, ceph-block health, the ESO generator and controller, namespace policy, network isolation, image provenance and operator access. Review whether an isolated excluded-from-aggregation environment is needed for first login. Reject activation if the backend cannot keep bootstrap material private. No server-side dry run belongs in offline validation.
2. In a new reviewed GitOps change, reference `copilot/ks.yaml` from the SIEM parent and remove suspension only after approval. Reassess the offline inactivity test in that same change. Confirm the namespace and deny policy, three Bound claims, immutable Secret and four Ready containers. Verify failed external connections, including DNS, without exposing logs.
3. On a trusted workstation, use an authorized localhost-only port forward to pod `copilot-0` in `soc-pilot`, local port 18080 to pod port 8080. Open `http://127.0.0.1:18080` exactly. This is a loopback-only pilot over a Kubernetes tunnel. No public TLS endpoint or shared workstation access.
4. A human operator should retrieve `/run/first-login/admin` from the backend through a private, approved channel without a session transcript or terminal logging. Sign in as admin, rotate immediately, store the new credential in the approved vault, verify a second login and remove the initial file. Never paste the value into chat or an issue. If the pod disappears before rotation the memory file is lost. Stop and review recovery or an explicitly approved reset of the disposable pilot. Never re-enable raw startup logs.
5. Create only a synthetic unprovisioned customer. Check a three-alert exercise, ownership, case linkage, duplicate handling, browser navigation and logout. Verify absence of real connectors, new paging, privileged workflows and unexpected traffic. Stop forwarding when finished.

## Withdrawal and recovery

Close the port forward. Use a reviewed GitOps change to scale the StatefulSet to zero and verify it has stopped **before** removing its parent reference. Suspension alone does not stop a running workload. Verify that both the namespace and its default-deny NetworkPolicy remain after pruning. Both have pruning disabled. The immutable orphan Secret and retained volumes form a matched set. Do not regenerate credentials for retained data, delete the namespace or remove claims automatically. Require explicit approval for final disposal.

Before any upgrade, preserve matching database, object, file and secret recovery points. OnDelete avoids automatic rolling replacement on a template edit. A rescheduled pod can still start the new image. Rehearse every migration before changing the desired digests. Recover a prior schema using matching snapshots and images in isolation. A Git revert cannot undo database migrations.
