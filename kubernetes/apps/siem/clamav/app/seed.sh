#!/bin/sh
# Preserve any existing cache. Never overlay downloaded databases on restart.
set -eu
cd /cache
for name in main daily bytecode; do
  if [ ! -s "$name.cvd" ] && [ ! -s "$name.cld" ]; then
    for sig in /var/lib/clamav/"$name"-*.cvd.sign; do
      cp "$sig" .
    done
    cp "/var/lib/clamav/$name.cvd" ".$name.cvd.tmp"
    mv ".$name.cvd.tmp" "$name.cvd"
  fi
done
