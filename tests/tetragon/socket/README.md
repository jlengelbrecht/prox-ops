# KRT-06 · Sonarr containerd connection guard

This pilot covers the Sonarr app and Exportarr on one approved worker.
Sonarr does not mount the host socket. This limits future access by path
if either socket becomes reachable. It does not grant access or mount it.

The [policy](../../../kubernetes/apps/media/tetragon-policies/app/sonarr-runtime-socket.yaml)
uses a single `security_socket_connect` kprobe on Tetragon 1.8.0. It compares the
Unix socket address with two exact names, /run/containerd/containerd.sock
and /var/run/containerd/containerd.sock. In enforce mode Override requests
EACCES via [fmod_ret](https://github.com/cilium/tetragon/blob/v1.8.0/pkg/sensors/tracing/generickprobe.go#L335-L355).
Disable kprobe multi for this policy only. The earlier BPF LSM monitor
failed to load on this worker during kernel symbol resolution. Leave node
security settings unchanged.
No signals or actions on file opens. Keep the cluster fd_install observer
and the independent Sonarr miner guard unchanged.

## Isolation and limits

- Check the media namespace, all three Sonarr labels, ReplicaSet owner,
  deployment, two container names and worker together. Exclude processes
  using either the host mount or host network namespace. Keep the hostname
  and control-plane exclusions. Preserve legitimate system clients.
- Tetragon can load a policy if it cannot evaluate the
  [node selector](https://github.com/cilium/tetragon/blob/v1.8.0/docs/content/en/docs/concepts/tracing-policy/k8s-filtering.md).
  Node selection limits loading under normal conditions. Never rely on it
  alone. Pod labels identify workloads by convention and API attribution
  can arrive late at startup. If Sonarr moves, recheck coverage before
  extending the guard. No placement or cluster access changes are required.
- Exact name checks do not resolve aliases or protect existing descriptors.
  Do not infer socket access from ordinary fd_install activity. Monitor
  the policy counters and masked Loki events. No Wazuh feed or page is
  added. Never test against a production runtime socket.

## Offline rehearsal

With the [disposable VM prerequisites](../outage/README.md), set
`approved_worker` from the independently verified placement. Run from the root

```sh
EXPECTED_SOCKET_WORKER="$approved_worker" KERNEL=/path/to/vmlinuz BUSYBOX=/path/to/busybox-static bash tests/tetragon/outage/run.sh --socket
```

The harness rejects changes to scope or hook shape, then substitutes
caller selection for Kubernetes selectors only inside the guest. It
creates its own listeners. It tests both exact addresses, similar Unix
names, loopback TCP, a different caller, both host exclusions individually,
monitor, denial, mode reversal and policy deletion. The same thread checks
ordinary connections immediately after each denial. The guest does not
exercise Kubernetes attribution. Never run its scripts on a host.

## Production gates and recovery

1. Verify Sonarr placement and readiness, the active node baseline and
   emergency access. Verify reconciliation, recovery services, system
   runtime clients and telemetry health before and after each step.
2. Start with monitor. Check the live spec and wait for at least two
   60-second scrapes. Require eight enabled policies on just the intended
   worker, seven on each other active node and one skip per other agent.
   Check the guard's kernel memory on the selected worker only. Require
   normal Sonarr activity and no unexpected matches for at least ten
   minutes before activation. Check scrape continuity and ring buffer,
   export, rate-limit and downstream delivery loss across the entire
   observation window. Stop on any loss or incomplete coverage and
   restart the window after recovery. Test removal through Flux before
   enforcing. Verify no load or attachment errors and repeat the full
   observation window after restoring the monitor.
3. Return to the verified monitor configuration before changing just
   policy-mode. Repeat placement and health checks for at least ten
   minutes after activation. Look for monitor_override or override in
   tetragon_tracingpolicy_selector_actions_total and filter by the policy
   label sonarr-runtime-socket. Absent counters alone do not prove success.
4. On any unintended match, selection drift, lost telemetry, new policy
   error, service degradation, restart or sustained CPU above 200m or
   memory above 768 MiB for five minutes, stop expansion and roll back.
   Revert activation through a reviewed Flux change to return to monitor.
   For resource or load trouble remove only the socket policy reference
   from the media policy kustomization. Flux pruning should restore seven
   policies per active agent with no socket maps or skips. Confirm the
   existing miner guard is still enforcing. Do not disable Tetragon or
   remove CRDs. GitHub checks and reconciliation take time. If Flux or
   cluster access fails, use the operator's independent recovery path.
