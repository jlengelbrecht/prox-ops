# One-time Wazuh recovery verification

These templates form two separate Flux changes. Do not enable both steps
at the same time. Never point the verifier at a production indexer.

1. Check the [backup prerequisites](../wazuh-backup/README.md). Activate
   only the policy and the two probes via the siem parent kustomization.
   Confirm both Jobs succeed, Cilium selects only the isolated probe for
   denial, and successful DNS checks bracket the three blocked attempts.
   Confirm worker headroom, NFS authorization, and the two latest
   ReplicationSource success times. Stop if any check fails.
2. Compare the pinned images and trusted rule digest with the release.
   Refresh the fixed 24-hour comparison window and aggregate counts in
   verify_index.py before a repeat exercise. Match on the recorded second
   and bracket both boundaries. Counts measure changes in volume, not
   identity or the loss of unobserved UDP events.
3. In a separate reviewed change include restore in app/kustomization.yaml.
   Each non-root mover reads one UNAS repository through a read-only
   subpath and verifies restored files. The selected snapshot must stay
   stable during the read and be less than eight hours old. Do not run
   retention concurrently. The drill needs enough storage for the
   uncompressed source, native repository and a second copy of restored
   indices. Its three ephemeral claims total 20 GiB for this exercise.
4. The inspector consumes only regular manager files, checks SQLite
   and reports aggregate counts. Only a digest-checked rule is passed to
   the manager tester. This starts wazuh-db and analysisd on disposable
   state without starting the normal manager entrypoint or integrations.
   A successful synthetic denial supplies the test document. The TLS
   issuer stays in memory and is never shared with the restored indexer.
5. A fresh indexer uses a disposable security index, loopback-only TLS
   and the vaulted local password. Verify anonymous denial, authenticated
   access, every restored shard, saved overview objects, two known rules,
   the baseline and one synthetic document after two PUTs. Reusing a
   document ID tests the isolated writer. The live Filebeat path, actual
   browser login, SSO and production failover are outside this drill.
6. Record Job start/completion time and aggregate results. Check all
   containers terminated. Remove the siem parent reference and the restore
   entry from app/kustomization.yaml via Flux. Verify deletion of the Job,
   temporary claims and backing volumes, generated code, policies and
   probes, and ensure the normal backups remain active. Never delete
   retained Wazuh volumes to rerun a test.
