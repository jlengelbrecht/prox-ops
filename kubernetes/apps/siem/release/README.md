# SEC-07 · Synthetic release and quarantine

This single offline worker has no NAS mount, service account token, listener or API grant. It can issue one inspected copy **to an isolated spool only**. It cannot import, modify a library, delete a raw file or control seeding. The normal deployment has no request writer or courier. Default deny in malware-scanning applies to all test pods.

| Storage | Worker | Other trusted actors |
|---|---|---|
| Existing inspection inbox, AV receipts and final reports | Read | Original separate writers, UIDs 568, 100 and 1000 |
| release-requests, 128 MiB CephFS | Read | Separate temporary writer UID 1002 |
| release-state, 2 GiB Ceph block, ReadWriteOncePod | Read/write | None |
| release-outbox, 1 GiB CephFS | Read/write | Temporary read-only courier and separate cleanup after drain |

## Protocol

Use one trusted synthetic batch at a time, at most 16 regular files of at most 32 MiB each. Keep queues below 64 entries. Use the [inspection protocol](../inspection/README.md) with new random attempts. Wait for both receipts. A candidate alone does nothing. Submit every file, including controls, for a decision. Write one immutable request per attempt using a hidden temporary file, fsync and atomic rename on the same volume. Never overwrite. Use mode 0644 and the exact job basename. The trusted writer must independently verify job and intended route. It alone sets the release or deny instruction.

The JSON object has exactly five fields. Use the basename for `job`, `synthetic-mp4-v1` for `policy`, `q` or `sab` for `route`, `release` or `deny` for `action` and an integer UTC epoch second for `until`. This deadline may shorten the 15-minute validity from AV start. It cannot extend it. Separate mounts and trusted writers are the authority boundary. UID checks are defense in depth. Receipts are unsigned and do not attest the actual media parser or YARA engine binary. Recheck scanner images and policy pins before each rehearsal. A different approved rule pack or ClamAV version requires review.

The SQLite transaction records the attempt, actual digest, evidence fingerprint, policy, time and outcome. A detected file gets a private quarantine copy. Other ineligible readable files get a private hold copy. Missing or unsafe input consumes the attempt without a copy. The original remains outside this worker's control. Only a matching eligible MP4 with complete evidence can spend a release. The decision is the cancellation cutoff. A later denial cannot revoke it. An interrupted issue leaves a spent reservation and fails readiness. Never automatically retry or replace a missing file.

A courier accepts only a complete, single-link regular file at the exact expected basename on the read-only outbox. Ignore hidden entries. Require owner 1001 and mode 0440. Split at the first newline into the JSON header and payload. Independently verify job, route, policy, size, deadline, expected digest and destination before a single exclusive handoff. No raw, report or state mount for this actor. Never resubmit or publish after expiry. This limits issuance, not how often a trusted reader can copy bytes. No production publisher is authorized.

## Operations

Run `python3 -B app/test_authority.py` and build the app with Kustomize. Verify all three claims, effective read/write permissions and default deny before use. Monitor readiness, aggregate outcome counts and capacity. There is no automatic eviction. Pause intake on missing decisions, low storage, clock skew, stale evidence or errors. Missing output means hold. Investigate any spent reservation against the private ledger and outbox before manual reconciliation. Use a fresh attempt and rescan after any uncertainty. Never start against a replaced or empty ledger after state loss. The pilot has no independent decision backup or rollback detection.

For cleanup stop producers and readers, remove only verified batch requests, then clear the corresponding inspection queues and outbox. Independently verify stored digests before clearing only the owned synthetic blobs. Keep decision tombstones. Logical removal does not certify physical erasure. Before rollback drain and verify the disposable queues, then revert the release deployment through Git. The state claim disables Flux pruning. Preserve that volume and never roll the ledger back independently. No changes to the scanner workloads are required.
