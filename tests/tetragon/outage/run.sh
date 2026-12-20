#!/usr/bin/env bash
# No disks, network cards, credentials, host BPF mounts or shared filesystems.
set -euo pipefail
: "${KERNEL:?Set KERNEL to a trusted x86_64 bzImage with tracing and BTF}"
: "${BUSYBOX:?Set BUSYBOX to a trusted static busybox}"
KERNEL=$(realpath "$KERNEL")
BUSYBOX=$(realpath "$BUSYBOX")
cd "$(dirname "$0")"
work=$(mktemp -d)
cid=
cleanup() {
    local status=$?
    if (( status != 0 )) && [[ -s $work/serial ]]; then
        # Keep only bounded, printable diagnostics from the disposable guest.
        tail -c 8192 "$work/serial" | LC_ALL=C tr -cd '[:print:]\n' >&2 || true
    fi
    if [[ -n $cid ]]; then docker rm -v "$cid" >/dev/null || true; fi
    rm -rf -- "$work" || true
    exit "$status"
}
trap cleanup EXIT
root=$work/root
mkdir -p "$root"/{bin,etc,proc,sys,run,tmp,dev,var/run,root,usr/bin,var/lib}
# cpio retains these modes. The guest reader drops to UID 65534.
# Keep the enclosing host directory private regardless of the caller's umask.
chmod 0755 "$root" "$root/tmp"
# Tetragon 1.8.0. Extract only the binaries and BPF objects. Never start this container.
cid=$(docker create --network none --entrypoint=/bin/true \
    quay.io/cilium/tetragon@sha256:5ed9088a1582131d71b06c98e0d549a37a71ae63ab13aabefc7a47553c822a9d)
docker cp "$cid:/usr/bin/tetra" "$root/usr/bin/"
docker cp "$cid:/usr/bin/tetragon" "$root/usr/bin/"
docker cp "$cid:/var/lib/tetragon" "$root/var/lib/"
install -m755 "$BUSYBOX" "$root/bin/busybox"
ln -s busybox "$root/bin/sh"
install -m755 guest.sh "$root/init"
touch "$root/krt05-vm"
case ${1:-} in
    --media-socket|--media-sonarr)
        kind=${1#--media-}
        "${PYTHON:-python3}" -IB ../media/render.py "$root" "$kind"
        if [[ $kind == socket ]]; then
            install -m644 ../socket/guest.sh "$root/socket-test.sh"
        fi
        reader=../$kind/reader.c
        ;;

    --socket)
        "${PYTHON:-python3}" -IB ../socket/render.py "$root"
        install -m644 ../socket/guest.sh "$root/socket-test.sh"
        reader=../socket/reader.c
        ;;
    --sonarr)
        "${PYTHON:-python3}" -IB ../sonarr/render.py "$root"
        reader=../sonarr/reader.c
        ;;
    "") cp policy.yaml "$root/observe.yaml"; reader=reader.c ;;
    *) exit 2 ;;
esac
cc -Wall -Wextra -Werror -static -O2 "$reader" -o "$root/probe"
cp "$root/probe" "$root/control"
if [[ -f $root/pilot.yaml ]]; then cp "$root/probe" "$root/pilot"; fi
(cd "$root" && find . -print0 | cpio --null -o -H newc --quiet) >"$work/initrd"
timeout 90 qemu-system-x86_64 -machine pc,accel=kvm -cpu host -m 2048 -smp 2 \
    -nic none -nodefaults -no-reboot -display none -serial stdio -monitor none \
    -kernel "$KERNEL" -initrd "$work/initrd" \
    -append 'console=ttyS0 quiet panic=1 rdinit=/init' >"$work/serial"
tr -d '\r' <"$work/serial" | grep '^LAB ' >"$work/result"
if [[ ${1:-} == --media-* ]]; then
    diff -u "../media/$kind.txt" "$work/result"
    cat "$work/result"
    exit 0
fi
if [[ ${1:-} == --socket ]]; then
    diff -u ../socket/expected.txt "$work/result"
    cat "$work/result"
    exit 0
fi
if [[ ${1:-} == --sonarr ]]; then
    diff -u ../sonarr/expected.txt "$work/result"
    cat "$work/result"
    tr -d '\r' <"$work/serial" | grep -E '^SAMPLE literal (allowed|denied)$'
    exit 0
fi
diff -u - "$work/result" <<'EXPECTED'
LAB allowed
LAB allowed
LAB monitor
LAB EACCES 1
LAB EACCES 2
LAB EACCES 3
LAB denied
LAB allowed
LAB enforced
LAB allowed
LAB allowed
LAB recovered
EXPECTED
cat "$work/result"
"${PYTHON:-python3}" -B replay.py "$work/result"
