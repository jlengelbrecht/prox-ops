# PostgreSQL upgrade guard

This opt-in Kustomize component generates one ConfigMap with the Python
coordinator, release reconciler and two SQL schemas. No live application
references it. It adds no workload, credentials, container image, RBAC,
Helm hook or Flux retry policy. The [local rehearsals](../../../tests/db-dump/README.md)
use disposable PostgreSQL instances and a temporary Flux installation.

## Decision and costs

Take a backup, restore it into a new database on the same PostgreSQL server,
and migrate that copy. This tests recovery before touching the candidate schema.
The original keeps its contents and identity during migration. Before opening
the new database to writers, the guard checks the matching release under the
normal database name. A confirmed rejection can return to the original without
another restore. This recovery window ends before normal writes resume.

Budget downtime for draining writers, dumping, restoring, migration, application
checks and cutover. Budget room for both databases, their indexes, WAL and backup
storage. The guard retains previous and rejected databases for investigation.
An operator must account for retention and cleanup before repeated use. It
never drops a database or prunes an application's existing recovery points.

## Contract

- The coordinator operates on one dedicated application database with one
  ordinary writer and a different trusted migration owner. The normal source
  connection limit must be unlimited. Keep the journal in a separate, restricted
  maintenance database on the same server. Enrollment binds the stable database
  name, current database OID, owner and writer OIDs and previous immutable
  release digest. Initial enrollment and subsequent release digests must come
  from trusted release evidence. A version string alone is insufficient.
- The caller provides a privileged SQL executor for the maintenance database.
  Each call must use a fresh session with autocommit outside explicit transactions,
  stop on the first error, close on failure and propagate exceptions. Use a trusted
  search path and bounded timeouts. Do not retry ambiguous commits. Do not give
  these credentials to application code. The tests use a disposable superuser.
- The caller drains application traffic, jobs, pools and all other writers and
  keeps them stopped until the correct app version is ready. The guard checks
  for existing sessions and prepared transactions and blocks new ordinary
  connections on the original. PostgreSQL's [connection limit](https://www.postgresql.org/docs/16/sql-createdatabase.html)
  exempts superusers and background workers. A single content comparison cannot
  prove uninterrupted isolation. Exclude privileged writers and replication,
  and require independent evidence of continuous exclusion from the adapter.
- The trusted adapter implements `Application` in [guard.py](guard.py). Bind the
  backup to the attempt ID and immutable snapshot ID. Retain the backup outside
  the database, protect its encryption keys, and retrieve that exact archive.
  Restore transactionally as an unprivileged owner. Verify the application data,
  grants, extensions, database settings, encryption and dependent state. The
  candidate starts from template0 with public CONNECT revoked. Run migration
  and initial health checks against the candidate alone.
- Implement `verify_release(attempt, release)` for **both** immutable digests.
  Check the matching code, schema and required privileges using `attempt.db`.
  The guard grants CONNECT for staging but keeps the ordinary connection
  limit at zero. Use a trusted, isolated verifier with bounded probes that
  cannot leave writes or external effects. The test probes use a maintenance
  connection with a transaction-local role change and rollback. This exercises
  SQL privileges without testing a real application login. Never give the
  application maintenance credentials.
- Return explicit booleans for completed checks. Return false or raise
  `Rejected` for a known failure after all work has stopped. An invalid backup
  ID aborts the upgrade. Raise on timeout or uncertain completion. A missing
  check result cannot authorize a switch. Return true from `source_unchanged`
  only after verifying the original contents and continuous write exclusion.
  The guard runs this check before staging and on either side of the previous
  release probe during fallback. A row count alone is insufficient.

## Verification before reopening

1. After migration, a transaction closes and renames the original. It gives
   the candidate the stable name with a zero connection limit, then records
   `staged`. The enrollment still identifies the original database OID.
2. Verify the target release while traffic remains paused. A confirmed
   rejection reverses the names in one transaction, closes the rejected
   database and enters `fallback`. A failure before staging skips the rename.
3. During fallback, verify the original data and previous release while
   ordinary sessions remain blocked. Any failed or uncertain check here
   requires review. An uncertain target check also stops without changing
   names again.
4. Recheck the database identities and the pause acknowledgement before
   opening the selected database. The final transaction records promotion
   or quarantine and removes the connection limit. The reconciler clears the
   traffic pause only after confirming the committed outcome.

The schema in [journal.sql](journal.sql) is for a fresh installation. An
older test journal needs the new `staged` and `fallback` phases before using
this code. Preserve existing attempts and resolve any interrupted upgrade
before changing the guard or its schema.

## Outcomes

