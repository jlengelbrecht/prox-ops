# CoPilot Indexer monitoring rehearsal

This test runs the stock CoPilot pilot, two nginx proxies and the real Wazuh Indexer in one rootless, network-disabled Podman pod. No Flux resources reference these files. All credentials, certificates, documents and indices are temporary. No production inputs or host port bindings are needed.

From the repository root, with the pinned images already cached, use Python 3.13, PyYAML, bcrypt, OpenSSL, Kustomize, uv and rootless Podman.

```sh
PYTHONPATH=tests/copilot uv run --python 3.13 --offline --no-project --with pyyaml --with bcrypt python -B tests/copilot/indexer/rehearse.py
```

The harness reads image pins from the pilot, its access proxy and the Wazuh StatefulSet. It uses the deployed OpenSearch configuration with a disposable security database. An admin fixture inside the Indexer seeds two dated indices and verifies integrity. CoPilot receives only a separate local connector password. The lab pod is removed on normal or exceptional exit. Use a private local temporary directory.

```mermaid
flowchart LR
    CP[Native Wazuh Indexer connector] -->|Basic on loopback| Client[nginx client]
    Client -->|TLS 1.3 with client certificate| Gateway[nginx gateway]
    Gateway -->|Verified TLS and dedicated reader| Indexer[Wazuh Indexer on loopback]
```

## What is visible

| CoPilot read | Fixed upstream scope |
|---|---|
| Cluster health | Aggregate cluster health, including cluster name and counts |
| Allocation | Node name, disk used, available, total and percent |
| Index list | One dated fixture index, document count, store size, replica count and health |

The cluster and node metrics span the cluster. Only the index list is scoped to one index. The customer record does not establish isolation. Never offer this connector to family accounts based on the customer filter. The reader needs cluster state and node statistics permissions which are broader than the UI. Keep its credentials on the Indexer side. Only the gateway can enforce the three exact request shapes. It replaces upstream authentication, discards inbound headers and bodies, and fixes the query and returned columns.

## Test contract

* Verify native connector authentication and all three data responses after creating one unprovisioned customer. Require one index and exclude a second index with an adjacent date.
* Reject missing client certificates, missing or wrong local passwords, unsupported methods, extra queries, body-bearing reads and other endpoints. Check independent Indexer denials for direct searches, document reads, writes, settings updates and unrelated index stats.
* Run the stock resize job. CoPilot 0.2.07 reports success even when the gateway denies the write. Require a 403 recorded for the actual resize path and verify both documents and field limits independently. The test records status codes only.
* Withdraw the gateway and verify loss of access. The shared test network does not prove cross-pod segmentation, certificate rotation or recovery after restore.

## Before a deployment proposal

1. Keep the console internal and owner-only. Check the actual approved index naming and retention window. Do not broaden the single fixture date to a wildcard by default. Confirm missing or expired indices are reported as unavailable.
2. Rehearse separate pods with mutual TLS, a dedicated issuer, narrowly selected Cilium peers and no route to port 9200. Rehearse certificate renewal, reader withdrawal and rollback. Keep the reader separate from existing search roles and keep all Indexer credentials out of CoPilot.
3. Review the Wazuh security configuration sync and startup sequence, credential rotation, logs, backups and the UDP collection gap from restarting the single core pod. Require an approved maintenance window and verify ingestion before and after. Keep new overlays inactive until review.
4. Treat denied scheduler requests as a known limitation. Verify status-only monitoring and a sustainable way to disable unsupported jobs before activation. The Graylog pipeline panel, Manager inventory, alert search, incident ingestion, AI and automated response are separate decisions.
5. Roll back by withdrawing connector access and the gateway first, then revoke dedicated credentials and restore the previous Git configuration. Verify denial and independent Wazuh operation. Never roll back by granting broader permissions.

## Two-pod overlay test

The [dormant Flux proposal](../../../kubernetes/apps/siem/indexer-monitor/README.md) also has a separate test. Run from the repository root with the same cached images, plus Helm and Kustomize. The test creates an internal-only Podman network with no host ports. Both probes require an isolated namespace with no IPv4 default route. The temporary pods, network and private files are removed on exit.

```sh
PYTHONPATH=tests/copilot uv run --python 3.13 --offline --no-project --with pyyaml --with bcrypt python -B tests/copilot/indexer/separate.py
uv run --python 3.13 --offline --no-project --with pyyaml python -B -m unittest discover -s tests/copilot -p 'test_*.py'
```

This rehearsal uses the rendered sidecar configurations and pinned container specs, an internal DNS alias, two dedicated issuing CAs and the real local Indexer and CoPilot images. Helm exercises the ESO templates with shared Sprig functions and synthetic input. Only the lab receives synthetic fixture passwords. The test replaces each leaf with an invalid peer identity then a valid renewal, removes and restores the native role, stops and restores the gateway and rotates both passwords. It checks credential rejection and reconnects CoPilot. In the split setup the gateway disables access logging. The single-pod test separately checks the resize denial status. Neither test provisions an actual Kubernetes Service, runs ESO or cert-manager controllers, or validates Cilium enforcement.
