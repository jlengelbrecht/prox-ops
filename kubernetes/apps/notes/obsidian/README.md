# Obsidian

A persistent Obsidian desktop (LinuxServer image) on the retained 10Gi Ceph `obsidian-config` claim, with Obsidian Sync running inside the app. The desktop is at `https://obsidian.homelab0.org` behind Authentik (Admins only).

The same pod runs the Obsidian MCP gateway (`services/obsidian-mcp`) at `https://obsidian-mcp.homelab0.org/mcp`. It is internal-only.

## Connecting a coding agent

The endpoint uses streamable HTTP with a per-client bearer token. It does not redirect to a browser login. One endpoint serves every vault that is open in the desktop, and all four clients can use all of them. Call `list_vaults` to get each vault's `id`, then pass `vault` on every tool call.

| Client | Token variable in the pod | Example |
|---|---|---|
| Claude Code | `OBSIDIAN_MCP_TOKEN_CLAUDE` | `claude mcp add --transport http obsidian https://obsidian-mcp.homelab0.org/mcp --header "Authorization: Bearer $OBSIDIAN_MCP_TOKEN"` |
| Codex | `OBSIDIAN_MCP_TOKEN_CODEX` | `[mcp_servers.obsidian]` with `url = "https://obsidian-mcp.homelab0.org/mcp"` and `bearer_token_env_var = "OBSIDIAN_MCP_TOKEN"` |
| OpenCode | `OBSIDIAN_MCP_TOKEN_OPENCODE` | a `remote` MCP entry with the URL and an `Authorization` header |
| Antigravity | `OBSIDIAN_MCP_TOKEN_ANTIGRAVITY` | an HTTP MCP server entry with the URL and an `Authorization` header |

Each token is a field of the 1Password item `obsidian-mcp-secret`. Keep a client's token in that machine's own secret store or environment. Never put it in a repository, a shell history or a chat. To rotate one token, change only that field. Within an hour the cluster picks it up and Reloader restarts the pod so the gateway picks up the new value.

Client machines need neither the Obsidian app nor SSH.

## Tools

- **Vaults:** `list_vaults` (open vaults with their ids), `list_all_vaults` (every vault the desktop knows, open or closed), `open_vault`, `create_vault`. A new vault opens in its own window and appears in `list_vaults` within a few seconds. Connecting it to Obsidian Sync is a one-time step in the desktop.
- **Notes:** `list_entries` (direct children of a folder), `read_note`, `read_note_with_images` (text plus embedded images in reading order, 10 per page), `search_notes`, `create_note` (creates missing folders), `append_note` (requires the current `revision`), `mutation_receipt` (reconciles a create or append whose response was lost), `read_embedded_image` (local raster images only).
- **Diagnostics:** `read_logs` (errors and warnings from a vault's desktop window), `list_plugins`, `search_plugins` and `plugin_package` (community plugin directory and exact release hashes), `read_settings` (setting files and plugin `data.json`; credential-looking values are redacted on a best-effort basis).
- **Organizing:** `create_folder`, `move` (moves or renames a note, attachment or folder; Obsidian rewrites links to it, as it does when you move a file in the app).
- **Needs your approval:** `replace_note`, `trash_note`, `trash_folder`, `plugin_install` (only the exact bytes you approved), `plugin_enable`, `plugin_disable`, `plugin_uninstall` and `set_setting` (one top-level key in `app`, `appearance` or a plugin's settings), through `prepare_action` and `commit_action`. The agent gets a link on `https://obsidian.homelab0.org/owner/...`. Open it while signed in to the desktop, check the exact change (replacements show a full diff), and approve. The approval lasts ten minutes. Trashed items go to that vault's `.trash` folder and can be restored from there.

## How it works

- **Everything goes through the app.** A private plugin (`obsidian-private-bridge`) runs in every vault window and performs reads and writes through Obsidian's own API, so Sync sees normal edits. When a vault window opens, the plugin registers itself under `/run/obsidian-bridge/<vault id>/` with a fresh credential. It deregisters when the window closes. The gateway mounts no vault content and talks to each plugin over a per-vault abstract Unix socket.
- **Bootstrap.** The `prepare-mcp-runtime` init container creates the private runtime directory. It installs the bundled plugin into every vault listed in the desktop's `obsidian.json` that already has Obsidian settings, and it never creates or initializes a vault itself. Vaults created through `create_vault` get the plugin from the window that created them. If an older copy of the plugin is installed (exactly its two files), bootstrap replaces it with the image's copy. Anything else in that directory, such as extra files, nested directories or symlinks, stops startup for review. Other plugins, Sync and Hindsight settings are left alone.
- **Network.** Cilium admits port 8000 only from the internal Envoy gateway. The policy applies to the whole pod, not to each container, so the gateway shares the desktop's egress (DNS, Obsidian Sync, GitHub, the internal gateway) plus the Authentik server on port 9000, which it uses for owner checks.

## Adding a vault

Create it in the desktop, or have an agent call `create_vault`. Either way it appears in `list_vaults` once its window is open, and no change in this repository is needed.

## Updating the gateway

Renovate tracks `ghcr.io/jlengelbrecht/obsidian-mcp` by digest. When a new image ships different plugin bytes, the next pod start refreshes the installed plugin, and the init log records it.
