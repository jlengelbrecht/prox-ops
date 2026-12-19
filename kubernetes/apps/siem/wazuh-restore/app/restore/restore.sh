#!/bin/sh
set -eu
umask 077
trap 'echo "read-only restore failed" >&2' EXIT
latest() {
    restic --no-lock --no-cache snapshots --host volsync --latest 1 --json
}
latest > "/meta/$1" 2>/dev/null
restic --no-lock --no-cache restore latest --host volsync --target /data/restore --verify >/dev/null 2>&1
latest > /tmp/after 2>/dev/null
cmp -s "/meta/$1" /tmp/after
trap - EXIT
echo "read-only restore verified"
