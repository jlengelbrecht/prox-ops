# One-time Wazuh registration

Merge only after the Wazuh and Open Connector rollouts from #2358 are Ready.
The operator reviews and merges this change. Avoid concurrent policy, token,
OAuth or connection edits until verification completes. Open Connector 1.11
has no conditional token-policy update. This Job compares policies before and
after its write but cannot exclude changes within the final request.

A restricted Job mounts only the Open Connector administrator token for up
to two minutes. It has no service-account token or access to the Wazuh
password. It uses the internal HTTP Service over the same cluster network
as the connector. The two temporary network policies restrict the Job to
DNS and the connector, and permit its inbound connection there. Treat any
ability to edit the Job, its code, the network or the Service as privileged.

The Job checks active runtime policies including OAuth backing tokens,
rejects ambiguous targets, and refuses to overwrite an existing provider
or connection. It adds the named connection and one action to the existing
omarchy-ai-access grants only after matching the expected service, header
and single discovered tool. If discovery or verification fails, it attempts
to disable the new provider. Verify the state in the console after a failure,
timeout or interrupted request. Inspect grants before retrying. If an
unrelated token could inherit access, stop and resolve that separately.
Check for future access inheritance when issuing any new keys.

Check the Flux Kustomization wazuh-mcp-registration and the Job
wazuh-mcp-registration-v1 in mcp. Through the intended Open Connector
connection omarchy-wazuh, call wazuh_read_mcp.get_alerts_aggregated with
timestamp_start set to now-15m. Confirm a successful response, only the
two expected rule IDs when present, and no raw search or response tools.
Verify an unrelated runtime is denied using an authorized test identity.

After checking the outcome remove this Kustomization from ks.yaml, this
directory and tests/wazuh_registration via a cleanup PR. Flux will prune
the Job and both temporary policies. Deleting only the Job causes Flux to
recreate it. Cleanup preserves the registration. To revoke it remove the
action and connection grant, disconnect the named connection, then delete
the provider in the Open Connector console. Never log tokens or responses.
