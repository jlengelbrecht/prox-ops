"""Exercise the pinned SSO settings and start URL inside the disconnected smoke pod."""
from pathlib import Path
import secrets
import socket
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx

if not __debug__ or {name for _, name in socket.if_nameindex()} != {"lo"}:
    raise SystemExit("Requires isolated network and assertions")

origin = "https://copilot.homelab0.org"
callback = origin + "/api/auth/sso/azure/callback"
tenant, app = str(uuid4()), str(uuid4())
secret = secrets.token_hex(24)
# Never follow a redirect to an identity provider or use a real credential.
with httpx.Client(base_url="http://127.0.0.1:8081/api/auth/", timeout=12, trust_env=False,
                  headers={"Host": urlsplit(origin).hostname, "Origin": origin}) as client:
    credentials = {"username": "admin", "password": Path("/run/first-login/admin").read_text().strip()}
    token = client.post("login", json=credentials).json()["token"]
    headers = {"Authorization": "Bearer " + token}
    assert client.get("sso/settings").status_code in (401, 403)
    assert not client.get("sso/status").json()["sso_enabled"]
    enabled = client.put("sso/settings", headers=headers, json={
        "sso_enabled": True, "azure_enabled": True, "azure_tenant_id": tenant,
        "azure_client_id": app, "azure_redirect_uri": callback, "azure_client_secret": secret,
    })
    assert enabled.status_code == 200 and enabled.json()["azure_client_secret_set"]
    assert secret not in enabled.text and secret not in client.get("sso/settings", headers=headers).text
    status = client.get("sso/status")
    assert status.json()["azure_enabled"] and secret not in status.text
    start = client.get("sso/azure/login")
    assert start.is_redirect and secret not in start.headers["location"]
    url = urlsplit(start.headers["location"])
    assert (url.scheme, url.netloc) == ("https", "login.microsoftonline.com")
    assert url.path == f"/{tenant}/oauth2/v2.0/authorize"
    query = parse_qs(url.query)
    assert query["client_id"] == [app] and query["redirect_uri"] == [callback]
    assert query["response_type"] == ["code"] and query["response_mode"] == ["query"]
    assert query["scope"] == ["openid profile email"] and query["state"] and query["nonce"]
    aborted = client.get("sso/azure/callback", params={"error": "access_denied"})
    assert aborted.is_redirect and aborted.headers["location"].startswith("/login?error_message=")
    assert client.put("sso/settings", headers=headers, json={
        "sso_enabled": False, "azure_enabled": False,
    }).status_code == 200
    assert client.get("sso/azure/login").status_code == 400
    assert client.post("login", json=credentials).status_code == 200
