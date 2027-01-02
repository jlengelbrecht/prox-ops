# Wazuh pilot

Flux reconciles one manager with Filebeat, one indexer and one dashboard in a
single StatefulSet pod. This is a private commissioning environment. The filtered Kubernetes audit pilot runs independently of the native
UniFi receiver. A deployed receiver does not prove live delivery. There is no remote enrollment,
public route or active response.
Alloy continues to send the full sanitized audit stream to Loki. Existing
runtime monitoring and Prometheus alerts remain independent of this pod.
They share Kubernetes and storage failure modes with Wazuh.

## Operating limits

- Reserve 1.815 CPU and 3768 MiB on one worker, with memory limits totaling
  8320 MiB. The separate identity, audit and Tetragon readers each request 10m and 32 MiB. Check scheduling headroom and Ceph health before rollout. The
  index and manager request 50 GiB and 10 GiB of RWO block storage.
  These are pilot allocations. Daily index growth and snapshot size must
  be measured before agreeing a retention window.
- Baseline admission allows the manager to start as root, change identity
  and chroot. The other containers run as UID 1000. No host namespaces,
  host mounts, privileged sysctls, Kubernetes API token or cluster RBAC.
  The single-node indexer disables mmap. The ten core containers share one
  network trust boundary. The default deny policy blocks pod ingress and
  egress. Only the internal Envoy proxy may reach the dashboard on TCP
  5601. Only the audit reader may reach the receiver on TCP 8443.
  Only the Tetragon reader may reach its receiver on TCP 8446.
  Only the identity reader may reach its receiver on TCP 8447.
  Only listed UniFi senders may reach native syslog on UDP 5514.
  Only the monitoring Prometheus pods may scrape TCP 9108 over mTLS.
  Manager API and indexer listeners stay on loopback.
- The manager accepts the sanitized audit schema from a local JSON lines
  file. Rule 100101 flags 401 and 403 responses. Rule 100102 flags accepted
  ClusterRoleBinding mutation requests, including possible dry runs. A
  successful response alone cannot establish a persisted change. Neither
  rule identifies a person or triggers containment.
- Filebeat loads templates and pipelines and writes alert indices. The
  manager's inventory connector is disabled. Wazuh 4.14.11 still starts
  its inventory harvester. The unused TLS endpoint on loopback port 1
  prevents it from contacting the indexer. Keep that port unused. Expect
  inventory initialization warnings until inventory is configured.
  Filebeat resolves its own password at runtime. Avoid the image's
  INDEXER_PASSWORD variable, which also populates the manager keystore.
  Validate alert delivery independently. Investigate any Filebeat output
  errors or non-TLS traffic. Check counts only, since transport errors
  can contain sensitive request data.
