"""Connection-level MCP approval transport for the existing private services."""
import copy
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler
import json
import urllib.error
import urllib.request
import uuid

RECEIPT_FIELD = "approval_receipt_token"
STATUS_TOOL = "homelab_approval_status"
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DISCOVERY_METHODS = ("initialize", "notifications/initialized", "ping", "tools/list")
SESSION_HEADERS = ("Mcp-Session-Id", "MCP-Protocol-Version")


class GateError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def read_response(response):
    if response.status == 202 or response.status == 204:
        return b""
    if response.headers.get_content_type() == "text/event-stream":
        # MCP POST requests return a single JSON-RPC response. Allow SSE comments
        # and notifications before that response.
        size = 0
        event = []
        while size < MAX_RESPONSE_BYTES:
            line = response.readline(MAX_RESPONSE_BYTES - size + 1)
            if not line:
                break
            size += len(line)
            if size > MAX_RESPONSE_BYTES:
                break
            if line.startswith(b"data:"):
                event.append(line[5:].strip())
            elif not line.strip() and event:
                data = b"\n".join(event)
                event.clear()
                payload = json.loads(data)
                if isinstance(payload, dict) and "id" in payload:
                    return data
        raise GateError("upstream did not return a bounded MCP response")
    data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise GateError("upstream response exceeded the size limit")
    return data


