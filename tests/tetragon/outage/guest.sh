#!/bin/sh
# PID 1 inside the disposable initramfs. Never start an agent on the host.
set -eu
[ "$$" = 1 ] && [ -f /krt05-vm ] || exit 1
export PATH=/bin:/usr/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mount -t tracefs tracefs /sys/kernel/tracing
mount -t debugfs debugfs /sys/kernel/debug
mount -t bpf bpf /sys/fs/bpf
mount -t cgroup2 none /sys/fs/cgroup
ip link set lo up
[ "$(ls /sys/class/net)" = lo ]
echo ok >/tmp/krt05-sentinel
echo ok >/tmp/krt05-control
echo "127.0.0.1 localhost" >/etc/hosts
hostname lab
tetragon --enable-k8s-api=false --server-address=127.0.0.1:54321 \
    --metrics-server=127.0.0.1:2112 >/tmp/agent 2>&1 &
pid=$!
tp() { tetra --server-address 127.0.0.1:54321 tracingpolicy "$@"; }
guard=krt05-openat
if [ -f /observer.yaml ]; then
    guard=sonarr-xmrig
    for file in xmrig xmrig-helper notxmrig; do
        ln /bin/busybox "/tmp/$file"
    done
fi
count() {
    wget -qO- http://127.0.0.1:2112/metrics > /tmp/metrics
    awk -v policy="${2:-$guard}" -v action="$1" '/^tetragon_tracingpolicy_selector_actions_total\{/ &&
        index($0,"policy=\"" policy "\"") && index($0,"action=\"" action "\"") {n+=$NF}
        END {print n+0}' /tmp/metrics
}
for i in $(seq 1 30); do
    kill -0 "$pid"
    if tp list >/dev/null 2>&1; then break; fi
    sleep 1
done
if [ -f /socket-test.sh ]; then
    . /socket-test.sh
    exit 1
fi
if [ -f /observer.yaml ]; then tp add /observer.yaml; fi
if [ -f /pilot.yaml ]; then
    guard=media-xmrig
    tp add /pilot.yaml
fi
tp add /observe.yaml
/probe allow
/control allow
[ "$(count monitor_notify_enforcer)" = 3 ]
[ "$(count notify_enforcer)" = 0 ]
echo LAB monitor
if [ -f /pilot.yaml ]; then /pilot deny; fi
if [ -f /observer.yaml ]; then echo "LAB observed $(count post detect-cryptominers)"; fi
tp set-mode "$guard" enforce
/probe deny
/control allow
[ "$(count notify_enforcer)" = 3 ]
echo LAB enforced
if [ -f /observer.yaml ]; then
    echo "LAB observed $(count post detect-cryptominers)"
    status=0
    /probe literal || status=$?
    case $status in
        0) echo "SAMPLE literal allowed" ;;
        42) echo "SAMPLE literal denied" ;;
        *) exit 1 ;;
    esac
fi
if [ -f /pilot.yaml ]; then
    /pilot deny
    tp set-mode "$guard" monitor
    /probe allow
    /pilot deny
fi
tp delete "$guard"
if [ -f /pilot.yaml ]; then /pilot deny; fi
/probe allow
/control allow
[ "$(count notify_enforcer)" = 0 ]
echo LAB recovered
poweroff -f
