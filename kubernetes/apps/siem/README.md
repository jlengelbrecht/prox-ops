# Wazuh pilot

Flux reconciles one manager with Filebeat, one indexer and one dashboard in a
single StatefulSet pod. This is a private commissioning environment. There is
no live audit exporter, remote enrollment, public route or active response.
Alloy continues to send the full sanitized audit stream to Loki. Existing
runtime monitoring and Prometheus alerts remain independent of this pod.
They share Kubernetes and storage failure modes with Wazuh.

## Operating limits

- Reserve 1.75 CPU and 3.5 GiB on one worker, with memory limits totaling
  7.5 GiB. Check scheduling headroom and Ceph health before rollout. The
  index and manager request 50 GiB and 10 GiB of RWO block storage.
  These are pilot allocations. Daily index growth and snapshot size must
  be measured before agreeing a retention window.
- Baseline admission allows the manager to start as root, change identity
  and chroot. The init container, indexer and dashboard run as UID 1000. No host namespaces,
  host mounts, privileged sysctls, Kubernetes API token or cluster RBAC.
  The single-node indexer disables mmap. The three containers share one
  network trust boundary. The default deny policy blocks pod ingress and
  egress. Only the internal Envoy proxy may reach the dashboard on TCP
  5601. Manager API and indexer listeners stay on loopback.
- The manager accepts the sanitized audit schema from a local JSON lines
  file. Rule 100101 flags 401 and 403 responses. Rule 100102 flags accepted
  ClusterRoleBinding mutation requests, including possible dry runs. A
  successful response alone cannot establish a persisted change. Neither
  rule identifies a person or triggers containment.
- Filebeat loads templates and pipelines and writes alert indices. The
  manager's inventory connector is disabled. Wazuh 4.14.11 still starts
  its inventory harvester. The unused TLS endpoint on loopback port 1
  prevents it from contacting the indexer. Keep that port unused. Expect
  inventory initialization warnings until inventory is configured.
  Filebeat resolves its own password at runtime. Avoid the image's
  INDEXER_PASSWORD variable, which also populates the manager keystore.
  Validate alert delivery independently. Investigate any Filebeat output
  errors or non-TLS traffic. Check counts only, since transport errors
  can contain sensitive request data.