| Journal state | Database behavior | Caller action |
|---|---|---|
| promoted | The verified candidate becomes the active OID and enrolled digest. The original stays closed. | Serve only the matching release. |
| quarantined | The original is back at its stable name and has passed the previous release check. Any rejected candidate stays closed. | Retain the prior app and report failure. Block that target digest. |
| hold or unfinished phase | No automatic retry or fallback. An interrupted final transaction may have committed even if its response was lost. | Stop traffic and alert. Read the journal and inspect the actual database identities before intervening. |

The journal permits one attempt per database and target digest. It rejects a
snapshot ID previously recorded for that database. An incomplete attempt blocks **all** target digests for the database, including after process
or server restart. A rejected target cannot be retried by restarting the job.
Use a new, reviewed release for a corrected build. There is no automatic
unquarantine, destructive cleanup or rollback after reopening.

If an attempt stops at `staged`, the stable name points to the candidate.
At `fallback`, it points to the original. In both cases keep traffic paused
and compare the two OIDs with the attempt and the enrolled release. A name
alone cannot establish which copy is safe to serve. An error in a transaction
can leave the last committed phase intact even when the Job reports `hold`.

## Coordinating traffic and GitOps retries

[reconcile.py](reconcile.py) wraps one release decision. Install [traffic.sql](traffic.sql)
after [journal.sql](journal.sql) in the maintenance database. Enroll a traffic
row for each target and choose a maximum number of retained databases.
The capacity check counts previous and rejected databases that still exist.
Evaluate free space, WAL, archive sizes and backup retention independently.
The SQL executor must return the trimmed scalar result as text.

1. The coordinator locks the traffic row, checks the enrolled release and
   database identity, and sets both `pause_id` and `request` to a fresh UUID.
   Stale releases, unregistered targets, exhausted capacity and previously
   rejected releases fail before another backup. An active pause or unfinished
   attempt takes precedence over an already-current release.
2. One trusted drain agent stops accepting traffic and finishes all outstanding
   work, including background writes. Only then may it acknowledge that request
   ID. It must stay paused while `pause_id` is set, even when `request` is
   null. Check the pause after every restart and stay paused if the check
   fails. Limit the agent's access to the relevant row and acknowledgement
   column. Multiple independent workers need an additional coordination layer.
3. The coordinator waits for the matching acknowledgement before calling
   the guard. The guard locks and rechecks that acknowledgement when freezing,
   staging, reverting and reopening. Direct calls to `upgrade` without a
   pause token omit this traffic check and are for isolated tests.
4. The coordinator clears only `request` and `acknowledged` after checking
   the pause, completed attempt, release and active database. If the reply
   is lost, the original `pause_id` and `requested_at` remain in force.
   A retry cannot release that pause. After a confirmed clear, the same
   process rechecks those identities in a separate statement that authorizes
   traffic by moving `pause_id` to `last_resumed` and clearing the timer.
   This commit is the point at which writes can resume. If the acknowledgement
   of that commit is lost, the coordinator reads back the matching receipt
   once. An unavailable receipt requires investigation. Do not assume the
   writer is still stopped or restore an older database in that case.
   The application must independently check that its code and schema are
   compatible before serving requests.
5. Return a successful Job exit code only for `promoted` or `current`.
   Quarantine can restore service on the prior version while Flux still
   reports a failed revision. A timeout or lost reply never authorizes a
   retry to clear a pause. Compare the pause ID, receipt, journal, database OIDs,
   deployed version and actual writer state before manual recovery.

Install the traffic schema, coordinator and drain agent together before
enrollment. An older agent that resumes on a null `request` cannot implement
this protocol.

## Observability

The Job reports a JSON decision with a component name, release digest,
result and per-invocation correlation ID. During a drain the correlation ID
identifies the traffic request. The database attempt has its own ID. Keep
adapter logs and secrets out of this event stream.

The [Prometheus rules](monitoring/rules.yaml) and [Wazuh rules](monitoring/wazuh.xml)
are standalone examples. The test verifies rule evaluation locally. A live
integration must supply independent metric collection during pauses, set the
scrape job label, review alert thresholds and rule IDs, and verify delivery.
The missing-metrics rule covers loss of the entire scrape job. Monitor
individual instances separately when sharing a job across applications.

## Limits before any rollout

The guard switches PostgreSQL databases only. It does not update application
pods, manage DNS or change Git. A real consumer needs an application-specific
adapter, backup retention and restore evidence, a bounded maintenance window,
alerts on failed or stuck attempts, and reconciliation that honors the journal.
Validate compatibility with any operator managing database names or grants.
A changed database OID can affect monitoring, replication and external tools.
Do not use this pattern for applications that write outside PostgreSQL without
coordinated protection of that state. The [coordinated recovery rehearsal](../../../tests/db-dump/README.md#coordinated-recovery-of-postgresql-files-and-s3-objects)
tests a synthetic application whose database selects a matching file directory
and S3 prefix. The guard itself cannot switch arbitrary volumes or buckets.
A failure after traffic resumes needs a separate recovery decision because
the retained copy can already be stale.
