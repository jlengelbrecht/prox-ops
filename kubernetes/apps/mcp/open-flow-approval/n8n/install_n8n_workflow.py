"""Reconcile the single approval notification workflow using n8n's cluster API."""
import json
import os
import re
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "http://n8n.tools.svc.cluster.local"
CREDENTIAL_NAME = "MCP timed access notifier"
CREDENTIAL_TYPE = "httpHeaderAuth"
CREDENTIAL_ID = "mcpTimedAccessV1"
WEBHOOK_PATH = "/webhook/mcp-timed-access"


class ApiError(RuntimeError):
    def __init__(self, method, path, code, response_format):
        self.code = code
        super().__init__(f"n8n {method} {path} returned HTTP {code} ({response_format})")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def client(api_key, notification_token):
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))

    def request(method, path, payload=None):
        is_webhook = path == WEBHOOK_PATH
        headers = (
            {"Authorization": "Bearer " + notification_token}
            if is_webhook else {"X-N8N-API-KEY": api_key}
        )
        if payload is not None:
            headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(BASE_URL + path, data=body, headers=headers, method=method)
        try:
            with opener.open(req, timeout=10) as response:
                raw = response.read(4_194_305)
        except urllib.error.HTTPError as error:
            # Server responses can include credential configuration. Report status only.
            response_format = "JSON" if error.headers.get_content_type() == "application/json" else "non-JSON"
            raise ApiError(method, path.partition("?")[0], error.code, response_format) from None
        if len(raw) > 4_194_304:
            raise RuntimeError("n8n response exceeded size limit")
        return json.loads(raw) if raw else {}

    return request


def find_workflow(request, name):
    rows = []
    cursor = None
    for _ in range(30):
        query = {"limit": 100}
        if cursor:
            query["cursor"] = cursor
        result = request("GET", "/api/v1/workflows?" + urllib.parse.urlencode(query))
        rows.extend(item for item in result["data"] if item.get("name") == name)
        cursor = result.get("nextCursor")
        if not cursor:
            break
    else:
        raise RuntimeError("n8n pagination exceeded limit")
    if len(rows) > 1:
        raise RuntimeError("More than one matching workflow")
    return rows[0] if rows else None


def identifier(item):
    value = item["id"]
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is None:
        raise RuntimeError("Invalid n8n resource ID")
    return value


def install(request, workflow, notification_token):
    workflows = "/api/v1/workflows"
    credentials = "/api/v1/credentials"
    existing = find_workflow(request, workflow["name"])
    webhook_id = workflow["nodes"][0]["webhookId"]
    if existing:
        detail = request("GET", workflows + "/" + identifier(existing))
        if not any(node.get("webhookId") == webhook_id for node in detail["nodes"]):
            raise RuntimeError("Checking the n8n workflow identity failed")
    payload = {"name": CREDENTIAL_NAME, "type": CREDENTIAL_TYPE,
               "data": {"name": "Authorization", "value": "Bearer " + notification_token}}
    credential_path = credentials + "/" + CREDENTIAL_ID
    try:
        credential = request("POST", credentials, {**payload, "id": CREDENTIAL_ID})
        created_credential = True
    except ApiError as error:
        if error.code != 409:
            raise
        credential = request("GET", credential_path)
        created_credential = False
    if (credential["name"] != CREDENTIAL_NAME or credential["type"] != CREDENTIAL_TYPE
            or identifier(credential) != CREDENTIAL_ID):
        raise RuntimeError("Notification credential does not match the installer")
    if not created_credential:
        request("PATCH", credential_path, payload)
    workflow["nodes"][0]["credentials"][CREDENTIAL_TYPE]["id"] = CREDENTIAL_ID
    if existing:
        path = workflows + "/" + identifier(existing)
        request("PUT", path, workflow)
    else:
        created = request("POST", workflows, workflow)
        path = workflows + "/" + identifier(created)
    current = request("GET", path)
    if not current["active"]:
        request("POST", path + "/publish", {})
        current = request("GET", path)
    if not current["active"]:
        raise RuntimeError("Notification workflow was not published")
    # The active version can be visible before n8n finishes registering its webhook.
    for attempt in range(4):
        try:
            response = request("POST", WEBHOOK_PATH, {"request_id": "install-probe"})
        except ApiError as error:
            if error.code != 404 or attempt == 3:
                raise
            time.sleep(1)
            continue
        if response != {"notify_request_id": "install-probe"}:
            raise RuntimeError("Notification webhook returned an unexpected response")
        return


if __name__ == "__main__":
    try:
        token = os.environ["TIMED_ACCESS_NOTIFICATION_TOKEN"]
        api_key = os.environ["N8N_API_KEY"]
        workflow = json.loads(Path("/app/n8n-review-notification.json").read_text())
        install(client(api_key, token), workflow, token)
        print("Timed access notification workflow published and verified")
    except RuntimeError as error:
        sys.exit(str(error))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        sys.exit(type(error).__name__)
