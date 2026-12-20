# Sourced only by PID 1 in the networkless disposable guest.
set -eu
[ "$$" = 1 ] && [ -f /krt05-vm ] && [ -f /socket-test.sh ] || exit 1
guard=sonarr-runtime-socket
mkdir -p /run/containerd /var/run/containerd
chmod 0755 /var /var/run /run /run/containerd /var/run/containerd

trial() {
    # The mount namespace control uses the guest filesystem once.
    # Every other trial uses fresh disposable mounts.
    unshare "${3:--mn}" /bin/sh -ec '
        if [ "$1" != -n ]; then
            mount -t tmpfs tmpfs /run/containerd
            mount -t tmpfs tmpfs /var/run/containerd
            mount -t tmpfs tmpfs /tmp
        fi
        if [ "$1" != -m ]; then ip link set lo up; fi
        shift
        exec "$@"
    ' sh "${3:--mn}" "$1" "$2"
}

if [ -f /pilot.yaml ]; then
    guard=media-runtime-socket
    tp add /pilot.yaml
fi
tp add /observe.yaml
trial /probe allow
trial /control allow
[ "$(count monitor_override)" = 2 ]
[ "$(count override)" = 0 ]
echo LAB monitor
if [ -f /pilot.yaml ]; then trial /pilot deny; fi
tp set-mode "$guard" enforce
trial /probe deny
trial /control allow
# Exercise each host exclusion independently using the selected caller.
trial /probe allow -m
trial /probe allow -n
[ "$(count override)" = 2 ]
echo LAB enforced
if [ -f /pilot.yaml ]; then trial /pilot deny; fi
tp set-mode "$guard" monitor
trial /probe allow
echo LAB reverted
tp delete "$guard"
if [ -f /pilot.yaml ]; then trial /pilot deny; fi
trial /probe allow
[ "$(count override)" = 0 ]
echo LAB recovered
poweroff -f
