# Agent session guardrails

`check.py` asks a cluster what an approved agent session may do in `database` and
`observability`, and compares the answers with the table in the script. It tests
`agent-write-accounts` in
`kubernetes/apps/access/warpgate/app/agent-guardrails.yaml` together with the role
in `k8s-admin.yaml`. This directory is outside the Flux path.

Use a throwaway cluster. The accounts, their rights and the workloads come from
this repository, so a chart update that renames an account or its pods shows up
here. Run it again when one of those charts changes, or when an app with rights
over the whole cluster moves into an open namespace.

1. Render the repository with the flate command from
   `.github/workflows/merge-steward.yaml` (`build all`) to `all.json`, and take
   out what the check needs. Nothing starts: no replicas, no Secrets.

   ```bash
   jq '{apiVersion: "v1", kind: "List", items: [
     (if type == "array" then . else .items end)[]
     | (.metadata.namespace | IN("database", "observability")) as $here
     | select((.kind | IN("ClusterRole", "ClusterRoleBinding"))
         or ($here and (.kind | IN("ServiceAccount", "Deployment", "StatefulSet")))
         or ($here and .metadata.name == "kube-prometheus-stack-grafana" and .kind == "ConfigMap"))
     | if .spec.replicas then .spec.replicas = 0 else . end]}' all.json > objects.json
   ```

2. Load it, from the top of the repository. The PostgreSQL definitions come from
   the operator version in `kubernetes/apps/database/cloudnative-pg`.

   ```bash
   kind create cluster --name agent-guardrails
   for ns in access database media observability; do
     kubectl create namespace "$ns"
     kubectl wait --for=create serviceaccount/default -n "$ns" --timeout=30s
   done
   kubectl apply --server-side -k 'https://github.com/cloudnative-pg/cloudnative-pg/config/crd?ref=v1.30.1'
   kubectl apply --server-side --force-conflicts -f objects.json
   kubectl apply -f kubernetes/apps/access/warpgate/app/k8s-admin.yaml \
     -f kubernetes/apps/access/warpgate/app/agent-guardrails.yaml \
     -f tests/agent-guardrails/setup.yaml
   ```

3. `python3 tests/agent-guardrails/check.py` has to end with every request as
   expected. To see that it can fail, delete the policy binding
   `agent-write-accounts` and run it again.
