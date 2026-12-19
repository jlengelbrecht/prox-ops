# KRT-04 admission and runtime baseline

On 19 December 2026 the 13 Ready nodes reported Kubernetes v1.37.2 and
Talos kernel 6.18.65 on amd64. The maintenance node was excluded. Each
active agent counted six enabled policies before the test.

## Admission

The [Talos template](../../talos/control-plane/01-admission-control.yaml.tpl)
defaults all three modes to Privileged. Generated configuration can retain
the kube-system exemption. Confirm the effective API server exemptions
before relying on defaults. Neither pilot namespace is in the template's
exemption list. No Talos change is part of this rollout.

Only the **audit** level changes, pinned to v1.37. Admission runs on API
requests. It does not re-evaluate a running process. A successful request
can carry a violation. Alloy keeps a fixed podSecurity flag for eligible
Pod writes, without copying annotation text. In Loki use
`{job="kubernetes-audit"} | json | namespace=~"media|iot" | podSecurity=~"violation|privileged"`.
Count dry runs separately and verify a successful response before calling
an event an admitted violation. A quiet window is inconclusive.

| Scope | Current enforce and warn | Audit | Review before tightening |
| --- | --- | --- | --- |
| media | Privileged | Baseline | Prowlarr's VPN uses NET_ADMIN and a host device mount. FileFlows and Plex request devices. Several images start as root and add startup capabilities. |
| iot | Baseline | Restricted | Home Assistant explicitly requests UID 0. Verify device access and writable configuration with a non-root image before changing this. |

All 14 sampled media Deployments and the database dump CronJob disable
token automount. They have no expected direct Kubernetes API dependency.
The newsletter sync CronJob looks up and execs into Tautulli and uses a
projected token. Keep that dependency under separate RBAC review. Home
Assistant has a projected token with no API consumer apparent in the
template. Verify actual integrations before removing it. The test Jobs
need neither API access nor tokens. No token or RBAC changes are included.

Production dry runs are pending. With an authorized context, exercise
synthetic Pod and controller templates with server dry run across both
namespaces. Compare a Restricted control, a VPN capability example in
media and UID 0 in iot. Check audit delivery for Pod submissions. Include
controller recreation in a separate maintenance test. Do not promote to
enforcement based on a template check alone.

To roll back audit collection, restore media audit to Privileged and iot
audit to Baseline, removing the two audit-version labels through Git.
Verify the reconciled labels against the previous revision. Preserve
enforce, warn and all other labels. Rollback cannot remove past records.

## Runtime

The two media exec policies for miner names and FileFlows privilege
activity, media exec and TCP observations, and both cluster fd_install
policies remain Post-only. API admission cannot stop an operation inside
an existing container. A Post event records an attempted operation and
cannot establish its return value. Neither tcp_connect nor fd_install
observations demonstrate support for return overrides. Never convert
those broad policies to denial based on this exercise.

Stage network isolation in empty Restricted namespaces before starting
any probe. Verify the namespaced krt-observe policy loads across Ready
agents. Only the labelled krt-canary Job should produce sys_openat
events for the exact absolute sentinel path. Compare immediate startup
with delayed opens, a control path, an unlabelled Job and the identical
label in krt-control. Verify successful file reads independently. Check
the masked Tetragon export in Loki and compare policy counters, agent
health and drops. This observation is outside the Wazuh allowlist.

Kubernetes API filtering can miss startup without runtime hooks. A
successful Post proves neither startup guarantees nor kernel support
for overriding a return. Require separate kernel feature evidence and
an isolated denial and reversal test before considering enforcement.
Stop on any unexpected match or loss. After the Jobs finish, confirm
the namespaces contain only drill resources, prune the test via Flux,
then verify both namespaces are gone and policy counts return to baseline.

