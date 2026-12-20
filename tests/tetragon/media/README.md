# Media runtime guards

These two namespaced policies extend the [miner](../sonarr/README.md) and
[socket](../socket/README.md) pilot to the other media applications.
Sonarr retains its independent guards. Keep the name lists disjoint.
Both new guards select Linux workers and exclude both control-plane roles.
They use the intersection of the media namespace, the listed application
labels and the listed container names. The lists apply in combination,
without authenticating an owning controller. Review the inventory before
adding or renaming a workload or sidecar.

The scope includes the VPN and exporter containers, the database dump
and the newsletter sync. Only future newsletter pods have the new label.
A short Job can finish before Tetragon learns its identity. The guard
does not grant socket access, change mounts, kill processes, or alter
the existing Post detector or Wazuh feed. The same limitations apply to
early attribution, unreadable filenames, aliases and open descriptors.

## Isolated validation

Use the [VM prerequisites](../outage/README.md) and run from the root
with KERNEL and BUSYBOX exported.

```sh
bash tests/tetragon/outage/run.sh --media-sonarr
bash tests/tetragon/outage/run.sh --media-socket
```

Compare the rendered templates to both validated pilot policies. The VM
replaces Kubernetes scope with separate guest executables. For each guard
keep the pilot enforcing, test the new policy in monitor and enforce,
reverse it and remove it. Verify the pilot still denies and unselected
controls still work. These tests exercise kernel behavior. Verify the
actual workload selection separately. Never probe the production sockets
or launch test executables in the cluster.

## Release and recovery

1. Check owner chains, labels, container names, host namespaces, mounts,
   node placement, scheduled templates, backup status and access health.
   Compare agent CPU, memory, telemetry and application health to baseline.
2. Deploy both new policies in monitor mode. Verify both live specs and
   per-worker attachment with zero control-plane loads. Require ten minutes
   of healthy telemetry, normal traffic and no unexpected matches before
   a separately reviewed mode change. Repeat after enforcement. Check
   ordinary scheduled completions separately as they occur.
3. Stop on any unexpected denial, scope drift, missed probe or action,
   agent restart, policy error, delivery loss, workload impact or sustained
   agent CPU above 200m or working set above 768 MiB for five minutes.
   Return both new modes to monitor through reviewed Flux rollback. For
   load problems remove just the two new policy references and verify
   pruning. Keep both Sonarr guards, original observations and access
   services intact. Allow for a reload gap and GitOps review latency.

## Coverage after activation

One shared warning fires after five minutes of continuous missing coverage
and routes to Discord. At fifteen minutes the critical alert fires and
routes to Discord and priority-1 Pushover. Allow for scrape, evaluation
and Alertmanager grouping delays (default group wait of one minute).
The timer survives pod moves. Sonarr keeps its own socket alert.
A short Job can finish between scrapes or before the warning delay.
Inventory includes running media pods outside the Sonarr deployment,
so a new app or container outside the approved lists needs review.

Use these queries in Prometheus.

- `media:guard_running unless on(namespace,pod,uid) media:guard_covered`
  lists running pods missing coverage.
- `media:guards_attached` identifies Ready workers reporting both sets of
  probes. Compare with node roles and the new pod's worker. Hook metrics
  lack policy namespaces, so a name collision invalidates the evidence.
- `media:guards_configured` is one when both resources declare enforcement.
  A monitoring rollback should clear the coverage signal.
- `media:guard_gap` also compares available non-Sonarr replicas with the
  number of covered Ready pods per deployment using ReplicaSet owners. Check kube-state-metrics if the gap
  appears without an attributable pod. The existing inventory warning
  detects loss of the Sonarr deployment series.

The signals indicate configuration and attachment. They cannot verify
kernel mode, every selector, or attribution of an individual operation.
Compare both live specs with Git and check actual workload owner chains,
pod labels, host access, container names and policy actions separately.
Keep the existing Wazuh detector independent. Coverage alerts contain
no event or pod details.

Run `python3 -B tests/tetragon/socket/test_coverage.py` from the root
to test both groups with simulated telemetry and empty receivers.
