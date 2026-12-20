"""Executed inside smoke.py's isolated, disposable backend only."""
from datetime import datetime, timezone
from pathlib import Path
import socket
import sys

import httpx

if not __debug__ or {name for _, name in socket.if_nameindex()} != {"lo"}:
    raise SystemExit("Requires isolated network and assertions")
host = "127.0.0.1:18080"
with httpx.Client(base_url="http://127.0.0.1:8080", timeout=20,
                  headers={"Host": host, "Origin": "http://" + host}) as client:
    page = client.get("/")
    assert page.status_code == 200 and "text/html" in page.headers["Content-Type"]
    assert client.get("/", headers={"Origin": "https://example.invalid"}).status_code == 403
    password = (Path("/run/first-login/admin").read_text().strip()
                if sys.argv[1] == "seed" else sys.stdin.read())
    response = client.post("/api/auth/login", json={
        "username": "admin", "password": password})
    assert response.status_code == 200
    client.headers["Authorization"] = "Bearer " + response.json()["token"]
    alerts = "/api/incidents/db_operations/"
    if sys.argv[1] == "seed":
        result = client.post("/api/customers", json={
            "customer_code": "LAB", "customer_name": "Synthetic review",
            "contact_first_name": "Lab", "contact_last_name": "Operator", "is_provisioned": False})
        assert result.status_code == 200
        for i, rule in enumerate([100211, 100211, 100212], 1):
            result = client.post(alerts + "alert", json={
                "alert_name": f"LAB-WZ-lab-{i}-{rule}", "status": "OPEN",
                "alert_description": f"Synthetic gateway class {201 if i == 3 else 200}",
                "alert_creation_time": datetime.now(timezone.utc).isoformat(),
                "customer_code": "LAB", "source": "wazuh", "assigned_to": "admin"})
            assert result.status_code == 200
    result = client.get(alerts + "alerts")
    assert result.status_code == 200
    for i, rule in enumerate([100211, 100211, 100212], 1):
        assert f"LAB-WZ-lab-{i}-{rule}" in result.text
