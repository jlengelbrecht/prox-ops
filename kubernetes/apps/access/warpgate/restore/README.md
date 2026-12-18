# Warpgate restore drill

Use this directory only for a supervised, one-shot drill. Confirm the pinned
broker matches the running digest, the source has completed a recent sync
and Ceph can accommodate 100 GiB. Avoid overlap with Restic maintenance
or a scheduled backup. The read-only repository mount requires --no-lock.
A concurrent prune can interrupt the drill. Never unlock or prune from here.

1. Confirm no previous drill objects remain. Add `- ../restore` to the resources
   of the adjacent app Kustomization in a reviewed PR. Check the Flux diff
   adds only the Job, generated ConfigMap and deny policy. Leave the existing
   source, service, deployment, credentials and retained claim alone.
2. Check the Job and each container status in access. Read only the fixed
   summaries of restore, inspect and probe. Do not export configuration,
   database records, credentials, raw broker logs or session recordings.
   Restic verifies restored contents. The inspection includes the SQLite WAL,
   checks integrity and foreign keys, requires populated tables, host key
   material and nonempty recording files, then binds the copy to loopback.
   Only the broker gets the encryption key. The health endpoint, Kubernetes
   TLS handshake and SSH banner must all pass. No external login or live
   upstream access is tested. A crash-consistent backup may contain an
   unfinished recording. File verification cannot prove complete playback.
3. Record the snapshot age, approximate elapsed time, counts and outcome.
   Remove the resource inclusion in a reviewed cleanup PR even on failure.
   Verify the Job, pod, ephemeral claim and backing volume, ConfigMap and
   policy disappear. The claim is pod-owned and uses ceph-block (Delete).
   An active deadline stops hung processes. A completed Job remains until
   cleanup because a TTL would make Flux recreate the drill repeatedly.

This validates recovery of the broker state with existing infrastructure.
Actual disaster recovery also needs independent access to the repository
password, original encryption key, certificate issuer, identity provider,
OpenBao and cluster administration without relying on the failed broker.
Never promote the drill copy. Its settings have been changed for isolation.

## Drill record

On 2026-12-18 the isolated Job completed in 5 minutes 31 seconds. Restic
restore and content verification took 4 minutes 31 seconds. SQLite integrity,
foreign keys, populated state, recording file presence and the three listener
checks passed on Warpgate 0.30.6. All four containers exited successfully.
The production pod remained Ready without a restart. This measures the Job
from start to completion, excluding review, GitOps reconciliation, rebuilding
dependencies and production cutover. It is not a guaranteed recovery time.
