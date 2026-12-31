# Media configuration recovery

This rollout protects eight Ceph configuration volumes against loss of the original
claims. Merging the parent references and expected-source rules activates both
jobs and alerts. Complete preflight before merge. The applications have no
dependency on their backup jobs. Keep Plex library writes and deletion enabled.

| Namespace | Source claim | UID and GID | Start time (planned UTC) | Restic cache |
| --- | --- | ---: | --- | ---: |
| media | plex-config | 568 | 00:10, 06:10, 12:10, 18:10 | 10 GiB |
| media | sonarr | 568 | 00:30, 06:30, 12:30, 18:30 | 5 GiB |
| media | radarr | 568 | 00:50, 06:50, 12:50, 18:50 | 5 GiB |
| media | fileflows-config | 1000 | 03:10 | 5 GiB |
| downloads | qbittorrent | 568 | 03:30 | 5 GiB |
| downloads | sabnzbd | 568 | 03:50 | 5 GiB |
| media | cleanuparr | 1000 | 04:10 | 5 GiB |
| media | maintainerr | 1000 | 04:30 | 5 GiB |

[VolSync Snapshot mode](https://volsync.readthedocs.io/en/stable/usage/restic/index.html)
uses a temporary volume from a CSI snapshot. Treat the result as crash-consistent.
Restic keeps points within two days, seven daily, four weekly and three monthly
points with a seven-day prune interval. Check the actual retention after pruning.
Restore archives contain credentials, databases and queue state.

The NFS repository export and the media share live on the same UNAS. A separate
encrypted, versioned copy with independently recoverable keys is still needed
for appliance loss. These jobs exclude the media share, sidecars stored there,
downloads, transcode space and FileFlows scratch. The Drive snapshot schedule
remains separate.

## Preflight before merge

1. Check each source claim against the running workload and confirm the snapshot
   class, available Ceph space, controller timezone and operator health. The
   source claims request 182 GiB in total. Reserve 45 GiB of caches plus room
   for snapshots, staging, writes during backup and restore drills. Measure
   actual bytes and churn on the NAS. The inherited 100 GiB NFS claim size is
   nominal. Staggered starts can overlap, especially during initial copies.
   Each mover requests 50m CPU and 512 MiB memory with a 2 GiB memory limit.
2. With storage approval, prepare a fresh directory for each row under
   `/var/nfs/shared/proxmox/volsync/<namespace>/<source-claim>`. Verify the
   exact subdirectory mounts using NFSv3 on each eligible worker. Test
   create, rename, lock and cleanup with isolated fixtures as the listed IDs.
   Confirm sibling repositories are absent from the mover mount. This limits
   visible paths inside the mover. Node access, shared numeric IDs and broader
   clients of the parent export remain trust boundaries. Stop if submounts
   fail. Do not widen the export, use a privileged mover or change live ACLs.
3. Create eight independent 1Password items in Automation, each named
   `volsync-<namespace>-<source-claim>` with a generated `RESTIC_PASSWORD`
   field. Keep recovery access independent of the cluster. Preserve any
   previous keys until their snapshots expire. Updating a Secret alone does
   not change the password of an initialized repository.
4. On a disposable snapshot clone, confirm the non-root mover can read every
   required file, including SQLite WAL files and root-created configuration.
   Check effective network denial for the mover label. Verify volume isolation
   and a synthetic canary restore before enabling the schedule. Never fix
   permission errors by recursively changing production ownership.

For the two new media sources, leave the six existing jobs, repositories and
credentials intact. Check both new source UIDs and contents on offline clones.
Keep the Cleanuparr configuration, users, events and SQLite sidecars together.
Verify Maintainerr rules, settings and history. Start restored clones with
network access denied and dummy media only. Reconcile pending cleanup and
retention actions before connecting either service to a live client.

## Acceptance and rollback

- After approved reconciliation check each ExternalSecret, the bound repository
  claim, and the first two positive ReplicationSource success times. Flux
  readiness alone cannot prove a backup. Verify the expected repository at
  `/mnt/repo/restic`, check Restic integrity and inspect aggregate error counts
  for unreadable files. Confirm no application restart or mount changes.
- Check Prometheus for the eight sources. Missing metrics warn after ten minutes.
  Two missed intervals warn and four page through the existing Alertmanager
  route. Test the rules offline with `tests/volsync/alerts.test.yaml`. Inspect
  freshness before the alert threshold during commissioning.
- Restore a recent and an older point into new scratch PVCs with separate
  access, no egress and no live media mounts. Use the application-compatible
  SQLite tools on disposable copies, retaining WAL and journal files. Check
  integrity and known catalog data. Start isolated app copies with matching
  versions and empty dummy media paths. Keep scans, deletion, external
  callbacks, downloads, seeding and transcodes disabled. Verify Plex identity,
  artwork and custom fields, automation mappings and queue state. Record
  durations and aggregate outcomes only. Remove just the drill resources.
- On errors, stop new jobs using a reviewed change to pause the affected
  ReplicationSource. Let active movers finish. Revert the affected Flux child
  and matching expected-source rule together if withdrawing the backup.
  Verify application claims remain bound. Repository PVs and PVCs have Flux
  pruning disabled and the PV reclaim policy is Retain. Preserve the NFS
  directories, passwords and recovery history. Reconcile the same bindings
  on retry. Never restore over a live claim as part of rollback.
