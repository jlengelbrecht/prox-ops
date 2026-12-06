"""Apply state.json to Warpgate through its admin API.

Creates and updates what the state lists. The Open Connector SSO migration
revokes only its certificate recorded by the previous enrollment. Weakening
the agent write path fails the job, even when this run repairs it.
"""
import hashlib
import http.client
import json
import os
import socket
import ssl
import sys
from contextlib import closing
from pathlib import Path

HOST, PORT, SNI = "warpgate", 443, "access.homelab0.org"
BASE = "/@warpgate/admin/api"
ADMIN_TARGET, ADMIN_ROLE, MAX_GRACE = "k8s-admin", "agent-admin", 3600
SOURCE_TARGET = "k8s-read"
BROKER_USER = "agent-open-connector"
BROKER_SSO = {"provider": "authentik-agents", "email": "agent-open-connector@invalid.homelab0.org"}
ENROLLMENTS = "/api/v1/namespaces/access/configmaps/warpgate-certificate-enrollments"
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
TOKEN = os.environ["WARPGATE_ADMIN_TOKEN"]
CTX = ssl.create_default_context()


class Conn(http.client.HTTPSConnection):
    # The certificate names the public host; the Service is reached directly.
    def connect(self):
        raw = socket.create_connection((HOST, PORT), timeout=20)
        self.sock = CTX.wrap_socket(raw, server_hostname=SNI)


def api(method, path, body=None):
    conn = Conn(HOST, PORT, context=CTX, timeout=20)
    data = None if body is None else json.dumps(body)
    headers = {"X-Warpgate-Token": TOKEN, "Content-Type": "application/json"}
    conn.request(method, BASE + path, data, headers)
    res = conn.getresponse()
    raw = res.read()
    if res.status >= 300:
        sys.exit(f"{method} {path}: HTTP {res.status}")
    return json.loads(raw) if raw else None


def by_name(path, key="name"):
    return {item[key]: item for item in api("GET", path)}


def require(ok, message):
    if not ok:
        sys.exit(f"refused: {message}")


def token_of(target):
    return target.get("options", {}).get("auth", {}).get("token")


def token_ref(source_name, source, target):
    """The source target's secret reference, pointed at this target's path."""
    token = source["auth"]["token"]
    require(isinstance(token, str) and source_name in token, "source token is not a secret reference")
    return token.replace(source_name, target)


def sync_target(name, want, roles, targets):
    require(name != ADMIN_TARGET or want["require_approval"] is True, f"{name} must require approval")
    source_name = want["copy_options_from"]
    source = targets[source_name]["options"]
    auth = {**source["auth"], "token": token_ref(source_name, source, name)}
    options = {**source, "auth": auth}
    body = {
        "name": name,
        "description": want["description"],
        "options": options,
        "ticket_requests_disabled": True,
        "ticket_require_approval": False,
        "require_approval": want["require_approval"],
    }
    if name not in targets:
        targets[name] = api("POST", "/targets", body)
        print(f"created target {name}")
    elif any(targets[name].get(k) != v for k, v in body.items() if k != "name"):
        api("PUT", f"/targets/{targets[name]['id']}", body)
        print(f"updated target {name}")
    tid = targets[name]["id"]
    have = {r["name"] for r in api("GET", f"/targets/{tid}/roles")}
    for role in want["roles"]:
        if role not in have:
            api("POST", f"/targets/{tid}/roles/{roles[role]['id']}")
            print(f"added role {role} to target {name}")


def tampered():
    """Weakened settings, found before sync repairs them."""
    found = []
    targets = by_name("/targets")
    target = targets.get(ADMIN_TARGET)
    if target and target["require_approval"] is not True:
        found.append(f"{ADMIN_TARGET} had approval turned off")
    if target and token_of(target) != token_ref(SOURCE_TARGET, targets[SOURCE_TARGET]["options"], ADMIN_TARGET):
        found.append(f"{ADMIN_TARGET} had its credential changed")
    grace = api("GET", "/parameters")["admin_approval_grace_period_seconds"]
    if grace is not None and grace > MAX_GRACE:
        found.append("approval memory was over 1 hour")
    return found


def certificate_enrollments():
    context = ssl.create_default_context(cafile=SERVICE_ACCOUNT / "ca.crt")
    headers = {
        "Authorization": "Bearer " + (SERVICE_ACCOUNT / "token").read_text().strip(),
    }
    with closing(http.client.HTTPSConnection("kubernetes.default.svc", context=context, timeout=20)) as connection:
        connection.request("GET", ENROLLMENTS, headers=headers)
        response = connection.getresponse()
        require(response.status == 200, f"read certificate enrollments: HTTP {response.status}")
        return json.loads(response.read()).get("data", {})


def verify_broker_sso(credentials):
    require(len(credentials) == 1 and all(credentials[0].get(key) == value for key, value in BROKER_SSO.items()),
            "Open Connector holds an unexpected SSO credential")


