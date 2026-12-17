# Omarchy approval relay

The deployed relay uses the [n8n and Discord approval flow](#timed-access-through-n8n-and-discord).
It keeps its existing Open Connector registration and receives votes through
Discord. The Flux relay and its pod configuration can reconcile independently
of Open Flow.

Before switching the relay, check Workbench for outstanding native approval
runs and finish or cancel them. After the relay rollout, resync the existing
`approval_relay` registration and verify the timed tools remain and the native
`request_approval` and `approval_status` actions have been removed. Verify a
Discord vote and approved read before retiring the Open Flow deployment.
Retain its PVC and keep the relay PVC and registration in place.

## Historical Open Flow pilot

The following sections describe the previous Workbench pilot for recovery
reference. The deployed Discord relay no longer enables these native actions.

The relay admits `homelab_list_vaults_empty` and `homelab_list_ai_access_vault` through Open Connector. After manual approval, each runs one exact-name `one_password.list_vaults` lookup on the existing `homelab-ai-access` connection. The empty probe expects `{"vaults":[]}`. The positive probe expects exactly one valid `AI-Access` vault and returns only `{"vaults":[{"name":"AI-Access"}]}` in the private receipt. The Open Flow run contains only the approval inputs and decision.

The agent requests approval with a new UUIDv4 and uses the private receipt from the response to check status. Retries reuse the same UUID and return the same receipt. The ten-minute deadline applies to both decisions and execution. The relay manages cancellation and never executes a late decision. Cancellation retries are bounded to eight days, beyond Open Flow v0.1.0's seven-day native wait lifetime. Unconfirmed cleanup remains visible in the stalled alert. After the eight-day recovery window, an operator can find the request ID in Workbench and cancel any remaining run. Once there is no active wait, run `python3 -B /app/relay.py --acknowledge-expired <request-id>` inside the relay container to clear the alert. The command only acknowledges aged, timed-out requests and cannot release execution. An Open Flow outage can delay the Workbench cancellation past the relay's deadline. The agent still receives `timed_out` and a late decision cannot release execution. A Connector call dispatched before the deadline can finish after it; a lost response is `indeterminate` and is never replayed. An interrupted execution becomes `indeterminate`; inspect the Connector audit before any retry. Receipts expire after at least seven days and the queue is bounded.

## Publish the workflow

Render the native Start → Approval graph using [render_workflow.py](render_workflow.py). In the Open Flow operator account, create a flow, apply the edits against the current draft revision, verify that it contains only Start and Approval with no auto-resolution, and publish it. Record the exact flow, publication, Start and Approval IDs. The standalone review graph replaces the former wrapper design. Earlier drafts can remain as drafts.

The Open Flow broker holds the existing operator credential within the Open Flow pod. It accepts only the scoped relay bearer on the private Service port and only starts, observes or cancels the pinned live publication. It reads the saved Approval wait and a matching manual resolution from the native run events. It verifies the corresponding Approval node result from that same run and returns only the evidence needed by the relay. Workflow Variables, public webhooks and approval links are unnecessary. Keep the approval graph free of integration nodes. Drain requests before changing the pinned publication or operation.

## Bootstrap and qualify privately

1. Use the existing 1Password workflow to provision an `open-flow-approval` item in Automation. The broker ExternalSecret uses `APPROVAL_BROKER_TOKEN`, `REVIEW_FLOW_ID`, `REVIEW_PUBLICATION_ID`, `REVIEW_START_NODE_ID`, and `REVIEW_APPROVAL_NODE_ID`. The relay ExternalSecret uses the same broker bearer, separate `MCP_TOKEN`, `METRICS_TOKEN` and `RECEIPT_KEY` values, the exact `HOMELAB_CONNECTION_ID`, and `CONNECTOR_TOKEN`. Give that Connector executor only `one_password.list_vaults` on the exact Homelab ID, with an empty provider-proxy and trigger grant. Keep values in 1Password and Kubernetes Secrets. Preserve the independent receipt key when rotating the MCP bearer. Before provisioning, the broker rejects requests and the existing Workbench can still serve its normal UI.
2. Run `cutover.py --check-clients --token-id <exact-omarchy-id>` before registering the service. It refuses existing same-scope keys that could execute the relay tools through unrestricted connection grants. The public route keeps OAuth issuance closed. Keep all future runtime keys on explicit connection grants while the pilot service is enabled. Register the private `approval_relay` service in Open Connector at `http://open-flow-approval:8080/mcp`. Configure its default connection with `MCP_TOKEN` as a bearer and verify exactly two synced actions. The short service hostname is the exact name trusted by the deployed Connector. Record the synced connection ID. Runtime clients need an explicit grant to this connection.
3. With a private, restricted test key, verify a pending request produces one Discord notice through Alertmanager, and inspect the matching Workbench run. Test approve, reject and timeout. An approved result must show one empty filtered lookup. Rejection and timeout must leave the provider untouched, and expiry must cancel the wait. Check wrong receipts, a forged decision, concurrent requests, retries and a relay restart. Confirm that loss of admission or observation produces a stalled alert. Resolve the rollout checks if any of these fail. Revoke the restricted test key before applying Omarchy’s grant.

## Apply or restore Omarchy's grant

[cutover.py](cutover.py) accepts the exact Connector IDs for the existing Omarchy runtime policy, the Homelab and Lumose connections, and the new relay connection. By default it previews a v1.11 management API replacement and writes a local mode-0600 snapshot. Use the established Authentik administrator session and Connector administrator credential through secure tooling. The script reads the JSON fields `administrator` and `cookie` from stdin and reports only status. The existing Omarchy key stays configured on the Omarchy client.

Run preview with `--token-id`, `--homelab-id`, `--lumose-id`, `--relay-id`, and `--snapshot`. After private qualification, pass those same arguments and `--apply`. The tool checks the live exact-ID policy and catalog against the preview, rechecks other same-scope grants, replaces only the named grant, and verifies the result. Open Connector v1.11 does not support conditional policy writes, so reserve the policy for this operation and keep other editors out of the same policy during the change.

The connection list removes the exact Homelab ID and preserves Lumose plus every unrelated connection. The tool does not alter existing blocks, proxy grants or trigger rules. Open Connector permits existing action wildcards to match future tools, so the synced catalog is checked to contain exactly the two fixed approval actions before apply. The relay serves only those two; keep the service definition fixed until a separately qualified change.

Verify with the actual Omarchy agent that both native action and provider-proxy requests to Homelab are denied, Lumose still works, and the two approval tools are usable. Another key with its own connection grant must be denied the relay tools. For the positive probe, request `homelab_list_ai_access_vault` with a fresh UUIDv4, approve the matching live run, and poll the receipt for `approved`, `succeeded` and one `AI-Access` vault name. Check the Connector audit for exactly one executor read after approval. Rejection and timeout should leave the executor audit unchanged.

If the initial grant cutover fails, use the same arguments and `--restore`; the script restores the snapshot only when the current policy exactly matches the applied policy. Restoring the old grant reopens the prior direct Homelab path. Record it as a temporary exception. Leave the retained request PVC in place.

## Update the positive probe

After `open-flow` and `open-flow-approval` are ready at the new revision, use `POST /api/custom-mcp/approval_relay/sync` with the existing configured relay `connectionId`. Open Connector saves the discovered input schema. Confirm sync succeeded, the two action IDs are unchanged, and `approval_relay.request_approval` lists both operation values. Use the existing Omarchy key for the production probe.

Before rolling back these two deployments, resolve or cancel any outstanding named-vault requests and confirm their Workbench runs closed. After rollback, resync the same connection to restore the old operation enum. Keep the Omarchy grant pointed at the relay throughout the code rollback.

Back up SQLite and its WAL/SHM consistently with writers stopped or the SQLite backup API. Restore matching application and data together. Store backups and local policy snapshots with restricted access. Keep approval inputs free of secrets.

## Timed access through n8n and Discord

The vault metadata probe uses `homelab_vault_metadata`. n8n uses its existing
Discord credential to post a native Approve/Reject poll in the private approvals
channel. The relay independently verifies the bot, channel, request, poll
choices and the configured human reviewer's vote through Discord's API. The
review deadline is ten minutes. After an approved decision, the same private
receipt can authorize repeated reads of the configured `AI-Access` vault name
for five minutes. Each read checks the lease and filters the upstream result.
A rejected or timed-out request cannot run the operation. Polling a receipt does
not invoke 1Password or extend the lease.

### When a Discord approval stays pending

Check the relay logs for `discord_approval` and the affected scope. The relay
emits at most one line per scope, stage and reason per minute. No poll text,
IDs, receipts or exception bodies are needed. A healthy pod can still be
waiting for Discord.

- `announce` covers the n8n acknowledgement. Check the workflow response if
  Discord shows a poll but the relay cannot confirm the message ID.
- `message` and `validate` cover reading the message and matching the exact
  poll. Check channel access, bot identity and the published workflow template.
- `waiting_reviewer` is normal until the configured reviewer submits a choice.
  `reviewer` and `final_reviewer` cover checking that identity with Discord.
- `close` and `waiting_finalization` cover ending the poll and waiting for the
  confirmed result. An interrupted response can recover on the next check
  against the same stored message.
- `store_message`, `store_decision` and `reconcile` identify local processing
  failures. Check storage health for `reason=storage`.

Poll the original private receipt. A retry never moves the decision deadline
or renews a lease. After a timeout, resolve the cause before requesting a
fresh approval. Verify one approved read and check that the expired receipt
cannot authorize another read.

### Provision and qualify

1. Use the existing n8n workflow and publish the updated **Build fixed approval
   poll** node from [the workflow template](n8n/discord-approval.json). Keep
   the same webhook path, Header Auth credential, Discord bot credential and
   private channel. The relay calls n8n's internal Kubernetes Service. The
   public gateway returns 404 for the production webhook and its test path.
2. Verify that `n8n-discord-mcp-approval` in Automation supplies
   `WEBHOOK_TOKEN`, `BOT_TOKEN`, `BOT_ID`, `CHANNEL_ID`, and `APPROVER_ID`.
   Wait for its ExternalSecret and relay rollout. Without a complete Discord
   configuration, the timed actions are unavailable.
3. Check the runtime grants before resyncing. Keep the direct Homelab
   connection denied and ensure Omarchy can use the three timed actions.
   Resync the existing `approval_relay` catalog against the same default
   connection. Verify it contains `request_timed_access`,
   `timed_access_status`, and `read_approved_vault_metadata`. The legacy
   `request_approval` and `approval_status` actions should be absent. The
   vault actions appear once their respective credentials are configured.
4. On Omarchy, use its existing Open Connector connection to call
   `request_timed_access` with scope `homelab_vault_metadata` and a fresh
   UUIDv4. Keep the receipt in the harness. Verify the relay read is denied
   before approval. Vote in Discord and poll `timed_access_status` with the
   request ID and receipt until it returns `approved` and `expires_at`.
   Call `read_approved_vault_metadata` twice before expiry and expect only
   `{"vaults":[{"name":"AI-Access"}]}` each time. Verify denial after expiry.
   In separate requests verify rejection, timeout and the corresponding
   absence of 1Password executions in Open Connector's audit. Also verify
   the original direct Homelab path stays denied and Lumose is unaffected.

To roll back the relay, verify the existing runtime grants and resync the
catalog after the previous revision is ready. Keep the retained SQLite
volume. For rotation, update the n8n Header Auth credential and matching
Automation field in the same maintenance window.

## Privileged MCP connections

The Proxmox, UniFi, and n8n Kubernetes MCP Services use the connection approval
relay. The existing MCP endpoint and upstream credentials stay configured in
Open Connector. Each initial tool call returns an approval receipt and queues
one Discord request. Use the connection's `homelab_approval_status` action with
`approval_receipt_token` to await a decision. Once approved, include that receipt
in calls on the same connection for up to five minutes. The wrapper removes the
receipt before forwarding a call. Existing Open Connector grants and upstream
permissions still govern which tools an agent can use.

### Rollout

1. Update the **Build fixed approval poll** node in the existing n8n workflow
   using [the checked-in template](n8n/discord-approval.json). Keep the existing
   workflow ID, header authentication, Discord credentials, and channel.
   Publish the updated workflow before redirecting Services. The webhook still
   accepts the existing AI-Access vault request.
2. Reconcile the staging change first. It starts the relay listeners and adds
   the private upstream aliases and network permissions. Verify the relay
   Deployment, its Discord ExternalSecret, and the listener readiness message
   in its logs.
3. Reconcile the separate activation change that redirects the existing
   Proxmox, UniFi and n8n Services to the relay and removes the old direct
   routes. The existing n8n paths from Agentgateway and LiteLLM then reach the
   same approval wrapper.
4. Sync the existing three custom MCP registrations in Open Connector using
   their existing connection IDs. This discovers the optional
   `approval_receipt_token` input and `homelab_approval_status` action. On
   runtime keys with explicit action allowlists, add only the status action
   for each privileged connection the key already uses. Leave its existing
   provider permissions in place.
5. Qualify each connection through the Omarchy key. Request a read, verify it
   returns pending before the Discord decision, and use one approved receipt
   on two existing read actions on the same connection. Check expiry and record
   the status of a declined request. A receipt for one MCP never grants use of
   another MCP. Use read-only actions for qualification.

For rollback, restore the former Service selectors and network policies as a
single GitOps change and resync the three catalogs to their original shapes.
The n8n workflow still supports the original vault-name request.

## AI-Access vault access through n8n and Discord

The two actions use the existing n8n workflow and designated Discord voter.
Each approval lasts five minutes from the verified vote and covers the entire
AI-Access vault. Requests and receipts are bound to one action.

| Action | Permission in AI-Access |
| --- | --- |
| `approval_relay.ai_access_read` | List items, read any item, and fetch attachments |
| `approval_relay.ai_access_read_write` | All read operations, plus creating and replacing items |

The relay supplies the pinned vault ID. Callers can select item and file IDs.
A single provider response is limited to 1 MiB. The Connect filter denies
deletion.

1. In Automation, provision `ai-access-discord-read` with the exact AI-Access
   `VAULT_ID` and a dedicated read-only 1Password Connect `CONNECT_TOKEN`
   restricted to that vault. Provision a distinct AI-Access read/write Connect
   token in `ai-access-discord-read-write` under `CONNECT_TOKEN`. Both tokens
   belong to the existing Homelab 1Password Connect server. Read and Read/Write
   use separate optional ExternalSecrets. Both use the same pinned vault ID.
2. Update **Build fixed approval poll** in the deployed n8n approval flow
   from the checked-in template, and publish it. Keep the workflow ID,
   webhook authentication, channel, and bot credentials. Wait for the
   GitOps deployment and the optional ExternalSecret to be ready.
3. Before resyncing the existing `approval_relay` registration, check other
   runtime policies for wildcard or unrestricted grants that could admit
   the new action. Keep those runtimes outside the new action. After sync,
   grant the two exact action names to the intended Omarchy runtime. Preserve
   the direct AI-Access denial and the other grants.
4. Use `phase: request` with a fresh `idempotency_token` UUID and an ephemeral
   public PEM encryption certificate in `recipient_certificate`. Poll
   `phase: status` using the returned `request_id` and `receipt_token`.
   After the Discord vote, use those receipt fields and the original certificate
   with `phase: list_items`, `phase: get_item` plus an `item_id`, or
   `phase: get_file` plus an `item_id` and `file_id`. Decrypt the CMS result in
   `vault_read_secret.cms_base64` in the local client process. Open Connector can
   serialize the ciphertext as text. Keep the private key and plaintext in
   memory and out of stdout, logs, prompts, and command arguments.
5. Test that reads work on different items under the same approved lease.
   Open a separate Read/Write request. Confirm the Read receipt cannot call
   the Read/Write action and that neither request enables access before its
   own vote. Verify rejection and expiry using a read operation.

### Submitting a write after Read/Write approval

The approved Read/Write status response includes the relay's ephemeral PEM
certificate as `write_recipient_certificate`. In the client process, prepare a
JSON object with `phase` (`create_item` or `replace_item`), `request_id`, a
fresh UUIDv4 `mutation_id`, and `item` containing the Connect Item body. For
`replace_item`, also include `item_id` and provide the full fields to retain.
The relay supplies the `vault` and target item ID. Encrypt the JSON to the
relay certificate with OpenSSL CMS AuthEnvelopedData using AES-256-GCM and DER
output. Base64-encode that envelope as `write_secret`.

Call the Read/Write action with the phase, request ID, receipt token, original
recipient certificate, mutation ID, ciphertext, and the item ID for replacement.
The MCP request is capped at 192 KiB. The relay encrypts the provider result
to the original client certificate. A relay restart rotates the write
certificate. Fetch it again before encrypting a new request. The relay admits
a mutation ID at most once per approval. If the result is ambiguous, use an
approved read to check what happened before deciding whether to submit another
write.

To disable the tool, revoke its action grant and the dedicated Connect
credential, and remove the optional Secret configuration. Roll the relay
Deployment through GitOps so the replacement pod starts without those
environment variables. Confirm the relay catalog omits the action before
resyncing the Open Connector registration.
