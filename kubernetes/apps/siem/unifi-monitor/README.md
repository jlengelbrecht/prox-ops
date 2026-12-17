# UniFi syslog activity

This observer records the newest Hubble FORWARDED timestamp for each expected
sender at the Wazuh pod on UDP 5514. It runs outside the syslog path and
does not restart the manager. A timestamp confirms a network observation.
Wazuh decoding, indexing, and Protect or Drive product coverage need separate
checks. UDP can be lost and the Hubble ring buffer can roll over.

The init container copies the Hubble CLI from the pinned Cilium image. The
observer queries the internal Relay every ten seconds with a 45-second overlap.
The single allowlist filter combines exact source IPs, a Wazuh pod prefix,
protocol, port and verdict. The observer checks the exact pod name again.
It requests routing metadata and timestamps and checks connected Relay peers against the Wazuh node reported by kube-state-metrics. The Relay endpoint can
expose cluster-wide metadata to its callers. NetworkPolicy confines this
workload to DNS, Relay, and incoming Prometheus scrapes. There is no Kubernetes
API credential, persistent storage, Wazuh login or external listener.

## Operations

Use this PromQL query for last-seen Unix timestamps across pod restarts.
A zero means no observation in the available history.

```promql
max by (device) (max_over_time(unifi_syslog_last_forwarded_seconds{namespace="siem",job="unifi-monitor"}[24h]))
```

- **UniFiSyslogMonitorUnavailable** warns after five minutes if the observer
  series are incomplete, the last successful query is over two minutes old,
  or the Wazuh node is missing from the connected peer list. Unrelated
  offline peers do not prevent collection.
- **UniFiSyslogSenderSilent** warns through the existing Discord warning route
  when 24 hours have elapsed since the last observed traffic, including
  never-seen senders after a full day. The rule uses a sample from 24 hours
  ago and requires at least 1,435 healthy one-minute samples in that day.
  Longer monitoring gaps delay warnings until coverage returns.
  A quiet source may have had nothing to report. Check UniFi history filtered
  to the sender and syslog VIP before taking action.

Keep SENDERS aligned with the Wazuh Service, manager, and network policy.
Update the expected count and tests on membership changes. Verify 15 devices
and a healthy observer in Prometheus after reconciliation. Revert the observer
Kustomization and its reference to roll back. Syslog delivery is independent.

## Local checks

Run from the repository root with Python 3.12+, Kustomize, yq and promtool.

```sh
python3 -m unittest discover -s tests/unifi_monitor
app=kubernetes/apps/siem/unifi-monitor/app
kustomize build "$app" >/dev/null
work=$(mktemp -d)
yq 'select(.kind == "PrometheusRule") | .spec' "$app/monitoring.yaml" > "$work/rules.yaml"
cp tests/unifi_monitor/alerts.test.yaml "$work/"
promtool test rules "$work/alerts.test.yaml"
```
