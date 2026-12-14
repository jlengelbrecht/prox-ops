# Check a Groschen backup

This one-time drill tests whether a selected database dump restores into PostgreSQL 16 and survives a restart. Merging these files does not schedule a job. Keep them outside Flux.

## Prepare a private copy

Use an approved operations session in the database namespace. Pick a retained snapshot from a successful postgres-dbdump run. Avoid the backup and prune window because the reader uses Restic without a lock. Use the same run for both the snapshot ID and archive size. Never commit the filled-in file.

Set three empty values in a local copy of `job.yaml`.

- `SNAPSHOT` is the exact Restic ID or an unambiguous hexadecimal prefix of at least eight characters.
- `DUMP_BYTES` is the byte count from the Groschen dump log. The transfer volume is limited to 8 MiB.
- `INVENTORY_SHA256` is the digest from the query below. Run it on a trusted, disposable database migrated to the release **at backup time**. Deriving it from the restored copy would hide missing tables or migrations.

```sql
SELECT encode(sha256(convert_to(string_agg(item, chr(10) ORDER BY item COLLATE "C"), 'UTF8')), 'hex')
FROM (
  SELECT 'table:' || tablename AS item FROM pg_tables WHERE schemaname = 'public'
  UNION ALL
  SELECT 'migration:' || name FROM public.schema_migrations
) AS inventory;
```

Review the pinned images, storage claim, existing Secret reference and node selection against the nightly job. Only the extractor receives the repository credential. It can read the shared repository, so review its command before use. The verifier sees only the extracted archive and a temporary directory. Neither container needs the live database password or application key.

## Run once after approval

1. Verify the cluster context. Check that no Job, pod or policy from a previous drill exists under the same name. Check for other policies that would grant these pods network access. NetworkPolicy allows are additive.
2. Create both resources from the private file with the Job still suspended. Confirm the policy selects the pod labels and blocks ingress and egress before starting it.
3. Resume the Job once. Watch its status and read only the short container results. Treat an incomplete run, timeout or missing success message as inconclusive. Keep detailed errors and database contents private.
4. Remove the Job and its pods before removing the policy, including after a failed or cancelled run. The Job has a ten-minute deadline and expires ten minutes after completion. The network policy needs separate cleanup. Delete the private copy.

The verifier checks the table and migration names, constraints and indexes. It compares counts and ordered content hashes before and after restarting the temporary server. Plaintext data and detailed logs stay in memory-backed volumes. A pass cannot establish row parity with the original database at backup time, application key recovery or a successful production cutover.
