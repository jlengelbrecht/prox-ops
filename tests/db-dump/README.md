# PostgreSQL upgrade recovery rehearsal

Run `python3 tests/db-dump/rehearse.py` from the repository root with Python 3.9+,
PyYAML and a local Docker engine. The script reads the image pins from the
[database dump job](../../kubernetes/components/db-dump/cronjob.yaml) and the
[Authentik verification job](../../kubernetes/apps/flux-system/authentik-restore/app/restore/job.yaml).
Docker may download these images on first use. The test containers have no network
access or host mounts. They use disposable storage, a generated Restic password
and local PostgreSQL sockets. No database connection arguments are accepted.

The test harness gives each disposable PostgreSQL, rclone and Restic shell
one hour to start commands. Each Docker command has a 90-second timeout.
The shell stays alive for two additional timeouts so the final command
and cleanup have time to finish. Normal exit removes the container immediately.
The finite lifetime also removes a detached shell if the runner dies.

## What the drill checks

- A synthetic owner creates seven tables with the names expected by the
  Authentik verifier. The schema and 896 rows are synthetic. A separate writer
  cannot log in while the backup is taken.
- The existing [dump and backup scripts](../../kubernetes/components/db-dump/configmap.yaml)
  refuse a missing Restic repository. In a separate container the drill initializes
  a fresh repository, backs up the fixture, and checks that the archive retrieved
  from its only snapshot is byte-identical to the original.
- The existing [restore verifier](../../kubernetes/apps/flux-system/authentik-restore/app/restore/verify.sh)
  checks population, restart and integrity. A second, same-major restore checks
  every fixture row against the source.
- Truncating the data section leaves the archive listing readable. A transactional
  restore detects the failure and leaves no fixture tables behind.
- A schema change commits, then a second migration fails inside a transaction.
  The drill restores the previous schema and rows to a separate database and
  checks them across a restart. The failed database stays intact.
- The restore skips grants. A probe verifies the missing privilege, reapplies
  the synthetic grant and exercises it using a rolled-back update.
- The recovery decision rejects an enabled writer and an update that changed
  one value without changing row counts, even after login is disabled again.

## Limits and production decision

The PostgreSQL-only drill is a local regression test. It does not perform a
live cutover, modify a Helm release or exercise network storage. The fixture
has a single application writer and a known set of business tables. Comparing
their contents checks this fixture. It cannot establish continuous write
exclusion for a real application.
The operator and migration owner remain separate from the fixture writer.

Before enabling unattended recovery, require evidence that all application and
background writers stayed stopped, including existing sessions, through
verification and cutover. If that evidence is missing, preserve both databases
and require review. Bind a verified recovery point to the application, database
and upgrade attempt. Exercise the actual application identity, grants, key
material and external state. Check that reconciliation cannot retry a failed
version or overwrite the recovery point. A failed recovery must stop and alert.

## Upgrade coordinator tests

The [upgrade guard](../../kubernetes/components/pg-upgrade-guard/README.md)
uses a verified copy as the migration target. The original rehearsal above
still exercises the independent restore-after-failure path.

Run the following from the repository root with the prerequisites above and
a local `kubectl` that includes Kustomize.

```sh
python3 -B tests/db-dump/test_component.py -v
python3 -B tests/db-dump/test_fixture.py -v
python3 -B tests/db-dump/test_upgrade.py -v
python3 -B tests/db-dump/test_reconcile.py -v
```

The render test uses a temporary directory and checks for exactly one ConfigMap.
The integration suite runs each case in a fresh network-disabled PostgreSQL
instance. It tests database promotion, failure after a committed change,
invalid backups, a post-restore mismatch, rejected health checks, an
interrupted upgrade, stale release requests and a privileged late write.
It also injects a failure after database renames to exercise atomic rollback
of the switch. The retained archive and the Restic repository are ephemeral
test data. The journal survives a PostgreSQL restart within each test, then
disappears when the test container exits.

The stable-name probes check the schema and rolled-back writer privileges
while a real writer connection still fails. A rejected probe must restore
the original OID and data, retain the rejected copy and block a retry.
Missing results, a failed previous release check, a late write and a failed
enrollment leave ordinary sessions blocked. The traffic tests also cover
lost acknowledgements and lost replies after a committed rename, promotion,
drain clear or explicit resume. Even a retry of the active release must
respect an outstanding pause. A previous receipt cannot release a new pause.

## Coordinated recovery of PostgreSQL, files and S3 objects

Run the [state rehearsal](test_state.py) with Python 3.9+, PyYAML and a local
Docker engine. Allow several minutes. The test accepts no endpoint or credential
arguments. It reads the existing PostgreSQL and Restic pins plus the
[MinIO](../../kubernetes/apps/siem/copilot/app/statefulset.yaml) and
[rclone](../../kubernetes/apps/object-store/unas-sync/app/cronjob.yaml) pins.
Docker may pull these images. The database and backup containers have no
network access. The object store and rclone share only an isolated loopback
interface. All four containers use disposable storage and no host mounts.

