# OpenBao Raft recovery drill

Use only for a supervised single-node exercise. The backup and the live
YubiHSM are both required. Never point the restore at a production API.
The production auth key can perform sensitive operations, so review the
image, shell scripts, mounts and both network policies as privileged code.

1. Check all production replicas, HSM connector readiness, the last nightly
   snapshot and the current NFS claim. Confirm the backup job and server
   use the exact verifier image. Pin the successful file and byte count in
   app/restore/job.yaml. Recheck the connector Service IP against
   app/yubihsm_pkcs11.conf and the pinned worker against the NFS allowlist.
   Keep clear of the next backup, pruning, seal rotation and upgrades.
2. Leave ./restore excluded from app/kustomization.yaml. In a reviewed PR
   add `- ./restore/ks.yaml` under resources in the parent namespace
   kustomization. Verify the rendered and applied namespace assignments.
   The existing OpenBao default deny stays in place. The temporary policies
   select a tokenless service account and drill label, deny ingress and
   permit only the connector on TCP 12345. No production server labels,
   service, API token or DNS allowance. Cilium sees the connector endpoint
   after Service translation. The preflight mounts no Secret or backup.
3. Require the preflight Job to complete with three DNS timeouts and three
   successful connector readiness checks. These check outbound behavior.
   Inspect the ingress deny rule separately. Neither status alone nor a
   DNS failure proves isolation. Stop on an unexpected policy, worker or
   connector change. Remove the temporary references even on failure.
4. In a second reviewed PR replace the inclusion comment in
   app/kustomization.yaml with `  - ./restore` under resources. Expect only
   the verifier ConfigMap and Job to be added. Recheck the first stage
   before merging. The init container repeats the probe, copies only the
   pinned snapshot read-only from the existing claim and checks the two
   internal hashes. The server has no NFS mount. Its only credential mount
   is the existing HSM PIN. Snapshot, Raft files and logs stay in memory.
5. Require Job Complete, both exit codes zero and all fixed pass markers.
   The temporary leader uses a fresh local bootstrap token for the restore
   only. The CLI targets loopback with redirects disabled and checks the
   snapshot seal without -force. Require a new unsealed leader identity
   after restore and the same identity after a clean restart and automatic
   unseal. Do not export credentials, server logs, IDs, state or records.
   No restored login or secret read is needed.
6. After the restore pod terminates, reverse both resource inclusions in a
   reviewed cleanup. Verify Flux pruning of the temporary Jobs, policies
   in both namespaces, service account and ConfigMaps. Recheck production
   replicas, connector, backup schedule and original claim. No Job TTL or
   manual deletion while enabled, as Flux could run the drill again.

The verifier times out after ten minutes. The exercise does not recover a
lost HSM, prove that the wrapped backup can provision a replacement device,
compare a live production ID, test downstream clients or re-form a
three-member cluster. Never promote the drill copy. The copied leases and
integrations must stay isolated from production services.

## Drill record

On 2026-12-18 the isolated Job restored the 08:47 UTC snapshot on
OpenBao 2.7.2 with the existing YubiHSM. All three preflight rounds and
the in-pod check returned the expected DNS timeout and connector readiness.
Flux reported both policies applied. Ingress was checked by configuration.

The Job ran from 20:44:00 to 20:44:33 UTC (33 seconds). Both containers
exited zero. The copy passed checksum verification and seal-checked restore.
The active identity changed from the temporary bootstrap value and survived
restart with automatic unseal. Clean shutdown passed. The three production
replicas and HSM connector remained Ready without restarts.

The snapshot was approximately 11 hours 57 minutes old. Job time excludes
review, provisioning, Flux rollout, replacement hardware and cutover.
