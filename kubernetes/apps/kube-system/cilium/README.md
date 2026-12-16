# Hubble mutual TLS

On a new cluster the bootstrap Helmfile installs Cilium before cert-manager.
Its Helm-generated credentials are temporary. Do not rerun bootstrap on
an existing cluster to rotate them. Helm reuses existing leaf credentials.

Flux waits for the cert-manager operator and the namespaced `hubble-pki`
issuers before applying the Cilium release. The chart creates Certificates
for `hubble-server-certs` and `hubble-relay-client-certs` with the existing
Secret names. During migration Helm removes the previous Secrets, including
the old `cilium-ca`. Expect a gap in flow visibility until cert-manager has
issued both leaves and the mounted files have refreshed. Check any other
consumers of the old CA before enabling ClusterMesh.

cert-manager renews each 90-day leaf after about 60 days with a new key.
The private CA renews one year before its ten-year expiry, retaining its
signing key so the overlapping chains remain compatible. A compromised CA
needs a coordinated key and trust change. Hubble and Relay reload mounted
credentials without restarting the CNI.

## Verify after rollout

1. Check the `hubble-pki` and `cilium` Flux Kustomizations and the Cilium
   HelmRelease in kube-system. Expect Ready on both Issuers and all three
   Certificates. Verify future `status.notAfter` and `status.renewalTime`
   values. No Secret data is needed.
2. In Hubble check a fresh flow and compare the connected peers with the
   online nodes. Check new Relay errors for TLS failures. A Ready relay pod
   alone does not demonstrate working peer connections.
3. Check the `hubble-certificates` PodMonitor and three distinct expiration
   metrics in Prometheus. Missing metrics for 30 minutes or expiry within
   14 days should trigger an alert. Inspect CertificateRequests and issuer
   health before retrying issuance. Keep mutual TLS enabled.

If issuance fails, fix the issuer or certificate configuration in Git.
A blind Helm rollback can restore expired credentials or fail on Secret
ownership. Avoid deleting the CA or restarting the networking DaemonSet.

## Local alert tests

From the repository root with yq v4 and promtool installed, run

```sh
work=$(mktemp -d)
yq 'select(.kind == "PrometheusRule") | .spec' kubernetes/apps/kube-system/cilium/app/hubble-monitoring.yaml > "$work/rules.yaml"
cp tests/hubble/alerts.test.yaml "$work/"
(cd "$work" && promtool test rules alerts.test.yaml)
```

See [Cilium TLS configuration](https://docs.cilium.io/en/stable/observability/hubble/configuration/tls/)
and [cert-manager CA operations](https://cert-manager.io/docs/configuration/ca/).
