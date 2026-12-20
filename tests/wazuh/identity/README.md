# INF-01 · Identity and administrative access

This is an offline draft. Only synthetic inputs are used. No access grants,
new collectors, secret mounts, network calls, notification routes or
production rules are part of this exercise.

## Source map

| Source | Evidence in Git and upstream | Proposed signal | Gap before enablement |
| --- | --- | --- | --- |
| Authentik | [Deployment](../../../kubernetes/apps/security/authentik/app/helmrelease.yaml), [event actions](https://docs.goauthentik.io/sys-mgmt/events/event-actions/), [log forwarding](https://docs.goauthentik.io/sys-mgmt/events/) | Start with login, login_failed and logout. Forward outcomes only. | Check server and worker coverage, unique event keys and the presence of a verified subject. An attempted username cannot establish an actor. Logout cannot establish revocation. |
| Warpgate | [Deployment](../../../kubernetes/apps/access/warpgate/app/helmrelease.yaml), [Alloy](../../../kubernetes/apps/observability/loki/app/alloy-helmrelease.yaml) | Requested, approved, denied, session started, session ended and explicit revocation are separate facts. | The Alloy counter tracks pending approvals. Confirm whether each transition carries a safe, non-bearer audit reference. Establish whose identity is represented. Exclude recordings and commands. |
| OpenBao | [Declared stdout audit device](../../../kubernetes/apps/openbao/openbao/app/helmrelease.yaml), [audit behavior](https://openbao.org/docs/audit/) | Classify allowlisted administrative operations at source, match request and response, emit one outcome. | Verify both halves and explicit success or denial. The existing PAM counter lacks this information. Never copy paths, request or response bodies, token accessors or upstream digests. Leave the audit device alone. |
| Open Connector | [Runtime](../../../kubernetes/apps/mcp/open-connector/app/deployment.yaml) and [approval relay](../../../kubernetes/apps/mcp/open-flow-approval/app/relay.py) | Track grants, expiry and explicit revocation separately from tool use. | Relay diagnostics suppress repeats for 60 seconds. They cannot serve as a decision ledger. Require an authoritative lifecycle stream without receipt tokens, votes, message contents or direct store access. |
| 1Password Connect | [Deployment](../../../kubernetes/apps/external-secrets/1password-connect/app/helmrelease.yaml), [API activity](https://developer.1password.com/docs/connect/api-reference/) | Consider coarse failed service access and configuration changes. | Verify audit visibility per replica, pagination, scope and retention. Do not grant vault access to a collector. Leave disabled if least privilege cannot be established. |

## Synthetic handoff

Run `python3 -B tests/wazuh/identity/test_contract.py`. The test models
a **normalized** adapter boundary. Its UUIDs are invented non-secret audit
references, never live session IDs. Action names beyond the three Authentik
events are illustrative. Confirm each source's format before writing any
adapter. Test keys are ephemeral. Production would require a separate
managed pseudonymization key and a rotation plan. Never reuse credentials.
Reject unexpected fields before projection. Keep raw inputs, rejected
values, network addresses and identity attributes out of errors and logs.

Investigators pivot by source and pseudonymous event reference. For an
elevation, follow the same change reference through approval, use, end and
revocation. A lifecycle can involve different actors. Missing transitions
stay unknown. Source-scoped actor references cannot connect unrelated
systems. A cross-source actor pivot requires a separately verified mapping.
Time proximity alone is insufficient.

Compare a successful reader heartbeat with independent source, rejection
and indexed counts for a **closed** replay window. Account for retries by
unique reference. Silence alone is normal. Production needs authenticated
watermarks, bounded late arrival, measured thresholds and outage recovery
tests. The offline examples use five minutes only as a test threshold.

## Next decision

First verify aggregate event shape and coverage for Authentik and Warpgate
under separate approval. Confirm OPS-08 independent recovery or obtain a
scoped exception before forwarding live data. An offline pass cannot close
INF-01. Require a reviewed rollout, observable loss detection, tested
rollback and explicit approval for any real notifications.
