# Flux rollout reads through Open Connector

Forge can verify Flux reconciliations and Kubernetes workload readiness through its existing Open Connector MCP endpoint. GitHub approval still controls merging. The Flux MCP server uses its own read-only Kubernetes service account.

After Flux deploys the service, register `flux_read_mcp` as a custom MCP in Open Connector at `http://flux-read-mcp:9090/mcp`. Use header authentication with the field `X-Open-Connector-Connection`. Create the named connection `forge-read` with `forge-read` as the field value. This value is an identifier. Open Connector enforces the named connection grant and Cilium limits access to the service to Open Connector pods.

Before registering, verify the policy of each other active MCP credential, including OAuth-backed tokens. Each must exclude `flux_read_mcp.*` at the provider level or have a connection allowlist that will exclude the new connection ID. Empty allowlists are unrestricted. Keep the provider unregistered if any other credential can inherit access.

Grant `flux_read_mcp.*` and the resulting connection ID to the existing Forge key while preserving its other grants. Confirm an unrelated key is denied and Forge can read a Flux Kustomization through Open Connector. Apply the same scope check when issuing future MCP credentials.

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
