# Restoring Langfuse's trace history

VolSync copies the ClickHouse volume to the NAS every day at 03:30 UTC
(`../backup`). Users, projects and prompts are in Postgres, which has its own
daily dump. Media attachments are in the `langfuse` bucket and have no backup.

Keeper isn't backed up. ClickHouse rebuilds Keeper's contents from its own
disk with two statements, and the ClickHouse operator runs the same two when a
replica has lost its Keeper entries. A copy of Keeper from another moment would
only disagree with the disk.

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

This hasn't been rehearsed on the live volume. Run the drill first, and take a
snapshot of both live volumes before changing anything.

1. Suspend the `langfuse` Kustomization and HelmRelease. Scale web, worker and
   the ClickHouse operator to 0, then the ClickHouse and Keeper StatefulSets.
2. Restore onto the live claim, like in `drill.yaml` but with
   `enableFileDeletion: true`, so files written since the backup go away.
3. Give Keeper an empty volume.
4. Revert the update in Git, and restore the Postgres dump from the same day if
   the update also migrated Postgres.
5. Start the operator and resume Flux. The operator registers the tables again.
   Check that `system.replicas` lists no read-only table.
