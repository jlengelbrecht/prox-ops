# CoPilot Indexer monitoring proposal

**Review only.** The SIEM parent references neither stage. The current Wazuh and CoPilot owners retain their original paths. No secret, device, connector, ingress or ingestion change is part of merging this proposal. Do not apply the directories directly.

**Architecture gate.** Wait for the Graylog decision before activating. Verify whether the pinned CoPilot release can use an independent backend for Graylog events. If it requires the same connector, decide which function takes priority. Do not widen this gateway for event collection or assign a second product administrative access to Wazuh. The Manager inventory overlays are a separate proposal. These workload overlays each extend the active base, so switching between proposals would remove the other sidecars. Compose and retest both explicitly if both are needed.

## Scope

```mermaid
flowchart LR
    subgraph c["soc-pilot · existing CoPilot pod"]
        CP[Native Indexer connector] -->|Basic on loopback 19200| Client[nginx client]
    end
    subgraph s["siem · existing Wazuh core pod"]
        Gateway[nginx gateway] -->|Verified localhost TLS 9200| Indexer[Wazuh Indexer]
    end
    Client -->|ClusterIP 19443 · mutual TLS| Gateway
```

| Accepted GET from CoPilot | Returned information |
|---|---|
| `/_cluster/health` | Cluster name, aggregate health and counts |
| `/_cat/allocation?format=json` | Node name and disk used, available, total and percent |
| `/_cat/indices?format=json` | One explicitly approved dated index with name, document count, store size, replicas and health |

Only the last row is index-scoped. The first two span the cluster. Use only for the owner. The Homelab record and customer filter do not provide tenant isolation. No document reads, search, aliases, writes, alerts, cases, actions, AI or Graylog pipeline access. Do not use this as a family portal. An expired or missing index is a coverage gap. Do not fall back to a wildcard.

CoPilot's native client does not verify remote certificates. Keep its local hop within the pod. The stock nginx client verifies the Service DNS name with a dedicated CA and presents a separate client certificate. The gateway requires the client CA, specific common name and local Basic credential. It constructs fixed requests, strips caller headers and bodies, authenticates as a dedicated reader and verifies the Indexer against its existing public CA. The supplied policies allow service DNS and one TCP link. Network policy selects pods, so all containers sharing either network namespace remain within that trust boundary. Verify the effective union of policies before activation.

Use separate random 48-character alphanumeric passwords. CoPilot stores its own connector password. The gateway-only Secret contains equivalent credentials for both accounts. Protect ESO, etcd, database and backups accordingly. Never print the Secret, rendered includes, nginx configuration dump or authentication traffic. No credentials belong in Git.

## Proposed rollout after separate approval

1. **Preflight.** Select one exact existing Wazuh date, a short end time and an owner. Verify backups, tested restore, resources, Pod Security, current Flux paths, Cilium enforcement, DNS and log redaction. The two stock sidecars together request 20m CPU and 64 MiB, with combined limits of 400m and 192 MiB. Each has an 8 MiB memory-backed temporary volume. No new PVC. Capacity and production recovery remain unverified. Schedule a maintenance window. Replacing the single core pod can lose UDP logs and interrupt detection and paging.
2. **Trust.** In a future reviewed change reference only `indexer-monitor/pki-ks.yaml` in the SIEM parent. Confirm both dedicated local CAs and both leaves are Ready. Copy only the public gateway and client CA certificates into the Automation item `copilot-indexer-monitor-trust` fields `gateway-ca` and `client-ca`. Verify fingerprints. Keep CA keys in their own namespaces.
3. **Native account.** In a separately approved private admin session use native Indexer security management to create a dedicated role and internal user, both named `copilot_overview`. Check for collisions first. Use the [tested role](../../../../tests/copilot/indexer/role.yml) with its single synthetic index replaced by the approved date. Assign just that role with no backend groups or other privileges. Audit existing global mappings. Store the password and full dated index name in `wazuh-indexer-monitor` fields `password` and `index`. Verify direct denials of search, document access, other index stats and writes. Raw cluster state and node stats privileges exceed dashboard needs. Never give this account to CoPilot. No privileged automation or changes to the existing security sync are included.
4. **Prepare.** Store an independent local password in `copilot-indexer-monitor` field `password`. Reference `indexer-monitor/prepare-ks.yaml` only once the prerequisites exist. Check Ready conditions, required key names, matching trust, and successful template validation without revealing values. A failed refresh may retain old credentials. Provisioning one customer does not configure any connector.
5. **Stage gateway then client.** Retain the same Flux owners and dependencies. Change `wazuh/ks.yaml` to depend additionally on `indexer-monitor-prepare` and point at `./kubernetes/apps/siem/indexer-monitor/gateway`. Preserve the target namespace. The overlay explicitly supplies the ESO 1.1.1 admission default `noUpper: false` for four existing generators. Confirm the original Wazuh services, feeds, notifications, identity, snapshot protection and ingestion resume. Verify only the intended peer can reach 19443, access without a client certificate fails and direct remote 9200 remains unreachable. Only then change `copilot/ks.yaml` to depend additionally on `indexer-monitor-prepare` and `wazuh` and point to `./kubernetes/apps/siem/indexer-monitor/client`. Confirm internal access, native sign-in and recovery still work. No second workload owner or gateway route.
6. **Data gate.** Before saving the connector, review the effect of recurring denied jobs, existing connector settings, credential storage and the explicit live-data approval. Use Wazuh-Indexer only, URL `http://127.0.0.1:19200`, username `monitor` and only the local password. Saving initiates verification. Confirm the three panels, the approved date and no unrelated data. Separately verify settings and documents remain unchanged. The scheduled resize may falsely report success. Do not grant writes to resolve that warning. Stop on unexpected access, excessive retries, failed recovery, logging of credentials or ingestion loss.

## Lifecycle and withdrawal

Leaves are projected without subPath and re-read on new TLS handshakes. Root bundles, nginx includes and Service addresses are read at process start. Plan overlap on CA rotation. Refresh and verify ESO then restart affected proxies under a change window for password, trust or Service changes. Recheck denials after restart. Removing a vault item alone does not revoke access.

Withdraw the native reader role and confirm denial first. Disconnect the connector using its supported settings. Revert the client path and extra dependencies to the previous CoPilot owner, then restore the Wazuh owner and verify ingestion, gap monitoring and backups. Remove preparation and PKI references last. Retire both credentials, role and user after confirming no dependencies. Account for snapshots and stale dashboard state. Do not delete customers, indices or persistent volumes during rollback.

See the [rehearsal instructions](../../../../tests/copilot/indexer/README.md) for coverage and limitations.
