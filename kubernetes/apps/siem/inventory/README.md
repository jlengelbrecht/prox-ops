# CoPilot inventory proposal

**Review only.** No parent references these resources. Keep both active Flux paths unchanged until the operator approves a specific agent, data retention, outage window and rollback. Do not apply these directories by hand. The existing Flux owners must remain the sole owners of their StatefulSets.

The proposed first trial is one owner, one already enrolled non-manager agent ID and at most seven days. Nobody else should have access to the pilot. The local inventory persists in CoPilot's database and may enter backups. Removing a reader does not erase those records. Approve a supported cleanup procedure and verify recovery in isolation before the first real sync.

```mermaid
flowchart LR
  subgraph cp["soc-pilot · CoPilot pod"]
    C[Native Manager connector] -->|Loopback 55001| A[Nginx client]
  end
  subgraph siem["siem · Wazuh core pod"]
    B[Nginx policy and credentials] -->|Verified localhost TLS 55000| M[Wazuh Manager]
  end
  A -->|ClusterIP 55443 · mutual TLS| B
  M -->|One allowed agent| B
```

The only new Service is internal. No new gateway, public DNS, user role, webhook, model, paging or incident feed. Preserve the existing internal Authentik gate, native Entra sign-in and local recovery. No route to the Indexer or the direct Manager API. The Graylog incident collector will remain disconnected.

## Access and failure boundaries

