# Kubernetes operations through Warpgate

Open Connector routes agent tool calls to the upstream Containers Kubernetes MCP image. The default kubeconfig context uses Warpgate's `k8s-read` target. A requested repair selects `k8s-admin` and Warpgate handles the session approval and recording. An approved or remembered session can cover subsequent operations under Warpgate's configured policy.

## Provisioning

The Authentik blueprint creates the `agent-open-connector` service account and an app password named `warpgate-open-connector-workload`. In Authentik Admin, verify that the account is active, has the `agents/harnesses` path, and belongs only to `warpgate-agents-read`.

Copy its app password from **Directory → Tokens and App passwords** into `APP_PASSWORD` on the 1Password item `warpgate-open-connector-workload` in Automation.

External Secrets exchanges the app password once per minute using the `warpgate-agents` provider. The MCP mounts the resulting ID token as a kubeconfig token file. Verify that `warpgate-kubernetes-mcp-token` reports `SecretSynced` and that its refresh time advances before starting the Warpgate cutover.

Warpgate config-sync configures `agent-open-connector` with the roles for `k8s-read` and `k8s-admin` and links it to `authentik-agents`. The migration checks the existing approval and MFA settings, verifies and revokes the enrolled legacy certificate using the public ledger, and then adds the SSO link. Wait for a successful config-sync run after deployment before testing the MCP.

Both kubeconfig contexts use the same identity. Warpgate records the account, target, Kubernetes activity, and the adapter's source IP. The shared account and adapter IP can reuse a remembered approval under Warpgate's configured policy.

To rotate the app password, create a replacement for the same Authentik account, update the Automation field, and verify successful token refresh and a read before retiring the old credential. The blueprint creates its named app password if it is absent. If you replace that named token, retire the blueprint entry as part of revocation so a later import cannot recreate it.

## Activation

Register `warpgate_kubernetes_mcp` in Open Connector at `http://warpgate-kubernetes-mcp:9090/mcp`. A Service alias in the Open Connector namespace resolves this name to the adapter Service in `access`. Use header authentication with `X-Open-Connector-Connection` and configure a named connection `default` with `omarchy-warpgate` as the header value. The value identifies the connection. Open Connector authorizes its use against the key policy.

Before registration, check that each unrelated active runtime key, including OAuth-backed credentials, excludes `warpgate_kubernetes_mcp.*` or has a nonempty connection allowlist that excludes the new connection. Keep the provider unregistered if another credential could inherit access.

Qualify the connection with a temporary scoped runtime token before granting the model clients access. Verify startup and reads use `k8s-read`. Exercise an approved repair against a disposable workload, confirm the request appears in Warpgate as `agent-open-connector` with the expected source address, and verify that an unapproved or rejected session cannot complete it. Check expiry and unrelated key denial. Revoke the qualification token. Add the new connection and provider grant to `omarchy-ai-access` while preserving its current grants.
