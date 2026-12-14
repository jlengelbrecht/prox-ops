# Wazuh pilot

Flux reconciles one manager with Filebeat, one indexer and one dashboard in a
single StatefulSet pod. This is a private commissioning environment. There is
no live audit exporter, remote enrollment, external route or active response.
Alloy continues to send the full sanitized audit stream to Loki. Existing
runtime monitoring and Prometheus alerts remain independent of this pod.
They share Kubernetes and storage failure modes with Wazuh.

## Operating limits

- Reserve 1.75 CPU and 3.5 GiB on one worker, with memory limits totaling
  7.5 GiB. Check scheduling headroom and Ceph health before rollout. The
  index and manager request 50 GiB and 10 GiB of RWO block storage.
  These are pilot allocations. Daily index growth and snapshot size must
  be measured before agreeing a retention window.
- Baseline admission allows the manager to start as root, change identity
  and chroot. The other two containers run as UID 1000. No host namespaces,
  host mounts, privileged sysctls, Kubernetes API token or cluster RBAC.
  The single-node indexer disables mmap. The three containers share one
  network trust boundary. Policies deny ingress and egress. Loopback and
  privileged Kubernetes access such as port forwarding remain possible.
- The manager accepts the sanitized audit schema from a local JSON lines
  file. Rule 100101 flags 401 and 403 responses. Rule 100102 flags accepted
  ClusterRoleBinding mutation requests, including possible dry runs. A
  successful response alone cannot establish a persisted change. Neither
  rule identifies a person or triggers containment.
- Filebeat loads templates and pipelines and writes alert indices. The
  manager's inventory connector is disabled. Wazuh 4.14.11 can still report
  startup warnings for the unused inventory indices. Validate alert
  delivery independently. Investigate any Filebeat output errors.
- Review the [upstream deployment](https://documentation.wazuh.com/current/deployment-options/deploying-with-kubernetes/kubernetes-deployment.html)
  and [single-node settings](https://github.com/wazuh/wazuh-docker/tree/v4.14.11/single-node)
  together when updating the three image digests.

## Verification

From the repo root with Kustomize, rootless Podman, Python 3.10+ and PyYAML,
run `python3 tests/wazuh/test_pilot.py`. This uses the manager's offline
rule engine and synthetic input. Check the deployed resources separately.

```sh
flux get kustomization wazuh -n flux-system
kubectl -n siem get certificates,externalsecrets,pvc
kubectl -n siem rollout status statefulset/wazuh --timeout=15m
kubectl -n siem exec wazuh-0 -c manager -- filebeat test output
```

Expect three ready containers, four issued certificates, a synced
ExternalSecret, two bound claims and a verified TLS handshake. For an
approved end-to-end test, append a single synthetic line in the manager.

```sh
kubectl -n siem exec -i wazuh-0 -c manager -- sh -c 'cat >> /var/ossec/logs/kubernetes-audit.json' <<'JSON'
{"actor":"synthetic","apiGroup":"","auditID":"00000000-0000-4000-8000-000000000001","code":"403","namespace":"fixture","resource":"pods","stage":"ResponseComplete","subresource":"","verb":"get"}
JSON
```

Check for one new rule 100101 alert with that audit ID in the test window,
including in the index. No real permission change is necessary.

Use an authorized session and `kubectl -n siem port-forward pod/wazuh-0 5601:5601`
for the dashboard at `https://127.0.0.1:5601`. Verify the dashboard with the
public CA certificate in a dedicated trust store. Keep the CA private key
inside the cluster. Use the generated admin credential only for commissioning
through an approved secret-handling path. Never print Secret contents in
logs or attach them to issues. Give analysts named read-only access before
onboarding them.

## Lifecycle and recovery

External Secrets creates the immutable wazuh-bootstrap Secret once.
Recreating the ExternalSecret preserves existing Secret data. Only the hashes are mounted
in the indexer. Its security index persists accounts across restarts.
Editing the seed file or regenerating the Secret will not rotate those
accounts. Coordinate supported security API changes and client credentials
during rotation. Stage a new versioned immutable Secret and switch references
only after verifying the new accounts. Never delete the existing Secret as
a way to rotate it. Reloader restarts the pod after leaf certificate renewal.
Reissue all leaves together during a CA rollover and verify all three probes.

Revert the Flux workload change to stop the pilot. The namespace is protected
from pruning. Keep both PVCs and the orphaned bootstrap Secret together.
If the Secret disappears, suspend reconciliation and restore the matching
credentials before restarting. Do not delete or recreate the security index
to recover access.

Before live forwarding, test an encrypted off-cluster backup and isolated
restore of both volumes, credentials and PKI. Set retention and disk alerts,
verify the access model and provide an independent outage signal. Then
allow only a filtered, authenticated source with a bounded queue, duplicate
handling, replay limits and source freshness monitoring. Keep unfiltered
events, request bodies and credentials out of the SIEM.
