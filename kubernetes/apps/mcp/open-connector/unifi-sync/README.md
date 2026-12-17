# One-time UniFi discovery refresh

Run only after the UniFi workload has reconciled and the existing Open Connector
catalog still shows the original four inventory reads plus approval status.
Avoid concurrent runtime, connection and provider edits during the refresh.

The two-minute Job uses the existing internal Open Connector admin credential.
Only the token key is mounted. It checks the exact provider, connection, initial
catalog and effective grants before posting to the UniFi discovery sync endpoint.
The request updates the saved catalog. No grants or controller settings are written.
The Job repeats its checks after the POST. The API has no atomic compare-and-sync.
If the POST times out or verification fails, inspect the provider before retrying.
The Job does not disable or overwrite the working inventory registration.

Verify the Job completed, the existing named connection exposes exactly 13 reads
plus approval status, and a new read requires Discord approval. Remove this
directory, the temporary Flux Kustomization and the matching test in the cleanup PR.
Confirm pruning of the Job, generated ConfigMap and both NetworkPolicies. Cleanup
leaves the saved catalog intact. To revert the expansion, restore the original
server allowlist and refresh the registration from that workload.