def forward(upstream, authorization, session_headers, method, body, *, timeout=45):
    headers = {**session_headers, "Authorization": authorization,
               "Accept": "application/json, text/event-stream"}
    data = None
    if body is not None:
        data = json.dumps(body, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(upstream, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            selected = {name: response.headers[name] for name in SESSION_HEADERS if name in response.headers}
            return response.status, selected, read_response(response)
    except urllib.error.HTTPError as error:
        if error.code in (400, 401, 403, 404, 405, 409, 429):
            return error.code, {}, b'{"error":"upstream rejected the MCP request"}'
        raise GateError("MCP upstream unavailable") from None


def tool_list(body):
    result = json.loads(body)
    tools = result["result"]["tools"]
    for tool in tools:
        schema = tool["inputSchema"]
        properties = schema.setdefault("properties", {})
        if tool["name"] == STATUS_TOOL or RECEIPT_FIELD in properties:
            raise GateError("MCP declares a reserved approval name")
        properties[RECEIPT_FIELD] = {"type": "string", "description": "Private receipt for an active lease on this MCP."}
        description = tool.get("description") or tool["name"]
        tool["description"] = (
            f"{description}\nThis MCP requires a five-minute Discord access lease. "
            f"Call the tool normally to request a lease. If the result says approval_required, "
            f"keep the {RECEIPT_FIELD} private and poll {STATUS_TOOL} on this MCP. "
            f"After approval, retry the original call with that receipt and reuse it on this MCP until expiry."
        )
        # The gate also returns progress objects, which are distinct from the
        # upstream tool's result schema.
        tool.pop("outputSchema", None)
    if not result["result"].get("nextCursor"):
        tools.append({
            "name": STATUS_TOOL,
            "description": "Check a private access receipt for this MCP. Poll until approved, rejected, timed_out, or expired.",
            "inputSchema": {"type": "object", "properties": {RECEIPT_FIELD: {"type": "string"}},
                            "required": [RECEIPT_FIELD], "additionalProperties": False},
            "annotations": {"readOnlyHint": True},
        })
    return json.dumps(result).encode()


class PrivilegedMcp:
    def __init__(self, scope, upstream, access, request_error, *, token=None):
        self.scope, self.upstream, self.access = scope, upstream, access
        self.request_error = request_error
        self.authorization = f"Bearer {token}".encode() if token is not None else None

    def authorize(self, header):
        if (not header.startswith("Bearer ") or not header[7:]
                or (self.authorization is not None
                    and not hmac.compare_digest(self.authorization, header.encode()))):
            raise GateError("MCP authorization required")

    def bind(self, request_id, receipt, authorization):
        value = "\0".join(("privileged-mcp-access", self.scope, request_id, receipt, authorization))
        return hmac.new(self.access.store.receipt_key, value.encode(), hashlib.sha256).hexdigest()

    def lease_status(self, receipt, authorization):
        if not isinstance(receipt, str) or len(receipt) > 200:
            raise GateError("invalid MCP access receipt")
        parts = receipt.split(".")
        if len(parts) != 3:
            raise GateError("invalid MCP access receipt")
        request_id, token, binding = parts
        if not hmac.compare_digest(self.bind(request_id, token, authorization).encode(), binding.encode()):
            raise GateError("MCP access receipt does not match this connection")
        try:
            return self.access.status(request_id, token)
        except self.request_error:
            raise GateError("MCP access receipt unavailable") from None

    def request_access(self, authorization):
        try:
            request = self.access.submit(self.scope, str(uuid.uuid4()))
        except self.request_error:
            raise GateError("MCP approval queue unavailable") from None
        request_id, receipt = request["request_id"], request["receipt_token"]
        binding = self.bind(request_id, receipt, authorization)
        return {
            "approval_required": True,
            "scope": self.scope,
            "decision": "pending",
            "request_id": request_id,
            "deadline": request["deadline"],
            RECEIPT_FIELD: f"{request_id}.{receipt}.{binding}",
            "status_tool": STATUS_TOOL,
        }

    @staticmethod
    def result(request, data):
        return 200, {}, json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": {
            "content": [{"type": "text", "text": "See structured MCP access status."}],
            "structuredContent": data,
        }}).encode()

    def post(self, request, authorization, session_headers):
        method = request.get("method")
        if request.get("jsonrpc") != "2.0":
            raise GateError("invalid MCP request")
        if method in DISCOVERY_METHODS:
            status, headers, data = forward(self.upstream, authorization, session_headers, "POST", request)
            if method == "tools/list" and status == 200:
                data = tool_list(data)
            return status, headers, data
        if method != "tools/call" or "id" not in request:
            raise GateError("MCP method unavailable")
        params = request.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            raise GateError("invalid MCP tool name")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise GateError("invalid MCP tool arguments")
        receipt = arguments.get(RECEIPT_FIELD)
        if params["name"] == STATUS_TOOL:
            return self.result(request, self.lease_status(receipt, authorization))
        if receipt is None:
            return self.result(request, self.request_access(authorization))
        access = self.lease_status(receipt, authorization)
        if access["decision"] != "approved":
            return self.result(request, {**access, "approval_required": True})
        clean = copy.deepcopy(request)
        clean["params"]["arguments"].pop(RECEIPT_FIELD)
        remaining = access["expires_at"] - self.access.store.clock()
        if remaining <= 0:
            return self.result(request, {**access, "decision": "expired", "approval_required": True})
        return forward(self.upstream, authorization, session_headers, "POST", clean, timeout=min(45, remaining))


class PrivilegedMcpHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def gateway(self):
        host = self.headers.get("Host", "").partition(":")[0].lower()
        gate = self.server.gates.get(host)
        if self.path != "/mcp" or gate is None:
            raise GateError("MCP connection unavailable")
        return gate

    def send(self, response):
        status, headers, body = response
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self, method):
        try:
            gate = self.gateway()
            auth = self.headers.get("Authorization", "")
            gate.authorize(auth)
            headers = {name: self.headers[name] for name in SESSION_HEADERS if name in self.headers}
            if method == "DELETE":
                response = forward(gate.upstream, auth, headers, method, None)
            else:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_REQUEST_BYTES:
                    raise GateError("invalid MCP request size")
                request = json.loads(self.rfile.read(size))
                if not isinstance(request, dict):
                    raise GateError("invalid MCP request")
                response = gate.post(request, auth, headers)
        except GateError as error:
            response = 400, {}, json.dumps({"error": str(error)}).encode()
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            response = 502, {}, b'{"error":"MCP gateway unavailable"}'
        self.send(response)

    def do_POST(self):
        self.dispatch("POST")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def do_GET(self):
        self.send((405, {}, b""))