def sync_broker_sso(user_id):
    # Warpgate applies its existing SSO MFA exemption to the user. Link the
    # workload identity only after checking that no other login method can use it.
    credentials = f"/users/{user_id}/credentials"
    for method in ("passwords", "public-keys", "otp"):
        require(not api("GET", f"{credentials}/{method}"), f"Open Connector holds an unexpected {method} credential")
    links = api("GET", f"{credentials}/sso")
    if links:
        verify_broker_sso(links)

    cert_path = f"{credentials}/certificates"
    certs = api("GET", cert_path)
    if certs:
        require(not links, "Open Connector holds certificates alongside its SSO credential")
        enrolled = {(f"open-connector-{key[:12]}", hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest())
                    for key, pem in certificate_enrollments().items() if pem != "pending"}
        require(all((cert["label"], cert["fingerprint"]) in enrolled for cert in certs),
                "Open Connector holds a certificate absent from its enrollment ledger")
        for cert in certs:
            api("DELETE", f"{cert_path}/{cert['id']}")
        require(not api("GET", cert_path), "Open Connector still holds a certificate")
        print("revoked the previous Open Connector client certificate")

    if not links:
        api("POST", f"{credentials}/sso", BROKER_SSO)
        verify_broker_sso(api("GET", f"{credentials}/sso"))
        print("linked the Open Connector Authentik identity")


def sync(state):
    params = state["parameters"]
    require(0 < params["admin_approval_grace_period_seconds"] <= MAX_GRACE, "approval memory is over 1 hour")
    current = api("GET", "/parameters")
    changed = {k: v for k, v in params.items() if current.get(k) != v}
    if changed:
        api("PUT", "/parameters", changed)
        print(f"updated parameters {sorted(changed)}")

    roles = by_name("/roles")
    for name, description in state["roles"].items():
        if name not in roles:
            roles[name] = api("POST", "/roles", {"name": name, "description": description})
            print(f"created role {name}")

    targets = by_name("/targets")
    for name, want in state["targets"].items():
        sync_target(name, want, roles, targets)

    users = by_name("/users", "username")
    for name, want in state["users"].items():
        description = want.get("create_description")
        if name not in users:
            if description is None:
                print(f"skipped user {name}: not in Warpgate yet")
                continue
            users[name] = api("POST", "/users", {"username": name, "description": description})
            print(f"created user {name}")
        user = users[name]
        uid = user["id"]
        # Revoked assignments stay listed, inactive. Granting one reactivates it.
        have = {r["name"] for r in api("GET", f"/users/{uid}/roles") if r["is_active"]}
        if description is not None:
            require(user.get("description") == description, f"user {name} already exists with a different description")
            require(have <= set(want["roles"]), f"user {name} has unexpected access roles")
            require(not api("GET", f"/users/{uid}/admin-roles"), f"user {name} holds an admin role")
        for role in want["roles"]:
            if role not in have:
                api("POST", f"/users/{uid}/roles/{roles[role]['id']}", {})
                print(f"added role {role} to user {name}")
        if want.get("workload_sso"):
            require(name == BROKER_USER and description is not None, "workload SSO is limited to the managed Open Connector user")
            require(current.get("mfa_policy_exempt_sso_users") is True, "existing SSO MFA exemption is disabled")
            # Before linking a credential, ensure the two access roles have
            # exactly the expected targets and writes still require approval.
            require(set(want["roles"]) == {"agent-read", ADMIN_ROLE}, "Open Connector user must hold only the agent access roles")
            verify()
            reads = {t["name"] for t in api("GET", f"/role/{roles['agent-read']['id']}/targets")}
            require(reads == {SOURCE_TARGET}, "agent-read must hold only k8s-read")
            require(targets[SOURCE_TARGET]["require_approval"] is False, "k8s-read must allow unattended reads")
            sync_broker_sso(uid)


def verify():
    """Hard limits. Editing state.json can't relax these."""
    targets = by_name("/targets")
    target = targets[ADMIN_TARGET]
    require(target["require_approval"] is True, f"{ADMIN_TARGET} no longer requires approval")
    admin_token = token_of(target)
    for name, other in targets.items():
        require(name == ADMIN_TARGET or token_of(other) != admin_token, f"{name} shares the {ADMIN_TARGET} credential")
    roles = by_name("/roles")
    held = {t["name"] for t in api("GET", f"/role/{roles[ADMIN_ROLE]['id']}/targets")}
    require(held == {ADMIN_TARGET}, f"{ADMIN_ROLE} must hold only {ADMIN_TARGET}")
    grace = api("GET", "/parameters")["admin_approval_grace_period_seconds"]
    require(grace is not None and grace <= MAX_GRACE, "approval memory is over 1 hour")
    users = by_name("/users", "username")
    for name, user in users.items():
        if name.startswith("agent-"):
            require(not api("GET", f"/users/{user['id']}/admin-roles"), f"{name} holds an admin role")


if __name__ == "__main__":
    with open("/config/state.json") as f:
        desired = json.load(f)
    weakened = tampered()
    sync(desired)
    verify()
    if weakened:
        sys.exit("refused: repaired, but " + "; ".join(weakened))
    print("in sync")
