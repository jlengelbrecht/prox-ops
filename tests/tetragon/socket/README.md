# KRT-06 · Sonarr containerd connection guard

The guard follows the Sonarr app and Exportarr across Linux workers.
Each eligible agent preloads the hook. The namespace, pod and container
selectors determine which callers can receive an error.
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
  using either the host mount or host network namespace. Keep both
  control-plane role exclusions and the Linux selector. Preserve legitimate system clients.
- Tetragon can load a policy if it cannot evaluate the
  [node selector](https://github.com/cilium/tetragon/blob/v1.8.0/docs/content/en/docs/concepts/tracing-policy/k8s-filtering.md).
  Node selection limits loading under normal conditions. Never rely on it
  alone. Pod labels identify workloads by convention and API attribution
  can arrive late at startup. After a move, check the new worker's probe
  and the new pod's labels. Leave runtime hooks off.
- Exact name checks do not resolve aliases or protect existing descriptors.
  Do not infer socket access from ordinary fd_install activity. Monitor
  the policy counters and masked Loki events. [Coverage alerts](coverage.md)
  watch for missing protection. This guard adds no Wazuh feed or per-attempt
  notification. Never test against a production runtime socket.

## Offline rehearsal

With the [disposable VM prerequisites](../outage/README.md), run from the root

```sh
KERNEL=/path/to/vmlinuz BUSYBOX=/path/to/busybox-static bash tests/tetragon/outage/run.sh --socket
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
2. Before any further expansion, monitor the new scope for at least ten
   minutes. Keep the current guard in place. Verify the same hook with
   both host exclusions, normal application traffic and no unexpected
   matches. Check at least two scrapes for each Ready worker. Rehearse
   removal of the temporary monitor through Flux. Verify no preview
   links, programs or positive kernel maps remain before expanding.
3. Check the live spec and the exact security_socket_connect link,
   program and positive policy allocation on every Ready Linux worker.
   Control-plane agents should skip the policy. Include returning workers
   in checks after maintenance. Check scrape continuity, ring buffer,
   export, rate-limit and downstream losses over the full window. Repeat
   health and placement checks for at least ten minutes after activation.
   Watch monitor_override and override in
   tetragon_tracingpolicy_selector_actions_total for sonarr-runtime-socket.
   Absent counters alone do not prove success.
4. On any unintended match, selection drift, lost telemetry, new policy
   error, service degradation, restart or sustained CPU above 200m or
   memory above 768 MiB for five minutes, stop expansion and roll back.
   Revert the worker expansion via Flux to return to the single-worker
   pilot, then verify that the pod is still on that worker. If it moved,
   coverage may be lost. To stop denying connections through the guard,
   set only policy-mode to monitor.
   For resource or load trouble remove only the socket policy reference
   from the media policy kustomization. Check that Flux pruned the policy
   and its links, programs and positive kernel maps are gone. Confirm the
   existing miner guard is still enforcing. Do not disable Tetragon or
   remove CRDs. GitHub checks and reconciliation take time. If Flux or
   cluster access fails, use the operator's independent recovery path.
