# Authentik database recovery drill

Use the existing nightly custom-format PostgreSQL dump from
security/authentik-backup. The drill runs in flux-system to avoid copying
the SOPS age key. Treat any edits as privileged. Never give the decrypt
step network access, a service account token, an NFS mount or an executable
provided by the backup. Use only a trusted backup.

1. Confirm the latest successful backup timestamp and byte count from the
   encrypt step. In app/restore/job.yaml pin that exact subPath and
   EXPECTED_BYTES. Check the image digests, database major version, NFS
   allowlist, scratch limits and worker readiness. All Jobs must select
   the same worker. Confirm no prior drill resources exist. Keep clear of
   the next backup and retention run.
2. In a reviewed PR add `- ./authentik-restore/ks.yaml` to the parent
   kustomization.yaml. Leave app/restore excluded. Expect only the Flux
   Kustomization, Cilium deny policy and two probes with no volumes or
   token. Confirm the policy selects the preflight pod and denies all
   ingress and egress. Require three timed-out DNS lookups on that pod,
   bracketed by successful control lookups on the same worker, and a
   completed control Job. Compare the fixed epoch markers. This tests
   outbound DNS. Check ingress by inspecting the rendered policy. No
   inbound listener is started. Stop and clean up if unverified.
3. Only after that check, add `- ./restore` under resources in
   app/kustomization.yaml in a second reviewed PR. Recheck the policy
   before merging while the preflight pod is running (about 24 minutes). Stop
   if the worker, Cilium agent or policy changed. Expect only a static
   read-only Retain PV and claim, script ConfigMap and restore Job.
   The restore pod repeats the negative DNS check before decryption.
   The kubelet mounts the export. Only stage sees the pinned file. Only
   decrypt sees the key. The verifier sees the dump read-only and runs
   a socket-only database on memory-backed temporary storage.
4. Require Job Complete and all three exit codes zero. Review fixed
   markers and counts only. Require successful authenticated decryption,
   transactional restore as authentik, seven nonempty tables, identical
   counts after PostgreSQL restart, and pg_amcheck. Never retrieve records,
   server logs or keys. Treat a missing marker as inconclusive and a failed
   step as a failed drill. Do not delete a Job under active reconciliation.
5. After the restore pod has terminated, remove both references added in
   steps 2 and 3 in a reviewed cleanup even on failure. Keep the policy
   active until termination. The restore Job has a 15-minute deadline and
   no TTL because Flux would recreate it. Verify the Kustomization, Jobs,
   pods, claim, PV, policy and ConfigMap are gone. Check production pods
   and the backup schedule. Leave UNAS, the original claim, age key and
   production database intact.

This exercises database contents and indexes. Restoring ownership and grants
is outside this test. Actual recovery still needs the age key independently
of Flux, the Authentik secret key, database credentials, deployment settings
and any external files. A database restart does not validate SSO or cutover.
Never promote the temporary database.