- The connector uses a dedicated local Basic password. The server checks it only for the exact GET authentication path, replaces it with the Manager reader credential and sends a POST. The connector receives a short-lived Manager bearer token. A compromised connector could reuse it if another Manager route were ever exposed. Keep port 55000 on loopback and verify that no alternate network path exists.
- For inventory, only GET `/agents?limit=500` is accepted. The proxy constructs a fresh query for one ID with an explicit field list and limit of one. The returned fields are ID, hostname, IP, OS name, groups, enrollment and last-seen timestamps, version and status. Verify actual groups and customer assignment before treating the records as scoped. The client cannot choose additional IDs, fields or query parameters.
- Deny other paths and verbs including key retrieval, response actions and configuration access. [Wazuh 4.14.11](https://github.com/wazuh/wazuh/blob/v4.14.11/framework/wazuh/agent.py#L470-L472) authorizes key reads with the same action as inventory. [CoPilot v0.2.07](https://github.com/socfortress/CoPilot/blob/v0.2.07/backend/app/connectors/wazuh_manager/utils/universal.py) disables Manager peer verification. Use both network controls and mutually authenticated proxies. Do not use the dashboard or administrator account.
- Both pods share loopback across containers. The client leaf is mounted only in its sidecar. Every CoPilot container can contact that sidecar, so the server independently checks credentials. A process already inside the core pod has access to the underlying loopback API. Review both trust boundaries. No API tokens, credentials, agent data or access logs should appear in review output.
- Both proxy images use the same pinned stock Nginx as internal access. Renovate requires manual review for these pins. Each requests 10m CPU and 32 MiB memory, with caps of 200m and 96 MiB, plus an 8 MiB memory-backed temporary volume within the memory budget. No new PVC. Capacity, backup growth and actual utilization are unverified.
- Adding or replacing either sidecar requires a pod replacement. Wazuh has a single replica and its restart can interrupt ingestion, detection and paging, including loss of UDP events. A missing or invalid mount or failed proxy can also affect pod readiness. Check all secret keys and test configuration before switching paths. Schedule a staffed window, capture telemetry baselines and abort on any Wazuh regression. CoPilot retains OnDelete.

## Offline review

Run at the repository root with Kustomize, Python and PyYAML. Never publish rendered secret values or private diagnostics.

```sh
for stage in pki prepare manager client; do
  kustomize build "kubernetes/apps/siem/inventory/$stage" >/dev/null || exit 1
done
python3 -B -m unittest discover -s tests/copilot -p test_inventory.py -v
```

The static suite checks dormancy, retained workload settings and storage, proxy mounts, route scope, identity and policy. The isolated pod test of the proposed Nginx rules used synthetic credentials and certificates, test mount paths and a loopback destination in place of cluster DNS. Two synchronizations admitted one agent, excluded the other and cleared the agent indicator. Missing certificate, missing or incorrect password, key path, unrelated queries and writes were denied. The Manager credential and scope template logic were also exercised with synthetic Sprig inputs. This does not demonstrate a live ESO reconciliation, cross-pod isolation, certificate rollover, agent reassignment or deletion.

## Proposed activation sequence

Each stage requires a future reviewed change. Stop if any gate fails. Never run two Flux owners for one workload.

1. **Preflight.** Prove Cilium separation, DNS, TLS rollover, revocation, backup and deletion in a disposable multi-pod environment. Validate that the reader cannot reach any other agent or tenant. Record the approved scope privately. Select an existing agent that cannot be reassigned during the pilot. If no suitable agent exists, defer. Verify the SIEM baseline, current snapshots, local recovery and both namespaces.
2. **Identity only.** Add only `inventory/pki-ks.yaml` to the SIEM parent. Check both issuers, both CAs and leaf readiness in each namespace. Each CA is dedicated to this link. From the public issuer chain in each `inventory-leaf` certificate Secret, exchange only the public CA PEMs through Automation item `copilot-inventory-trust` fields `manager-ca` (siem) and `client-ca` (soc-pilot). Verify fingerprints independently. Never export private keys.
3. **Provision without a route.** In an approved private session use Wazuh's native RBAC to create a dedicated `copilot_inventory` user with one role and only an allow policy for `agent:read` on `agent:id:<approved-id>`. Confirm effective permissions and no other roles. Never use a wildcard. Save its password and the exact zero-padded ID in Automation item `wazuh-inventory-reader` fields `password` and `agent-id`. Save an independent random proxy password in `copilot-inventory` field `password`. Use distinct ASCII passwords of at least 24 characters. The CoPilot connector gets only the proxy password.
4. **Prestage secrets.** Add `inventory/prepare-ks.yaml` to the parent. Verify ESO Ready and key names without reading values. Validate matching public roots and secret projections privately. Never run `nginx -T` on a configured proxy. Rehearse the rollback before touching the core pod.
5. **Manager window.** In `wazuh/ks.yaml` add dependency `inventory-prepare` and change only the path to `./kubernetes/apps/siem/inventory/manager`. Preserve the existing namespace, ownership and all dependencies. Wait for Wazuh readiness, original claims, ingest, rule processing, normal notification health and backup monitoring. Verify the new port rejects clients without the dedicated certificate. Confirm there is no external listener.
6. **Client window.** In `copilot/ks.yaml` add dependencies `inventory-prepare` and `wazuh` and point the same owner at `./kubernetes/apps/siem/inventory/client`. Keep `copilot/access-ks.yaml` untouched. Follow the [OnDelete runbook](../copilot/README.md#ondelete-maintenance) with separate replacement approval. Check sign-in and existing Entra connectivity. Prove other sources cannot reach 55443, and the pilot cannot reach 55000 or 9200. Verify denial for bad TLS, credentials, methods and extra query parameters.
7. **Final data gate.** Saving the connector verifies immediately and can start scheduled collection. After separate live-data approval, configure only Wazuh-Manager in CoPilot with URL `http://127.0.0.1:55001`, user `inventory` and its proxy password. Verify two automatic 15-minute cycles and sidebar refresh, exactly the approved agent, correct customer mapping, no duplicates, no secondary data access and no extra notifications. Keep Indexer, provisioning, response, AI and Graylog off. Check daily and expire the trial on time.

## Rotation and withdrawal

- Monitor certificate expiry and reissuance. The proxies use variable leaf file paths and fresh TLS sessions. Projected files may take time to update. Test a new handshake after renewal. Static trust bundles and credential includes require an approved Nginx reload or planned pod replacement. ESO refresh alone does not update a running Nginx configuration. For CA succession, stage overlapping public bundles before switching leaf issuers, prove new trust and then remove the old roots. Review [cert-manager CA rotation](https://cert-manager.io/docs/configuration/ca/) before the renewal window.
- For suspected disclosure or withdrawal, revoke the dedicated user and invalidate active tokens, deny the link at the network boundary and remove the connector credentials. Check that existing sessions fail. Preserve unrelated network policies and authentication. Verify permitted cleanup of already synchronized records, transcripts and backups against retention obligations.
- Restore the original `copilot/entra` path and original dependencies, including a controlled OnDelete replacement. Restore `wazuh/app` and its original dependencies in a separate maintenance window. Verify each original StatefulSet, claim, native SIEM health and internal login. Only then withdraw the preparation and PKI Kustomizations in reverse order and retire the dedicated items and RBAC. Do not delete the namespaces, existing Wazuh CA, bootstrap credentials or PVCs.
