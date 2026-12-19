#!/bin/bash
# Only the verified detection rule enters this clean manager image.
set -euo pipefail
umask 077
exec 3>&1
exec >/dev/null 2>&1
trap 'echo "isolated manager replay failed" >&3' EXIT
bash /etc/cont-init.d/0-wazuh-init
cd /var/ossec
install -m 0640 -o root -g wazuh /rules/kubernetes_rules.xml etc/rules/kubernetes_rules.xml
bin/wazuh-db
sleep 1
bin/wazuh-analysisd
for i in {1..30}; do test -S queue/sockets/logtest && break; sleep 0.5; done
test -S queue/sockets/logtest
event='{"actor":"synthetic","auditID":"00000000-0000-4000-8000-000000000001","stage":"ResponseComplete","code":"403","verb":"get","resource":"pods"}'
result=$(printf '%s\n' "$event" | bin/wazuh-logtest -l /feed/kubernetes-audit.json 2>&1)
grep -Eq "^[[:space:]]*id: '100101'" <<<"$result"
echo "synthetic denial matched 100101" >&3
# Generate disposable loopback TLS material. No production PKI in the drill.
cd /private
openssl req -new -newkey rsa:2048 -nodes -x509 -subj /CN=drill -days 1 -keyout ca.key -out ca.crt
openssl req -new -newkey rsa:2048 -nodes -subj /CN=wazuh-indexer -keyout tls.key -out node.csr
echo "subjectAltName=IP:127.0.0.1,DNS:localhost" > ext
openssl x509 -req -in node.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out tls.crt -days 1 -extfile ext
install -o 1000 -g 1000 -m 0400 ca.crt tls.key tls.crt /tls/
printf '{"rule":{"id":"100101"},"data":%s}\n' "$event" > /tls/replay.json
chown 1000:1000 /tls/replay.json
trap - EXIT
