# Homelab Security Overview

[Open the dashboard](https://wazuh.homelab0.org/app/dashboards#/view/homelab-security-overview-v1)
on the internal gateway as an authorized Wazuh admin. After signing in you
can also open **Dashboards** and search for **Homelab Security Overview**.
It opens on the last 24 hours and refreshes every minute.

## Read the results

The six top cards count indexed alert documents by manager timestamp.
Duplicates in older data can increase counts. The AP rules can suppress
repeats for 15 minutes. A quiet chart cannot confirm delivery.

| Card | Wazuh rule IDs | First check |
| --- | --- | --- |
| No block reported | 100211 | Confirm the action and impact in UniFi. This detection pages immediately. |
| Blocked threats | 100212 | Look for repeats or subsequent access. |
| Admin login failures | 100210 | Review UniFi Network logins near the failure. |
| Availability faults | 100213–100214, 100221–100225, 100231–100235 | Separate device outages, loop prevention, AP restarts and driver faults. |
| API denials | 100101 | Check the caller and automation behind Kubernetes 401 and 403 responses. |
| Binding requests | 100102 | Verify the actual ClusterRoleBinding change. Successful responses include dry runs and reconciliation. |

The two charts separate network security from Kubernetes volume.
The table includes availability faults and shows the last alert per rule
and description in the selected window. Discover links open a fresh
24-hour search with only rule ID and description selected. If investigating
another interval, set the same absolute UTC range in both tabs. For other
rules, including high-severity OS, Protect and Drive activity, use
[Threat Hunting](../README.md#threat-hunting-priorities). These panels
exclude endpoint, hypervisor and Tetragon activity.

Check the independent Prometheus rules for WazuhCoreUnavailable and
WazuhAuditDeliveryFailed. Verify the UniFi source and receiver separately
when syslog is quiet. Kubernetes readiness cannot establish delivery of a
particular UDP datagram. No network access or alerts are configured here.

## Repeated UniFi warnings

The bottom row counts distinct alert IDs for slow RADIUS authentication
and for each IPS list. Use the default rolling 24 hours with no extra
filters to compare with [the automated checks](../README.md#unifi-correlation).
Each card intersects its rolling window with the dashboard time picker
and any additional filters. A historical or narrower selection can hide
alerts. The cards show estimates and can still show an incomplete count
when an ID is missing. Verify telemetry health before relying on a zero.
The colors show threshold crossings before the alert hold time.

### Check manually

In the Wazuh dashboard, open the indexer's **Dev Tools** console and run
[unifi-repeat.http](../wazuh/app/unifi-repeat.http) as one request. Use an existing account
with read access to the alert indices. The query returns aggregate counts and
manager timestamps only. It runs on demand and changes no alert routes or
saved objects.

Check for a successful response, `timed_out: false`, no failed shards and
an exact hits total equal to the sum of the three bucket document counts.
Treat failed or incomplete searches as unknown. In
`aggregations.signals.buckets`, use these initial triage thresholds.

| Bucket | Review when | Next check |
| --- | --- | --- |
| `radius_24h` | At least two distinct 100317 alerts in 24 hours | Compare first and last times with UniFi Network authentication events and AP load. A delay alone does not establish a failed login or identify an AP. |
| `tor_1h`, `alien_1h` | At least four distinct 100301 failures for the same list in one hour | Check gateway updates and whether the next list refresh succeeds. Keep the two lists separate. |

`distinct_alerts.value` estimates unique manager IDs. Compare it with
`doc_count` to spot possible replay. If `missing_id.doc_count` is nonzero,
some documents cannot be deduplicated. Verify borderline results before
taking action. Multiple alerts can describe one underlying incident.

Only the UDM SE sender and expected decoders qualify. The search excludes
documents with indexed `full_log` or `previous_output` fields, unnamed IPS
lists and older generic Network events. Rule 100317 starts at rollout.
An empty bucket has null timestamps. Verify sender health and indexing
before interpreting silence. The query avoids manager frequency rules
that can attach earlier message text to an alert.

Test with Podman, Python and PyYAML using the pinned manager template and
a disposable indexer with networking disabled.

```sh
python3 -m unittest discover -s tests/wazuh -p test_repeat.py
```

## Append to the existing ten-panel dashboard

Export the dashboard with its references first. Compare the live panel
layout and references with the previous generated version. Stop on
unexpected edits or conflicting IDs. Create only the three new metric
visualizations with ID suffixes `-radius`, `-tor` and `-alien`.
Append their generated panels and matching references to the existing
dashboard using its current saved-object version to guard against concurrent
edits. Preserve all other dashboard attributes, the index pattern and
the ten original visualizations. Read back all three references, check the
grid for overlaps and compare the counts with the query above. To undo
this addition, remove just these panels and references with another
version check before deleting any unused new visualizations.

## Build and install once

Run from the repository root with Python 3.10 or later. The generator is
offline and outside the Flux resource list. The objects persist in the
indexer. This is a manual import, with no change to the default landing page.

```sh
python3 -m unittest discover -s tests/wazuh -p test_overview.py
python3 kubernetes/apps/siem/overview/overview.py > homelab-security.ndjson
```

1. In **Dashboards Management → Saved objects**, check for the dashboard
   title and the exact IDs in the file. Stop on a collision. If already
   installed, verify the existing objects. Never replace a shared pattern.
2. Import the NDJSON with automatic overwrite and new copies disabled.
   The 15 objects are one dedicated timestamp index pattern, thirteen
   visualizations and one dashboard. Preserve IDs because the links use
   the dedicated pattern. Check all results, including partial failures.
3. Compare the six cards with the Discover links and an independent count
   over the same fixed range. Reject timed-out searches and failed shards.
   Verify anonymous access still requires authentication.

## Roll back

Export the installed objects before removal. Confirm the IDs against the
original file, check for edits and inspect relationships. Delete only objects
created during this import, starting with the dashboard, then its unused
visualizations, then the dedicated pattern if unused. Keep edited or shared
objects for review. After a partial import, use its success list and the
preflight inventory. Never delete an alert index or the Wazuh default
pattern. Reimport the export with conflicts disabled to restore.
