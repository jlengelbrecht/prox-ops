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