- Review the [upstream deployment](https://documentation.wazuh.com/current/deployment-options/deploying-with-kubernetes/kubernetes-deployment.html)
  and [single-node settings](https://github.com/wazuh/wazuh-docker/tree/v4.14.11/single-node)
  together when updating the three image digests.

## Dashboard access

Open **Monitoring → Wazuh** on Homepage or use [the internal dashboard](https://wazuh.homelab0.org).
Sign in with an account in `authentik Admins`, then choose **Sign in with
Authentik**. The gateway still enforces forward auth. The separate SAML
application requires the same group and agent exclusion. It signs an
`ak-<user ID>` subject and only the `wazuh-sso-operators` backend role.
This grants OpenSearch `all_access` and Wazuh manager `administrator`.
Group removal prevents fresh grants. Revoke active sessions separately
for immediate offboarding. No automatic analyst or agent grant exists.

Use local username `admin` with the Automation vault item
`wazuh-core-bootstrap` for recovery. It works behind the gateway when
SAML is unavailable. If Authentik itself is unavailable, use the authorized
port forward below. The gateway rejects Authorization headers, routes the
outpost callback only to Authentik and verifies dashboard TLS. Only the
exact SAML assertion consumer path skips the dashboard XSRF check.

The separate `wazuh-dashboard` Flux Kustomization waits for Authentik and
the Wazuh core. To withdraw browser access remove that Kustomization
from `siem/kustomization.yaml` through Git. The core and its default
deny policy stay in place. Check the internal DNS record separately.

After rollout check that internal DNS follows `internal.homelab0.org`.
If an unmanaged record already exists, reconcile only the Wazuh name
with the internal DNS owner. Verify a signed-out browser starts Authentik
login, an unauthorized account is denied and an admin still sees the
login selector. Verify SAML reaches Wazuh with the named subject, confirm
manager and indexer administrator access and test local login in a separate
browser session. Never publish the route through the external gateway.

## Verification

From the repo root with Kustomize, rootless Podman, Python 3.10+ and PyYAML,
run `python3 -m unittest discover -s tests/wazuh`. This uses the manager's offline
rule engine and synthetic input. Check the deployed resources separately.

```sh
flux get kustomization wazuh -n flux-system
flux get kustomization wazuh-dashboard -n flux-system
kubectl -n siem get certificates,externalsecrets,pvc
kubectl -n siem rollout status statefulset/wazuh-core --timeout=15m
kubectl -n siem exec wazuh-core-0 -c manager -- filebeat test output
```

Expect a completed security-sync init container, three ready containers,
five issued certificates, three synced ExternalSecrets, two active bound
claims and a verified TLS handshake. For an
approved end-to-end test, append a single synthetic line in the manager.

```sh
kubectl -n siem exec -i wazuh-core-0 -c manager -- sh -c 'cat >> /var/ossec/logs/kubernetes-audit.json' <<'JSON'
{"actor":"synthetic","apiGroup":"","auditID":"00000000-0000-4000-8000-000000000001","code":"403","namespace":"fixture","resource":"pods","stage":"ResponseComplete","subresource":"","verb":"get"}
JSON
```

Check for one new rule 100101 alert with that audit ID in the test window,
including in the index. No real permission change is necessary.

For local diagnostics use an authorized session and `kubectl -n siem port-forward pod/wazuh-core-0 5601:5601`
for the dashboard at `https://127.0.0.1:5601`. Verify the dashboard with the
public CA certificate in a dedicated trust store. Keep the CA private key
inside the cluster. Use the vault password only for recovery and verification. Never print Secret contents in
logs or attach them to issues. Give analysts named read-only access before
onboarding them.

## Lifecycle and recovery

External Secrets creates the immutable wazuh-core-bootstrap Secret once.
Recreating the ExternalSecret preserves existing Secret data. Only the
hashes are mounted in the indexer. Its security index persists accounts
across restarts. Editing the seed file or regenerating the Secret will
not rotate those accounts.

### Local administrator and SAML reconciliation

Change only the `password` field in Automation / `wazuh-core-bootstrap`.
Use 32 random alphanumeric characters. The sync accepts 24–72 printable
ASCII characters without spaces and permits symbols. This local account
uses bcrypt. The separate manager API credential retains its own rules.
The original Kubernetes bootstrap Secret's `admin` value is a seed only.

External Secrets checks the password and public Authentik metadata every
15 minutes. Changes restart this single pod, briefly interrupting access
and Filebeat. The dedicated IdP signing key stays in security. Check the
`authentik-wazuh-signing` Certificate and worker blueprint on renewal.
Allow for propagation before testing. A stale descriptor can temporarily
break SSO while the local login continues to work.

Before serving traffic, the init container runs the pinned indexer on
loopback against the retained index, trusts a separate client identity
and backs up the current security documents to private temporary storage.
It updates changed documents only, preserving unrelated accounts, roles
and the exchange key. It checks the new login over verified TLS, then
stops the private process. The serving indexer has no sync admin DN,
client key or plaintext password. The manager startup hook binds the
exact backend role via its local API. A conflicting rule blocks startup.

Check ExternalSecret conditions and the init container's last completed
step without dumping data. For a bad vault update, restore its previous
field version and let reconciliation run again. For a failed rollout,
repair the configuration and replace the failed pod after the template
is corrected. A Git revert alone does not revert the persisted security
index. Keep the descriptor mounted until the SAML domain has been removed
using the maintenance process below. To retire SSO, disable the IdP grant,
revoke sessions, remove the manager rule and indexer mapping, restore
basic challenge and verify local login before removing the SAML files.

### Pilot replacement

The first replacement uses a new StatefulSet name, Secret names and issuing
CA. The claim templates create `state-wazuh-core-0` and `index-wazuh-core-0`.
The retired manager queue includes an old keystore. Keep both original
claims offline and preserve the original orphaned Secret for investigation.
Never mount them into the new pod or restore the old security index over
the new one. Check the pod volume references and both claim identities
before commissioning. If the replacement fails, stop the new workload
through Flux and repair it in place. Do not roll back to the retired pod.

### Manual indexer service account maintenance

Use the bundled [securityadmin.sh](https://docs.opensearch.org/latest/security/configuration/security-admin/)
during an approved maintenance window. Expect a brief interruption to
Filebeat and dashboard access. Rehearse on an isolated restore first.

1. Stage a separately named immutable Secret. Keep the current Secret,
   PVCs and client references intact. Preserve the manager API password
   for this operation. Its rotation is separate from indexer passwords.
2. The serving indexer has no admin DN. A temporary reviewed Flux
   change must authorize the exact DN of a dedicated short-lived client
   certificate under `plugins.security.authcz.admin_dn` and restart the
   indexer. Use the trusted CA, a separate key and a protected maintenance
   session. Never use the node certificate. Stop if the admin identity
   cannot be verified.
3. Use `securityadmin.sh -backup` against `127.0.0.1:9200` with cluster
   name `wazuh` and verified TLS (`-cacert`, `-cert`, `-key`). Protect the
   backup outside the pod. Start with its current internal user database.
   Replace only the intended bcrypt hashes for `shipper`, `kibanaserver`
   (Secret key `dashboard`). Leave `admin` under vault control. Keep every other
   user, role mapping and reserved flag. Do not commit hashes or passwords.
4. With the same connection settings apply just that database using
   `securityadmin.sh -f <updated-internal-users.yml> -t internalusers`.
   This replaces the complete internal users document. Verify each new
   login and expected roles via `GET /_plugins/_security/authinfo` over
   verified HTTPS **before** switching any client references.
5. Switch the Secret references in Flux, including the bootstrap hashes.
   Verify manager API access, Filebeat output, dashboard login and a new
   indexed test alert. If verification fails, restore the backed-up users
   with the same single-document command and revert the references.
6. Remove the temporary admin DN and key material, restart the indexer
   and verify readiness again. Retire old credentials only after success.

### Certificates and rollback

Reloader watches the three serving certificates. The init-only client
certificate renews independently without forcing a restart.
Reissue all leaves together during a CA rollover and verify all three probes.

Set replicas to zero through Flux to stop the pilot. The namespace is protected
from pruning. Keep both PVCs and the orphaned bootstrap Secret together.
If the Secret disappears, suspend reconciliation and restore the matching
credentials before restarting. Do not delete or recreate the security index
to recover access.

Before live forwarding, test an encrypted off-cluster backup and isolated
restore of both volumes, credentials and PKI. Set retention and disk alerts,
verify the access model and provide an independent outage signal. Then
allow only a filtered, authenticated source with a bounded queue, duplicate
handling, replay limits and source freshness monitoring. Keep unfiltered
events, request bodies and credentials out of the SIEM.
