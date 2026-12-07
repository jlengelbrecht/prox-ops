# AI-Access approvals inside Open Connector

Agents use the existing Open Connector MCP endpoint and the existing
`one_password` provider. n8n sends the Discord poll, checks its identity,
and verifies the designated reviewer's final vote. Open Connector binds the
decision to the authenticated runtime and permission. The `homelab-ai-access`
connection resolves its existing Connect token inside Open Connector.

## Validate the candidate

From this directory, run:

```sh
node test-decisions.mjs
docker build -t prox-ops-open-connector-n8n-approval:local .
```

The build applies the patch to the source revision of the stock image,
regenerates the catalog and console, and tests the action runner and proxy
boundary. Repeat qualification against each upstream upgrade. The
`Open Connector approval image` workflow verifies the build on pull requests.
On `main` it publishes `ghcr.io/jlengelbrecht/open-connector-n8n-approval`
under the source commit SHA and records the digest in its run summary. Use
that digest for the existing Open Connector deployment during cutover.

## Stage the decision workflow

Import `discord-decisions.json` into n8n as **MCP AI-Access Discord decisions**.
The authenticated private check webhook receives the configured channel, bot,
and reviewer IDs from the Open Connector deployment. Bind the existing
**MCP Discord approval webhook** credential to the webhook and the existing
**MCP Approvals Discord Bot** credential to each Discord HTTP node. Keep success,
error, manual, and progress execution data disabled. Publish it after the
GitOps path restrictions are applied. The existing poll posting workflow
continues to serve `/webhook/mcp-discord-approval-v1`.

## Enable the gateway

Before pinning the digest, verify that the cluster can pull it using the
same registry access as the deployment. Open Connector uses a Recreate
strategy, so the current pod stops before the replacement pulls its image.
For a public package, pull the exact digest from the cluster network using a
fresh Docker configuration with no credentials. For a private package, stage
a reviewed `imagePullSecrets` reference in the `mcp` namespace and verify a pull
with that identity. The publication job's authenticated pull tests its own
registry access.

After that check passes, pin the digest through GitOps and configure these
settings in the existing deployment.

| Setting | Source |
| --- | --- |
| `OOMOL_CONNECT_N8N_VAULT_CONNECTION_ID` | The existing Homelab connection ID from `open-flow-approval-secrets/HOMELAB_CONNECTION_ID` |
| `OOMOL_CONNECT_N8N_VAULT_ID` | `open-connector-ai-access/VAULT_ID` in the Automation vault, synced by External Secrets |
| `OOMOL_CONNECT_N8N_APPROVAL_WEBHOOK_TOKEN` | The existing `open-flow-discord-approval/WEBHOOK_TOKEN` |
| `OOMOL_CONNECT_N8N_APPROVAL_CHANNEL_ID` | The existing `open-flow-discord-approval/CHANNEL_ID` |
| `OOMOL_CONNECT_N8N_APPROVAL_BOT_ID` | The existing `open-flow-discord-approval/BOT_ID` |
| `OOMOL_CONNECT_N8N_APPROVAL_APPROVER_ID` | The existing `open-flow-discord-approval/APPROVER_ID` |

Before rollout, save the AI-Access vault UUID in the `VAULT_ID` field of
the `open-connector-ai-access` item in the Automation vault. The preflight
waits for the Kubernetes Secret and validates the identifier's format without
printing it.

If the preflight Job fails, check its pod events and the
`mcp/open-connector-ai-access` ExternalSecret status without reading the value
into logs. After editing the Automation item, record when the edit was saved
and wait for External Secrets Operator to refresh. The normal interval is
one hour. To request an earlier refresh through GitOps, change the
`force-sync` annotation on the ExternalSecret to a fresh quoted timestamp
in a separate PR. Confirm `.status.refreshTime` is later than the edit and
the ExternalSecret is Ready before retrying. For a registry failure, correct
registry access before retrying. Then submit a GitOps PR that changes the Job's
`metadata.name` in `ai-access-preflight/job.yaml`, for example from
`open-connector-pull-82e9a0a0` to `open-connector-pull-82e9a0a0-r2`. Flux
prunes the failed Job and runs a fresh one with the synced Secret. Correcting
the item alone does not restart a failed Job. Keep the previous deployment
running until `open-connector-approval-preflight` reports Ready.

Before merging the ownership transfer, merge and reconcile the separate
prune-protection change in the existing `open-flow-approval/app` path.
Verify that both live ExternalSecrets in `mcp`, `open-flow-approval-secrets`
and `open-flow-discord-approval`, have the annotation
`kustomize.toolkit.fluxcd.io/prune: disabled`. The old Flux Kustomization can
reconcile the new revision before the parent creates the new Kustomization.
After the transfer, keep the annotation until the old `open-flow-approval`
inventory no longer includes the ExternalSecrets and the rollout rollback
window has closed.

Once the candidate is running, check the exact connection ID and review all
runtime grants before enabling the intended Omarchy runtime on the AI-Access
connection. Grant the exact native actions needed for this vault. The gateway
rejects direct HTTP actions, provider proxy requests, and triggers on the pinned
connection. The old vault-name probe also needs retirement at cutover. Other
connections follow their existing policies.

Use the same MCP connection to call `one_password.request_vault_access` and
`one_password.vault_access_status` on `homelab-ai-access`. Set permission to
`read` or `read-write`. Verify the two separate Discord votes, that Read cannot create
or replace items, that a different runtime cannot reuse the approval, and
that an expired or rejected approval cannot act. A gateway restart drops
approvals. Keep test writes limited to an agreed disposable item.

Item lists return metadata. Item reads, attachment reads, and write results
return compact JWE encrypted to the supplied RSA SPKI public key using
RSA-OAEP-256 and A256GCM. A Read/Write status supplies the public key used for
the write body. Encrypt a JSON object containing `request_id`, a fresh
`mutation_id`, `action`, and the Connect `item` object. For a replacement, include
`item_id` and the full item fields to retain. Pass the ciphertext as
`item_secret`. Keep plaintext and the client private key in memory. Check the
vault before retrying a write with an ambiguous result.

For rollback, remove the runtime's direct connection grant before reverting
the image, then verify direct AI-Access remains denied. Retire the old AI-Access
relay actions and their optional credential syncs after the gateway path has
passed both approval checks. The relay's other MCP gates have their own rollout.
