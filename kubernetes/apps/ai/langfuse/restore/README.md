# Restoring Langfuse's trace history

VolSync copies the ClickHouse volume to the NAS every day at 03:30 UTC
(`../backup`). Users, projects and prompts are in Postgres, which has its own
daily dump. Media attachments are in the `langfuse` bucket and have no backup.

Keeper isn't backed up. ClickHouse rebuilds Keeper's contents from its own
disk with two statements, which `verify.yaml` runs. A copy of Keeper from
another moment would only disagree with the disk. The ClickHouse operator does
not do this for an empty Keeper: it takes the tables for deleted and leaves them
read-only.

## Drill

The drill restores the newest backup into a scratch volume, starts ClickHouse
on it with an empty Keeper and no network, and checks every table. It doesn't
touch the live volume. Its log shows row counts and dates, no trace contents.

1. Apply `drill.yaml` and wait until the ReplicationDestination
   `langfuse-clickhouse-drill` reports a `lastSyncTime`.
2. Make sure the image versions in `verify.yaml` match the live pods, apply it
   and read the Job's log. It ends with `RESTORE DRILL PASSED` or `FAILED`.
3. Delete the Job, the ConfigMap, the ReplicationDestination and the claim, all
   named `langfuse-clickhouse-drill` in `ai`.

## Going back after a bad update

This hasn't been rehearsed on the live volume. Take a snapshot of both live
volumes before changing anything.

1. Pick a backup from before the update. A nightly run after it has already
   copied the migrated tables, and without a choice VolSync restores the newest.
   Set `spec.restic.restoreAsOf` to a time just before the update in
   `drill.yaml` and run the drill with it.
2. Suspend the `langfuse` Kustomization and HelmRelease. Scale web, worker and
   the ClickHouse operator to 0, then the ClickHouse and Keeper StatefulSets.
3. Restore onto the live claim. Delete any `langfuse-clickhouse-live` left from an
   earlier attempt, because VolSync won't run the same trigger twice. Apply a copy
   of only the ReplicationDestination from `drill.yaml` with these fields changed,
   and wait for its `lastSyncTime`:

   ```yaml
   metadata:
     name: langfuse-clickhouse-live
   spec:
     restic:
       destinationPVC: clickhouse-storage-volume-langfuse-clickhouse-0-0-0
       restoreAsOf: "<the time from step 1>"
       # Removes files written since the backup.
       enableFileDeletion: true
   ```

   Delete it afterwards. Deleting it leaves the live claim in place.
4. Give Keeper an empty volume: with its StatefulSet at 0, delete the claim
   `clickhouse-storage-volume-langfuse-keeper-0-0`. This can't be undone except
   from the snapshot taken at the start. Scale only the Keeper and ClickHouse
   StatefulSets back up, and check that the new claim's age is minutes.
5. Run the two `SYSTEM RESTORE` statements from `verify.yaml`, the second one for
   every table. Continue once `system.replicas` lists no read-only table.
6. Revert the update in Git, and restore the Postgres dump from before the update
   if it also migrated Postgres.
7. Start the operator, then resume Flux. Once the HelmRelease shows the reverted
   version, check that web and worker each run one replica. Flux doesn't undo a
   manual scale-down by itself, so scale them to 1 if they are still at 0.
