# SEC-07 · Whole-job inspection and decision contract

**Synthetic shadow mode.** [decision.py](../intake/app/decision.py) produces one advisory result for a complete download attempt. It has no publisher, approval client, credentials, network connection or write path. The [intake observer](../intake/README.md#whole-job-observer) reports aggregate counts for the deployed pilot. It requires an independent synthetic request and grab feed, and consults private persistent detection history. Live request authentication, physical quarantine and rollback protection remain prerequisites for production use. The live downloaders and importers continue to use their existing paths.

```mermaid
flowchart LR
    Q["qBittorrent · tv-sonarr or radarr"] --> I["JOB2 snapshot and intake ledger"]
    S["SABnzbd · sonarr or radarr"] --> I
    I --> F["Private member copies"]
    F --> A["ClamAV receipts"]
    F --> Y["YARA-X and ffprobe reports"]
    A --> Y
    I --> D["Whole-job evaluator"]
    A --> D
    Y --> D
    C["Controller feed · request, grab, verified completion"] --> D
    D <--> H["Private binding and detection history"]
    D --> O["One advisory result"]
```

## One decision per attempt

| Disposition | Rule |
| --- | --- |
| `quarantine` | A trusted matching worker record indicates detection or quarantine, or the caller reports a prior detection. This overrides other faults, cancellation and expiry. Even a failed secondary scan can carry a positive. |
| `hold` | Any other uncertainty. Examples include a reserved intake row, missing final report, changed target, rule hit requiring review, expired evidence, unsupported type or exceeded budget. |
| `candidate` | All expected members passed the same supported policy and the current binding still matches. No import, deletion, clearance or release permission follows. |

Only the existing small MP4 profile can produce a candidate. The intake format represents 1–8 members and up to 3 GiB of inventory. Submissions are limited to 32 MiB per member and 64 MiB total. Larger metadata-only jobs stay held with zero worker submissions. Archives, software, games and bundles containing subtitles also stay held, even if individual members pass inspection. Never drop a sibling or submit a subset to obtain a candidate.

## Trusted caller responsibilities

1. Start from a complete, independently verified [JOB2 snapshot](../intake/app/whole.py). Freeze the original canonical header from the intake batch. Bind a lowercase SHA-256 `intent` commitment to the authoritative request, client instance, grab, target, operation and deletion generation. Use a fresh generation for each retry even with identical bytes. A Seerr title match cannot establish that identity.
2. Call `bind(header, intent=..., engine=..., pack=...)` with the expected ClamAV engine string and [approved rule digest](../yara-x/app/assets.py) from trusted policy. It returns canonical JSON bytes containing `schema`, `manifest`, `intent`, `engine` and `pack`. The manifest includes the source, category, containment state, attempt, original timestamp and ordered member keys, sizes, kinds and content digests. Reject malformed input at capture. A binding digest identifies bytes and cannot authenticate their origin.
3. Reconcile the complete private copy, source inventory, containment state, current intent and policy independently. Preserve the original capture time when reconstructing the current binding. Supply `current=None` if revoked, superseded or unknown. Read a consistent immutable snapshot of the [intake ledger](../intake/app/intake.py) and verify worker ownership, immutable final files and completeness before calling. Never use the client as the authority for these checks.
4. Supply `av` and `reports` separately as lists of `(member_basename, canonical_json_bytes)` pairs from the [worker writers](inspect_job.py). Scope both to this attempt. Preserve duplicates until validation. Identical repeats are idempotent. Conflicting records veto a candidate. Reject oversize inputs upstream and preserve detections independently even if the batch cannot be evaluated. Each list is bounded to 64 records and each record to 2 KiB.
5. Pass the durable quarantine state for the affected job. Only an explicit `False` permits a candidate. Independently retain positive evidence across restarts and re-evaluate late arrivals against the original attempt. Never let an older clean result clear a positive. Missing input, exceptions and unreadable state must block progress.

```python
result = decision.evaluate(
    snapshot_db,
    frozen=original_binding,
    current=rechecked_binding,
    av=antivirus_records,
    reports=combined_records,
    quarantined=prior_detection,
)
```

The result contains `schema` (`whole-job-v1`), `binding` (SHA-256 or null), `members`, `receipts`, `reports`, `disposition`, sorted `reasons` and `expires`. Counts describe matching records, including negative verdicts. Keep the underlying evidence to distinguish AV coverage, YARA-X review and media validity. Only candidates have an expiry, bounded by 15 minutes from capture and each AV start. Recheck freshness, including the 72-hour database limit, on every use. Do not cache a candidate as an authorization. Keep identifiers private and export only aggregate counts and reason codes.

### Exhausted ClamAV retries

The initial scan and two retries share one budget. A third transport failure or recovery after a crash that spent the third slot produces a terminal `retry-exhausted` hold. The AV receipt and combined report each contain exactly `job`, `bytes`, `at`, `result` (`hold`) and `reason` (`retry-exhausted`). The receipt retains the first attempt time. The combined report records its own creation time. Neither record claims a successful scan.

The observer counts this reason once per affected job. An absent combined report still adds `missing-evidence`. A detection on any member still quarantines the job. The release validator rejects the short records. Restore scanner health and start a fresh authorized generation for a rescan. Leave the old holds and markers intact until normal cleanup. Older generic holds cannot be retrospectively attributed to exhausted retries.

### Operator-authorized reinspection in the synthetic pilot

[reinspect.reserve](reinspect.py) runs on the trusted controller workstation. It has no deployment, daemon, live identity integration or release path. It prepares one replacement feed for an otherwise healthy small MP4 job. An operator must approve the exact current parent commitment. Never accept that commitment from a downloader. The caller authenticates the operator and verifies each snapshot. A digest alone proves neither.

Before staging the control or spending approval, check free storage and the [pilot batch limits](../intake/README.md). Reserve room for the original, the control and the full replacement alongside all other work. Pass `batch_inputs` as a verified mapping from each existing parent attempt ID to its scanner input count, including unrelated work and retired drops absent from the feed. Count zero only for a verified metadata-only hold. Stop if the inventory is incomplete or changes. With the successor included, both parent and input counts must stay at or below 16. An eight-member original plus a control and an eight-member replacement cannot fit. Never split a bundle to fit.

1. Keep the original drop, markers, ledger and both sets of worker records intact. Require a stable shadow result. Recheck the active request and grab, source containment, exact inventory and private copies. Stop on withdrawal, ambiguous history, any unresolved release or other affected work. Keep the current feed fresh.
2. After the final held report, submit an independent synthetic health control. Wait for all its members to qualify under the same engine and rules. Stage the original source again under a fresh generation, outside the drops. Recheck that both sources and the current feed still match. Complete this within the original evidence window.
3. Pass the read-only intake snapshot, canonical feed bytes and both sets of `Evidence` to the helper. For each, supply the active pin from the observer history, all AV and combined records and the checked prior quarantine state. Supply the approved parent pin separately, the new generation and complete JOB2 envelope. The controller must verify that these IDs and the new grab are unused, including against history outside the snapshot.
4. Use one private persistent journal directory per controller, exclusively managed by that controller. Serialize batch changes from inventory through submission so different parents cannot claim the same remaining capacity. The helper rechecks evidence and feed freshness after hashing and before spending the approval. Each parent has one create-only receipt. It links the original pin, control, new attempt, envelope digest and successor commitment. Never retry on a write error or delete a spent record. This local journal has no independent backup or rollback protection.
5. On success, recheck both inputs and authority, then atomically install the returned feed before committing the exact staged envelope. Preserve the same request, target, revision, deletion generation and client identity. Only the grab, generation, manifest and derived attempt change. Stop if the feed changed, expired or cannot be installed. On interruption reconcile the receipt, current feed, history, ledger and worker files before considering further action.

The previous pin retires when the new feed replaces it. The observer then counts that retained drop as `unverified-request`. Its original AV and combined evidence still record `retry-exhausted`. Each new member needs independent, fresh results. Even a full candidate grants no release. For rollback stop submissions, withdraw the replacement, verify idle state and retain history. Never reactivate the original pin. See the [pilot cleanup instructions](../intake/README.md#correlation-and-history).

### Automatic source revalidation in shadow mode

The serialized synthetic controller runs `revalidate.watch` for each installed batch, including a replacement. Keep the pre-submission checks above. Pass the exact canonical JOB2 header bytes from verified staging for every active attempt. Bind each attempt to its independently verified original client directory, including when the new generation uses the same source. Never derive a filesystem path from request text.

- Supply a bounded `snapshot(attempt)` that rereads the entire dedicated source directory with `whole.snapshot(root, parts)[0]` on the read-only source worker. Report uncertain reads as an exception. The controller compares every member path key, size, kind and digest. A changed, missing or unreadable source withdraws that attempt's complete request, grab and completion. Identical content elsewhere retains its own authorization and original expiry.
- Supply a bounded scanner progress check as `finished()`. The controller checks sources after every poll, including the final acknowledgement, waiting one second between sweeps. It stops when all requests are withdrawn or inspection finishes. Continue monitoring if retaining authority after that point. This loop runs only while the controller is active. Polling can miss transient changes and cannot make a NAS read atomic with a feed update.
- Use a single exclusive feed writer. Its `exchange(old, new)` must compare installed bytes even on no change, atomically replace only matching state and verify readback. Preserve the original timestamp. A fresh empty feed explicitly retires all remaining pins. Confirm retirement in observer history before cleanup. Missing or expired feeds cannot establish permanent withdrawal. Stop on any controller error or timeout, reconcile actual state and never replay an old feed or spent reservation.

The observer can briefly report an earlier decision until it reads the update. Worker results still describe the staged bytes. This controller grants no release, changes no downloader state and gives the scanners no source mounts.

### Fail-closed simulated publication

Use [publication.py](publication.py) for one isolated synthetic batch. The only publication is a one-use row in a private workstation SQLite file. It cannot create release requests, move files or authorize the existing per-file release service. A shadow candidate alone is insufficient.

1. Commission once with the verified initial feed, trusted engine and rule digest. Use a fresh path in a private local directory with working file locks and durable writes. Associate the batch with exactly one file for its lifetime. Keep it across restarts. Never replace a missing, expired or uncertain journal by commissioning the same work again.
2. Construct `Gate` with that path, the original canonical headers, a fresh installed-feed digest reader and an independent source reader as above. Serialize all writes through this gate. Use `reconcile(exchange)` for each monitor poll and after interruption. The first failed source check saves the reduced feed before any remote write. Pending intent blocks the entire batch. After confirming the old writer has stopped and no IO is outstanding, compare the installed digest. Replace only the exact old feed, accept the exact intended successor without retransmission, and stop on anything else. Verify readback and reread all surviving sources after each change. No exchange extends expiry.
3. Call `record(attempt, evidence, confirm)` at the simulated publication boundary. The evidence adapter must recheck the staged bytes, intake ledger, complete scanner records, active observer commitment and durable quarantine state. Return a consistent intake snapshot and `reinspect.Evidence`. The synchronous controller must check the current request and pin, veto quarantine or uncertainty and return the fresh challenge and matching pin. The challenge prevents accidental reuse of an old response. Authenticate adapters separately. Bound every call. Treat every exception or missing response as a stop.
4. The gate checks all active inventories before and after confirmation, with the requested directory last. It checks the installed digest again and evaluates the whole job. The synthetic round has a 30-second limit including evidence collection. Feed and scanner expiry can end it earlier. The transaction records the attempt once. No reusable permission leaves the gate. On ambiguous completion inspect the journal and never retry an uncertain publication.

Stop and reconcile manually on feed expiry or lost state. Explicitly withdraw outstanding requests and verify retired pins. Expiry alone can leave a dormant pin. Retain the private journal as synthetic audit evidence. Rollback stops the controller and preserves spent records. The local lock cannot serialize independent NAS edits, external approval changes or a real library write. A production publisher would still need authenticated authority, protected recovery state and coordination with deletion and replacement through the final commit.

## Large-file and recursive coverage

For an offline coverage audit use the same `bind` and `evaluate` calls with an explicit `"profile": "expanded"` in the header. The resulting binding is incompatible with JOB2 submissions. It accepts up to 64 observations in a 32 KiB header, including large objects represented by their metadata. The evaluator reads no files or worker ledger in this mode. It always records `observation-only`. Its only possible outcomes are hold and quarantine.

- Freeze a parent-first inventory with a unique key, content digest and byte size for each `container`, additional `volume` and `leaf`. Each entry has a `parent` containing the enclosing container key or null for top-level objects. Independently verify volume grouping, extraction completion and the entire expected inventory. If a volume or child is missing, extraction failed or the inventory is uncertain, supply `current=None`. Keep all available positive evidence. The evaluator cannot discover an omitted file from the reported tree alone.
- Check up to five levels, 32 extracted objects and 3 GiB of cumulative expanded content. Exceeding any budget adds `expansion-limit`. The extractor must enforce resource bounds while it runs. This retrospective check cannot contain an extractor.
- Supply pairs as above, using `whole.member_name` and canonical JSON with `job`, `bytes`, `binding` (SHA-256 of the frozen bytes) and one observation. Use `av` with `ok`, `detected`, `uncovered`, `limit` or `incomplete` in the first list. Use `yara` with `no-hit`, `review` or `incomplete` in the second. These summaries lack the live workers' freshness proofs. Preserve the underlying evidence separately.
- Above the lab ceiling of 2,000 MiB per object, record `av-uncovered` even if a caller reports success. A cumulative scanner limit on any volume remains visible as `av-limit` even when all leaves passed. Conflicting observations are excluded from coverage counts, but verified `av-limit` and `av-uncovered` reasons remain visible. No large-file exception, extractor deployment or automatic release is implied.

[Synthetic examples](test_expanded.py) exercise the size boundary, missing volumes, malformed trees, late detections, stale attempts and cumulative limits without creating large files.

## Maintenance and validation

The contract uses the Python standard library and existing modules. No custom image, package install or extra daemon is required. The Kubernetes Renovate manager tracks the stock Python and ClamAV images. The [custom managers](../../../../.github/renovate/customManagers.json5) track the YARA-X release archive and static FFmpeg image used for ffprobe. Renovate proposes upgrades. It cannot maintain local policy, the curated YARA-Forge selection or application code. Changes to these remain reviewed repository work.

[Flux Local](../../../../.github/workflows/flux-local.yaml) runs the offline suites on SIEM changes. The compatibility test derives the ClamAV version from its Deployment and exercises the existing [release validator](../release/app/authority.py) with that version and the approved rule digest. A mismatch requires review before upgrading. Do not weaken validation to pass an update.

Run from `kubernetes/apps/siem` with Python 3.12 or newer.

```bash
for suite in intake/app inspection release/app; do
  python3 -IB -m unittest discover -s "$suite" -p 'test_*.py' || exit 1
done
```

[Contract tests](test_decision.py) use real completion adapters with fixture callbacks, SQLite, worker serialization and simulated engine responses. They cover all four routes, interrupted writes, duplicate content, late evidence and changed intent. A real scanner rehearsal remains a separate qualification. Production adoption also requires authenticated inputs, durable quarantine, measured capacity, protected storage and independent authorization. No approval product is required for this evaluator. Reverting the observer integration rolls only the intake Deployment and removes its observer ConfigMaps. Preserve the existing intake ledger and queues.
