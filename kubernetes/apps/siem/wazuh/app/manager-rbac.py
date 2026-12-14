"""Bind only the dedicated Authentik backend role to the manager administrator role."""
import base64
import json
import os
import ssl
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

TLS = ssl.create_default_context(cafile="/run/manager-tls/ca.crt")


def request(auth, path, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    req = Request("https://127.0.0.1:55000/security/" + path, data, method=method,
                  headers={"Authorization": auth, "Content-Type": "application/json"})
    with urlopen(req, context=TLS, timeout=4) as response:
        result = json.load(response)
    if result["error"] != 0:
        raise RuntimeError("Manager rejected RBAC request")
    return result["data"]


def reconcile():
    credentials = os.environ["API_USERNAME"] + ":" + os.environ["API_PASSWORD"]
    auth = "Basic " + base64.b64encode(credentials.encode()).decode()
    auth = "Bearer " + request(auth, "user/authenticate", "POST")["token"]
    name = "authentik_wazuh_admin"
    rule = {"FIND": {"backend_roles": "wazuh-sso-operators"}}
    role, = [item for item in request(auth, "roles?search=administrator")["affected_items"]
             if item["name"] == "administrator"]
    matches = [item for item in request(auth, "rules?search=" + name)["affected_items"]
               if item["name"] == name]
    if not matches:
        matches = request(auth, "rules", "POST", {"name": name, "rule": rule})["affected_items"]
    entry, = matches
    if entry["rule"] != rule:
        raise RuntimeError("Unexpected manager role rule")
    if entry["id"] not in role["rules"]:
        path = f'roles/{role["id"]}/rules?rule_ids={entry["id"]}'
        role, = request(auth, path, "POST")["affected_items"]
        if entry["id"] not in role["rules"]:
            raise RuntimeError("Manager role association failed")


if __name__ == "__main__":
    # postStart runs concurrently with the manager entrypoint.
    for attempt in range(30):
        try:
            reconcile()
            break
        except (URLError, TimeoutError):
            if attempt == 29:
                raise
            time.sleep(4)