- Review the [upstream deployment](https://documentation.wazuh.com/current/deployment-options/deploying-with-kubernetes/kubernetes-deployment.html)
  and [single-node settings](https://github.com/wazuh/wazuh-docker/tree/v4.14.11/single-node)
  together when updating the three image digests.

## Security triage

Check visibility before interpreting a quiet dashboard. In Prometheus,
`WazuhCoreUnavailable` fires after five minutes with no ready core replica or
no readiness series. Check kube-state-metrics, then StatefulSet readiness,
manager processes, UDP listener, Filebeat output and indexer health. A healthy
reader alone confirms delivery only as far as the journal. A generic
StatefulSet mismatch can also fire after 15 minutes.

`WazuhStorageMetricsMissing` fires after ten minutes without a valid
available-byte and positive capacity pair for each of the state and index
claims. Check mount status, kubelet scrapes and CSI statistics. Zero bytes
free is a pressure signal. Missing measurements mean headroom is unknown.
Verify both series for both claims before expanding ingestion.

Both alerts rely on the independent Prometheus and Alertmanager path in
the cluster. The current critical and warning routes select Discord.
Neither rule sets the Pushover pager label. Verify both rules are loaded
and have healthy evaluations after rollout. Check their inputs before
treating a missing series as an outage. A total cluster failure still needs
external monitoring. To roll back, revert the rule additions through Flux.
No Wazuh pod restart is needed.

### Kubernetes audit indexing freshness

The SIEM operator owns both warnings. Prometheus evaluates them outside
Wazuh every 30 seconds and Alertmanager routes them to Discord. No pager
label or automatic remediation is attached. Check these signals in order.

1. Check `KubernetesAuditFeedMissing` and `KubernetesAuditWriteDrops` for
   each control plane. Compare the node inventory with the expected nodes.
2. Check `WazuhAuditDeliveryFailed`. The reader polls even during quiet
   periods. The receiver tracks the latest source timestamp per rule after
   syncing the journal to disk. It republishes on successful batches,
   including empty polls, and recovers from both journal generations.
3. `WazuhAuditTelemetryUnavailable` warns after three minutes without both
   usable rule pairs. Check the `wazuh-notify` scrape, both textfiles and
   `wazuh_audit_{journal,index}_success_timestamp_seconds` (two metrics).
   Each success must be less than three minutes old. Check local indexer
   TLS, shard health and the restricted reader if only index updates stop.
   A successful empty search yields zero. A failed search cannot advance
   the heartbeat. Allow up to six minutes for a frozen probe to warn.
4. `WazuhAuditIndexBehind` warns per rule when the latest indexed Wazuh
   timestamp stays behind the highest source timestamp Prometheus observed
   through five minutes ago for three minutes. The 23-hour lookback spans
   receiver restarts, even when a quiet rule has rotated out of both
   journal files. This requires at least one successful scrape before the
   record disappears and retention of that sample in Prometheus.
   Check rule 100101 (denials) or 100102 (accepted
   binding requests). Compare the receiver, manager and index over aligned
   windows, allowing for clock skew. Inspect Filebeat output and indexer
   disk pressure. Confirm both fresh rule series and renewed progress before
   closing the incident. A missing probe can clear the lag warning.

The existing audit-counts process queries only the maximum timestamp per
rule over 24 hours once per minute using the restricted count identity.
The MCP response still contains counts only. Neither metric file carries
event text, audit IDs or actors. This checks progress, not completeness.
A later event can mask an earlier gap. Journal source times older than
23 hours age out of the comparison. A cleared warning alone cannot prove
recovery. This monitor does not call Open Connector or validate UniFi
decoding. Check the separate Hubble sender and UniFi correlation alerts.

Keep Alloy and Loki running. Pause expansion on unknown coverage. If
storage pressure or sustained loss risks overwriting recoverable input,
coordinate a reviewed pause of the filtered reader, record the gap and
plan replay within Loki's 14 days. UDP has no equivalent replay guarantee.
For a failed rollout revert the freshness change through Flux. This
restarts the core and reader. A whole-cluster outage requires an external
heartbeat receiver, which is still outstanding.

### Threat Hunting priorities

Use a fixed time range and filter on `rule.id` in Wazuh. These are operator
triage guidelines. Only rule 100211 pages on a single event. [UniFi correlation](#unifi-correlation)
also pages on repeats of 100317 or 100301. Containment remains manual.

| Rule | Priority and first action |
| --- | --- |
| 100211 | Urgent review. Check the originating console for action and impact. A block was not reported by this rule. |
| 100212 | Reported blocked. Review repeated targets and any subsequent successful activity. |
| 100210 | Investigate clusters of administrator login failures and unexpected successful access. Confirm identity at the source. |
| 100215–100217 | Review high-severity OS, Protect and Drive events in the corresponding console before escalation. |
| 100213–100214, 100221–100225, 100231–100235 | Check device availability, switching loops and wireless health. Repeated AP alerts can be suppressed for 15 minutes per rule. |
| 100240 | Review firewall block volume separately from intrusion detections. |
| 100241–100242 | Check configuration changes against planned work and the console audit history. |
| 100243–100244 | Check routing activity in Network before investigating unexpected transitions. |
| 100258, 100261 | Check Wi-Fi credentials or EAP/RADIUS health before attributing a failure to abuse. |
| 100260 | Review the AP VLAN assignment and upstream port configuration. |
| 100310–100311 | Verify the honeypot or Wi-Fi impersonation warning and the affected device in Network. |
| 100301 | Check the last successful IPS update and repeated checksum failures before relying on signature freshness. |
| 100303, 100305, 100307, 100309 | Check gateway memory, failed services, DHCP scope and DNS load in the console. |
| 100312–100316 | Compare outages, recovery, failover and WAN performance with ISP history. |
| 100320–100322, 100326 | Verify administrator activity and user activation against planned changes in the source console. |
| 100323–100325, 100327 | Check Protect for tampering, device state and the type of sound detected. A disconnect alone does not establish tampering. |
| 100317 | Compare the timestamp and affected AP in UniFi with RADIUS service logs. A slow exchange can still succeed. |
| 100201–100205 | Use ordinary console events and administrative access as context. |
| 100101 | Group denials by actor digest, verb and resource. Check failed automation and unusual bursts. |
| 100102 | Compare accepted requests with actual RBAC state and approved changes. A patch can be a dry run or reconciliation. |
| Other rules | Review separately before routing. Avoid forwarding full events to notification channels. |

### Network threat notifications

Wazuh sends rule 100211 to its local custom integration. The integration
checks the decoder and event class, then advances a timestamp on the state
volume. The textfile exporter reads this directory and the separate repeat metrics volume. Prometheus scrapes
it every 30 seconds with a dedicated client certificate. No notification
credentials, outbound network access or indexer queries are needed for the threat integration.
The manager readiness probe refreshes the file mtime while integratord runs.
This heartbeat does not exercise the entire detection path.

Alertmanager groups detections under one **WazuhUniFiThreatDetected** alert.
The alert stays active for ten minutes from the last detection. The existing
Discord and priority-1 Pushover recipients get fixed text and the dashboard
link, with a one-hour repeat interval for ongoing activity. There is no clear
message. Expiry says nothing about containment. In Threat Hunting, filter on
`rule.id:100211` for the entire interval and confirm the action in UniFi.
Check related blocked events (100212) and affected devices before responding.

**Delivery checks**

- Check `up{job="wazuh-notify",namespace="siem"} == 1`, a fresh
  `node_textfile_mtime_seconds`, zero `node_textfile_scrape_error` and
  one `wazuh_unifi_threat_last_timestamp_seconds` series (initially zero).
  A missing scrape or gauge, stale heartbeat or read error for five minutes
  triggers a Discord warning. Check the PodMonitor, both notification
  certificates, exporter and manager process before trusting a quiet signal.
- Verify the Alertmanager configuration reload and route before sending any
  test. With owner consent, submit one short-lived `WazuhNotificationTest`
  directly to Alertmanager with the same labels as the threat rule. Verify
  both recipients see TEST ONLY. This checks delivery downstream of detection.
  Exercise the actual rule with synthetic data in the isolated manager only.
- Alertmanager retries transient errors within its group interval. Check
  notification failures per integration. A prolonged outage can lose pages.
  Scrape recovery can pick up the persisted timestamp only within ten minutes.
  UDP during manager downtime can be lost. Review the corresponding window in
  UniFi and Wazuh after an outage. Historical indexed alerts are never replayed.
- For urgent suppression, silence only `WazuhUniFiThreatDetected` in
  `siem` with an expiry. To roll back, revert the change via Flux, including
  the rule and receiver together. Removing the receiver alone would re-enable
  the generic pager routes. The core restarts and retains its volumes.

### Daily Discord summary

At 08:00 America/New_York the daily-summary worker refreshes the previous
complete UTC day. It queries on startup, hourly and at UTC midnight as well.
Allow a few minutes for collection, scrape, evaluation and delivery. The
report counts indexed alert documents across all rules and breaks out
100101, 100102, 100202, 100211, 100212, 100240, 100301 and 100317. Other
rules contribute only to the total. A quiet count does not prove coverage.
Review ingestion warnings and late arrivals separately.

The generated daily_summary_counts login can search only wazuh-alerts-4.x-*
and read timestamp and rule.id. The loopback request asks for zero hits.
Only numeric metrics cross the existing mTLS scrape. Discord credentials
stay with Alertmanager. No new listener, outbound access or MCP permission
is needed. The dedicated info route groups by UTC report day, sends to
Discord alone and skips resolved messages. Existing incident routes remain
independent.

Check for nine series with `count(wazuh:daily_documents:fresh{namespace="siem"})`.
Compare the send and success timestamps after 08:00. A failed query retries
every 30 seconds. Five minutes of incomplete coverage triggers a separate
Discord warning. Only a complete post-schedule snapshot within the next
30 minutes may trigger the report. A missed window is not backfilled.
Check Alertmanager reload health and provider failures separately. Restarts
or lost notification state can affect delivery. Avoid manually replaying a
report until you have checked the channel.

To suspend delivery, disable only the WazuhDailySummary rule via GitOps.
Reverting the full change restarts the core and briefly interrupts UDP.
The security sync does not prune existing indexer users. Revoke the daily
role and user through a reviewed security update if retiring this reader.

### UniFi correlation

Once per minute, the `unifi-repeat` sidecar runs the fixed
[aggregate search](wazuh/app/unifi-repeat.http) against the loopback
indexer using the pod CA and a generated, separate read-only identity.
It can search only UniFi rules 100317 and 100301 from the gateway.
Document security excludes indexed raw log and previous output fields.
The field allowlist includes those two paths so the exclusion can operate.
The existing MCP account still sees only Kubernetes audit counts.
No new port, outbound connection or service account token is required.

The worker atomically publishes three counts of distinct manager IDs,
missing ID counts and a success timestamp in a separate memory volume.
The existing mTLS exporter reads both directories. Only the threat
file contributes to its original heartbeat. Partial responses and query
errors never publish zeros. A missing ID suppresses that signal. Check
`wazuh:unifi_repeat_distinct:fresh{namespace="siem"}` for three fresh
series. After three minutes without a successful sample counts go stale.
Three minutes of incomplete coverage raises a Discord warning, including
when the exporter is absent. Check scrape health and `unifi-repeat`
before interpreting silence. A successful search cannot prove UDP delivery.

Two distinct delays in 24 hours or four checksum failures for a single
list in an hour trigger separate warning alerts after one minute.
They stay active for five minutes after the condition clears to absorb
brief interruptions. Alertmanager sends both to Discord and priority-1
Pushover via the existing pager and warning routes. Pushover repeats
every two hours while active. A cleared message can mean the window
expired or telemetry went missing. Verify recovery in UniFi.
Compare with the [overview cards](overview/README.md#repeated-unifi-warnings)
using the default filters. No automatic blocking is performed.

For urgent suppression, silence only `WazuhUniFiSlowRadiusRepeated`
or `WazuhUniFiIPSChecksumRepeated` with an expiry. A Flux revert
restarts the core. The indexer persists users independently of Git.
Before pruning the generated secret on permanent removal, retire the
specific `unifi_repeat_counts` account and role through the offline sync
and verify denial. Remove the three dashboard panels separately.

### Compare indexed documents with distinct audit requests

The counts connector returns indexed documents for two rules. To check
for repeated IDs use the following read-only query in an authorized
indexer console. Keep the response filter to exclude keys and documents.
For cross-layer comparisons replace both relative bounds with the same
fixed UTC interval at every layer. Run separately for 100101 and 100102.
The audit journal uses source time and the manager uses alert time.
Account for delayed ingestion and rotated files at both boundaries.

```http
GET wazuh-alerts-4.x-*/_search?allow_partial_search_results=false&allow_no_indices=false&filter_path=timed_out,_shards,hits.total,aggregations.ids.sum_other_doc_count,aggregations.ids.doc_count_error_upper_bound,aggregations.multiplicity,error.type,status
{
  "size": 0,
  "track_total_hits": true,
  "timeout": "10s",
  "query": {
    "bool": {
      "filter": [
        { "term": { "rule.id": "100102" } },
        { "range": { "timestamp": { "gte": "now-24h", "lt": "now" } } }
      ]
    }
  },
  "aggs": {
    "ids": { "terms": { "field": "data.auditID", "size": 5000 } },
    "multiplicity": { "stats_bucket": { "buckets_path": "ids>_count" } }
  }
}
```

Require an aggregatable audit ID field, successful shards, no timeout,
exact hit totals, zero omitted documents, zero bucket error and a
multiplicity sum equal to total hits. Treat other results or missing
fields as inconclusive. Narrow the window if the bucket limit is reached.
For a complete result, multiplicity count gives distinct IDs and sum
minus count gives extra documents for the same IDs. A maximum above one
warrants checking manager repeats, Filebeat registry continuity and output
retries. Preserve the original evidence. Never delete indices, clear the
registry or suppress an actor based on document counts.

### Filebeat replay protection

A volume remount can give the same alerts file a different device number.
Filebeat tracks the input by device and inode, so it can resend earlier
lines after a pod move. The manager startup script adds a SHA-256 fingerprint
of the complete alert line to `@metadata._id` before the Wazuh ingest
pipeline parses it. The pipeline selects the UTC daily index from the
original timestamp. On the pinned image, a replay uses the same bulk
create ID and the indexer retains the first document. Filebeat acknowledges
the duplicate conflict. Two alerts with different manager IDs remain
distinct even if they have the same rule and timestamp. This applies to
all manager alert lines including UniFi. It cannot combine independently
generated alerts with different content for the same source event.

Keep the registry and existing indices. Older documents have generated IDs
and cannot match the new fingerprints. The first reread of pre-cutover
lines can add one fingerprinted copy. Exclude that transition from incident
totals and compare fixed post-rollout windows after the daily rotation.
Use the aggregate check above and compare the two rules against manager
counts. Check shipper failures and all source feeds after each rollout.
Document counts alone cannot prove complete delivery.

Changing the startup script rolls the single core pod and can lose UDP
during the interruption. Confirm nine ready containers, active Filebeat
output and healthy audit delivery. For a regression revert the change
through Flux. This returns to generated IDs and can cause replay again.
The networkless test in `tests/wazuh/test_pilot.py` checks the pinned
Filebeat bulk requests, duplicate responses and restart bookmarks without
connecting to a live cluster.

## Identity and administrative access

In Threat Hunting use `rule.groups: "identity_access"`, then filter on
`data.identity.source` or `data.identity.action`. Rule IDs are fixed. See also [OpenBao](#openbao-audit-feed) and [connector counts](#open-connector-and-1password-connect).

| Rules in order | Source | Actions in order |
| --- | --- | --- |
| 100501–100503 | Authentik | login, login_failed, logout |
| 100510–100511 | Warpgate | authenticated, authentication_failed |
| 100512–100515 | Warpgate | requested, approved, rejected, timed_out |
| 100516–100517 | Warpgate | started, ended |
| 100518–100521 | Warpgate | access_granted, access_revoked, admin_granted, admin_revoked |

The reader selects [Authentik event creation](https://docs.goauthentik.io/sys-mgmt/events/event-actions/)
and typed [Warpgate audit messages](https://github.com/warp-tech/warpgate/tree/v0.30.6)
from existing Alloy streams. Verify templates after upgrades. Login includes
automated sessions. A failed login has no attributed subject. A Warpgate
subject identifies the affected user or grantee, never the approver.
Use `data.identity.reference` to pair requests with decisions or timeouts
and target starts with ends. Approval and target references are deliberately
separate. For a role change use both reference and subject. Session end
does not establish revocation. Cross-source attribution remains open.

Only the reader mounts the ESO-generated immutable key. Source and purpose
separate HMAC tags for subject, reference and event. Never copy this key
into backups or tickets. A new key starts a new correlation period. For
planned rotation use a new versioned key, switch the reader through review
and accept up to five minutes of replay under new IDs. The preserved key
survives Flux resource deletion, but cannot be recovered from the Wazuh
archive. No usernames, credentials, client addresses, commands, recordings,
target names, session IDs or raw messages are copied into alert fields.
The existing Loki tenant and its writers remain trusted. The reader can
reach that tenant over internal HTTP. NetworkPolicy restricts destinations,
not which streams Loki will serve.

The reader polls every 30 seconds plus processing. For Authentik,
Warpgate and OpenBao, queries end five seconds behind the reader clock. `observed_ns` is the Loki timestamp. A five-minute overlap
and one minute of delivery grace support restart replay. Limit 64 events
per query plus an overflow check, 128 unique per source within six minutes.
The append-only journal warns at 64 MiB and applies backpressure at
128 MiB on the manager volume. Never rotate the input while running.
Before retirement compare all unique journal tags with the index,
verify backup coverage, pause the reader, stop the manager and preserve a
copy under a separate reviewed maintenance plan. The input spool is excluded from the manager archive.
Indexed alerts follow existing snapshots. Compare distinct event tags after
recovery because a manager reread can duplicate alerts.

- **WazuhIdentityDeliveryFailed** covers missing or unready reader, parser
  rejection, overflow, Loki and mTLS errors. Check aggregate per-source
  counts and the oldest affected time. Investigate gaps beyond five minutes
  in Loki before retention expires. Do not append to the live journal.
- **WazuhIdentityWindowIncomplete** retains a rejection or overflow warning
  for ten minutes after the most recent affected poll. It is per source and
  resets on receiver restart. Check source format and event bursts before replay.
- **WazuhIdentityHeartbeatMissing** checks the receiver and textfile scrape
  even during quiet periods. Compare `wazuh_identity_latest_seconds` by
  signal with source activity and indexed events. The heartbeat alone
  cannot detect silent upstream loss or prove indexing.
- To stop all identity forwarding, scale the reader to zero through Flux.
  Preserve the journal and key. Expect `WazuhIdentityDeliveryFailed` to
  fire after two minutes without a ready replica. A sustained stop also
  triggers `WazuhIdentityHeartbeatMissing` about four minutes after the
  last successful receiver POST. Allow time for scraping and evaluation
  plus Alertmanager's one-minute wait for a new group. Both are Discord
  warnings with cleared messages after recovery. Neither pages.
- After the single-pod Wazuh replacement, verify readiness and fresh
  UniFi and Kubernetes receipt. UDP during replacement can be lost.
  Login, authorization and active response stay unchanged.

### Open Connector and 1Password Connect

Use `rule.groups: "open_connector"` or `rule.groups: "onepassword_connect"`
in Threat Hunting. Add `data.identity.source: "onepassword_lumose"` to
isolate one deployment. A document represents one category in one closed
UTC minute. `data.identity.minute_count` is the number of matching log
lines in that minute, encoded as decimal text. Convert it to an integer
when adding counts. The dashboard document count measures active minutes
per category. It cannot measure distinct callers or unique operations.

| Source | Loki scope | Evidence |
| --- | --- | --- |
| `open_connector` | mcp, open-connector runtime | Final action outcomes, audit write problems and selected HTTP responses |
| `onepassword_homelab` | mcp, onepassword-connect | AI access and the approved handoff service |
| `onepassword_lumose` | mcp, onepassword-connect-lumose | Separate Lumose service |
| `onepassword_eso` | external-secrets, onepassword-connect | Cluster External Secrets service |

| Rule IDs in order | Action values in order |
| --- | --- |
| 100550–100553 | action_completed, action_failed, action_cancelled, action_rejected |
| 100554–100556 | audit_failure, http_denied, http_failure |
| 100557–100558 | probe_ok, probe_failed for Open Connector |
| 100560–100563 | read_ok, write_ok, access_denied, request_failed |
| 100564–100565 | probe_ok, probe_failed for Connect |

Open Connector uses the [runtime action logger](https://github.com/oomol-lab/open-connector/blob/3d673b103d5c14b4ade6b8fc4802fcbdafe62091/src/server/actions/action-runner.ts).
Rejection means an unknown action. An audit persistence or retention
warning can accompany a completed action. HTTP 401/403 and 5xx outcomes
are separate from action results. No action establishes a grant, approval
or revocation. The relay's rate-limited diagnostics are excluded.

The Connect API completion logs cover GET (including lists), POST,
PATCH, PUT and DELETE under /v1/. Read and write successes require 2xx.
A 401 or 403 is a denial. Other recognized unsuccessful responses are
grouped. Status cannot establish that a specific secret was accessed.
Proxy-only rejections, dropped requests, direct cloud access and sync
worker output are outside this feed. Successful health probes are sampled
for the minute ending every five minutes. They only establish liveness.
Failed probes are counted every minute. Counts combine replicas.

#### Data boundary and checks

- Fixed [Loki metric queries](https://grafana.com/docs/loki/latest/query/metric_queries/)
  classify the existing logs in Loki. The queries restrict namespace,
  app, container and pod pattern before parsing. They group exclusively
  by constant outcome. No Connect credential, runtime token, API access
  or extra network permission is granted to Wazuh. Raw source logs
  already retained in Loki and access to that tenant remain separate
  risks. This change neither deletes nor sanitizes those originals.
- The reader accepts only a matrix with the expected outcome label.
  The reader and receiver validate an exact five-field schema. Source,
  action, UTC minute end in nanoseconds and a positive count up to
  999999 are the only inputs. The event ID is a deterministic digest of
  source, action and minute end. No input text, URLs, vault/item names,
  caller IDs, headers, error details, token material or subject tags enter
  the journal. Wazuh rules suppress full logs. There are no new pages.
- Every poll reads four closed one-minute buckets after at least 30
  seconds of grace. Replay uses the first accepted count per bucket.
  Late records can be missed. The usual five-minute event overlap
  applies only to the other feeds. Monitor journal usage and query cost.
  Unsupported selected records and no successful probes across the four
  minutes flag incomplete coverage. Existing delivery and gap warnings
  go to Discord. Unselected or renamed log formats can remain invisible.
- After upgrades, replay invented private markers with a verified Loki
  logcli binary via `LOGCLI=/path/to/logcli python3 -B -m unittest discover -s tests/wazuh -p test_connect.py`.
  Verify the four sources and their counts over a closed window using
  aggregate queries only. Check probe and activity counts separately.
  Confirm no unexpected identity fields, full logs or previous output,
  healthy reader and exporter, zero source gaps and fresh UniFi and
  Kubernetes indexing after the single-pod restart.
- For rollback set `CONNECTOR_AUDIT` to `disabled` in the reader through Flux.
  Preserve the compatible receiver, manager rules and journal. Older
  receivers cannot recover a journal containing these new sources.
  Verify the other three feeds continue. Re-enabling can replay only the
  overlapping minutes.

### OpenBao audit feed

Use `rule.groups: "openbao"` or `data.identity.source: "openbao"` in Threat Hunting.
Filter by `rule.id: "100533"` for renewal errors. The original eleven
outcomes remain review-only. The derived deadline alert below uses the
existing Discord and Pushover routes without active response.

| ID | Action | Meaning |
| --- | --- | --- |
| 100530 | login_issued | Login returned a token |
| 100531 | login_error | Login error, including denied login |
| 100532 | renew_issued | Token renewal returned a token |
| 100533 | renew_error | Token renewal error, including denied renewal |
| 100534 | denied | Other explicit permission denial |
| 100535 | operation_error | Other error response |
| 100536 | revoke_response | Token revocation response |
| 100537 | admin_response | Write response under system, authentication or identity endpoints |
| 100538 | write_response | Other create, update, patch or delete response |
| 100539 | read_response | Read or list response |
| 100540 | other_response | Other authorized operation response |
| 100541 | warpgate_recovery_missed | No matching fresh login within two minutes of a Warpgate self-renewal error |

The existing [stdout audit device](https://openbao.org/docs/audit/) supplies
request and response records through Alloy and Loki. No direct OpenBao
connection, new credential, change to the audit device or operational log
collection is required. Several endpoints such as seal status and health
are outside the audit stream. Silent upstream loss needs separate checking.

The reader joins a unique request and response on the same OpenBao pod by
request ID and verifies matching namespace ID, path and operation. Only the
response contributes an event. Its tag uses the request ID, and an optional
subject tag uses the authenticated entity on non-error responses. This can
identify automation. Neither upstream digests nor client addresses, tokens,
accessors, paths, bodies, errors or policy names are sent to Wazuh.
A response category indicates a policy-allowed operation with no top-level
audit error, including writes with no content. The reader ignores payload
fields, including any application errors present only there. It cannot prove that a secret was read, changed or revoked. Check
the source separately when investigating. Do not infer compromise from a
renewal error alone.

For each five-minute response window the query fetches one extra minute
of request history. Missing responses get one minute of grace. Conflicts,
unmatched responses, excessive delay or unsupported formats flag gaps.
Above 256 input records the reader rejects the whole OpenBao batch to
avoid joining partial data. The Loki reply limit is 1 MiB. More than 64
projected events in one window flags overflow and sends the oldest 64.
Compare paired Loki counts with distinct journal and indexed event tags
by response timestamp, excluding derived rule 100541. Check the OpenBao gap and
latest metrics alongside reader health. The shared journal can fill faster
with read activity. Check growth at least weekly and act on its capacity
warning before the shared feeds stall.

For an OpenBao-only rollback set `OPENBAO_AUDIT` to `disabled` in the
reader Deployment through Flux and confirm the other polls continue.
Keep the new receiver, rules and journal. A receiver predating this feed
cannot recover a journal containing OpenBao rows. Confirm no additional
OpenBao writes after rollout. Re-enabling replays only the overlap.

#### Warpgate recovery after an OpenBao renewal error

Search for `rule.id: "100541"`. Match the finding's `data.identity.reference`
to the original `100533` event's `data.identity.event`. Every renewal error
remains searchable. The recovery check covers only Warpgate self-renewal
errors with the expected policy. It leaves both token lifetimes unchanged.

The reader compares validated pairs in its existing five-minute Loki window.
A recovery requires a Kubernetes login issuing a different token after the
error and within 120 seconds inclusive. Both records must have the Warpgate
policy and match on OpenBao namespace, entity and source address. Accessors
and addresses are compared only in memory. A restarted pod at a new address
can miss this match. Check deployments and later logins when investigating.
Successful login alone cannot establish successful secret access.

If an unresolved token leaves the renewal without policies, the reader
can make one additional bounded Loki query per poll. It looks for a
paired, allowed read in the ten minutes before that error with the same
OpenBao namespace, address and audit HMAC of the presented token. Only
consistent prior policy, entity and accessor evidence can identify the
caller. No historical rows or token digests leave the reader. The query
covers the five-minute window plus ten minutes and the usual pairing
margin, with the same 256-record and 1 MiB limits. An unattributed
renewal stays searchable and signals a Discord coverage gap without
preventing decisions for other renewals.

- A complete window must include another valid OpenBao response at or
  beyond the deadline. Without that evidence, allow another minute before
  signalling a coverage gap. Pending Kubernetes logins within the deadline
  defer that decision until paired or the one-minute pairing grace expires.
  An ambiguous login, invalid base pair or overflow suppresses new
  findings for that poll. Later complete polls can still detect the miss.
  After five minutes the original error leaves the lookback. Lost or late
  records can hide a miss or create a false alarm. A quiet feed beyond
  15 minutes or an absent recovery metric triggers a Discord warning
  after five minutes of sustained loss.
- The journal emits the latest missed deadline for Prometheus when it
  commits the derived finding. Notification does not depend on indexing.
  The reader polls about every 30 seconds. Allow for scrape, evaluation
  and Alertmanager's one-minute group wait after detection. Discord and
  priority-1 Pushover share a ten-minute notification window. Both channels
  mark the end of the alert window. Verify recovery separately.
- Check subsequent login issuance and read outcomes, Warpgate readiness,
  service account token projection, OpenBao health and audit coverage.
  Preserve ordinary access checks. Never copy tokens or raw records into
  alerts. For rollback revert only this correlation change through Flux,
  retaining the OpenBao-capable receiver, key and journal. Verify existing
  feeds after the single-pod restart.

## Tetragon policy observations

Search Wazuh Threat Hunting for `rule.groups: "tetragon"`. Use
`rule.groups: "tetragon_enforcement"` for just the four media guards.
Pivot on `data.krt.policy`, `data.krt.workload`, `data.krt.node` and
`data.krt.event_time`. The manager records observations only.

| Rule | Scope | Interpretation |
| --- | --- | --- |
| 100413 | media, detect-cryptominers | An attempted execution matched a filename suffix. Confirm the binary independently. |
| 100414 | media, fileflows-privilege-monitor | The caller matched the sudo or su selector. The policy covers media workloads regardless of the policy name. |
| 100415 | media, sonarr-runtime-socket or media-runtime-socket | A socket kprobe reported Override on a guarded containerd path. |
| 100416 | media, sonarr-xmrig or media-xmrig | An execve tracepoint reported NotifyEnforcer on a direct miner-name match. |
| 100411 | siem, krt-sentinel, sentinel-index | Temporary scratch-file probe enabled on the reader only during a reviewed drill. |

The networkless Tetragon 1.8 VM reported the same actions in monitor
and enforce modes. Treat `override` and `notify_enforcer` as guard matches.
Check mode and coverage at event time and corroborate the outcome before
claiming a denial. The miner Post rule and guard can report the same
attempt. Count them separately. Rule 100125 can associate any of the six
production policies with nearby media audit activity.

Existing Prometheus runtime alerts own notification. The privilege utility alert observes execution separately
and can differ from a caller match. Wazuh never pages or enforces these
rules. Keep broad file, token, process and network streams in Loki.

The dedicated reader polls Loki tenant 1 every 30 seconds using the
[range API](https://grafana.com/docs/loki/latest/reference/loki-http-api/).
Loki access uses the existing internal HTTP trust boundary. NetworkPolicy
restricts destinations, but a compromised reader could query other tenant
data at that endpoint. Trust Alloy and Loki writers for origin. The
reader checks exporter labels, node agreement, namespace and the exact
policy, event type and action combination. The Sonarr pair requires the
sonarr workload, including its sidecar. The media pair excludes sonarr.
The two Post policies still require kprobes. Other events including
cleanup actions cannot enter the journal. Only policy, action, namespace, workload, node and UTC event
time cross mutual TLS to the dedicated receiver. Never forward command
lines, probe arguments, binary paths, full logs or pod names. Cert-manager
renews both identities and Reloader picks up replacements.

The replay cursor is a moving five-minute window ending five seconds
behind the reader clock, refreshed before each policy query. The reader
reserves eight seconds for delivery and rejects expiring source records
individually, marking that poll incomplete. Each query takes at most 32 records plus an
overflow check. Each policy has its own journal budget of 64 distinct
events within six minutes including a minute of delivery grace. Each
canonical record is at most 512 bytes. The receiver syncs complete JSON
lines and directory changes before acknowledgement. It recovers the
deduplication set from a single append-only journal under `krt-feed` on
the manager volume, including after a lost acknowledgement. A partial
trailing write is truncated on recovery. The manager archive checks
journal identity and metadata on both sides of the copy. Identical six-tuples at the same nanosecond collapse. A
manager reread can produce a second alert ID. Filebeat protects retries of
the same manager line. Check indexed counts separately.

- **WazuhTetragonJournalCapacity** warns at 1.5 MiB. New rows that would
  exceed 3 MiB receive backpressure. Never rotate or truncate the live input.
  Investigate unexpected volume, compare the complete journal with indexed
  alerts, verify a fresh manager backup, then plan reviewed maintenance
  with the reader paused and manager stopped. Confirm consumption before
  retiring any journal. Preserve its contents for recovery.
- **WazuhTetragonDeliveryFailed** covers stale or absent reader readiness,
  including incomplete windows, validation failures, overflow and mTLS
  errors. Check aggregate counts from `deploy/wazuh-krt-reader`, certificate
  status, volume headroom and `wazuh-core` health. A quiet healthy window
  still requires a successful Loki query and authenticated acknowledgement.
- **WazuhTetragonJournalGap** compares independent policy activity over ten
  minutes with recent journal evidence per policy. A nearby match can mask
  a missing record. Check exporter drops, Alloy and Loki, then compare
  journal timestamps with rule counts in Threat Hunting. The warning covers
  delivery to disk only. Neither check guarantees indexing.
- After a rollout check all six reader results, per-policy journal signals
  and warnings. With no guard hits, verify rule behavior offline and
  leave live indexing unconfirmed until the first real match. For rollback
  revert the feed change through Flux, preserve the journal and check the
  two Post policies again. The independent guards remain loaded.
- After recovery allow a full poll. Investigate longer gaps or overflow
  in Loki before expiry. Record the affected interval and obtain a reviewed
  bounded replay plan for older records. Never manually append to the feed.
- For an indexing drill, review a temporary namespaced Post policy and
  network-isolated Job as in PR #2432. Name the Job `sentinel-index` and
  add `--canary` to the reader command. Confirm one 100411 record, all six
  fields and no raw fields after multiple polls. Prune the Job, policy
  and temporary Flux entry and remove the flag.
- To stop forwarding, remove the reader Deployment via Flux and account
  for the resulting delivery alarm. For full rollback revert the feed,
  backup and probe changes together. Keep the PVC and indexed history.
  Expect a single-core restart and a UDP gap. Verify existing audit,
  UniFi and backup health afterward.

## Kubernetes audit detections

Deploy the compatible Wazuh receiver before changing the control-plane
Alloy projection. Both legacy detections continue to accept the original
schema. Extended records have `signal`, `actorClass`
and `podSecurity`. The tuned collector adds `dryRun` and `targetClass`. The receiver validates the signal against the remaining
metadata. Only the receiver creates correlation rows. A client cannot submit
a review as a source event.

| Rule | Evidence to review |
| --- | --- |
| 100101 / 100102 | Existing API denial and accepted ClusterRoleBinding mutation. |
| 100110 | Pod exec, attach or port forwarding. A 101 upgrade uses ResponseStarted only. Ordinary 2xx requests use ResponseComplete. |
| 100111 | Accepted ephemeral container change or Pod operation with a Pod Security audit violation. `privileged` requires the explicit privileged=true marker. `violation` covers other policy failures. |
| 100112 | Accepted Role, RoleBinding or ClusterRole mutation. Check actual state and Flux history for reconciliation and dry runs. |
| 100113 | Selected Secret get, list and completed watch requests or service account token creation. Exclude routine service, node and Flux callers except cluster-wide Secret lists. |
| 100114 | Kustomization or HelmRelease mutation outside ordinary Flux controller patch and update traffic. Excludes status writes. |
| 100115 | Accepted node proxy request. |

In Threat Hunting use `rule.groups: "kubernetes_review"` for the following
review-only associations. No automatic response or new pager route is enabled.
The daily digest, MCP reader and index freshness pairs retain their existing scope.

- 100121 joins a namespaced RBAC write to subsequent interactive pod access.
- 100122 joins interactive access to subsequent sensitive access.
- 100123 joins a forbidden operation to accepted access of the same pod
  subresource type. Different pods in one namespace can match.
- 100124 joins a Flux resource mutation to a namespaced RBAC write.
- 100125 compares media pod or interactive activity with the latest available
  media policy timestamps from the read-only KRT metrics mount. The independent
  reader exposes seconds. Allow two minutes either way. No user or workload
  identity link is implied. Multiple hits can collapse into one hint.

Actor joins require ordered, distinct source times no more than 120 seconds
apart, equal nonempty namespaces and the same pseudonymous actor and class.
Anonymous, unknown, node and impersonated identities never participate. Shared
service accounts may represent many callers. Flux controller identity is a
triage hint only. Verify actual grants, reconciliation revision and independent
state before acting. A policy annotation may be absent on exempt namespaces.
Responses include dry runs. No request bodies, object names or commands are
available for attribution.

The journal rebuilds a six-minute window and retries joins on every poll.
One review per anchor and sequence type is retained within that window,
including when separate queries arrive out of order. An earlier arrival may
already have supplied the predecessor. Count requests by distinct audit ID
on primary rules. A review reuses the later audit ID and carries the earlier
ID separately for actor joins. The runtime hint uses the policy as an
additional deduplication key. Late arrivals outside the window can be missed.

For rollback restore the previous Alloy projection first. Confirm all three
collectors healthy and allow six minutes for the old window to drain before
reverting the Wazuh changes. Preserve the journal and archive. Recheck delivery
and indexing separately. The isolated manager tests use synthetic events only.

### Tuning controller activity

The journal classifies only the new complete projection with fixed `dryRun`
and `targetClass` values. The collector checks target metadata before
discarding it. The receiver verifies known actor hashes and the operation
independently, and adds `controller` and, only on a match, `baseline`.
The collector is trusted for facts that the receiver cannot reconstruct.
An unavailable or ambiguous dry-run flag leaves the original severity.
Legacy input remains accepted without tuning.

Use `rule.groups: "kubernetes_routine"` for the level 3 records and
`rule.groups: "kubernetes_audit" AND NOT rule.groups: "kubernetes_routine"`
for the rest. A child rule replaces its parent's ID for the matching event.
Include both when comparing historical counts. The existing binding,
denial, freshness and notification rules keep their IDs and scope.

- 100130 replaces 100112 only for successful dry-run patches by Flux
  Operator to the approved gate bindings, scoped Flux gate Role or three
  Flux ClusterRoles. Even an identical patch without the dry-run flag
  stays at level 7. Keep the namespace test aligned with the ResourceSet.
- 100131 replaces 100113 for the two known Talos configuration reads,
  cluster Secret watches by Talos, the API server or controller manager,
  built-in controller token requests in kube-system by controller manager
  and the delegated Helm storage listing in flagger-pilot.
- 100132 replaces 100123 for a possible newsletter client retry. Require
  a kubectl-shaped GET 403 followed within one second by a CREATE 101 on
  pod exec, the newsletter service account, media namespace, Tautulli
  target class and the 06:00–06:05 UTC window. The review group and both
  primary records remain visible. No command or object identifier is
  collected, so the two targets could be different replicas.

These matches describe behavior. A compromised
controller could repeat the same actions. Keep all evidence and review
frequency changes. A cluster watch is counted once per completed request,
regardless of how many updates the watch returned. Existing limits on
service and node reads remain. No historical reclassification is performed.
Use the collector-first rollback order above.

## Kubernetes audit transport

The separate `wazuh-audit-reader` queries Loki tenant 1 every 30 seconds
for the last five minutes of selected sanitized events, ending five seconds
behind wall time. The API server audit policy stays unchanged. Search **Threat Hunting** for
`rule.groups: "kubernetes_audit"` or `rule.id: "100101" OR rule.id: "100102"`.
These are manager-local alerts. No endpoint agent registration is required.
Use `data.auditID` and `data.auditTimeNs` (UTC Unix nanoseconds) to correlate
with the original sanitized event in Loki. Wazuh alert time is ingestion time.

The reader can reach DNS, Loki and the private audit receiver. The existing
Loki endpoint uses cluster HTTP with a tenant header. NetworkPolicy restricts
the destination but does not authorize individual Loki streams. Keep this
reader isolated. The receiver accepts only the dedicated client certificate
over mTLS. It checks the field allowlist again and writes a single JSONL
file in a separate subdirectory of the existing state claim. It has no
access to other manager files or credentials. Neither component logs event
payloads. The app logs aggregate delivery counters only.

- An empty query still checks the receiver. Readiness requires a successful
  round trip for all four queries in the last 105 seconds. A failed poll leaves
  the last success time unchanged. Before the first success the reader
  remains unready. The delivery alert fires after two
  minutes unavailable. Existing Alloy alerts monitor upstream freshness
  independently. Storage warnings start at 30% free. Escalate to the
  operator before the generic PVC alerts at 85% and 95% usage.
- Separate queries fetch up to 200 accepted cluster binding mutations,
  800 denials, 400 activity records and 160 sensitive requests per poll.
  Six-minute limits reserve 500, 2,000, 600 and 240 IDs respectively
  plus 160 correlation rows. Invalid input, overflow or a failed
  write fails that poll. Each query still runs. The receiver keeps the
  records that fit and deduplicates retries. It retains one prior 4 MiB file
  generation, plus a final batch and any derived reviews. Rotation can strand
  unread rows during a collector interruption. Recent IDs
  survive receiver restarts. An acknowledged append is not an index receipt.
  A crash, clock skew or prolonged collector outage can cause gaps or
  duplicates. Wazuh retries available input from its local bookmark.
- Use `kubectl -n siem logs deploy/wazuh-audit-reader --tail=10` to check
  matched, written and rejected counts. A single failed poll can recover
  before readiness changes. To find transient failures across pod restarts,
  search the retained Alloy pod logs in Loki over the incident window with
  `{namespace="siem", container="reader", pod=~"wazuh-audit-reader-.+"} |= "audit window incomplete"`.
  Check Filebeat and the dashboard separately. On an outage longer than the replay window, reconcile IDs
  with Loki during its 14-day retention. No historical bulk import runs.
  Never generate a real authorization failure to test ingestion.
- To pause, scale only the reader to zero through Flux. The delivery alert
  should fire. To withdraw permanently revert the feed commit. The
  retained state claim keeps the bounded journal. Loki delivery continues.

## Native UniFi syslog

The internal Service requests `10.20.67.29` and publishes
`syslog.homelab0.org` through UniFi DNS. It maps UDP 514 to the manager's
UDP 5514 without a NodePort. Cilium L2 announcements require Cluster traffic
policy. The cluster uses DSR to preserve the sender address across nodes.
The load balancer, NetworkPolicy and manager restrict senders to individual
addresses. The following consoles can trigger the custom CEF rules.

| Sender | Expected source | Accepted CEF products | Base rules |
| --- | --- | --- | --- |
| UDM SE | `10.20.66.1` | UniFi Network, OS | 100201, 100202, 100203, 100240–100244 |
| UNVR Pro | `10.20.64.3` | UniFi Protect, OS | 100204, 100203 |
| UNAS Pro 8 | `10.20.66.109` | UniFi Drive, OS | 100205, 100203 |

The UNVR requires a separate Milkyway firewall policy above the inter-VLAN
block. Allow IPv4 UDP only from `10.20.64.3` to `10.20.67.29` on destination
port 514. This policy lives on the UDM outside Flux. Remove the exception
when retiring the UNVR feed. Both UNVR and UNAS test events matched OS
rule 100203. Verify Protect and Drive events independently.

CyberSecure also forwards direct logs from five APs, five switches, the
RPS and PDU. The source ranges in
[syslog.yaml](wazuh/app/syslog.yaml) identify the verified devices by model.
Check the adopted device and its current address against UniFi flows to the
VIP before adding a sender. Recheck assignments on DHCP changes and remove
retired addresses before reuse. Update the Service, policy, manager and
boundary test together. Keep the exact addresses in
`UNIFI_APS`, `UNIFI_SWITCHES`, the per-AP rules, `AP_HOSTS` and `SWITCH_HOSTS`
aligned. The receiver tests map all 15 senders to separate loopback addresses.
The RPS and PDU are outside both device roles. Never admit a subnet or
an unadopted device.

Direct logs use the stock Wazuh rules plus the device rules below.
Search by sender (for example `location: "10.20.65.47"`) and compare with
Hubble UDP 5514 forwarding.
The AC Pro at `10.20.65.159` sent 2,246 datagrams in a short sample.
Compare indexed alerts for this source with receiver health, audit delivery
and storage pressure. If it overwhelms ingestion, remove just its address
from all three allowlists and adjust its rule and tests. To pause all direct streams,
clear Access Points and Switches in CyberSecure while retaining Gateway
and the system categories. This does not require disabling console CEF.

This LAN transport is cleartext and unauthenticated. Source filtering cannot
prevent spoofing. A hostname or a different port does not enable TLS.
UDP has no delivery acknowledgement or replay. Keep the secure agent socket
on loopback. Forwarding before a successful off-cluster restore drill requires
an explicit pilot exception.

1. Verify the VIP reservation outside DHCP, Flux rollout, Service address,
   disk headroom, dashboard and existing audit feed. Changing the manager
   configuration restarts the single pod and can lose datagrams.
2. Use `10.20.67.29`, port `514`. In Network check both Integrations →
   System Logging / SIEM and CyberSecure → Traffic Logging → Activity Logging
   (Syslog). The Integrations panel alone did not establish delivery here.
   Select all structured categories. Only the UDM SE has approval for
   **Include Raw Logs**. Leave Debug Logs and Netconsole off. Keep direct
   device senders outside the allowlist unless separately verified.
3. Configure Protect and Drive independently under Integrations → System
   Logging / SIEM, with all available structured categories and raw logs off.
   A console may emit only OS events. Do not assume a product from its UI.
4. Test one console at a time. Check UDP delivery and Wazuh Threat Hunting
   for `rule.groups: "unifi"` with the expected source in `location` and a
   fresh timestamp. Older Network events use `rule.groups: "unifi_network"`.
   Allow for indexing delay. Check source, UDP delivery and CEF framing on
   a miss. Never widen to an entire VLAN. The Kubernetes-only MCP counts
   cannot validate this feed.

### UniFi Network context

Only the gateway can trigger the following children of rule 100201.
They add no fields or notifications. Use these filters in Threat Hunting.

| Filter | Network CEF header | Level |
| --- | --- | --- |
| `rule.id:100240` | 203, firewall block | 3 |
| `rule.id:100241` | 545 with title `Config Created` | 5 |
| `rule.id:100242` | 546 with title `Config Modified` | 5 |
| `rule.id:100243` | 542 with title `Policy-Based Routing Started` | 3 |
| `rule.id:100244` | 543 with title `Policy-Based Routing Stopped` | 3 |

Count Network configuration events with
`rule.groups:unifi_config_change AND rule.groups:unifi_network`.
The `unifi_config_change` group alone also includes UniFi OS changes. The
[Network examples](https://github.com/Halino/Wazuh-Unifi/blob/a053096f5ab9e98900b041cfd759899649bcde1c/tests/sample_logs.txt)
include an older general change under 545. Unknown titles for 545 and 546
stay under 100201. The rules check titles in memory and omit the full message.
After rollout, compare new counts with the corresponding console events.
Historical alerts retain their original IDs. Only 100211 pages on a single event.

To verify routing, select a time range entirely after rollout. Compare
`rule.id:100243` and `rule.id:100244` separately against the totals for
`rule.groups:unifi_network AND data.unifi.event_class:542` and the same
query for 543. Check residuals with
`rule.id:100201 AND data.unifi.event_class:(542 OR 543)`. A matching
header confirms only that specific event. The controller API reports
routing activity without CEF IDs, so similar counts alone are inconclusive.
The rules accept case and separator variants of the two fixed titles.
Other titles remain under 100201 at level 3. Keep archives off.

### Console and Protect detections

In Threat Hunting, filter new alerts with `rule.groups:unifi_console`.
Use `rule.groups:unifi_console_audit` to narrow the view to recognized
administrative events and user activation. Use the sender table above
to check `location` against `data.unifi.product`. The new group applies
only after deployment. Existing documents keep their original groups.

| Rule | Product | CEF class and exact title | Level |
| --- | --- | --- | --- |
| 100320 | OS | 1000 Admin Accessed UniFi OS | 3 |
| 100321 | OS | 1004 Admin Created New Config, 1005 Admin Modified, Changed or Updated Config, 1007 Admin Removed Config | 5 |
| 100322 | OS | 1018 User Activated | 8 |
| 100323 | Protect | 2161 smartDetectTamper | 9 |
| 100324 | Protect | 2150 deviceDisconnected | 6 |
| 100325 | Protect | 2103 deviceConnected | 3 |
| 100326 | Protect | 2308 adminActivity | 5 |
| 100327 | Protect | 2161 smartAudioDetect | 5 |

These are candidate mappings informed by [Phastier's Protect events](https://github.com/phastier/wazuh/tree/26e3d5fdfc4a12002380519d58c063d5318c0c01)
and [community OS observations](https://github.com/secopsxsaiyan/wazuh-unifi/blob/main/custom_rules/unifi_rules.xml).
The 1005 title variants are hypotheses. Check each class and time against
the console before relying on it. Titles are tested in the header only.
The decoder also accepts a short site token and the model suffix NVR Pro,
UNVR Pro, NAS Pro or UNAS Pro with an optional 8 on the NAS models.
Rules keep only product, numeric class and severity from the CEF payload.

Source severity 8–10 always retains rule 100215, 100216 or 100217 at
level 9. Other unrecognized titles keep 100203, 100204 or 100205.
For example, ordinary smart detections sharing class 2161 do not by
themselves indicate tampering. Only 100211 pages on a single event.

Verify with a fixed time window after the manager starts. Compare a known
console action with the product, rule and sender in the index. Check
`rule.groups:unifi_protect` for the UNVR and `rule.groups:unifi_drive`
for the UNAS separately. A built-in test may only emit UniFi OS class 1.
The UNAS integration observed so far offers OS categories. Leave Drive
on its generic and high-severity rules until a distinct application event
is confirmed. File access auditing remains unverified. Keep raw logs off
on both consoles.

### Gateway security and health

Use `rule.groups:unifi_gateway` in Threat Hunting for these rules from
the UDM SE. Repeated 100301 and 100317 alerts can page through
[UniFi correlation](#unifi-correlation). Recovery
is level 3 context and stays outside `unifi_detection`.

| Rule | Signal | Level |
| --- | --- | --- |
| 100301 | IPS list checksum verification failed | 5 |
| 100303 | earlyoom reports less than 10% memory available | 8 |
| 100305 | systemd service failed with a result or a start job failed | 6 |
| 100307 | dnsmasq found no address range for a DHCP request | 6 |
| 100309 | dnsmasq reached the concurrent DNS query limit | 6 |
| 100310 | Honeypot triggered | 10 |
| 100311 | Wi-Fi impersonation detected | 10 |
| 100312, 100313 | Internet down, restored | 8, 3 |
| 100314 | WAN failover | 6 |
| 100315, 100316 | High latency, packet loss | 4 |
| 100317 | Slow RADIUS authentication reported by Network | 6 |

Rule 100317 matches UniFi Network class 534 and the exact CEF title
`Slow RADIUS Authentication` from the UDM SE. Use `rule.groups:unifi_radius`
in Threat Hunting. The console reported a delay over ten seconds on Network
11.1.61. Wazuh does not measure elapsed time or infer failed authentication.
Check the most recent event timestamp before treating a dashboard banner as
a recurrence. Look up the AP in UniFi using that time. The CEF decoder
discards AP and client details. Do not group these alerts by AP or count a
persistent banner as multiple alerts. Older class 534 documents can remain
on 100201 and lack the title needed to verify the match.

Rules 100310–100316 check exact [UniFi Network CEF titles](https://help.ui.com/hc/en-us/articles/33349041044119-UniFi-System-Logs-SIEM-Integration)
in the header. The existing numeric classes take precedence. Update
`UNIFI_RESERVED_CLASSES` when adding a Network class rule. A class number
alone can be ambiguous across versions. In particular, class 401 also
appears on client events. Check the originating console before taking action.

The first five rules require matching system logs. They handle standard BSD
syslog, repeated hostnames and bare program prefixes. Some
[gateway examples](https://github.com/phastier/wazuh/blob/main/decoders/unifi_udm_syslog.xml)
were observed with debug logging. Keep debug off. A quiet rule does not
prove the event is exported or the system is healthy. Compare the event
time against the console and the UDM forwarding timestamp. Recheck after
firmware upgrades. Memory, DHCP and DNS each have a five-minute cooldown.
A missing DHCP range can indicate a scope or VLAN mismatch.

Only the known IPS list tokens `tor` and `alien` can be extracted. Other
checksum failures retain no filename. Count 100301 by time and list in
Threat Hunting. Avoid frequency rules on raw logs until the isolated UDP
probe verifies that `previous_output` cannot retain prior messages.
The new rules omit full messages, service arguments and DNS names.
The stock systemd parent 40700 also handles ordinary BSD systemd messages.
Keep the decoder guard on 100305 so unrelated stock rules still work.

After a Flux update, confirm readiness, replay synthetic events in the
isolated rule tester, and check new gateway alerts for unexpected senders,
`full_log` or `previous_output`. Revert the gateway decoders and rules
together through Flux if these checks fail. A single-pod restart can lose
UDP events. No device changes are required.

### Switch and access point logs

Use `rule.groups:unifi_switch` or `rule.groups:unifi_ap` for the signals
below. Use `rule.groups:unifi_device` to include earlier AP fault rules.
Compare `location` with the sender inventory. These are source IP checks
on LAN syslog. The model string alone cannot authorize a sender.

| Rule | Signal | Level |
| --- | --- | --- |
| 100251–100253 | Switch loop protection, 802.1X or spanning-tree activity, respectively | 3 |
| 100255, 100256 | Switch port link up or down | 3 |
| 100258 | AP reports a possible pre-shared key mismatch | 5 |
| 100260 | AP cannot assign a VLAN tag | 6 |
| 100261 | AP reports EAP authentication failure | 5 |
| 100271–100275 | DNS timeout, sampled once per AP in 300 seconds | 4 |
| 100281–100285 | Association or disassociation, sampled once per AP in 900 seconds | 3 |

Treat switch components as context. A subsystem name alone cannot establish
a loop or failed login. Check Network rule 100214 for an STP block.
Check the console for affected clients. These decoders extract only fixed
component or authentication tokens, or a bounded port number and link state.
They omit the message body, station identifiers and network names. Standard
syslog metadata can remain. Only 100211 pages on a single event.

Each sampled range follows the same AP order as 100221–100225. DNS and
station timers are independent. These counts cannot measure client population
or total failures. A manager restart resets the timers. For a rollout,
compare new rule counts by sender with Hubble forwarding. Check for
unexpected locations and any `full_log` fields. A quiet device needs a
matching real event before claiming live coverage. Revert the rules and
decoders together through Flux if routing, privacy or volume checks fail.

The [switch](https://github.com/phastier/wazuh/blob/main/decoders/unifi_switch.xml)
and [AP kernel](https://github.com/phastier/wazuh/blob/main/decoders/unifi_ap_kernel.xml)
formats at revision `26e3d5fd` informed the synthetic tests. Keep the local decoder after the
stock kernel parent and before the stock Symantec decoder. Rerun the
isolated receiver tests after firmware or manager changes.

### UniFi detections

In Threat Hunting, use `rule.groups: "unifi_detection"` for actionable
events and `rule.groups: "unifi"` for the full custom feed. These rules run
only on the manager. They do not change devices or trigger active response.

| Rule | Trigger | Level |
| --- | --- | --- |
| 100210 | Network class 101, admin login failure | 8 |
| 100211 | Network class 200, threat detected without a reported block | 12 |
| 100212 | Network class 201, threat detected and blocked | 7 |
| 100213 | Network class 512, device offline | 8 |
| 100214 | Network class 538, STP port blocked | 9 |
| 100215–100217 | OS, Protect or Drive CEF severity 8–10 | 9 |
| 100221–100225 | AP schedules a hostapd restart after a nonzero exit | 8 |
| 100231–100235 | AP reports a hostapd driver initialization failure | 8 |

The Network classes are based on observed CEF examples for [admin login
failure](https://github.com/wazuh/wazuh/issues/31243), [detection](https://community.ui.com/questions/Wrong-timestamp-for-SEIM-Server-logs-from-Security-Detections/fbe29fe1-3636-4114-b71b-7f67c4b2c7f3),
[blocked threats](https://graylog.org/post/ubiquiti-unifi-data-in-graylog/),
[offline devices](https://community.ui.com/questions/e9be8e0f-27cd-4303-a184-8db89c36bb19)
and [STP](https://community.ui.com/questions/3b49501e-5602-4314-8dc7-e7a05abc5d06).
Verify class semantics against the console after upgrades. Look up the
timestamp and event class in UniFi for client and threat details.
Rules 100206 and 100207 classify recognized CEF before generic text
matching so a login failure cannot leak extensions through stock rule 2501.

The AP rules accept both immediate exit messages and [messages with
elapsed seconds](https://community.ui.com/questions/hostapd-error/2ca58848-cf93-4221-ab0d-19a6684c8d84).
Check the rule ID against a real restart when one occurs on each firmware.
Keep the mounted filename `0329-unifi_decoders.xml` ahead of the stock
`0330-symantec_decoders.xml`. Both formats can begin with 12 characters
and a comma. If Symantec claims the AP message first, rule 7300 suppresses
it. Test the device prefix and the full hostapd path with a PID after
upgrades. Directory order alone did not fix this in the pinned manager.
The manager decodes these signals before generic syslog rules. It retains
neither process arguments nor radio names from the message body.
Each AP has separate 900-second restart and driver suppression windows. For the
AC Pro, check restart rule 100223 and driver failure rule 100233 separately.
One may fire without the other. A manager restart resets the timers.
Neither signal alone establishes hardware failure. Check radio and virtual interface presence and compare
restart counts before considering reprovisioning. Suppression reduces
indexed alerts only. UDP traffic continues.

Rules 100201–100205 keep numeric event class, severity and where applicable
the product. Rule 100202 identifies [Network admin access class 544](https://help.ui.com/hc/en-us/articles/33349041044119-UniFi-System-Logs-SIEM-Integration).
They omit the full message. Syslog host and timestamp metadata may remain.
Stock rules can retain sensitive raw text. Unmatched messages may produce
no alerts and full archives remain disabled. Kubernetes rules accept events
only from the local audit file. Check alert rates, index growth and
`WazuhStoragePressure` after expansion. Disable raw export first for
excessive volume or sensitive content.

To stop, return the affected sender to **Internally Stored** in each enabled
menu. Revert the corresponding Git change and confirm Flux reconciles the
expected source restrictions and the audit feed remains healthy. Keep the
Service and DNS while other senders rely on them. No PVC deletion is needed.

## Read-only Wazuh MCP

The [GenSecAI server](https://github.com/alokemajumder/Wazuh-MCP-Server)
runs separately in `siem`. Its single tool `get_alerts_aggregated` counts only
indexed rules 100101 and 100102 by Wazuh ingestion time. Use
`timestamp_start` of `now-5m`, `now-15m`, `now-30m`, `now-1h`, `now-6h`,
`now-12h` or `now-24h` (default), end at `now` and leave top_rules at
its default. No agent, severity, description or raw document data is returned.
A missing index, failed shard, timeout or inconsistent count fails the call.
Compare successful counts with the same window in Threat Hunting. Source
event times can differ from ingestion times during replay.

Keep `WAZUH_API_VERSION=4` while the adapter targets Wazuh 4.x. The manager
is deliberately unreachable. Automatic detection falls back to a 5.x
findings probe that the adapter rejects with HTTP 400, even when the
connector pod is Ready. Before changing major versions, review the adapter
and run `python3 -m unittest discover -s tests/wazuh -p test_counts.py`.
This exercises the pinned MCP image against the adapter with synthetic
counts and no external network.

Open Connector alone can reach the internal Envoy listener over HTTP on
9090. The `X-Open-Connector-Connection` value `omarchy-wazuh` identifies
the named connection. It is public and grants no authority by itself.
Access depends on Open Connector key policy and network policy. Envoy
exposes only /mcp. The upstream server listens on loopback with its own
auth disabled. It has no manager credentials, indexer password, client
key or Kubernetes API token. External integrations and response tools
are disabled. The client Envoy uses mTLS to reach a dedicated counts
adapter on the core pod. That adapter constructs fixed searches on
loopback, rejects other identities and returns only validated counts.
The separate indexer role restricts searches by index, document and field.
Neither Wazuh API has a Service or a remote listener.

Open Connector stores the registration separately from Flux. Use
`wazuh_read_mcp.get_alerts_aggregated` on connection `omarchy-wazuh` with
`timestamp_start` set to `now-15m`. For Wazuh, add only this action and
connection to `omarchy-ai-access`. Preserve every unrelated grant, including
Lumose and the approval relay, during registration and revocation. Review
active runtime and OAuth grants whenever issuing keys. Verify that an
unrelated test key cannot use the connection and that raw search and
write actions are absent.

After Flux reconciles the cleanup of #2360, verify that all five
temporary resources are absent before repeating the count query.

| Namespace | Kind | Name |
| --- | --- | --- |
| `flux-system` | Kustomization | `wazuh-mcp-registration` |
| `mcp` | Job | `wazuh-mcp-registration-v1` |
| `mcp` | ConfigMap | `wazuh-mcp-registration-<hash>` (check every suffix) |
| `mcp` | NetworkPolicy | `wazuh-mcp-registration` |
| `mcp` | NetworkPolicy | `open-connector-wazuh-registration` |

Do not revert cleanup to re-register. The retired Job used an HTTP
administrator request. Rotate the Open Connector administrator token
separately and repeat the count query after the connector restarts. For
recovery, reconcile any partial state in the authenticated HTTPS console
before granting access. Pause concurrent policy edits and verify all
runtime and OAuth grants before and after any change. The provider uses
Streamable HTTP at `http://wazuh-read-mcp:9090/mcp` with the public header
above. Keep administrator credentials off this data path.

To revoke access, remove only the Wazuh action and connection grants,
disconnect `omarchy-wazuh`, then delete the Wazuh provider. Pruning
the bootstrap resources alone leaves the registration in place.

External Secrets generates a dedicated 48-character machine password.
Only security-sync and audit-counts mount it. Replacing the generated
Secret triggers a core restart. Verify the new login and continued
denial of document writes. Reloader also tracks each serving and client
certificate. Monitor the brief outage during a core restart.
To withdraw, revoke the connection and provider first. Revert the
manifests to close the route. The indexer retains the restricted account
until an approved security maintenance removes the user and role.
Do not remove the security index or either claim.

## Dashboard access

Open **Monitoring → Wazuh** on Homepage or use [the internal dashboard](https://wazuh.homelab0.org).
For the security overview and three correlation cards, open [Homelab Security Overview](https://wazuh.homelab0.org/app/dashboards#/view/homelab-security-overview-v1) or see the [import and recovery guide](overview/README.md).
Sign in with an account in `authentik Admins`, then choose **Sign in with
Authentik**. The gateway still enforces forward auth. The separate SAML
application requires the same group and agent exclusion. It signs an
`ak-<user ID>` subject and only the `wazuh-sso-operators` backend role.
This grants OpenSearch `all_access` and Wazuh manager `administrator`.
Group removal prevents fresh grants. Revoke active sessions separately
for immediate offboarding. No automatic analyst or agent grant exists.

Use local username `admin` with the Automation vault item
`wazuh-core-bootstrap` for recovery. It works behind the gateway when
SAML is unavailable. If Authentik itself is unavailable, use the authorized
port forward below. The gateway rejects Authorization headers, routes the
outpost callback only to Authentik and verifies dashboard TLS. Only the
exact SAML assertion consumer path skips the dashboard XSRF check.

The separate `wazuh-dashboard` Flux Kustomization waits for Authentik and
the Wazuh core. To withdraw browser access remove that Kustomization
from `siem/kustomization.yaml` through Git. The core and its default
deny policy stay in place. Check the internal DNS record separately.

After rollout check that internal DNS follows `internal.homelab0.org`.
If an unmanaged record already exists, reconcile only the Wazuh name
with the internal DNS owner. Verify a signed-out browser starts Authentik
login, an unauthorized account is denied and an admin still sees the
login selector. Verify SAML reaches Wazuh with the named subject, confirm
manager and indexer administrator access and test local login in a separate
browser session. Never publish the route through the external gateway.

## Central image updates

Renovate groups the manager, indexer and dashboard into a single
version update. Only patches may auto-merge after a three-day soak and
required checks. Review minors and individual digest rebuilds manually.
Majors also need dashboard approval. The MCP server has its own lifecycle.

Flux Local Test checks the rendered release tags and digest pins, the
security-sync init image and synthetic events in the candidate manager.
A partial release or mismatched patch fails the required Flux Local Success
check. This does not exercise a data migration. Follow the
[Wazuh upgrade guide](https://documentation.wazuh.com/current/upgrade-guide/index.html)
and verify recovery before a migration.

## Verification

From the repo root with Kustomize, rootless Podman, Python 3.10+ and PyYAML,
run `python3 -m unittest discover -s tests/wazuh`. This uses the manager's offline
rule engine and synthetic input. Check the alert expressions using
`promtool` and Mike Farah's `yq` before checking the deployed resources.

```sh
work=$(mktemp -d)
cp tests/wazuh/alerts.test.yaml tests/wazuh/notifications.test.yaml tests/wazuh/correlation.test.yaml tests/wazuh/freshness.test.yaml tests/wazuh/daily.test.yaml tests/wazuh/krt.test.yaml tests/wazuh/identity.test.yaml "$work/"
yq 'select(.kind=="PrometheusRule") | .spec' kubernetes/apps/siem/wazuh/app/identity-feed.yaml > "$work/identity.yaml"
yq 'select(.kind=="PrometheusRule") | .spec' kubernetes/apps/siem/wazuh/app/krt-feed.yaml > "$work/krt.yaml"
yq 'select(.kind=="PrometheusRule") | .spec' kubernetes/apps/siem/wazuh/app/audit-feed.yaml > "$work/rules.yaml"
yq 'select(.kind=="PrometheusRule") | .spec' kubernetes/apps/siem/wazuh/app/notifications.yaml > "$work/notify-rules.yaml"
yq 'select(.kind=="PrometheusRule") | .spec' kubernetes/apps/siem/wazuh/app/correlation.yaml > "$work/correlation-rules.yaml"
yq '.spec' kubernetes/apps/siem/wazuh/app/freshness.yaml > "$work/freshness-rules.yaml"
yq '.spec' kubernetes/apps/siem/wazuh/app/daily.yaml > "$work/daily-rules.yaml"
(cd "$work" && promtool test rules alerts.test.yaml notifications.test.yaml correlation.test.yaml freshness.test.yaml daily.test.yaml krt.test.yaml identity.test.yaml)
```

```sh
flux get kustomization wazuh -n flux-system
flux get kustomization wazuh-dashboard -n flux-system
kubectl -n siem get certificates,externalsecrets,pvc
kubectl -n siem rollout status statefulset/wazuh-core --timeout=15m
kubectl -n siem exec wazuh-core-0 -c manager -- filebeat test output
```

Expect a completed security-sync init container, ten ready core containers,
Ready identity, audit, Tetragon and MCP deployments, fifteen issued certificates, seven synced ExternalSecrets, two active bound
claims and a verified TLS handshake. Validate synthetic events in an
isolated instance. Do not append records manually to the live journal.
Check the reader's counters and confirm matching IDs in Threat Hunting.

For local diagnostics use an authorized session and `kubectl -n siem port-forward pod/wazuh-core-0 5601:5601`
for the dashboard at `https://127.0.0.1:5601`. Verify the dashboard with the
public CA certificate in a dedicated trust store. Keep the CA private key
inside the cluster. Use the vault password only for recovery and verification. Never print Secret contents in
logs or attach them to issues. Give analysts named read-only access before
onboarding them.

## Lifecycle and recovery

See [OPS-08 off-cluster backups and recovery](wazuh-backup/README.md) for the
two encrypted repositories, required credentials and isolated restore procedure.

External Secrets creates the immutable wazuh-core-bootstrap Secret once.
Recreating the ExternalSecret preserves existing Secret data. Only the
hashes are mounted in the indexer. Its security index persists accounts
across restarts. Editing the seed file or regenerating the Secret will
not rotate those accounts.

### Local administrator and SAML reconciliation

Change only the `password` field in Automation / `wazuh-core-bootstrap`.
Use 32 random alphanumeric characters. The sync accepts 24–72 printable
ASCII characters without spaces and permits symbols. This local account
uses bcrypt. The separate manager API credential retains its own rules.
The original Kubernetes bootstrap Secret's `admin` value is a seed only.

External Secrets checks the password and public Authentik metadata every
15 minutes. Changes restart this single pod, briefly interrupting access
and Filebeat. The dedicated IdP signing key stays in security. Check the
`authentik-wazuh-signing` Certificate and worker blueprint on renewal.
Allow for propagation before testing. A stale descriptor can temporarily
break SSO while the local login continues to work.

Before serving traffic, the init container runs the pinned indexer on
loopback against the retained index, trusts a separate client identity
and backs up the current security documents to private temporary storage.
It updates changed documents only, preserving unrelated accounts, roles
and the exchange key. It checks the new login over verified TLS, then
stops the private process. The serving indexer has no sync admin DN,
client key or plaintext password. The manager startup hook binds the
exact backend role via its local API. A conflicting rule blocks startup.

Check ExternalSecret conditions and the init container's last completed
step without dumping data. For a bad vault update, restore its previous
field version and let reconciliation run again. For a failed rollout,
repair the configuration and replace the failed pod after the template
is corrected. A Git revert alone does not revert the persisted security
index. Keep the descriptor mounted until the SAML domain has been removed
using the maintenance process below. To retire SSO, disable the IdP grant,
revoke sessions, remove the manager rule and indexer mapping, restore
basic challenge and verify local login before removing the SAML files.

### Pilot replacement

The first replacement uses a new StatefulSet name, Secret names and issuing
CA. The claim templates create `state-wazuh-core-0` and `index-wazuh-core-0`.
The retired manager queue includes an old keystore. Keep both original
claims offline and preserve the original orphaned Secret for investigation.
Never mount them into the new pod or restore the old security index over
the new one. Check the pod volume references and both claim identities
before commissioning. If the replacement fails, stop the new workload
through Flux and repair it in place. Do not roll back to the retired pod.

### Manual indexer service account maintenance

Use the bundled [securityadmin.sh](https://docs.opensearch.org/latest/security/configuration/security-admin/)
during an approved maintenance window. Expect a brief interruption to
Filebeat and dashboard access. Rehearse on an isolated restore first.

1. Stage a separately named immutable Secret. Keep the current Secret,
   PVCs and client references intact. Preserve the manager API password
   for this operation. Its rotation is separate from indexer passwords.
2. The serving indexer has no admin DN. A temporary reviewed Flux
   change must authorize the exact DN of a dedicated short-lived client
   certificate under `plugins.security.authcz.admin_dn` and restart the
   indexer. Use the trusted CA, a separate key and a protected maintenance
   session. Never use the node certificate. Stop if the admin identity
   cannot be verified.
3. Use `securityadmin.sh -backup` against `127.0.0.1:9200` with cluster
   name `wazuh` and verified TLS (`-cacert`, `-cert`, `-key`). Protect the
   backup outside the pod. Start with its current internal user database.
   Replace only the intended bcrypt hashes for `shipper`, `kibanaserver`
   (Secret key `dashboard`). Leave `admin` under vault control. Keep every other
   user, role mapping and reserved flag. Do not commit hashes or passwords.
4. With the same connection settings apply just that database using
   `securityadmin.sh -f <updated-internal-users.yml> -t internalusers`.
   This replaces the complete internal users document. Verify each new
   login and expected roles via `GET /_plugins/_security/authinfo` over
   verified HTTPS **before** switching any client references.
5. Switch the Secret references in Flux, including the bootstrap hashes.
   Verify manager API access, Filebeat output, dashboard login and a new
   indexed test alert. If verification fails, restore the backed-up users
   with the same single-document command and revert the references.
6. Remove the temporary admin DN and key material, restart the indexer
   and verify readiness again. Retire old credentials only after success.

### Certificates and rollback

Reloader watches the serving certificates and the audit reader client. The init-only client
certificate renews independently without forcing a restart.
Reissue all leaves together during a CA rollover and verify all three probes.

Set replicas to zero through Flux to stop the pilot. The namespace is protected
from pruning. Keep both PVCs and the orphaned bootstrap Secret together.
If the Secret disappears, suspend reconciliation and restore the matching
credentials before restarting. Do not delete or recreate the security index
to recover access.

The limited feed depends on Loki for source recovery. It cannot restore
Wazuh history. Before live forwarding, test encrypted off-cluster
backup and isolated recovery of both claims, credentials and PKI or
obtain an explicit operator exception for this limited pilot. Measure
growth and agree on index and manager retention before increasing the
event budget. Keep unfiltered events, request bodies and credentials out
of the SIEM.
