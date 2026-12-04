# Flux rollout reads through Open Connector

Forge can verify Flux reconciliations and Kubernetes workload readiness through its existing Open Connector MCP endpoint. GitHub approval still controls merging. The Flux MCP server uses its own read-only Kubernetes service account.

After Flux deploys the service, register `flux_read_mcp` as a custom MCP in Open Connector at `http://flux-read-mcp:9090/mcp`. Use header authentication with the field `X-Open-Connector-Connection`. Create the named connection `forge-read` with `forge-read` as the field value. This value is an identifier. Open Connector enforces the named connection grant and Cilium limits access to the service to Open Connector pods.

Before registering, verify the policy of each other active MCP credential, including OAuth-backed tokens. Each must exclude `flux_read_mcp.*` at the provider level or have a connection allowlist that will exclude the new connection ID. Empty allowlists are unrestricted. Keep the provider unregistered if any other credential can inherit access.

Grant `flux_read_mcp.*` and the resulting connection ID to the existing Forge key while preserving its other grants. Confirm an unrelated key is denied and Forge can read a Flux Kustomization through Open Connector. Apply the same scope check when issuing future MCP credentials.
