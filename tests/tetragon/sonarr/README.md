# KRT-06 · Sonarr runtime protection

The only authorized workload is the Sonarr deployment in media, including
Exportarr. All three pod labels must match. They identify a workload by
convention and cannot authenticate its owner. Verify the owner chain
again on chart or label changes. The policy follows pod placement, so all
agents load it. No exceptions, signals, new pages or runtime socket blocks.

The [guard](../../../kubernetes/apps/media/tetragon-policies/app/sonarr-xmrig.yaml)
matches the case-sensitive suffix `/xmrig` in the direct execve filename
argument. In monitor mode it records the match. In enforce mode it
requests EACCES using fmod_ret. The exit tracepoint clears unconsumed
notifications. Keep the independent media-wide miner detector on Post.
Prometheus and the existing Wazuh feed retain that observation. An alert
alone proves neither successful execution nor a successful denial.

This is a limited indicator. An unreadable filename at syscall entry
can be missed. The check uses the supplied string, without resolving file
identity. It does not cover renamed binaries, other calls or all launches
during startup. The chart has [runtime hooks](https://tetragon.io/docs/concepts/runtime-hooks/)
disabled. Pod identity can arrive late. The broad fd_install observer also
matches routine file accesses. It cannot establish an unauthorized socket
connection. Keep socket enforcement separate pending dedicated validation.

## Rehearsal

Use the [offline VM prerequisites](../outage/README.md). From the repository root run

```sh
KERNEL=/path/to/vmlinuz BUSYBOX=/path/to/busybox-static bash tests/tetragon/outage/run.sh --sonarr
```

The harness checks the rendered namespace, labels, exact entry and exit
actions and mode. In the disposable guest it replaces Kubernetes scope
with the calling binary and always begins in monitor. It uses BusyBox
true under multiple names. It requires three selected monitor matches,
three confirmed denials, successful similar-name and unselected controls,
continued Post counts and restored execution after policy removal. A
separate literal-path sample reports its outcome because residency varies.
Only synthetic guest processes perform these checks. Never launch a test
executable in production.

## Stage and reverse

1. Record the deploy revision, baseline and owner approval. Verify the
   label intersection selects exactly one Sonarr pod and both containers
   stay Ready. Check the preceding 48 hours for miner matches and confirm
   normal process activity. Missing series alone are inconclusive.
2. Apply only monitor mode first. Verify the media Flux reconciliation,
   live policy, per-agent load and the same checks below for at least ten
   minutes. Require routine Sonarr activity with zero unexpected matches
   before a separately reviewed mode change. Repeat after activation.
3. Check all Ready agents, policy errors, enforcer misses, agent restarts,
   exporter failures, rate drops, ring loss, Alloy coverage, Wazuh reader
   and container readiness. Compare five-minute CPU rates and working sets
   against the pre-change baseline. Check per-policy action counters for
   monitor_notify_enforcer or notify_enforcer. Ignore exit cleanup counts
   when counting matches. Confirm any hits against sanitized Loki metadata.
4. Stop expansion and revert on an unexpected match, wider selection,
   workload degradation, telemetry loss, policy errors or missed actions.
   Revert for agent CPU above 200 millicores or working set above 768 MiB
   sustained for five minutes. Use a reviewed Flux revert of the activation
   to return to monitor. For overhead or load failures also remove the guard
   reference from the media policy kustomization so Flux prunes the object.
   Preserve the four original media policies. Verify recovery, including
   six original policies per agent after removal. GitOps review and sync
   introduce rollback latency.
