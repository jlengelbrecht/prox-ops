# Kubernetes audit delivery

The control-plane DaemonSet reads the active API server audit file through a dedicated read-only mount. It runs as the existing directory owner with no service account token or API permissions. The separate pod-log collector retains its original configuration. Apply the two network policies before starting any reader. The validation label gets no ingress or egress. Keep it separate from the collector instance label and check for overlapping allow policies.

Use the same hostPath declaration as the Talos API server. The separate kubelet filesystem view reported the existing directory missing with `type: Directory`. With the API server’s empty type, isolated UID 65534 readers opened the active file read-only on all three control planes. Keep the mount scoped to this exact directory. When platform versions change, recheck ownership and readability before rollout.

## What reaches Loki

The audit stream in tenant 1 has only `job="kubernetes-audit"` and `node_name` labels. A new JSON line records the audit ID, stage, verb, response code, namespace, resource, subresource, API group and a pseudonymous hash of the actor. The timestamp comes from the audit stage. The fixed hash is linkable and guessable. Limit access to authorized readers. No request or response bodies, URI, object name, command arguments, user agent, headers or arbitrary annotations are included.

The collector selects ResponseComplete, ResponseStarted and Panic records with a valid metadata shape and HTTP code. A long-running request can have multiple stages. Correlate by audit ID and stage. RequestReceived, records over 256 KiB and unrecognized input are excluded. Host audit logs remain the source for full incident details.

Positions in an emptyDir survive container restarts. A new pod starts at the end of the current file to avoid replaying historical data. Replacement downtime can leave a gap. No rotated archives are backfilled. Keep the local audit policy and rotation in place.

## Review-only signals

Deploy the [Wazuh receiver and review rules](../../kubernetes/apps/siem/README.md#kubernetes-audit-detections) first. Alloy adds five fixed fields to selected events. Other audit records retain the original nine fields. These fields stay out of stream labels.

- `signal` selects denials, accepted binding and other RBAC mutations, interactive pod operations, selected pod writes, node proxy requests, selected sensitive reads or token creation, and changes to Flux reconciliation resources. Count a 101 upgrade at ResponseStarted and ordinary 2xx successes at ResponseComplete. Long-running watches may only be visible on completion.
- `actorClass` distinguishes the Helm and Kustomize controller identities from other service accounts, node identities, anonymous, missing, delegated and other callers. Impersonation takes precedence. Flux patch and update requests on its own resource types are excluded from the GitOps signal. Controller identity does not establish that an operation was approved.
- `podSecurity` is normally `none`. On core Pod writes and ephemeral container changes, a nonempty `pod-security.kubernetes.io/audit-violations` value yields `violation` or `privileged` when it contains an explicit `privileged=true` marker. The annotation stays in the collector. An audit violation can accompany an accepted request. A denial alone does not establish its cause, and absence of the annotation does not establish safety.
- `dryRun` is `yes` for a single literal `dryRun=All` query parameter, `no` for an ordinary path without this parameter, and `unknown` for missing, ambiguous or unsupported forms. A lack of dry-run evidence does not prove a change persisted.
- `targetClass` describes a limited set of controller targets. No URI, target name, client string, delegated identity or selector is copied. The receiver separately matches actor hashes, including Flux Operator, before lowering severity. The built-in controller token list follows Kubernetes v1.37.2 [controller RBAC definitions](https://github.com/kubernetes/kubernetes/blob/v1.37.2/plugin/pkg/auth/authorizer/rbac/bootstrappolicy/controller_policy.go). Recheck it on upgrades. Unrecognized targets keep their original severity.

The receiver checks this projection independently. Test synthetic inputs against both components before changing the selection. For rollback, revert this collector first, confirm three healthy senders, and allow six minutes for the receiver window to drain before reverting the receiver. No change to the API server audit level is needed.

## Checks

Run the logging fixtures with the versions and environment variables from the Hindsight logging workflow. The native test renders the pinned chart and checks a real Alloy process against a loopback Loki receiver.

```sh
python -m unittest discover -s tests/hindsight-observability -p 'test_alloy_*.py' -v
work=$(mktemp -d)
cp tests/kubernetes-audit/alerts.test.yaml "$work/"
yq '.spec' kubernetes/apps/observability/loki/app/audit-alerts.yaml > "$work/rules.yaml"
(cd "$work" && promtool test rules alerts.test.yaml)
```

1. Verify the active API server file, ownership and aggregate stage counts on each control plane using an isolated, tokenless read-only check. No live payloads belong in test fixtures, shell output or PRs.
2. Confirm a Ready collector and a healthy scrape for each API server node. Compare `loki_source_file_read_lines_total`, `loki_process_custom_kubernetes_audit_events_total` and `loki_write_sent_entries_total{component_id="loki.write.audit"}`. Inspect rejection and drop counters if they diverge. The two Prometheus rules warn on missing deliveries and failed writes. A quiet API server or a missing scrape can also cause a warning.
3. With an authorized tenant reader, check `sum by (node_name) (count_over_time({job="kubernetes-audit"}[10m]))`. Compare the nodes to API server placement. Confirm searchability and the field allowlist privately. Verify an approved harmless request by audit ID when its verb is audited. Never manufacture a denied production action to test the rule.
4. If privacy, CPU, memory, ingestion volume or delivery checks fail, revert the collector and alert change through GitOps. Wait for its pods to disappear before removing policy. No API server flag, permission change or restart is needed.
