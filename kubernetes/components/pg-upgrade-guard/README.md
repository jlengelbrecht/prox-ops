# PostgreSQL upgrade guard

This opt-in Kustomize component generates one ConfigMap with the Python
coordinator, release reconciler and two SQL schemas. No live application
references it. It adds no workload, credentials, container image, RBAC,
Helm hook or Flux retry policy. The [local rehearsals](../../../tests/db-dump/README.md)
use disposable PostgreSQL instances and a temporary Flux installation.

## Decision and costs

Take a backup, restore it into a new database on the same PostgreSQL server,
and migrate that copy. This tests recovery before touching the candidate schema.
The original keeps its contents and identity during migration. On rejection
the guard can reopen it without another restore.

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
  candidate starts from template0 with public CONNECT revoked. The application
  writer only receives CONNECT at successful cutover. Run migration and health
  checks against the candidate alone. Suppress all external side effects.
- Return explicit booleans for completed checks. Return false or raise
  `Rejected` for a known failure after all work has stopped. An invalid backup
  ID aborts the upgrade. Raise on timeout or uncertain completion. A missing
  check result cannot authorize a switch. The final source check must return
  true to reopen or promote. It must cover more than row counts.

## Outcomes

| Journal state | Database behavior | Caller action |
|---|---|---|
| promoted | One transaction retains the closed original, moves the checked copy to the stable name, grants the writer access and advances the enrolled digest. | Serve only the matching release. |
| quarantined | A known failure leaves the original available after validation. Any rejected candidate stays closed. | Retain the prior app and report failure. Block that target digest. |
| hold or unfinished phase | No automatic retry or fallback. An interrupted final transaction may have committed even if its response was lost. | Stop traffic and alert. Read the journal and inspect the actual database identities before intervening. |

The journal permits one attempt per database and target digest. It rejects a
snapshot ID previously recorded for that database. An incomplete attempt blocks **all** target digests for the database, including after process
or server restart. A rejected target cannot be retried by restarting the job.
Use a new, reviewed release for a corrected build. There is no automatic
unquarantine, destructive cleanup or post-cutover rollback.

## Coordinating traffic and GitOps retries

[reconcile.py](reconcile.py) wraps one release decision. Install [traffic.sql](traffic.sql)
after [journal.sql](journal.sql) in the maintenance database. Enroll a traffic
row for each target and choose a maximum number of retained databases.
The capacity check counts previous and rejected databases that still exist.
Evaluate free space, WAL, archive sizes and backup retention independently.
The SQL executor must return the trimmed scalar result as text.

1. The coordinator locks the traffic row, checks the enrolled release and
   database identity, and records a unique pause request. Stale releases,
   unregistered targets, exhausted capacity and previously rejected releases
   fail before another backup. An active request or unfinished attempt takes
   precedence over an already-current release.
2. One trusted drain agent stops accepting traffic and finishes all outstanding
   work, including background writes. Only then may it acknowledge that request
   ID. It must stay paused across restarts and whenever it cannot confirm the
   current state. Limit its access to the relevant row and acknowledgement
   column. Multiple independent workers need an additional coordination layer.
3. The coordinator waits for the matching acknowledgement before calling
   the guard. It clears the pause only if the request, completed attempt,
   release and active database still match. The application must independently
   check that its code and schema are compatible before serving requests.
4. Return a successful Job exit code only for `promoted` or `current`.
   Quarantine can restore service on the prior version while Flux still
   reports a failed revision. A timeout or lost reply never authorizes a
   retry to clear a pause. Compare the request, journal, database OIDs,
   deployed version and actual writer state before manual recovery.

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
coordinated protection of that state. A failure after traffic resumes needs a
separate recovery decision because the retained copy can already be stale.
