# Loki exposure monitoring

Alloy checks a copy of outgoing general pod logs after CRI reassembly and
filtering. Both the broad pipeline and the separate Hindsight projection
feed the same local counter component. The ordinary Loki destination
continues to receive each selected line once. The counter component keeps
one constant label, drops other stream labels and has no log destination.
Prometheus adds its usual scrape labels. Alerts aggregate across collectors.

## Interpret the alerts

- **LokiCredentialExposure** goes to Discord and Pushover for recognizable
  keys, tokens, authorization headers, credentials embedded in URLs or
  long credential assignments. This includes Plex and API key patterns
  outside the existing drop rules.
- **LokiVaultMetadataExposure** goes to both channels for likely vault IDs
  or item title filters. A metadata match alone does not establish that
  a password was present.
- **LokiExposureMonitorMissing** goes to Discord after five minutes of
  incomplete inventory, missing scrapes, failed configuration load or
  missing scan activity. The scan counter uses a five-minute lookback.
  Check for a quiet worker before treating this as a fault.

A single positive scrape can fire. Match counters age out after two idle
minutes and the alert looks back five minutes. A resolved alert only means
the observation window ended. An Alloy restart before the next scrape can
lose a brief signal. Reloading Alloy resets its local counters.

## Investigate safely

1. Check scan progress and collector health. Compare the number of active
   collectors with the desired Alloy DaemonSet size. Check Loki write
   failures separately.
2. Inspect aggregate metrics first. Identify the pattern family from
   the metric name. Use only bounded Loki count queries with fixed
   patterns if further narrowing is necessary. Query strings and console
   commands can themselves be logged. Never supply a real secret, title
   or raw event to a query, command, issue or notification.
3. Contain the emitting source or add a tested filter. Confirm new matches
   stop during normal traffic. Assess retained copies, readers and access
   history before planning credential rotation. Existing Loki retention
   and application logs are independent of this monitor.

```promql
count(increase(loki_process_custom_exposure_scanned_total{namespace="observability",component_id="loki.process.exposure",scan="exposure"}[5m]) > 0)
sum by (__name__) ({namespace="observability",component_id="loki.process.exposure",__name__=~"loki_process_custom_exposure_(credential|parameter|metadata)_total"})
```

This is a heuristic detector. It cannot confirm ingestion, identify every
secret, or block new formats. Short, encoded or split values can evade
matching. It does not inspect retained records, direct Loki writes,
stream labels, or the dedicated Kubernetes audit collector. Test changes
with synthetic input and local receivers only.

## Access review

The [Loki authentication guide](https://grafana.com/docs/loki/latest/operations/authentication/)
describes the authenticating proxy needed to establish caller identity.
A tenant header alone selects data. Review network reachability and
[Grafana data source access](https://grafana.com/docs/grafana/latest/administration/data-source-management/)
independently. A dashboard restriction alone does not limit what a Grafana
viewer can query.

### Ingress boundary

[The Cilium policies](app/ingress.yaml) select only the Loki backend,
caches and canaries in observability. Cilium must supply the namespace,
[service account](https://docs.cilium.io/en/stable/security/policy/kubernetes/)
and workload labels. Check the actual CiliumEndpoint identities and the
rendered Services before upgrading the chart or changing these clients.

| Destination | Allowed pod clients |
| --- | --- |
| Backend TCP 3100 | Alloy, Alloy audit, Grafana, Grafana upgrade rehearsal, Prometheus, Loki canary, Loki backend and the three SIEM Wazuh readers (audit, identity, KRT) |
| Backend TCP 9095/9096 and TCP/UDP 7946 | Loki backend peers |
| Chunks and results caches TCP 11211 | Loki backend |
| Cache exporters TCP 9150, canary TCP 3500 | Prometheus |

These rules apply to service and direct pod access. Query, push and metrics
share TCP 3100. All permitted HTTP clients can reach each of those routes.
Keep Grafana authorization under separate review. Pods that can assume an
allowed identity and labels, node-local host access, and privileged API
access such as port forwarding remain trust boundaries. Review additive
policies too. Egress and tenant handling are unchanged.

For rollout, compare two successful TCP rounds from an unrelated pod with
two denied rounds after enforcement. Include the Service, headless endpoint,
each cache and the canary. Confirm policy drops in Hubble, since DNS errors
or a backend outage can also prevent connections. Check fresh readiness
from Grafana and each SIEM reader, both Alloy write rates, retries, drops,
all scrape targets, canary continuity, cache traffic and workload readiness.
Keep the probe separate from the allowed client labels and prune it after
verification. Never send log content or credentials as part of a probe.

If a required path fails, revert the ingress resource entry and manifest
through reviewed GitOps. Remove any temporary check Job and its policy
at the same time. Verify Flux pruning, restored connectivity and collector
health. Removing restrictions reopens previous pod access.
