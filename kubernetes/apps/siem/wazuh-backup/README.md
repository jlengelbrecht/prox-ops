# OPS-08 recovery plan

Keep additional production feeds gated until a clean recovery from **both**
UNAS repositories has been verified. A fresh VolSync metric alone cannot
prove that a usable application snapshot was copied.

## Recovery points

| Data | UTC staging schedule | Restic repository under the UNAS export |
| --- | --- | --- |
| Wazuh alerts, monitoring and dashboard indices | 05:30, 11:30, 17:30, 23:30 | `volsync/siem/wazuh-snapshots` |
| Manager state and audit and KRT journals | 05:35, 11:35, 17:35, 23:35 | `volsync/siem/wazuh-manager-backup` |

VolSync takes Ceph snapshots of both staging claims every six hours at
00:00, 06:00, 12:00 and 18:00 UTC. It encrypts separate Restic repositories
with the shared Automation vault item `volsync-restic` field `RESTIC_PASSWORD`.
Retention keeps 7 daily, 4 weekly and 3 monthly recovery points. NFS permits
writes from the backup workers. The repositories share a password and
failure domain. They provide no protection against deletion by a trusted
writer or loss of the NAS.

The indexer registers a dedicated filesystem repository during private startup.
It seeds it once and schedules incremental snapshots. The policy expires
its own local copies after seven days with a minimum of eight. Keep the
whole repository including its manifests. Never hand-edit it or mount a
second writer. The security index and global state are excluded. The
read-only metrics loop looks for a successful snapshot containing both
alert and dashboard indices using the pinned repository format. Retest
that format and restore compatibility on upgrade.

The manager Job reads only the live state claim on its current worker.
It uses an online backup of each SQLite database and stages a tar archive
with ownership and mode metadata for api, etc, queue, logs, audit-feed, krt-feed and
filebeat. It omits symlinks, sockets, devices, notification state and selected
API key material. The KRT journal has a fixed path and no automatic
rotation. A missing or changing journal aborts the attempt and preserves
the previous archive for the Job retry. Treat the archive as sensitive. Other files can change
during packaging. The two applications and individual databases have
independent recovery points. A crash can leave scratch files. Use only
the atomically published manager.tar from a verified Restic restore.

Allow about 6h30 plus copy time of exposure under normal conditions.
A missed staging cutoff adds an interval. A failure can extend this
indefinitely. At seven hours investigate WazuhNativeSnapshotStale and
WazuhManagerArchiveStale independently of the two and four interval
VolSync alarms. Check the native policy, last complete archive, staging
space, mover status and the actual repository timestamps. A fresh copy of
old data is insufficient. Stop expansion while any check is failing.

## Restore and cutover gates

1. Confirm access independently of the lost cluster to the UNAS, Git,
   the two vault items including `wazuh-core-bootstrap` field `password`,
   and the Authentik administration path. Verify the chosen Restic snapshots
   can be decrypted. Never print credentials. Before disaster recovery,
   freeze writers and preserve original claims, Secrets and NAS copies.
2. Use a separate namespace or the dedicated isolated drill selector.
   Apply the deny policy first, check that the control resolves cluster
   DNS while all three lookups time out in the isolated pod on the same
   worker. Stop on any unexpected connectivity. Use read-only repository
   subpaths, no Service or API token, fresh disposable storage, loopback
   listeners only, and disable integrations, forwarding and notifications.
3. Restore both repositories with Restic verification. Check the latest
   successful native snapshot, manager archive and source timestamps.
   Start the pinned empty indexer with new TLS material and a fresh
   security index. Register the restored repository read-only. Restore
   only the selected data and dashboard indices with global state disabled.
   Never import old security state. Validate login, historical alerts,
   the shared overview with its references, SQLite integrity, the audit
   journal and a synthetic replay before considering cutover.
4. For an actual replacement, rebuild trusted configuration from the
   reviewed revision. Reissue the CA and leaves with cert-manager, refresh
   Authentik metadata and trust, and regenerate machine users with ESO
   and security-sync. Reconcile restored manager API passwords and RBAC.
   Preserve enrolled agent keys if present. Restore reviewed state into
   clean volumes with the manager stopped and original ownership intact.
   Do not execute scripts from an archive or blindly import old Filebeat
   offsets, sockets, heartbeat files or pending notification queues.
5. Compare cutoffs with source counters. Deduplicate Kubernetes replay by
   audit ID from the sanitized Loki window. Unindexed UDP traffic can be
   lost permanently. Record observed gaps separately from snapshot age,
   elapsed Job time, checks skipped and recovery dependencies. Verify SSO,
   receivers and monitoring before deliberately reconnecting live inputs.
6. After a drill, wait for pod termination before pruning its policy and
   temporary volumes through Flux. Verify claim and PV deletion. Leave
   production, staging, retired volumes and off-cluster copies untouched.
   To stop new backups, suspend the relevant schedules through Git and
   stop the native policy separately. Do not prune repositories.

## Commissioning failure

The one-time `wazuh-stage-first-v1` Job gates creation of the manager
ReplicationSource so its first copy contains a completed archive. If that
Job fails, examine termination status and fix the source, mount or capacity
issue before continuing. A script change replaces the Job via its scoped
Flux force annotation. For a retry without a template change, increment
the Job name suffix in a reviewed change. Verify the new Job completes
and the ReplicationSource succeeds. Remove the commissioning Job from
Git after verification. Later CronJob failures use the normal retry and
freshness alarms.

## Retire the commissioning snapshot after seven days

The first manually created snapshot, `seed`, is outside policy expiry.
It pins its segments on Ceph and in every Restic copy until retired.
At the seven-day warning, require all of the following before removal.

- Confirm the dedicated ops08 filesystem path, a successful isolated
  restore, and at least eight newer successful scheduled recovery points
  with both alert and dashboard indices.
- Verify two newer completed VolSync copies on UNAS and a clean read-only
  restore of a scheduled replacement. Check no repository task is running.
- With operator approval use the authenticated local indexer snapshot
  API to issue only `DELETE /_snapshot/ops08/seed`. Never delete individual
  files, use wildcards, change the policy or prune UNAS history manually.
- Confirm the seed lookup returns 404, newer recovery points remain
  available, the seed gauge becomes zero, the native gauge stays fresh
  and the next VolSync copy succeeds. Previously copied segments expire
  through Restic retention. If any prerequisite fails, retain the seed,
  keep the warning open and check available space until recovery is proven.
