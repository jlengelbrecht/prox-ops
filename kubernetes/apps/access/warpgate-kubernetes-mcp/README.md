# Kubernetes operations through Warpgate

Open Connector routes agent tool calls to the upstream Containers Kubernetes MCP image. The default kubeconfig context uses Warpgate's `k8s-read` target. A requested repair selects `k8s-admin` and Warpgate handles the session approval and recording. An approved or remembered session can cover subsequent operations under Warpgate's configured policy.

## Provisioning

Create two Warpgate service users, each with a single target role. Give the read user `agent-read` and the repair user `agent-admin`. Verify both role target lists and keep both service users outside the Warpgate administrator roles. Create an API token for each user and store the tokens in the Automation vault item `warpgate-kubernetes-mcp` under `K8S_READ_TOKEN` and `K8S_ADMIN_TOKEN`.

The Kubernetes MCP deployment mounts the two synced token files in the protected `access` namespace. The kubeconfig uses the internal Warpgate Service and validates TLS for `access.homelab0.org`. The MCP pod's network policy admits Kubernetes API traffic through Warpgate.

## Activation

Register `warpgate_kubernetes_mcp` in Open Connector at `http://warpgate-kubernetes-mcp.access:9090/mcp`. Use header authentication with `X-Open-Connector-Connection` and configure a named connection `default` with `omarchy-warpgate` as the header value. The value identifies the connection. Open Connector authorizes its use against the key policy.

Before registration, check that each unrelated active runtime key, including OAuth-backed credentials, excludes `warpgate_kubernetes_mcp.*` or has a nonempty connection allowlist that excludes the new connection. Keep the provider unregistered if another credential could inherit access.

Qualify the connection with a temporary scoped runtime token before granting the model clients access. Verify startup and reads use `k8s-read`. Exercise an approved repair against a disposable workload, confirm the request appears in Warpgate, and verify that an unapproved or rejected session cannot complete it. Check expiry and unrelated key denial. Revoke the qualification token. Add the new connection and provider grant to `omarchy-ai-access` while preserving its current grants.
