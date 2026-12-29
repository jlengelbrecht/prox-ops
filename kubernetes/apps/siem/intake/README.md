# SEC-07 · Offline intake and source containment pilot

One persistent worker feeds the [inspection inbox](../inspection/README.md) from two untrusted CephFS drops. Only disposable clients and synthetic jobs are supported. No NAS mounts, listener, API token, new network access, release request access or library path. No standing adapters run against live clients. The [release worker](../release/README.md) independently requires an explicit decision.

| Actor | Reads | Writes |
|---|---|---|
| Synthetic client-local adapter | Its own completion API and raw job | Its own isolated drop, stop commands for its own torrent |
| Intake UID 568 | Both drops | Private RWOP ledger and existing inbox |
| Independent verifier | Synthetic source and receipt evidence | No intake storage |
| Separate authorization writer | Trusted batch plan | Release requests only |

The namespace, volume permissions and trusted controller are the isolation boundary. A producer can forge metadata for its own feed. Neither a client assertion nor a scanner verdict grants permission to release. Keep the downloader away from the inspection and authorization claims. Only the trusted synthetic controller can change generation or authorize a fresh attempt. A shared namespace administrator or compromised controller is outside this pilot's protection.

## Client contract

Use the generated ConfigMap read-only inside each isolated client. Initialize each empty drop with a dedicated Ceph-only helper with fsGroup 568 before attaching a client. Never apply an fsGroup change to a NAS export. Call the adapter locally on completion with a trusted fixed root, separate drop, stable random 128-bit generation in lowercase hex, a client job identity and callbacks to that client's local API. Use the same generation across retries. Keep credentials local. No job names or source paths in logs, IDs or receipts. At most 16 jobs per batch, one file per job, at most 32 MiB per file.

- qBittorrent uses the dedicated client's info, files and stop operations. Stop every completed transfer before processing the batch. Call sources.torrent with callbacks returning one info row by hash, all files by hash and stopping that exact hash. Require a stopped complete single-file torrent with zero reported upload and an unchanged snapshot. Recheck on the source before any separate authorization. Never automatically resume. A completion observer cannot prevent peer uploads during transfer or guarantee a stop on adapter failure. Tests use only loopback in a deny-all network. Keep live swarm use blocked.
- SABnzbd uses sources.usenet with a history row lookup by job ID and a queue membership callback. Check Completed, absence from the queue and the category path before and after copying. Require a file directly in the category root or one regular file in a flat job directory, including when history names that file. No repair, extraction or source deletion here.
- On failure leave the job isolated. Do not use any other path to import. Multi-file, nested, partial, changed or unsupported jobs stay at source for review. A rejected source job has no automatic restoration. Passing a non-MP4 as binary enables scanning without eligibility for automated release. Keep raw controls stopped and separate from the approved handoff.

## Durability and recovery

Use dedicated immutable producer envelopes. The worker checks strict schema, source, category, containment state, timestamp, size and SHA-256 before publishing a separate copy. Each attempt is spent before publication. Interrupted or malformed work cannot be retried into a clean result under that same ID. Storage faults block progress. Monitor heartbeat, disk usage, bounded result counts and outstanding reservations. The 16-job limit counts pending envelopes only. Each drop and the inbox have a separate 64-entry ceiling including spent and temporary files. Between batches stop the disposable clients, verify each terminal ledger record and the matching source envelope ID and digest, then use a separate helper mounted only to that drop to remove verified synthetic envelopes. Confirm both drops are empty and preserve ledger records. Stop on any discrepancy. No independent ledger backup or rollback protection is provided.

If a reservation blocks intake, stop writers and consumers. Scale the worker to zero by reviewed GitOps, wait for normal detach and preserve private snapshots of the original claims. With operator approval inspect the original ledger and inbox offline, including pending names, digest, link counts, downstream reports and release state. Never infer non-delivery from a missing file. Stop on ambiguity, corruption or conflicting evidence. Reconcile any release first. After verified cleanup retire only the identified reservation in one SQLite transaction by matching attempt, source, job and reserved outcome. Require exactly one affected row, preserve the ID permanently and verify integrity after reopening. Never re-create an issued copy. Restore a single worker through GitOps and check idle state before any new generation.

Run python3 -B app/test_intake.py and build the app with Kustomize. To roll back, stop submissions, drain verified synthetic data and remove the intake deployment through a reviewed revert. The private state PVC disables pruning. Preserve it and the existing scanner and release claims. No live client or library changes are part of the rollback.
