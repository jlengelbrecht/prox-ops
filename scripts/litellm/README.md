# LiteLLM subscription logins

The shared Codex and Grok credentials live in separate directories on the
`litellm-data` PVC. The proxy refreshes them when requests need a new access
token. The access-token expiry indicates when refresh is due. Providers can
revoke a session before that time.

## Initial setup

Deploy the LiteLLM and Prometheus manifests through Flux. The workstation
commands use the selected kubectl context in namespace `ai`. The operator
needs to read the Deployment and CronJobs, create and delete Jobs, and read
Pod logs. Reconnect also needs to create and delete a temporary Secret,
patch the LiteLLM Deployment, and watch its rollout.

External Secrets Operator syncs the following 1Password Automation items
into Secrets of the same names in `ai`. Each probe uses a dedicated scoped
virtual key.

| Secret | Keys |
|---|---|
| `litellm-subscription-probe-codex` | `gateway-key` is a virtual key restricted to `chatgpt-gpt-6-luna`. |
| `litellm-subscription-probe-grok` | `gateway-key` is an owner virtual key with the exact `project-grok-native` grant. `claude-bearer` supplies the raw bearer value required by the route's existing header guard, without the `Bearer ` prefix. |

In 1Password, edit the `litellm-subscription-probe-grok` item in the
Automation vault. Add a password field named `claude-bearer` and save it.
Use the Claude Code OAuth bearer expected by the route's header guard.
The Grok OAuth session is renewed separately through `reconnect grok`.
External Secrets Operator refreshes these Secrets every 15 minutes.

Each CronJob runs a small uncached model request every 30 minutes. Prometheus
warns after 75 minutes without success. Missing or invalid probe credentials
cause the same warning. The Job logs report the specific outcome, UTC check
timestamp, and access-token expiry using redacted fields.

## Check status or reconnect

```sh
python3 scripts/litellm/subscription_auth.py status codex
python3 scripts/litellm/subscription_auth.py status grok
```

For an explicit context, put `--context NAME` and, if needed,
`--kubeconfig PATH` before the command. Status runs a one-shot copy of the
scheduled check. `sign_in_required` indicates a missing credential or an
expired record without a refresh token. A Codex `refresh_failed` can also
come from a temporary provider or network failure. The Grok callback returns
a generic rejection, so an HTTP 401 can also indicate a probe-key or
identity-check problem.

For reconnect, use a local Python 3.10–3.15 environment with the same LiteLLM
version as the proxy base.

```sh
python3 -m venv "$HOME/.local/share/litellm-subscriptions"
"$HOME/.local/share/litellm-subscriptions/bin/python" -m pip install 'litellm==1.111.1'
"$HOME/.local/share/litellm-subscriptions/bin/python" scripts/litellm/subscription_auth.py reconnect codex
"$HOME/.local/share/litellm-subscriptions/bin/python" scripts/litellm/subscription_auth.py reconnect grok
```

Run one reconnect at a time. For Codex, enter the displayed device code on
the ChatGPT sign-in page. For Grok, open the printed xAI URL in a browser on
the workstation running the command. The browser returns to a temporary
loopback callback on that workstation. Use the account intended for the
shared route.

The command creates a short-lived, network-isolated Job and transfers the
fresh credential through a temporary Kubernetes Secret. The Job stages it
on the PVC. A Deployment annotation selects that renewal for activation by
the init container on the next proxy start. Expect a brief outage during
that restart. The init container replaces the active file atomically before
the proxy begins making requests. The command confirms activation and
reruns the model probe. No pod shell is needed.

If interrupted after staging, check status first. A fresh reconnect can
supersede a staged credential. Staging older than one hour is rejected at
activation. A Job left by a terminated client expires after 20 minutes.
Its temporary Secret is owned by that Job.

When changing the proxy image or token directories, review the matching probe
runtime, both helpers, and their contract tests in the same change.
