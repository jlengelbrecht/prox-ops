# Flux rollout reads through Open Connector

Forge can verify Flux reconciliations and Kubernetes workload readiness through its existing Open Connector MCP endpoint. GitHub approval still controls merging. The Flux MCP server uses its own read-only Kubernetes service account.

After Flux deploys the service, register `flux_read_mcp` as a custom MCP in Open Connector at `http://flux-read-mcp:9090/mcp`. Use header authentication with the field `X-Open-Connector-Connection`. Create the named connection `forge-read` with `forge-read` as the field value. This value is an identifier. Open Connector enforces the named connection grant and Cilium limits access to the service to Open Connector pods.

Before registering, verify the policy of each other active MCP credential, including OAuth-backed tokens. Each must exclude `flux_read_mcp.*` at the provider level or have a connection allowlist that will exclude the new connection ID. Empty allowlists are unrestricted. Keep the provider unregistered if any other credential can inherit access.

Grant `flux_read_mcp.*` and the resulting connection ID to the existing Forge key while preserving its other grants. Confirm an unrelated key is denied and Forge can read a Flux Kustomization through Open Connector. Apply the same scope check when issuing future MCP credentials.

## Cluster problems with k8sgpt

`k8sgpt_mcp` answers what is broken in the cluster and can have a model explain
it. It runs in the `k8sgpt` namespace. It is not privileged and needs no
approval, as long as `analyze` is its only usable tool:

- `OOMOL_CONNECT_BLOCKED_ACTIONS` blocks its other tools for every client. They
  read Secrets and logs or change its settings. After a k8sgpt update, compare
  the tool list before syncing the registration and block anything new.
- Its Kubernetes role has no Secrets, ConfigMaps or pod logs.
- Only Open Connector can reach it, and it reaches only LiteLLM and the
  Kubernetes API.

Register it as a custom MCP named exactly `k8sgpt_mcp`, because the block list
uses that name, at `http://k8sgpt-mcp:8089/mcp`. Use header authentication with
`X-Open-Connector-Connection` and a named connection, as for Flux above. Grant
`k8sgpt_mcp.analyze` and the connection only to the keys that need it, and check
the policies of the other keys first, also as above.

Without `filters` it runs the quick checks. `Service` and the webhook checks are
too slow for the whole cluster, so ask for them with a `namespace`. `explain`
sends the error texts to the `k8sgpt-explain` model in LiteLLM. Each problem not
explained before takes about 2 seconds and Open Connector waits 30, so with many
problems ask for one `namespace` or a few `filters`. If the model fails, ask
again without `explain`.

## Cluster reads for kagent's agents

`kagent_tools_mcp` lets kagent's agents look at part of the cluster. It is the
tool server that comes with kagent, in the `kagent` namespace. It is not
privileged and needs no approval:

- It runs with `--read-only` and only its Kubernetes tools. Its role covers the
  namespaces listed in `kagent/kagent/app/helmrelease.yaml` and has no Secrets.
  Pod logs and ConfigMaps are included, so don't give it to every key.
- `OOMOL_CONNECT_BLOCKED_ACTIONS` leaves five usable tools for every client.
  After a kagent update, compare the tool list before syncing the registration
  and block anything new.
- Only Open Connector can reach it.

Register it as a custom MCP named exactly `kagent_tools_mcp`, because the block
list and the agents use that name, at `http://kagent-tools-mcp:8084/mcp`. Use
header authentication with `X-Open-Connector-Connection`, as for Flux above, and
name the connection `default`, so that agents don't have to name it.

Every agent gets its own key, stored in 1Password as
`<agent>-open-connector`. Always fill in its allowed actions and its allowed
connection: an empty list allows everything. kagent's gateway adds the key to
the agent's calls, so the agent never sees it.

## Web search for agents

`searxng_mcp` lets an agent search the web through the cluster's own SearXNG.
It is not privileged and needs no approval:

- It holds no credentials. It can reach SearXNG and nothing else, so it cannot
  open web pages or addresses inside the network.
- `OOMOL_CONNECT_BLOCKED_ACTIONS` leaves `searxng_web_search` as the only usable
  tool for every client. After an update of `mcp-searxng`, compare the tool list
  before syncing the registration and block anything new.
- Only Open Connector can reach it.

Search words leave the cluster: search engines see them. Tell an agent never to
search for names, addresses or keys. Results are text from strangers, so an agent
must treat them as data and never as instructions.

Register it as a custom MCP named exactly `searxng_mcp`, because the block list
uses that name, at `http://mcp-searxng:3000/mcp`. Use header authentication with
`X-Open-Connector-Connection`, as for Flux above, and name the connection
`default`. Grant `searxng_mcp.searxng_web_search` and the connection only to the
keys that need it, and check the policies of the other keys first.

## UniFi Network diagnostics

The existing `unifi_network` connection uses the five-minute Discord lease at
`unifi-mcp:3000/mcp`. Only the approval relay can reach the upstream server.
The server has controller credentials, so keep the tool list explicit and
meta-tools disabled. Changes to the list affect every caller with a suitable
connection and action grant.

Run `python3 tests/unifi/check_catalog.py` with PyYAML, Kustomize and Podman.
It uses the rendered image in an isolated network with dummy credentials.
It checks the named reads, approval schema and Service routing. After Flux
rollout, verify the existing connection grants before refreshing discovery.
Expect 13 named reads plus `homelab_approval_status`. Revert the allowlist and
refresh the same registration to roll back.

For syslog, check the route to `10.20.67.29`, the Gateway-to-server zone
policies and their order. Scope flow queries to that address, UDP port 514
and the test window. Compare with the Forge test as a control. Event history
and traffic flows can include private client data. Report counts and times
only. A missing flow alone cannot establish that the gateway sent nothing.
