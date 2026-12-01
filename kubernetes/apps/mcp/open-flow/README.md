# Open Flow approval pilot

Open [Open Flow](https://open-flow.homelab0.org), sign in through Authentik, then enter the operator token from the `open-flow-secrets` item in Automation. The operator token can manage workflows and decide approvals. Keep it with human operators.

Create a draft with a Start node, an Approval node, and a Connector Action on its approved branch. The `open-flow-1password` item in Automation supplies the dedicated Open Connector token. It grants `hackernews.get_top_stories` and allows `one_password.list_vaults` on the existing `homelab-ai-access` and `lumose-develop` connections. For a 1Password smoke test, filter `List Vaults` to a nonexistent vault name. Confirm the run waits before approval, then check that the approved run history contains zero vault records. Agent MCP, bearer-token API calls, provider callbacks, webhook triggers, and approval links delivered outside Workbench are disabled for this rollout.

The retained Ceph volume stores SQLite and workflow run history. Use non-confidential workflow inputs and outputs until volume and backup encryption are qualified. Keep provider credentials in Open Connector and deployment secrets in 1Password. Open Flow can persist Variables and dashboard-configured credentials as plaintext in SQLite.

Renovate opens PRs for stable image tags and digest changes. Before merging any image change, check the upstream release, stop writes, and take a restricted, quiesced backup of `/data/open-flow`. Restore the backup and the matching image together if a migration needs to be rolled back. When retiring the instance, remove retained volumes and backups through the cluster's authorized storage process.
