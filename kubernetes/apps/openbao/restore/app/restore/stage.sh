#!/bin/sh
set -eu
set -o pipefail
umask 077
exec 2>/dev/null
test "$(stat -c %s /input/backup.snap)" = "$EXPECTED_BYTES"
cp /input/backup.snap /snapshot/backup.snap
cd /snapshot
test "$(stat -c %s backup.snap)" = "$EXPECTED_BYTES"
# Stream only the known members. Never extract paths or run checksum
# verification against filenames supplied by an archive.
test "$(tar -tzf backup.snap | sort)" = "$(printf '%s\n' SHA256SUMS SHA256SUMS.sealed meta.json state.bin | sort)"
for file in meta.json state.bin; do
    actual=$(tar -xOzf backup.snap "$file" | sha256sum | cut -d' ' -f1)
    expected=$(tar -xOzf backup.snap SHA256SUMS | awk -v file="$file" '$2 == file {print $1}')
    test "$actual" = "$expected"
done
test "$(tar -xOzf backup.snap SHA256SUMS.sealed | wc -c)" -gt 0
echo 'snapshot checksums passed'
