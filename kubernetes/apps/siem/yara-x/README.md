# SEC-07 · Offline YARA-X inspection worker

Synthetic pilot in the restricted malware-scanning namespace. No live consumer, public endpoint, importer, Wazuh action or scheduled scan. ClamAV remains a separate Deployment with a private Unix socket. The worker has no access to it. No live media or NAS volumes are mounted.

## Deployment and trust

- Flux waits for the existing ClamAV namespace and default deny. Only the short-lived setup Job has egress, limited to exact DNS names and TCP 443 to DNS-derived addresses for GitHub releases. Shared IPs can serve other names. Keep certificate verification, the redirect allowlist and pinned archive hashes. Only public software and rules enter the separate 256 MiB CephFS cache.
- The offline init container independently verifies both archives, extracts just the Linux amd64 CLI and rebuilds the fixed selection. The final digest locks the twelve community rules, upstream notices and nine local media indicators together. Never automatically load a new rule feed. The cache is mounted read-only during installation and absent from the scanner. The engine and rules live on a private read-only mount during scans.
- The [offline inspection worker](../inspection/README.md) consumes synthetic submissions after receiving their ClamAV receipts. No standing producer or release action exists. Its readiness probe runs both positive and negative controls. It requests 100m CPU, 256 MiB RAM and 512 MiB ephemeral storage. Limits are two cores, 2 GiB RAM and 4 GiB ephemeral storage. Run one synthetic job at a time. Large inputs can cause node disk pressure. Check free space first. Short reads, timeouts, unexpected diagnostics, skip results and absent completion evidence are incomplete.

## Validation

Run the following **inside the scanner container** in an approved recorded session. Use only synthetic data. A caller must bound total time including input transfer, require the expected exit status and parse the matching JSON result. Treat lost output or process termination as incomplete. No-hit is advisory. Neither no-hit nor readiness can clear missing ClamAV coverage or media validation.

```sh
/engine/yr --version
python3 -IB /config/scan.py --self-test
digest=$(printf '%s' 'synthetic media control' | sha256sum | cut -d' ' -f1)
printf '%s' 'synthetic media control' | python3 -IB /config/scan.py "$digest"
```

Use a separate synthetic fixture with a PDF header to require review. Supply a wrong receipt to require incomplete. The CLI accepts a SHA-256 argument and reads only stdin, capped at 3 GiB. Exit codes are 0 for no-hit, 1 for review and 2 for an incomplete scan. Above 256 MiB the current ClamAV profile cannot cover the stream. Hold these jobs even with a successful YARA-X pass. This worker does not implement any release decision.

## Updates and rollback

Renovate tracks the stock Python images and the official VirusTotal/yara-x GitHub release attachment. Review the archive digest and rerun controls before merging. The release test uses the same Renovate module as scripts/test_spektr_renovate.py. For a rule update review provenance, licenses and the exact selection from YARA Forge Core separately. Compare the resulting pack with the offline pilot, review the digest change and run all positive controls before merging. Never substitute the entire feed for a failed selection.

The hashed ConfigMap rolls the worker and replaces the immutable setup Job through a resource-specific Flux force annotation. Failed downloads leave a failed Job. Diagnose connectivity and pins before recreating it through an approved repair. If the worker cannot initialize, inspect the Job, cache and init status. Roll back by reverting this change through review. Flux will remove the dedicated disposable cache and worker resources. Verify ClamAV remains Ready and its signature claim and network controls are intact.
