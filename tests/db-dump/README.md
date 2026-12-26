# PostgreSQL upgrade recovery rehearsal

Run `python3 tests/db-dump/rehearse.py` from the repository root with Python 3.9+,
PyYAML and a local Docker engine. The script reads the image pins from the
[database dump job](../../kubernetes/components/db-dump/cronjob.yaml) and the
[Authentik verification job](../../kubernetes/apps/flux-system/authentik-restore/app/restore/job.yaml).
Docker may download these images on first use. The test containers have no network
access or host mounts. They use disposable storage, a generated Restic password
and local PostgreSQL sockets. No database connection arguments are accepted.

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

This is a local regression test. It does not perform a live cutover, modify a
Helm release or exercise network storage. The fixture has a single application
writer and a known set of business tables. Comparing their contents is a test
oracle. It cannot establish continuous write exclusion for a real application.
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
python3 -B tests/db-dump/test_upgrade.py -v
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
