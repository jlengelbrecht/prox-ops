# SEC-07 · Persistent inspection pilot

The existing ClamAV and YARA-X Deployments run a serial, filesystem-backed service for **synthetic data only**. No HTTP listener, new credentials, API grants, NAS mount or default producer. This is a screening service. It cannot publish, delete, stop a torrent or perform source quarantine.

| Actor | Inbox | Antivirus receipts | Final reports | Other access |
|---|---|---|---|---|
| Temporary trusted loader | write | none | none | read-only synthetic source |
| ClamAV Python sidecar | read | write | none | private clamd socket |
| YARA-X worker | read | read | write | read-only engine, rules and ffprobe |
| Temporary verifier | read | none | read | isolated test output only |

All three claims are CephFS in malware-scanning. Their names are inspection-inbox (1 GiB), inspection-av and inspection-reports (128 MiB each). Mount unneeded claims nowhere. No ServiceAccount token. Treat namespace access to create pods, exec, or mount these claims as privileged. The RPC boundary is the clamd Unix socket, shared only with the AV sidecar. It has daemon command access. The ClamAV pod shares the existing mirror-only egress with FreshClam. The YARA-X pod stays default-deny. Its pinned image volume supplies only the static ffprobe executable via an offline init copy. Both scanner rollouts interrupt processing briefly.

## Protocol

1. Exclusive trusted loader, one batch at a time. Allow at most 16 jobs per batch, 32 MiB per file. Submit each regular file under a fresh 128-bit random attempt ID, dash, SHA-256 of the full file and suffix .mp4 or .bin. Both identifiers use lowercase hexadecimal. The name contains no source metadata. Write a temporary file on the same claim, fsync, close and atomically expose it without replacing any name. Consumers need read permission. Never edit or reuse a submission. Input location and permissions are an administrative trust boundary.
2. Both roles rehash every input independently. The first role requires a fresh loaded database before and after streaming. The second checks job identity, bytes and freshness, uses the existing whole-input YARA-X receipt and checks eligible MP4 streams with ffprobe over an anonymous seekable descriptor with the fd-only protocol and external references disabled. The pilot requires a leading ftyp box with an isom, iso2, mp41, mp42 or avc1 major brand and rejects QuickTime branding. Unrecognized variants stay held. No original filename, arbitrary URI, source path or command comes from the caller.
3. Each stage commits one JSON document under the same basename on its own claim. No overwrite. Missing, malformed, stale, future, incomplete or conflicting evidence means hold. Missing AV evidence produces no final report. A detection has quarantine priority. A clean AV result plus a YARA-X review stays held. No automatic archive release. Only a valid MP4 with complete results can become a candidate. Packet counting is a structural test and does not guarantee playback or safety.
4. An authorized consumer would have to re-verify job, size, full digest, source ownership, actual engine versions and policy, fresh AV database, timestamps and all three results, then spend an independent single-use decision. Never consume a candidate after its expiry (15 minutes from AV start). There is no standing consumer. Reports are trusted within the namespace, unsigned and disposable. Require a new ID and rescan after a fault. Never infer approval from absence or a cached digest.
5. Queue depth above 64 directory entries (including partial files) stops intake and eventually fails the heartbeat. Readiness also retains the original scanner controls. Check pod readiness, PVC capacity and aggregate result counts before and after every batch. Jobs are deliberately retained through restarts, with no automated deletion. Owner cleanup must stop submissions, wait for completion and remove only batch-owned inputs first, then matching receipts and reports. Verify all three queues empty. Do not expose reports, media or incident details in logs.

## Review and rollback

Run python3 -B test_inspect_job.py here and build both adjacent scanner app directories with kustomize. Verify both ConfigMaps get matching runtime hashes. Only the namespace and storage owner (ClamAV) declares the shared claims. YARA-X depends on it. Before any rollback stop producers, drain the pilot, check evidence and clear only disposable test entries. Revert the YARA-X consumer first, then the AV sidecar and pilot claims through reviewed GitOps changes. PVC removal can destroy pilot data. Leave the signature and engine caches intact. No direct live downloader integration or automated response is authorized.
