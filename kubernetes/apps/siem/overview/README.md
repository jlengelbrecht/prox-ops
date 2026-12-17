# Homelab Security Overview

[Open the dashboard](https://wazuh.homelab0.org/app/dashboards#/view/homelab-security-overview-v1)
on the internal gateway as an authorized Wazuh admin. After signing in you
can also open **Dashboards** and search for **Homelab Security Overview**.
It opens on the last 24 hours and refreshes every minute.

## Read the results

Each count represents indexed alert documents by manager timestamp.
Duplicates in older data can increase counts. The AP rules can suppress
repeats for 15 minutes. A quiet chart cannot confirm delivery.

| Card | Wazuh rule IDs | First check |
| --- | --- | --- |
| No block reported | 100211 | Confirm the action and impact in UniFi. Only this detection pages. |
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
   The 12 objects are one dedicated timestamp index pattern, ten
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
