# Offline recovery checks

Apply this component at the namespace root. Only label disposable test pods
with `recovery.homelab0.org/offline: "true"`. Never add the label to a
production workload. This policy creates no pods, snapshots, mounts or jobs.

Before attaching a snapshot copy, check that Flux reconciled the policy.
Use a credential-free pod with the same label on the selected worker to
confirm that cluster DNS and the Kubernetes API are unreachable. Compare
against an unlabeled, data-free control. Stop on successful connectivity
from the labeled pod or if the control cannot reach the targets.

Run as the intended non-root mover identity, drop all capabilities, disable
service account token mounting and use the regular pod network. Do not
expose a Service or reuse application labels. Mount only disposable restored
claims. Keep database recovery writes in scratch storage. Report aggregate
outcomes only. Clean up the pods, restored claims and temporary snapshots,
then verify their removal. Remove the policy only after all labeled pods
are gone.
