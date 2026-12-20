# Sonarr socket coverage

Check these series in Prometheus. A positive sample for the current pod and
node means that the required telemetry is present. This check does not send
connections to containerd or establish that an individual call was denied.

| Series | Meaning |
| --- | --- |
| `sonarr:running_pod` | Running Sonarr Deployment pod name and UID, including a running container during startup. |
| `sonarr:socket_guard_attached` | Ready node with a responding agent, positive map allocation for the media guard, socket link and program. Control-plane roles are excluded. |
| `sonarr:socket_guard_configured` | Guard resource requests enforcement and selects all three expected Sonarr labels. |
| `sonarr:socket_guard_covered` | Current pod UID, placement, all three labels, both container names, declared enforcement and a matching attachment. |
| `sonarr:socket_guard_gap` | An uncovered running pod or more available replicas than covered pods. Absent in steady state. |

The alerts keep one timer across pod and node changes. A gap lasting five
minutes warns in Discord. After fifteen minutes a critical alert goes to
Discord and priority-1 Pushover. The existing Alertmanager inhibition rule
suppresses the warning during escalation. Allow for scrape, evaluation and
grouping delays. A missing deployment inventory warns separately. Scaling
to zero intentionally does not page.

Kube-state-metrics lists and watches namespaced policies and exports the three
application labels for pods in all namespaces. The configured mode comes
from the Kubernetes resource. Agent metrics establish attachment. Neither
source confirms the in-kernel mode or every selector and action. A rollback
to monitor intentionally reports a gap. If reverting the metrics integration,
revert the dependent queries together.

Hook counters lack a policy namespace. Another policy with the same name
in namespaced inventory or a conflicting kernel allocation on the worker
makes attachment ambiguous and triggers the same coverage check. Keep the
guard name unique across the cluster.

On a gap check the current Sonarr ReplicaSet and containers, the live
`media/sonarr-runtime-socket` policy, Flux, node labels, and Tetragon
scrapes on the new worker. Confirm the reviewed mode, selectors and hook
before relying on the guard. API attribution can lag at pod startup.
Do not test a production socket. See [recovery](README.md).

From the repo root run `python3 -B tests/tetragon/socket/test_coverage.py`
with PyYAML, Kustomize, promtool and amtool. It simulates a move while the
old worker stays protected, evaluates the rendered rules, and checks the
real routing tree with empty receivers.
