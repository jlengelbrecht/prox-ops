"""Expose only start, observe and cancel for one published Open Flow approval."""
import hmac
import json
import math
import os
import re
import time
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OPERATIONS = ("homelab_list_vaults_empty", "homelab_list_ai_access_vault")
TARGET = "homelab-ai-access"
MAX_WINDOW = 600
RECOVERY_SECONDS = 8 * 24 * 60 * 60
REQUEST_FIELDS = {"request_id", "operation", "target", "deadline"}
TERMINAL_FAILURES = ("canceled", "failed", "indeterminate")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def request_id(value):
    parsed = uuid.UUID(value)
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("invalid request id")
    return value


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("missing timestamp zone")
    return parsed.timestamp()


class Broker:
    def __init__(self, operator, flow, publication, start, approval, clock=time.time):
        if not operator or not all(valid_id(item) for item in (flow, publication, start, approval)) or start == approval:
            raise ValueError("incomplete pinned workflow settings")
        self.operator, self.flow, self.publication = operator, flow, publication
        self.start_node, self.approval_node, self.clock = start, approval, clock
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def upstream(self, path, body=None, key=None):
        headers = {"Authorization": "Bearer " + self.operator, "Accept": "application/json"}
        if body is not None:
            headers.update({"Content-Type": "application/json", "Idempotency-Key": key})
        req = urllib.request.Request("http://127.0.0.1:3000/v1/" + path, headers=headers,
                                     method="GET" if body is None else "POST",
                                     data=None if body is None else json.dumps(body).encode())
        with self.opener.open(req, timeout=4) as response:
            raw = response.read(262145)
            if len(raw) > 262144:
                raise ValueError("Open Flow response too large")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError("unexpected Open Flow response")
            return result

    def check_run(self, run, run_id):
        if (not valid_id(run_id) or run.get("runId") != run_id or run.get("source") != "live"
                or run.get("flowId") != self.flow or run.get("publicationId") != self.publication
                or run.get("triggerNodeId") != self.start_node
                or run.get("initiator") != {"actorId": "operator", "channel": "api"}):
            raise ValueError("unexpected run identity")

    def check_publication(self):
        path = "flows/" + self.flow
        flow = self.upstream(path)
        live = flow.get("live") or {}
        revision = live.get("revisionId")
        if (flow.get("flowId") != self.flow or flow.get("status") != "active"
                or live.get("enabled") is not True or live.get("publicationId") != self.publication or not valid_id(revision)):
            raise ValueError("configured publication is not live on the designated flow")
        content = self.upstream(path + "/revisions/" + revision)
        graph = content["content"]["document"]["graph"]
        nodes = graph["nodes"]
        if (content.get("flowId") != self.flow or content.get("revisionId") != revision
                or set(nodes) != {self.start_node, self.approval_node}
                or nodes[self.start_node].get("kind") != "start" or nodes[self.approval_node].get("kind") != "approval"
                or graph["edges"] != [{"source": self.start_node, "target": self.approval_node}]):
            raise ValueError("configured revision is not a plain Approval workflow")

    def start(self, body, *, expired=False):
        if set(body) != REQUEST_FIELDS:
            raise ValueError("invalid request shape")
        key = request_id(body["request_id"])
        deadline = body["deadline"]
        now = self.clock()
        if (body["operation"] not in OPERATIONS or body["target"] != TARGET
                or type(deadline) not in (float, int) or not math.isfinite(deadline)):
            raise ValueError("invalid operation or window")
        if expired:
            if not now - RECOVERY_SECONDS - 5 < deadline <= now:
                raise ValueError("cleanup is outside its time window")
        elif not now < deadline <= now + MAX_WINDOW + 5:
            raise ValueError("invalid operation or window")
        self.check_publication()
        run = self.upstream("runs", {
            "publicationId": self.publication, "version": 2, "inputs": {},
            "trigger": {"nodeId": self.start_node, "outputs": body},
        }, key="omarchy-approval:" + key)
        run_id = run.get("runId")
        self.check_run(run, run_id)
        if expired:
            # Replay an ambiguous admission using the same native idempotency key.
            # A fresh expired run is harmless and is canceled in this call as well.
            return self.observe({"run_id": run_id}, cancel=True)
        return {"run_id": run_id}

    def observe(self, body, *, cancel=False):
        run_id = body.get("run_id")
        expected_fields = {"run_id"} if cancel else {"run_id"} | REQUEST_FIELDS
        if set(body) != expected_fields or not valid_id(run_id):
            raise ValueError("invalid run id")
        path = "runs/" + run_id
        run = self.upstream(path)
        self.check_run(run, run_id)
        status = run.get("status")
        if cancel:
            if status not in (*TERMINAL_FAILURES, "completed"):
                outcome = self.upstream(path + "/cancel", {"version": 1}, key="cancel:" + run_id)
                if outcome.get("runId") != run_id or outcome.get("status") not in (*TERMINAL_FAILURES, "completed"):
                    raise ValueError("cancellation not confirmed")
            return {"run_id": run_id, "state": "closed"}
        if status in TERMINAL_FAILURES:
            return {"run_id": run_id, "state": "failed"}
        if status in ("queued", "running", "starting"):
            return {"run_id": run_id, "state": "starting"}
        if status not in ("waiting", "completed"):
            raise ValueError("unknown run status")

        history = self.upstream(path + "/events?limit=100")
        events = history["events"]
        if (history.get("runId") != run_id or history.get("historyComplete") is not True
                or history.get("done") is not (status == "completed") or len(events) >= 100):
            raise ValueError("unexpected approval history size")
        waits = [event["payload"] for event in events if event["kind"] == "wait.created"]
        if len(waits) != 1 or waits[0].get("nodeId") != self.approval_node or not valid_id(waits[0].get("waitId")):
            raise ValueError("expected exactly one saved Approval wait")
        wait = waits[0]
        result = {"run_id": run_id, "wait_id": wait["waitId"], "waiting_since": timestamp(wait["waitingSince"])}
        if status == "waiting":
            active = run.get("waits", [])
            if (len(active) != 1 or active[0].get("waitId") != wait["waitId"]
                    or active[0].get("nodeId") != self.approval_node
                    or active[0].get("actions") != ["approve", "reject"] or "autoContinueAt" in active[0]):
                raise ValueError("unexpected active wait")
            return {**result, "state": "waiting"}

        resolved = [event["payload"] for event in events if event["kind"] == "run.resolved"]
        decisions = {"approve": "approved", "reject": "rejected"}
        if (len(resolved) != 1 or resolved[0].get("waitId") != wait["waitId"]
                or resolved[0].get("source") != "manual" or resolved[0].get("action") not in decisions):
            raise ValueError("missing manual approval evidence")
        completed = [event["payload"] for event in events if event["kind"] == "node.completed"]
        action = resolved[0]["action"]
        proof = [output["outputs"].get(action, {}) for output in completed
                 if output.get("nodeId") == self.approval_node and output.get("flowId") == self.flow]
        inputs = {key: body[key] for key in REQUEST_FIELDS}
        if (len(proof) != 1 or proof[0].get("action") != action or proof[0].get("inputs") != inputs
                or proof[0].get("resolvedAt") != resolved[0].get("resolvedAt")):
            raise ValueError("approval output does not match persisted resolution")
        return {**result, "state": decisions[action], "resolved_at": timestamp(resolved[0]["resolvedAt"])}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def setup(self):
        self.request.settimeout(6)
        super().setup()

    def answer(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/healthz":
            return self.answer(200, {"ok": True})
        self.answer(404, {})

    def do_POST(self):
        paths = ("/start", "/observe", "/cancel", "/expire")
        token = self.server.bearer
        if (self.path not in paths or not token or
                not hmac.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode())):
            return self.answer(404, {})
        broker = self.server.broker
        if broker is None:
            return self.answer(503, {})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024:
                raise ValueError("invalid body size")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("invalid body")
            if self.path in ("/start", "/expire"):
                result = broker.start(data, expired=self.path == "/expire")
            else:
                result = broker.observe(data, cancel=self.path == "/cancel")
            self.answer(200, result)
        except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
            self.answer(400, {"error": "approval unavailable"})


def main():
    server = ThreadingHTTPServer(("0.0.0.0", 8081), Handler)
    server.bearer = os.environ.get("APPROVAL_BROKER_TOKEN")
    try:
        server.broker = Broker(*(os.environ.get(name) for name in (
            "OPEN_FLOW_TOKEN", "REVIEW_FLOW_ID", "REVIEW_PUBLICATION_ID", "REVIEW_START_NODE_ID", "REVIEW_APPROVAL_NODE_ID",
        )))
    except ValueError:
        server.broker = None
    server.serve_forever()


if __name__ == "__main__":
    main()
