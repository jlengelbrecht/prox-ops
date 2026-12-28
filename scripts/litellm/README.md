# LiteLLM subscription logins

The shared Codex and Grok credentials live in separate directories on the
`litellm-data` PVC. The proxy refreshes them when requests need a new access
token. The access-token expiry indicates when refresh is due. Providers can
revoke a session before that time.

## Initial setup

Deploy the LiteLLM and Prometheus manifests through Flux. The workstation
commands use the selected kubectl context in namespace `ai`. The operator
needs to read the Deployment and CronJobs, create and delete Jobs, and read
Pod logs. The Codex reconnect also needs to run a command in the LiteLLM pod.
The Grok reconnect instead needs to create and delete a temporary Secret,
patch the LiteLLM Deployment, and watch its rollout.

Warpgate's `k8s-admin` target covers status and the Codex reconnect. Approve
the session in Warpgate when the command starts. That target can't create
Secrets, so the Grok reconnect needs other admin access.

External Secrets Operator syncs the following 1Password Automation items
into Secrets of the same names in `ai`. Each probe uses a dedicated scoped
virtual key.

| Secret | Keys |
|---|---|
| `litellm-subscription-probe-codex` | `gateway-key` is a virtual key restricted to `chatgpt-gpt-6-luna`. |
| `litellm-subscription-probe-grok` | `gateway-key` is a virtual key with the exact `project-grok-native` grant. Its alias and internal owner ID are both `litellm-subscription-probe-grok`. |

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

Run one reconnect at a time and use the account intended for the shared
route.

### Codex

```sh
python3 scripts/litellm/subscription_auth.py --context NAME reconnect codex
```

The sign-in runs inside the LiteLLM pod. Enter the displayed device code on
the ChatGPT sign-in page within 15 minutes. The new login replaces
`auth.json` only once it is complete, and the tokens never leave the volume.
The proxy rereads the file on each request, so it doesn't restart. A refresh
of the old login could still be running, so the command waits 35 seconds and
puts the new login back if it was overwritten. It then reruns the model probe.

If interrupted, check status first. A sign-in already waiting in the pod can
still finish until its code expires.

### Grok

The Grok sign-in returns to a loopback address, so it runs on the
workstation. Use a local Python 3.10–3.15 environment with the same LiteLLM
version as the proxy base.

```sh
python3 -m venv "$HOME/.local/share/litellm-subscriptions"
"$HOME/.local/share/litellm-subscriptions/bin/python" -m pip install 'litellm==1.111.1'
"$HOME/.local/share/litellm-subscriptions/bin/python" scripts/litellm/subscription_auth.py reconnect grok
```

Open the printed xAI URL in a browser on the workstation running the command.
The browser returns to a temporary loopback callback on that workstation.

The command creates a short-lived, network-isolated Job and transfers the
fresh credential through a temporary Kubernetes Secret. The Job stages it
on the PVC. A Deployment annotation selects that renewal for activation by
the init container on the next proxy start. Expect a brief outage during
that restart. The init container replaces the active file atomically before
the proxy begins making requests. The command confirms activation and
reruns the model probe.

If interrupted after staging, check status first. A fresh reconnect can
supersede a staged credential. Staging older than one hour is rejected at
activation. A Job left by a terminated client expires after 20 minutes.
Its temporary Secret is owned by that Job.

When changing the proxy image or token directories, review the matching probe
runtime, both helpers, and their contract tests in the same change.
