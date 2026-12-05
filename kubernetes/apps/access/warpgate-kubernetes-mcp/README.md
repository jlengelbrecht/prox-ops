# Kubernetes operations through Warpgate

Open Connector routes agent tool calls to the upstream Containers Kubernetes MCP image. The default kubeconfig context uses Warpgate's `k8s-read` target. A requested repair selects `k8s-admin` and Warpgate handles the session approval and recording. An approved or remembered session can cover subsequent operations under Warpgate's configured policy.

## Provisioning

Warpgate config-sync creates `agent-open-connector` with access roles for `k8s-read` and `k8s-admin`. It grants no Warpgate administrator role. Supply the enrollment public key through `PUBLIC_KEY_PEM` in the Automation item `warpgate-open-connector-enrollment` so it is loaded by External Secrets. When the user's `certificate_enrollment` is enabled, the job claims the public key in the `access/warpgate-certificate-enrollments` ConfigMap before asking Warpgate to sign it. The ConfigMap holds the public certificate and prevents reissuing it for the same key after revocation.

Verify the signed certificate matches the private key. Store the standard base64 encoding of each PEM file as a single-line field in the 1Password item `warpgate-open-connector-client`. Use `CLIENT_CERT_PEM_B64` for the certificate and `CLIENT_KEY_PEM_B64` for the key. Confirm both fields decode to the verified PEM bytes before moving the item to Automation. External Secrets decodes the fields into the `tls.crt` and `tls.key` files mounted by the MCP.

When upgrading an existing item, add both fields alongside the original fields and verify the item is in Automation before deploying the updated ExternalSecret. Preserve the original fields through rollout verification and the rollback window.

The MCP mounts the credential from the `access` namespace and connects directly to the Kubernetes listener on the Warpgate Service. Separate read and admin contexts use the same client certificate. Warpgate records the account, target, Kubernetes activity, and the adapter's source IP. The shared account and adapter IP can reuse a remembered approval under the configured Warpgate policy.

Rotate the certificate before expiry. Replace the public key in the enrollment item. Store the replacement pair together in the client item. External Secrets syncs the pair and Reloader restarts the MCP deployment. Verify a read over the new certificate before revoking the old certificate in Warpgate. If enrollment stops with a pending claim, use a fresh key and revoke any certificate for the previous claim.

## Activation

Register `warpgate_kubernetes_mcp` in Open Connector at `http://warpgate-kubernetes-mcp:9090/mcp`. A Service alias in the Open Connector namespace resolves this name to the adapter Service in `access`. Use header authentication with `X-Open-Connector-Connection` and configure a named connection `default` with `omarchy-warpgate` as the header value. The value identifies the connection. Open Connector authorizes its use against the key policy.

Before registration, check that each unrelated active runtime key, including OAuth-backed credentials, excludes `warpgate_kubernetes_mcp.*` or has a nonempty connection allowlist that excludes the new connection. Keep the provider unregistered if another credential could inherit access.

Qualify the connection with a temporary scoped runtime token before granting the model clients access. Verify startup and reads use `k8s-read`. Exercise an approved repair against a disposable workload, confirm the request appears in Warpgate as `agent-open-connector` with the expected source address, and verify that an unapproved or rejected session cannot complete it. Check expiry and unrelated key denial. Revoke the qualification token. Add the new connection and provider grant to `omarchy-ai-access` while preserving its current grants.
