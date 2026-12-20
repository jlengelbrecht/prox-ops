# Tetragon event delivery and alert checks

[Sonarr miner guard](sonarr/README.md) · [Sonarr containerd guard](socket/README.md) · [Socket coverage](socket/coverage.md) · [Media expansion](media/README.md)

Run `python3 tests/tetragon/check.py` from the repository with PyYAML, Helm, Kustomize and promtool 3.8 on PATH. To use downloaded archives set `TETRAGON_CHART` and `KPS_CHART`. The check verifies their names and versions against Flux, renders both charts, builds the actual rule resource, runs the rule fixtures and parses the dashboard queries.

The agent writes a rotating file. The stdout sidecar reads it and Alloy counts process records after CRI decoding. Alloy forwards to Loki tenant `1`. The agent's [export counter](https://github.com/cilium/tetragon/blob/v1.8.0/pkg/exporter/exporter.go) advances `tetragon_events_exported_total` and the last event timestamp only on success. Encoding failures increment `tetragon_events_export_failed_total`. The independent Alloy counter measures reads before the write to Loki. Confirm storage separately.

## Upgrading the agents

Use the chart version as the single Renovate target. The 1.8.0 chart
ships matching agent and operator tags and hubble-export-stdout v1.1.1.
Retain the existing runtime export directory so the writer and reader
move together without a second log location. Check the rendered values
with the command above. The chart now uses a privileged mount-bpf-fs
init container and a capability-limited main agent. The agent still
requires sensitive host access. Runtime hooks remain disabled.

Before adding a new policy, verify that the operator has reconciled the
CRDs, all Ready nodes have updated agents and the six original policies are
enabled on each. Check both media policies, the two other namespaced
policies and both cluster policies with the target version's tracing
policy parser. Watch agent restarts, scrape coverage, export drops,
ring loss, Alloy delivery and the Wazuh KRT reader after the roll.
An offline node must be verified separately when it returns.

If rollout fails, revert the chart and image changes together through
Flux. The operator normally preserves newer CRDs on downgrade. Check
schema compatibility before reverting and do not delete the CRDs.
Keep canary policies out of the upgrade and remove any later canary
before rolling back the agents.

## Export burst sizing

On 16–18 December 2026 the busiest CI node peaked at roughly 175 events/s
during the 03:45–03:50 UTC window. Sum per-node irates of successful exports,
failed exports and rate-limit drops. The [exporter](https://github.com/cilium/tetragon/blob/v1.8.0/pkg/exporter/exporter.go)
counts rejected events separately. The [limiter](https://github.com/cilium/tetragon/blob/v1.8.0/pkg/ratelimit/ratelimit.go)
refills at 200/s with a burst capacity of 12,000 at the new setting.
Each agent has its own bucket with the same limit. Neither CI events nor
policy hits are excluded to meet it. The replay uses rounded one-minute
rates and cannot guarantee delivery for shorter bursts.

After rollout compare Ready nodes, active agent scrapes, enabled policies,
ring buffer loss, per-node export drops and Alloy reads. Verify the next CI
burst with the same checks. Watch the 1 GiB agent limit, restarts, log
rotation, Loki write failures and the existing sustained 100 KiB/s cluster
alarm. A short spike can exceed that threshold. If pressure or sustained
ingestion failures develop, revert the budget and its test together through
Flux. The old budget can drop events during CI. Keep the alerts active.

## Original ConfigMap inventory

The original definitions remain in Git history. The stack selects PrometheusRule resources. The [event counters](https://github.com/cilium/tetragon/blob/v1.8.0/pkg/metrics/eventmetrics/eventmetrics.go) use uppercase event types and policy and hook labels. The chart preserves event namespaces and supplies the agent node.

| Original alert | Disposition |
| --- | --- |
| TetragonDMZShellExecution | Dashboard only. Routine media startup scripts can run shells. A shell alone is insufficient evidence for a critical alert. |
| TetragonIoTShellExecution | Dashboard only for the same reason. Establish a workload baseline first. |
| TetragonPrivilegeEscalation | Warn on observed sudo or su executions in media, downloads and IoT. The signal does not establish successful escalation. |
| TetragonEnforcementAction | Retired. The policy event counter has no action label. TetragonMinerPolicyMatch reports a specific existing observation. |
| TetragonSensitiveFileAccess | Dashboard shows the two path policies. The event counter has no path label and normal credential reads can be frequent. |
| TetragonAnomalousConnections | Dashboard shows the media network policy. There is no generic connect event type or validated IoT baseline. |
| TetragonConfigModification | Retired. No write-specific policy or path label supports this claim. Probe arguments are intentionally omitted. |
| TetragonEventRateHigh | Replaced with TetragonExportDrops for measured rate-limit losses. TetragonExportVolumeHigh warns above 100 KiB/s for 15 minutes. Raw throughput remains on the dashboard. |
| TetragonMetricsAvailable | Retired the continuous success notification. Use node:tetragon_agent_up:max and TetragonCoverageUnknown. |
| TetragonAgentDown | Compare Ready nodes with successful scrapes. Failed and missing targets both count. Offline nodes rejoin automatically on readiness. |
| TetragonPolicyErrors | Use the [policy state gauge](https://github.com/cilium/tetragon/blob/v1.8.0/pkg/metrics/policymetrics/policymetrics.go) for error and load_error. |

TetragonExportFeedMissing compares active export attempts or policy events against Alloy reads by node over 15 minutes with a five-minute hold. A quiet node with no increase in successful exports, failed exports or eligible policy events is exempt. The alert detects a missing feed and can miss partial losses when Alloy continues to read events. This cannot detect a simultaneous loss of all upstream activity. A single event can fall between scrapes. Use log searches for investigation.

## Rollout and acceptance

1. Before merging, privately capture the current Prometheus rules and targets from the rules and targets pages. Compare the names above. Check `count by (job,node) (up{job="tetragon"})`, `count by (type) (tetragon_events_total)`, `count by (policy,hook) (tetragon_policy_events_total)` and `count by (state) (tetragon_tracingpolicy_loaded)`. Resolve label differences before relying on the alerts.
2. Watch Flux and the first updated agent. The rolling budget permits two unavailable agents in total including any existing outage. Check for policy load failures and verify both containers are Ready. The agent limits exports to 12,000 per minute and rotates at 10 MiB with five backups. Verify the actual rotation, agent memory, log volume and drops. If readiness, privacy or volume checks fail, revert the change through GitOps. The previous version has a known monitoring gap.
3. In an approved test namespace use a uniquely named short-lived workload running /bin/true. Correlate the same name, event time and node in bounded export-stdout logs and a tenant 1 Loki search such as `{namespace="kube-system",container="export-stdout"} |= "process_exec" |= "unique-probe-name"`. Confirm arguments, ancestors and probe payloads are absent. Keep only timestamps and sanitized identifiers.
4. Compare `node:tetragon_agent_up:max`, `max by (node) (tetragon_events_last_exported_timestamp)`, `sum by (node_name) (increase(loki_process_custom_tetragon_events_total[15m]))` and `sum by (node) (rate(tetragon_events_exported_bytes_total[15m]))`. Check per-node Loki results over the same interval including the media and download workloads. Verify all eight alerts and the recording rule are healthy in Prometheus.
5. Use an isolated Alertmanager or approved test receiver for delivery tests. Production routes warning, high and critical alerts to Discord. These rules omit the pager label. Check firing, grouping, repeat suppression and resolution. For an event test use an approved isolated replica of the detection with the benign probe binary and namespace, and a test-only route. Capture redacted times and counts. Never generate a real policy violation or page production to exercise the route.
