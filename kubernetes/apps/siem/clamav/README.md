# Standalone ClamAV · SEC-06

Flux manages one scanner in `malware-scanning`. There is no Service, route, shared media mount, download integration, deletion, quarantine or alert forwarding to Wazuh. A [private inspection sidecar](../inspection/README.md) automatically scans synthetic submissions on a separate read-only CephFS inbox. There is no standing producer. It can only receive local requests on its private Unix socket. Never publish clamd directly over TCP.

## Health and updates

- The pinned upstream image seeds missing databases on a dedicated 2 GiB Ceph RBD cache. FreshClam checks the official mirror 12 times per day with database tests enabled. The scanner mounts that cache read-only and checks it every three minutes. It pauses scanning during reload to bound memory. Recreate updates interrupt availability.
- Only the seed and updater can write the cache. The updater has no socket mount. Containers share a network namespace. Cilium allows DNS for the update TXT record and mirror, and TCP 443 to DNS-derived mirror addresses. Other hostnames may share those IPs. Keep TLS verification enabled. Do not attach personal data to this pod.
- Startup and liveness check the daemon. Readiness also requires a loaded daily database under 72 hours old, no more than five minutes in the future and a successful benign stream scan. Inspect `clamdscan --version` inside the clamd container and check FreshClam status after upgrades. A failed update can leave an older engine serving until the freshness threshold. Readiness is a health signal, not an authorization check.
- The existing Prometheus stack evaluates `ClamAVUnavailableOrStale` after 20 minutes with no available replica or missing deployment telemetry. Check the pod, storage, DNS and HTTPS before retrying. Preserve the cache on update failures to avoid repeat downloads. Do not force retries when the mirror rate-limits requests.

## Validation and limits

Use disposable fixtures only. Check for a clean stream, a standard harmless antivirus test detection, encrypted content and a read error. Verify the Unix socket mode is 0600, no TCP listener exists and the daily database is current. Check both container restart counts and memory after updates. Requests total 350m CPU and 2.5 GiB RAM during normal operation. Limits total 3 CPUs and 7 GiB RAM. Temporary extraction space is bounded.

The inspection profile caps streams and individual files at 256 MiB, aggregate inspection at 512 MiB, recursion at 12, files at 5,000 and scan time at 120 seconds. These conservative limits do not cover typical large media. Encrypted content and limit alerts require review. An OK response alone cannot certify full inspection. A future gate must hold unsupported, oversized, unreadable, incomplete, errored and timed-out inputs and independently check freshness. No gate is enabled here.

## Rollback

Revert the activation PR through review. Confirm the Deployment, update egress rule and alert rule disappear after Flux prunes the child Kustomization. The namespace, default deny and signature PVC are protected from pruning. The cache is reproducible and contains no user files. Retain it for retry. Deleting the PVC also deletes its backing volume and requires a separate decision.