See [Pod Security Admission](https://kubernetes.io/docs/concepts/security/pod-security-admission/),
[Tetragon scope](https://tetragon.io/docs/concepts/tracing-policy/k8s-filtering/)
and [return overrides](https://tetragon.io/docs/concepts/enforcement/).

## Evidence from 19 December 2026 UTC

[Stage one](https://github.com/jlengelbrecht/prox-ops/pull/2440) installed
the two audit labels and isolated the test. Flux reconciled d713f916.
All 15 pilot Deployments remained available. The original namespace
manifests were reproduced by reversing only the audit changes locally.
Both test namespaces were empty with Restricted admission and one
deny-all NetworkPolicy each. The only tracing policy in them selected
the labelled Pod in krt-canary. All 13 Ready agents reported seven
enabled policies before the [test Jobs](https://github.com/jlengelbrecht/prox-ops/pull/2441).

All 13 current agents reported override_return false, kprobe_multi true,
fmodret_syscall true and lsm true in their startup feature checks. The
[pinned direct action](https://github.com/cilium/tetragon/blob/v1.6.1/pkg/sensors/tracing/generickprobe.go#L456-L467)
checks for the missing helper. Do not deploy the direct Override fixture
even if it passes CRD validation. The [separate enforcer](https://github.com/cilium/tetragon/blob/v1.6.1/pkg/sensors/tracing/enforcer.go#L167-L193)
can select fmod_ret. Treat that as a candidate only. First verify the
selector and syscall pairing, namespace isolation and startup behavior
in observation mode. Require a new review before testing any denial.

The [probe revision](https://github.com/jlengelbrecht/prox-ops/tree/93a9f879e17dece7ece80a553db5d28376ac9cd3/kubernetes/apps/krt-observe)
used one worker and three identical processes. The target schedule was
0, 45 and 60 seconds. The control schedule was 15, 30 and 75 seconds.
Use event times relative to container start. File paths are masked, so
the distinction relies on timing. Do not reapply the whole directory
in one step. Verify isolation and policy loading first.

Flux reconciled 93a9f879. From 16:52:13 to 16:53:34 UTC all three
Jobs ran on the same worker and completed with exit zero, no restarts
and 18 successful reads in total. Loki saw all three workloads. Only
the intended workload produced matches, at 1.43, 46.43 and 61.43
seconds after container start. All three were Post events without
arguments or parent details. No events occurred at the control times.
This is one startup sample on one worker. The chart disables runtime
hooks, so a later startup can still be missed. There was no denial.

## KRT-05 isolated enforcement drill · 19 December 2026 UTC

[Upgrade](https://github.com/jlengelbrecht/prox-ops/pull/2443) and
[startup recovery](https://github.com/jlengelbrecht/prox-ops/pull/2445)
brought all 13 active agents and the operator to v1.8.0. The operator
reported both CRDs current. Helm rolled back the first attempt after
startup failures and an OOM kill. The successful retry used a 512 MiB
request, 1 GiB limit and 120-second startup budget. Peak observed
working set was about 664 MiB. Agent replacement can leave gaps.

1. [Monitor](https://github.com/jlengelbrecht/prox-ops/pull/2444) first.
   Both Restricted namespaces were empty with ingress and egress denied.
   Only the chosen worker loaded the additional policy. Twelve agents
   reported it skipped. Check actual agent counts before starting Jobs.
2. [Three readers](https://github.com/jlengelbrecht/prox-ops/pull/2446)
   ran on that worker without tokens or network access. Each had its own
   memory-backed scratch volume. Only the labelled reader in krt-canary
   matched. Its masked events arrived around 1.7, 46.7, 61.7 and 91.7
   seconds after container start. No matches at control offsets.
3. [Denial](https://github.com/jlengelbrecht/prox-ops/pull/2447) changed
   only the mode. The sys_enter_openat selector matched the exact
   sentinel argument and used NotifyEnforcer with fmod_ret. The exit
   tracepoint cleared unconsumed notifications. The selected process
   confirmed three consecutive EACCES responses with successful control
   reads. A Prometheus scrape showed four notify_enforcer actions with
   no reported misses. Neither the unlabelled reader nor the labelled
   reader in the other namespace failed.
4. [Reversal](https://github.com/jlengelbrecht/prox-ops/pull/2448)
   removed just the policy. The same selected process successfully
   reopened the sentinel three times and exited zero at 18:12:19 UTC
   with no restarts. Both controls stayed healthy. Loki recorded 27
   masked matches across the two phases, all on the intended reader.
   All 13 agents returned to six policies each before cleanup.

The probe checks an exact syscall argument on one worker. It cannot
establish general file protection or reliable enforcement before Pod
identity is available. Runtime hooks stayed off. No SIEM outage,
notification grouping or production enforcement was tested. Keep the
review and verification steps separate if repeating this exercise.

The follow-up [isolated outage rehearsal](outage/README.md) verified
denial without a reachable receiver, replay and notification grouping.
Production enforcement remains outside the scope of both drills.
