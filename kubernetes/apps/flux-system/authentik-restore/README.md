# Authentik database recovery drill

This one-time Job uses the existing nightly custom-format PostgreSQL dump
from security/authentik-backup. It runs in flux-system to avoid copying the
SOPS age key. Treat any edits as privileged. Never give the decrypt step
network access, a service account token, an NFS mount or an executable
provided by the backup. Use only a trusted backup.

1. Confirm the latest successful backup timestamp and byte count from the
   encrypt step. In app/job.yaml pin that exact subPath and EXPECTED_BYTES.
   Check the image digests against the backup and the database major version,
   the NFS allowlist and the scratch limits. Confirm no prior drill resources
   exist. Keep clear of the next backup and retention run.
2. Add `- ./authentik-restore/ks.yaml` under resources in the parent
   kustomization.yaml in a reviewed PR. Expect only this Flux Kustomization,
   a static read-only Retain PV and claim, Cilium deny policy, script ConfigMap
   and Job. The kubelet mounts the export. Only stage sees the pinned file.
   Only decrypt sees the key. The verifier sees the dump read-only and runs
   a socket-only database on memory-backed temporary storage.
3. Check the Job itself for Complete and all three exit codes. Flux Ready
   alone only confirms application. Review fixed markers and counts only.
   Require successful authenticated decryption, transactional restore as
   authentik, seven nonempty tables, identical counts after PostgreSQL
   restart, and pg_amcheck. Never retrieve records, server logs or keys.
   Treat a missing marker as inconclusive and a failed step as a failed
   drill. Do not retry by deleting the Job under active reconciliation.
4. Remove the parent reference in a reviewed cleanup even on failure. The
   Job has a 15-minute deadline and no TTL because Flux would recreate it.
   Verify the Kustomization, Job, pod, claim, PV, policy and ConfigMap are
   gone. Check the production Authentik pods and backup schedule. Leave
   the UNAS files, original claim, age key and production database intact.

This exercises database contents and indexes. Restoring ownership and grants
is outside this test. Actual recovery still needs the age key independently
of Flux, the Authentik secret key, database credentials, deployment settings
and any external files. A database restart does not validate SSO or cutover.
Never promote the temporary database.
