# Open Flow approval pilot

Open [Open Flow](https://open-flow.homelab0.org), sign in through Authentik, then enter the operator token from the `open-flow-secrets` item in Automation. The operator token can manage workflows and decide approvals. Keep it with human operators.

If the Workbench shows its local sign-in form after an Authentik session expires, reload the page to renew Authentik before entering the operator token. Background API calls return HTTP 401 when the gateway session expires. Page navigation starts the Authentik flow.

The original manual smoke-test draft can still use its dedicated Open Connector token, which grants `hackernews.get_top_stories` and `one_password.list_vaults` on the existing `homelab-ai-access` and `lumose-develop` connections. The Omarchy pilot uses the separate [approval relay](../open-flow-approval/README.md): the private broker starts a pinned native approval run and checks its saved manual decision. The relay executes the fixed lookup after approval. Envoy still blocks public access to the MCP, bearer Control API, webhook and approval-link endpoints.

The retained Ceph volume stores SQLite and workflow run history. Use non-confidential workflow inputs and outputs until volume and backup encryption are qualified. Keep provider credentials in Open Connector and deployment secrets in 1Password. Open Flow can persist Variables and dashboard-configured credentials as plaintext in SQLite.

Renovate opens PRs for stable image tags and digest changes. Before merging any image change, check the upstream release, stop writes, and take a restricted, quiesced backup of `/data/open-flow`. Restore the backup and the matching image together if a migration needs to be rolled back. When retiring the instance, remove retained volumes and backups through the cluster's authorized storage process.
