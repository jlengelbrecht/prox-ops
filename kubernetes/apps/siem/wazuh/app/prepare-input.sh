#!/usr/bin/env bash
set -eu
# The manager runs this hook after seeding the persistent log directory.
touch /var/ossec/logs/kubernetes-audit.json
chmod 640 /var/ossec/logs/kubernetes-audit.json
# Refresh the API certificate on every restart, including with an existing PVC.
ssl=/var/ossec/api/configuration/ssl
install -o wazuh -g wazuh -m 0400 /run/manager-tls/tls.crt "$ssl/server.crt"
install -o wazuh -g wazuh -m 0400 /run/manager-tls/tls.key "$ssl/server.key"