```sh
python3 -B tests/db-dump/test_state.py -v
```

The synthetic application keeps documents in PostgreSQL. One row selects
both a file directory and an object prefix by a shared generation ID. It
also holds the release digest and expected SHA-256 hashes. The test includes
an empty file, a configuration file, a binary object and a nested object.

1. After the single writer acknowledges the pause, collect the database dump,
   files and objects in one Restic snapshot. Its manifest binds every member
   to the database, attempt and two release digests. Recheck the original
   after capture.
2. Restore the exact snapshot by full ID into scratch space. Compare the
   inventory and hashes with the manifest, then compare the payload with the
   restored database. Populate a fresh directory and object prefix and change
   the pointer in the candidate database only.
3. Migrate and verify the candidate while traffic is paused. Switching the
   database selects its matching files and objects. A known rejection after
   the rename returns to the previous database and its untouched storage.
   The test checks the writer view after restart and retries the rejected release.
4. Remove the original PostgreSQL, file and object containers and all loose
   backup files. Recover using the separate Restic repository and the journal
   references held by the test process. Verify the repository, reject a mismatched
   snapshot ID and restore each version into fresh stores. After a PostgreSQL
   restart, prove that login remains blocked until validation completes.

| Injected fault | Required outcome |
|---|---|
| A snapshot omits an empty file | Reject the incomplete inventory |
| A same-size stale object has a valid archive checksum | Reject the mismatch with the database inventory |
| The original object changes during capture | Stop before restoring the candidate |
| A restore stops after writing one file | Keep the partial generation separate from the original |

Each fault must leave writes paused, prevent migration and block retries of
both the same and a different target after a PostgreSQL restart.

This test uses a single synchronous writer, small in-memory payloads and a
fixed inventory. The application understands generation IDs. A real consumer
would need to prevent writes to published generations, protect the recovery
catalog and keys outside the failed system, validate permissions and metadata,
and test its own backup destination. The test does not preserve filesystem
ACLs, object versions or bucket policies. It makes no change to live workloads.

## Disposable Flux rehearsal

Run this from the repository root on a local Linux Docker engine with
`docker save --platform`, Bash, Git, Python 3.10+, PyYAML, kubectl, kind and
the Flux CLI. Tested with kind v0.33.0 and Flux v2.9.5 on amd64. Allow several
minutes and sufficient Docker space for Kubernetes, the controllers, PostgreSQL,
Restic, Prometheus and the Wazuh manager. Image pulls use the network.

```sh
bash tests/db-dump/flux/run.sh
```

The runner creates a new single-node kind cluster with a separate kubeconfig,
temporary credentials and a scratch backup volume. It builds a local fixture
image from existing repository pins. The Flux source and Kustomize controllers
consume eight OCI revisions published to a registry inside the test cluster
over a loopback port forward. The runner deletes its cluster, local fixture
image and temporary files on exit. Docker may retain downloaded image layers.

Each revision changes the Job template. Only the test Job allows Flux to
replace it. The Job has zero Kubernetes retries and a deadline. The test
checks Flux readiness for each artifact digest, the active database release,
the HTTP response, a background writer and the cumulative backup count.

| Requested change | Expected result | Serving | Backups |
|---|---|---|---|
| A to B | Verified copy promoted | B | 1 |
| Repeat B | Already current | B | 1 |
| B to C | Health check fails after the candidate migration commits | B | 2 |
| Retry C with a new Job | Quarantine blocks the replay | B | 2 |
| B to F | Stable-name check fails after the rename. Original OID restored | B | 3 |
| Retry F with a new Job | Quarantine blocks the replay | B | 3 |
| B to D | Repaired release promoted | D | 4 |
| D to E | Retained database limit reached | D | 4 |

During each migration the synthetic service returns HTTP 503 and its write
counter stays constant. A separate Pod mounts the repository read-only,
checks the stored data and matches every snapshot ID and attempt tag to
the journal. It has no database credentials. After snapshot verification,
the drill clears an acknowledged request without authorizing a resume.
It checks that the service still responds with HTTP 503 and the counter
remains unchanged across successive requests. The last check feeds the eight
Job decisions and two control events to Wazuh's log tester, then verifies
the expected rule IDs.
The Prometheus rule tests use simulated time series. These tools run in local
containers with networking disabled.

This test uses a single process that understands all fixture schema versions.
The database is ephemeral and the archive fits in memory. The test covers
Flux reconciliation of the database Job only. It does not exercise a Renovate
PR, application pod rollout, external backup storage or live SIEM delivery.
