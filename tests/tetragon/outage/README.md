# KRT-05 outage and notification rehearsal

Production keeps the two Post policies, the independent Prometheus alerts
and their existing destinations. This directory is **test-only**. Never
apply its VM policy to Kubernetes or run the guest init script on a host.
No production Wazuh account, token, outage or notification is needed.

## Repeat the drill

Use Linux x86-64 with KVM access, a trusted kernel with BTF, tracefs and
fmod_ret support, a static BusyBox, QEMU, GNU cpio, a static-capable C
compiler, Python with PyYAML, OpenSSL, Kustomize, promtool, Docker and
Podman. Cache the pinned images beforehand for fully offline execution.
From the repository root, provide paths to the two local artifacts.

```sh
KERNEL=/path/to/vmlinuz BUSYBOX=/path/to/busybox-static bash tests/tetragon/outage/run.sh
python3 -m unittest discover -s tests/wazuh -p test_krt.py
python3 -m unittest discover -s tests/wazuh -p test_pilot.py -k test_krt_policy_actions
```

The VM boots a temporary initramfs with two virtual CPUs, 2 GiB RAM,
loopback only, no disks and no shared folders. A stopped Docker container
supplies the agent binaries and BPF objects. Only the guest runs Tetragon.
The guest selector uses an exact executable path in place of Kubernetes
selectors. See the [prior one-worker drill](../admission.md#krt-05-isolated-enforcement-drill--19-december-2026-utc)
for real namespace, label and node scoping.

## Evidence from 19 December 2026 UTC

| Check | Observed result |
| --- | --- |
| Tetragon 1.8.0 on an isolated Linux 7.3.8 guest | The receiver port refused connections before and after every pair of reads. Three monitor actions allowed access. Three enforcement actions returned EACCES only for the selected binary and sentinel argument. Both control paths succeeded. |
| Reversal | Removing the policy restored all reads. The guest powered off. |
| Notification before Wazuh recovery | The three verified denials shared one alert fingerprint and produced one firing group on the local Discord sink. The manager started only after that group arrived. |
| Isolated Wazuh 4.14.11 replay | Test rule 100419 matched all three trials in wazuh-logtest. Allowed reads, monitor mode, an action without a confirmed denial and a different policy did not match. Submitting the same fingerprint after replay produced no second notification during the observation period. |
| Production rule fixtures | At minute four, two workload alerts, a delivery warning and a journal gap were firing. At minute six the two workload alerts remained and the feed warnings had cleared. |
| Alertmanager 0.30.0 | Repeating the two synthetic workload alerts gave one group with two members. A separate delivery group resolved independently. No Pushover group. The route tree came from Git with accelerated group timers and only loopback webhooks. |
| Production receiver code with a synthetic Loki window | Eight failed polls over four simulated minutes. After recovery the mTLS receiver committed three events. The overlapping retry wrote zero. A fresh receiver after 330 seconds saw no events. Check Loki for gaps beyond five minutes. |

The harness transfers fixed probe outcomes through the guest console.
It uses actual permission results because monitor and enforce can emit
the same action name. It injects test alerts into a local Alertmanager
and checks real Prometheus rules separately with promtool. It does not
measure provider delivery, indexing or long repeat intervals. Neither
KRT05SentinelDenied nor rule 100419 is installed in production. The
production reader accepts Post only. Any expansion requires a separate
review of the signal, scope, notification ownership and rollback.

## One-worker Kubernetes repeat on 19 December 2026 UTC

[Isolation and monitor](https://github.com/jlengelbrecht/prox-ops/pull/2451)
preceded the [three readers](https://github.com/jlengelbrecht/prox-ops/pull/2452).
Both Restricted namespaces denied ingress and egress. Only one worker
loaded the policy and the other 12 skipped it. All three readers started
at 20:06:55 UTC. The selected reader first matched 17.19 seconds later.
Its next matches followed the planned target offsets of 45, 60 and 90
seconds relative to the first match. Neither control reader matched.

[Temporary enforcement](https://github.com/jlengelbrecht/prox-ops/pull/2453)
returned EACCES on the selected scratch path. The reader checked that its
loopback receiver refused connections before and after each of the first
three denials. It then started the receiver with ephemeral mTLS credentials.
The readiness marker required acknowledgements of three new outcomes and
zero on retry. The receiver reused the production HTTP and mTLS handlers
with a test-only in-memory journal. A Prometheus scrape showed nine
enforcer actions with zero reported misses. Reads continued until reversal.

For the separate local correlation test we reconstructed the three fixed
trial records from the verified readiness condition. We exported no pod
logs. The local sink observed one firing group before the isolated manager
started. Its rule matched all three outcomes and rejected four controls.
Recovery produced no duplicate group in the accelerated test window.
Production Wazuh stayed online and did not receive these test verdicts.

[Policy removal](https://github.com/jlengelbrecht/prox-ops/pull/2454)
restored access. The same selected reader reopened the sentinel three
times and exited successfully at 20:24:28 UTC without a restart. Both
control readers stayed healthy. Loki recorded 64 masked matches across
both modes from the selected reader alone. The shared action name in
Loki cannot distinguish a successful monitor read from a denial.

[Cleanup](https://github.com/jlengelbrecht/prox-ops/pull/2455) restored
the pre-drill repository tree. Both namespaces were absent by 20:39 UTC.
All 13 agents reported six enabled policies each. No active test maps,
policy errors, export failures or firing Tetragon alerts remained. All
13 nodes exported events through Alloy. The nine Wazuh containers and
the separate KRT reader were Ready. Any wider denial policy requires a
separate scope review, operator approval and a tested reversal.
