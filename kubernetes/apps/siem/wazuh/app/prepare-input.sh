#!/usr/bin/env bash
set -eu
# The receiver owns only this subdirectory. Never follow links in its
# writable directory as root. Preserve the journal across restarts.
chown 1000:1000 /feed
chmod 750 /feed
if [[ ! -e /feed/kubernetes-audit.json ]]; then
    (set -o noclobber; umask 027; : > /feed/kubernetes-audit.json)
fi
test -f /feed/kubernetes-audit.json
test ! -L /feed/kubernetes-audit.json
chown -h 1000:1000 /feed/kubernetes-audit.json
# The KRT journal is included in the existing manager backup.
if [[ ! -d /krt ]]; then
    mkdir -p /krt
fi
test ! -L /krt
chown -h 1000:1000 /krt
if [[ ! -e /krt/events.json ]]; then
    (set -o noclobber; umask 027; : > /krt/events.json) || test -f /krt/events.json
fi
test -f /krt/events.json
test ! -L /krt/events.json
chown -h 1000:1000 /krt/events.json
if [[ ! -d /identity ]]; then
    mkdir -p /identity
fi
test ! -L /identity
chown -h 1000:1000 /identity
if [[ ! -e /identity/events.json ]]; then
    (set -o noclobber; umask 027; : > /identity/events.json) || test -f /identity/events.json
fi
test -f /identity/events.json
test ! -L /identity/events.json
chown -h 1000:1000 /identity/events.json
# Refresh the API certificate on every restart, including with an existing PVC.
ssl=/var/ossec/api/configuration/ssl
install -o wazuh -g wazuh -m 0400 /run/manager-tls/tls.crt "$ssl/server.crt"
install -o wazuh -g wazuh -m 0400 /run/manager-tls/tls.key "$ssl/server.key"

# Only Filebeat needs the shipper credential. The image copies INDEXER_PASSWORD
# into the manager keystore, which is also consumed by the inventory harvester.
# Filebeat resolves its own environment reference without storing the value.
config=/etc/filebeat/filebeat.yml
sed -i 's/^  #password:$/  password: "${FILEBEAT_PASSWORD:?missing shipper credential}"/' "$config"
grep -Fq 'password: "${FILEBEAT_PASSWORD:?missing shipper credential}"' "$config"

# The same Ceph volume can present a different device number after a move.
# Match a re-read of the complete manager JSON line, including Wazuh's alert
# ID and timestamp. Filebeat offsets, host metadata and delivery time can vary.
if ! grep -Fxq '# Wazuh alert document identity' "$config"; then
    cat >> "$config" <<'YAML'

# Wazuh alert document identity
processors:
  - fingerprint:
      fields: [message]
      method: sha256
      target_field: "@metadata._id"
      ignore_missing: false
YAML
fi

# The manager owns this isolated state directory. The exporter gets a read-only
# mount and no access to manager logs, the queue or credentials.
install -o root -g wazuh -m 0750 /run/custom-notify /var/ossec/integrations/custom-notify
install -d -o wazuh -g wazuh -m 0755 /var/ossec/notify
if [[ ! -e /var/ossec/notify/threat.prom ]]; then
    (set -o noclobber; umask 022; echo 'wazuh_unifi_threat_last_timestamp_seconds 0' > /var/ossec/notify/threat.prom)
fi
