"""Small, fail-closed approval relay. Only fixed operations in OPERATIONS are admitted."""
import argparse
import base64
import hashlib
import copy
import hmac
import http.client
import json
import math
import os
import re
import sqlite3
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FILTER_NAME = "__approval_probe_no_such_vault__"
AI_ACCESS_VAULT = "AI-Access"
TIMED_OPERATION = "homelab_list_ai_access_vault"
TIMED_SCOPE = "homelab_vault_metadata"
VAULT_READ_SCOPE = "homelab_ai_access_read"
VAULT_READ_TOOL = "ai_access_read"
VAULT_WRITE_SCOPE = "homelab_ai_access_read_write"
VAULT_WRITE_TOOL = "ai_access_read_write"
VAULT_WRITE_POLL = "read/write access (including item creation and edits) to the AI-Access vault"
VAULT_READ_PHASES = ("list_items", "get_item", "get_file")
VAULT_WRITE_METHODS = {"create_item": "POST", "replace_item": "PUT"}
MAX_VAULT_WRITE_BODY = 192 * 1024
ACCESS_SECONDS = 300
POLL_CHECK_SECONDS = 10
POLL_POST_RETRY_SECONDS = 60
DISCORD_API = "https://discord.com/api/v10"
POLL_WEBHOOK = "http://n8n.tools.svc.cluster.local/webhook/mcp-discord-approval-v1"
PRIVILEGED_MCP = {
    "proxmox-mcp": ("Proxmox", "http://proxmox-mcp-upstream.mcp.svc.cluster.local:8000/mcp"),
    "unifi-mcp": ("UniFi", "http://unifi-mcp-upstream.mcp.svc.cluster.local:3000/mcp"),
    "n8n-mcp": ("n8n", "http://n8n-mcp-upstream.mcp.svc.cluster.local:3000/mcp"),
    "redfish-mcp": ("Dell iDRAC Redfish", "http://redfish-mcp-upstream.mcp.svc.cluster.local:8000/mcp"),
}
OPERATIONS = {
    "homelab_list_vaults_empty": {
        "target": "homelab-ai-access",
        "tool": "one_password.list_vaults",
        "arguments": {"filter": f'name eq "{FILTER_NAME}"'},
        "grant": "one_password.list_vaults:homelab-ai-access",
        "window_seconds": 600,
    },
    "homelab_list_ai_access_vault": {
        "target": "homelab-ai-access",
        "tool": "one_password.list_vaults",
        "arguments": {"filter": f'name eq "{AI_ACCESS_VAULT}"'},
        "grant": "one_password.list_vaults:homelab-ai-access",
        "window_seconds": 600,
        "expected_vault": AI_ACCESS_VAULT,
    },
}
MAX_BODY = 4096
MAX_PENDING = 20
MAX_REQUESTS = 5_000
RECEIPT_RETENTION_SECONDS = 7 * 24 * 60 * 60
STALL_SECONDS = 45
RECOVERY_SECONDS = 8 * 24 * 60 * 60
CONNECTOR_TIMEOUT_SECONDS = 8
RECONCILE_PAUSE_SECONDS = 3
RECONCILE_STALE_SECONDS = 120


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def operation_spec(operation, connection_id):
    definition = OPERATIONS[operation]
    return {**copy.deepcopy(definition), "connection_id": connection_id}


def spec_digest(spec):
    return digest(json.dumps(spec, sort_keys=True, separators=(",", ":"), allow_nan=False))


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def uuid4(value):
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return False
    return parsed.version == 4 and str(parsed) == value


def snowflake(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{16,19}", value) is not None


def valid_time(value, earliest, latest):
    return type(value) in (int, float) and math.isfinite(value) and earliest <= value < latest


class RequestError(Exception):
    pass


def approved_vault_result(response, expected_vault):
    if not isinstance(response, dict) or response.get("success") is not True:
        raise ValueError("invalid protected action response")
    data = response.get("data")
    vaults = data.get("vaults") if isinstance(data, dict) else None
    if expected_vault is None and vaults == []:
        return {"vaults": []}
    if expected_vault is not None and isinstance(vaults, list) and len(vaults) == 1:
        vault = vaults[0]
        if isinstance(vault, dict) and vault.get("name") == expected_vault:
            vault_id = vault.get("id")
            if isinstance(vault_id, str) and re.fullmatch(r"[a-z0-9]{26}", vault_id):
                return {"vaults": [{"name": vault["name"]}]}
    raise ValueError("protected action returned unexpected vaults")


class Store:
    def __init__(self, path, clock=time.time, *, connection_id, receipt_key):
        self.path, self.clock, self.connection_id = path, clock, connection_id
        self.receipt_key = receipt_key.encode()
        self.lock = threading.RLock()
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS requests (
                  id TEXT PRIMARY KEY, caller TEXT NOT NULL, idem TEXT NOT NULL,
                  receipt_hash TEXT NOT NULL, operation TEXT NOT NULL,
                  target TEXT NOT NULL, connection_id TEXT NOT NULL, grant_name TEXT NOT NULL,
                  spec_hash TEXT NOT NULL,
                  run_id TEXT UNIQUE, start_attempted INTEGER NOT NULL DEFAULT 0,
                  wait_id TEXT, last_observed REAL, cleanup_checked REAL NOT NULL DEFAULT 0,
                  closed INTEGER NOT NULL DEFAULT 0,
                  created REAL NOT NULL, deadline REAL NOT NULL,
                  decision TEXT NOT NULL DEFAULT 'pending',
                  flow_pending INTEGER NOT NULL DEFAULT 0,
                  execution TEXT NOT NULL DEFAULT 'not_started',
                  result TEXT NOT NULL DEFAULT '{}',
                  UNIQUE(caller, idem));
                CREATE INDEX IF NOT EXISTS requests_pending ON requests(decision, deadline);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=10000")
            with db:
                yield db
        finally:
            db.close()

    def submit(self, caller, operation, idem):
        if caller != "omarchy" or operation not in OPERATIONS:
            raise RequestError("unauthorized operation")
        if not uuid4(idem):
            raise RequestError("idempotency key must be a random UUIDv4")
        spec = operation_spec(operation, self.connection_id)
        fingerprint = spec_digest(spec)
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM requests WHERE caller=? AND idem=?", (caller, idem)).fetchone()
            if row:
                if row["operation"] != operation or row["spec_hash"] != fingerprint:
                    db.execute("ROLLBACK")
                    raise RequestError("conflicting retry")
                receipt = self.receipt(row["id"], idem)
                db.execute("COMMIT")
                return {"request_id": row["id"], "receipt_token": receipt,
                        "deadline": row["deadline"], "retry": True}
            now = self.clock()
            db.execute("""DELETE FROM requests WHERE deadline < ?
                       AND (decision IN ('rejected','unavailable')
                            OR (decision='timed_out' AND (closed=1 OR start_attempted=0))
                            OR execution IN ('succeeded','failed','indeterminate'))""",
                       (now - RECEIPT_RETENTION_SECONDS,))
            active, total = db.execute("""SELECT COUNT(CASE WHEN decision IN ('pending','approved')
                                       AND execution='not_started' AND deadline>? THEN 1 END),
                                       COUNT(*) FROM requests""", (now,)).fetchone()
            if active >= MAX_PENDING or total >= MAX_REQUESTS:
                raise RequestError("approval queue is full")
            request_id = str(uuid.uuid4())
            receipt = self.receipt(request_id, idem)
            db.execute("""INSERT INTO requests
                (id,caller,idem,receipt_hash,operation,target,connection_id,grant_name,spec_hash,created,deadline)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (request_id, caller, idem, digest(receipt), operation, spec["target"],
                 self.connection_id, spec["grant"], fingerprint,
                 now, now + spec["window_seconds"]))
            db.execute("COMMIT")
            return {"request_id": request_id, "receipt_token": receipt,
                    "deadline": now + spec["window_seconds"], "retry": False}

    def receipt(self, request_id, idem):
        return hmac.new(self.receipt_key, f"approval-receipt-v1:{request_id}:{idem}".encode(), hashlib.sha256).hexdigest()

    def mark_interrupted_claims(self):
        with self.lock, self.connect() as db:
            db.execute("UPDATE requests SET execution='indeterminate' WHERE execution='claimed'")

    def get(self, request_id, receipt):
        with self.lock, self.connect() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if not row or not isinstance(receipt, str) or not hmac.compare_digest(row["receipt_hash"], digest(receipt)):
                raise RequestError("request unavailable")
            self._expire(db, row)
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            return self._public(row)

    @staticmethod
    def _public(row):
        return {"request_id": row["id"], "operation": row["operation"],
                "target": row["target"], "deadline": row["deadline"],
                "decision": row["decision"], "execution": row["execution"],
                "result": json.loads(row["result"])}

    def _expire(self, db, row):
        if row["decision"] in ("pending", "approved") and row["execution"] == "not_started" and self.clock() >= row["deadline"]:
            db.execute("UPDATE requests SET decision='timed_out' WHERE id=? AND decision IN ('pending','approved') AND execution='not_started'", (row["id"],))

    def expire_all(self):
        with self.lock, self.connect() as db:
            db.execute("UPDATE requests SET decision='timed_out' WHERE decision IN ('pending','approved') AND execution='not_started' AND deadline<=?", (self.clock(),))

    def mark_start_attempt(self, request_id):
        with self.lock, self.connect() as db:
            db.execute("UPDATE requests SET start_attempted=1 WHERE id=?", (request_id,))

    def record_run(self, request_id, run_id):
        if not valid_id(run_id):
            raise RequestError("invalid run identity")
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT run_id FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None or row["run_id"] not in (None, run_id):
                raise RequestError("run does not match request")
            db.execute("UPDATE requests SET run_id=?,start_attempted=1 WHERE id=?", (run_id, request_id))
            db.execute("COMMIT")

    def observe(self, request_id, evidence):
        state = evidence.get("state")
        if state not in ("starting", "waiting", "approved", "rejected", "failed"):
            raise RequestError("invalid native run state")
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None or not row["run_id"] or evidence.get("run_id") != row["run_id"]:
                raise RequestError("run does not match request")
            now = self.clock()
            if now >= row["deadline"]:
                self._expire(db, row)
            elif row["decision"] == "pending":
                if state == "failed":
                    db.execute("UPDATE requests SET decision='unavailable',closed=1 WHERE id=?", (request_id,))
                elif state in ("waiting", "approved", "rejected"):
                    wait = evidence.get("wait_id")
                    started = evidence.get("waiting_since")
                    if (not valid_id(wait) or row["wait_id"] not in (None, wait)
                            or not valid_time(started, row["created"] - 5, min(now + 5, row["deadline"]))):
                        raise RequestError("wait does not match request")
                    decision = state if state in ("approved", "rejected") else "pending"
                    if decision != "pending" and not valid_time(
                        evidence.get("resolved_at"), started, min(now + 5, row["deadline"]),
                    ):
                        raise RequestError("decision is late or out of order")
                    db.execute("""UPDATE requests SET decision=?,wait_id=?,last_observed=?,flow_pending=1,closed=?
                                  WHERE id=?""", (decision, wait, now, int(decision != "pending"), request_id))
            db.execute("COMMIT")

    def claim(self, request_id):
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if not row:
                db.execute("ROLLBACK")
                return None
            # Approval at the deadline is too late even if callback arrived first.
            if row["decision"] != "approved" or not row["flow_pending"] or not row["run_id"] or not row["wait_id"] or self.clock() >= row["deadline"] or row["execution"] != "not_started":
                db.execute("COMMIT")
                return None
            try:
                spec = operation_spec(row["operation"], self.connection_id)
                valid = (row["spec_hash"] == spec_digest(spec) and row["connection_id"] == spec["connection_id"]
                         and row["target"] == spec["target"] and row["grant_name"] == spec["grant"]
                         and row["deadline"] == row["created"] + spec["window_seconds"])
            except (KeyError, TypeError, ValueError):
                valid = False
            if not valid:
                db.execute("UPDATE requests SET execution='failed',result='{}' WHERE id=?", (request_id,))
                db.execute("COMMIT")
                return None
            db.execute("UPDATE requests SET execution='claimed' WHERE id=? AND execution='not_started'", (request_id,))
            db.execute("COMMIT")
            return {**spec, "deadline": row["deadline"]}

    def finish(self, request_id, execution, result=None):
        with self.lock, self.connect() as db:
            db.execute("UPDATE requests SET execution=?, result=? WHERE id=? AND execution='claimed'",
                       (execution, json.dumps(result) if result is not None else "{}", request_id))

    def cancel_expired_claim(self, request_id):
        with self.lock, self.connect() as db:
            db.execute("UPDATE requests SET decision='timed_out', execution='not_started' WHERE id=? AND execution='claimed' AND deadline<=?",
                       (request_id, self.clock()))

    def runnable(self):
        self.expire_all()
        with self.lock, self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM requests WHERE decision='pending' ORDER BY created")]

    def cleanup_batch(self):
        now = self.clock()
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = [dict(row) for row in db.execute(
                """SELECT * FROM requests WHERE decision='timed_out' AND closed=0
                   AND start_attempted=1 AND deadline>? ORDER BY cleanup_checked, created LIMIT 6""",
                (now - RECOVERY_SECONDS,))]
            db.executemany("UPDATE requests SET cleanup_checked=? WHERE id=?", [(now, row["id"]) for row in rows])
            db.execute("COMMIT")
            return rows

    def mark_closed(self, request_id, run_id):
        with self.lock, self.connect() as db:
            db.execute("UPDATE requests SET closed=1 WHERE id=? AND run_id=?", (request_id, run_id))

    def acknowledge_expired(self, request_id):
        with self.lock, self.connect() as db:
            updated = db.execute(
                """UPDATE requests SET closed=1 WHERE id=? AND decision='timed_out'
                   AND start_attempted=1 AND closed=0 AND deadline<=?""",
                (request_id, self.clock() - RECOVERY_SECONDS),
            )
            return updated.rowcount == 1

    def approved_unclaimed(self):
        self.expire_all()
        with self.lock, self.connect() as db:
            return [r[0] for r in db.execute("SELECT id FROM requests WHERE decision='approved' AND execution='not_started'")]

    def metrics(self):
        self.expire_all()
        with self.lock, self.connect() as db:
            rows = db.execute("""SELECT id,operation,target,created,last_observed,decision
                                 FROM requests WHERE decision='pending'
                                 OR (decision='timed_out' AND closed=0 AND start_attempted=1)
                                 OR (decision='unavailable' AND deadline>?)""",
                              (self.clock(),)).fetchall()
        lines = []
        for metric, description in (
            ("pending", "Approval has a saved native human wait."),
            ("stalled", "Approval admission, observation or cancellation needs attention."),
        ):
            lines.extend((f"# HELP open_flow_approval_{metric} {description}", f"# TYPE open_flow_approval_{metric} gauge"))
            for row in rows:
                waiting = row["decision"] == "pending" and row["last_observed"] is not None
                stalled = (row["decision"] != "pending"
                           or self.clock() - (row["last_observed"] or row["created"]) >= STALL_SECONDS)
                if (metric == "pending" and waiting and not stalled) or (metric == "stalled" and stalled):
                    lines.append(f'open_flow_approval_{metric}{{request_id="{row["id"]}",operation="{row["operation"]}",target="{row["target"]}"}} 1')
        return "\n".join(lines) + "\n"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def post_json(url, token, payload, *, idempotency_key, connection_id=None, timeout=8):
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Idempotency-Key": idempotency_key}
    if connection_id is not None:
        headers["X-OO-Connector-App-Id"] = connection_id
    req = urllib.request.Request(url, data=json.dumps(payload, separators=(",", ":")).encode(),
                                 headers=headers, method="POST")
    return request_json(req, timeout)


def request_json(req, timeout, *, context=None):
    raw = request_body(req, timeout, context=context)
    return json.loads(raw) if raw else {}


def request_body(req, timeout, *, context=None):
    opener = urllib.request.build_opener(
        NoRedirect(), urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
    )
    with opener.open(req, timeout=timeout) as response:
        if response.status // 100 != 2:
            raise RuntimeError("upstream request failed")
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise RuntimeError("upstream response too large")
        return raw


def poll_failure(error):
    # Never log response bodies, exceptions, URLs or IDs from the poll.
    if isinstance(error, urllib.error.HTTPError):
        return f"http_{error.code}" if type(error.code) is int and 400 <= error.code <= 599 else "http"
    if isinstance(error, http.client.HTTPException):
        return "http_protocol"
    if isinstance(error, sqlite3.Error):
        return "storage"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, OSError):
        return "transport"
    if isinstance(error, (ValueError, TypeError, KeyError, AttributeError)):
        return "invalid_response"
    return "internal"


class DiscordPoll:
    def __init__(self, *, webhook_token, bot_token, channel_id, bot_id, approver_id):
        if not all(map(snowflake, (channel_id, bot_id, approver_id))) or bot_id == approver_id:
            raise ValueError("invalid Discord configuration")
        self.webhook_token, self.bot_token = webhook_token, bot_token
        self.channel_id, self.bot_id, self.approver_id = channel_id, bot_id, approver_id

    @staticmethod
    def question(row):
        deadline = datetime.fromtimestamp(row["deadline"], timezone.utc).strftime("%H:%M:%S UTC")
        scope = row.get("scope", TIMED_SCOPE)
        if scope == TIMED_SCOPE:
            action = "reading the AI-Access vault name"
        elif scope == VAULT_READ_SCOPE:
            action = "read-only access to items in the AI-Access vault"
        elif scope == VAULT_WRITE_SCOPE:
            action = VAULT_WRITE_POLL
        else:
            action = f"access to the {PRIVILEGED_MCP[scope][0]} MCP connection"
        return f"Allow {action} for 5 minutes? Request {row['id']}. Vote before {deadline}."

    def discord(self, method, path):
        req = urllib.request.Request(
            DISCORD_API + "/channels/" + self.channel_id + path,
            headers={"Authorization": "Bot " + self.bot_token, "User-Agent": "DiscordBot (https://github.com/jlengelbrecht/prox-ops, 1)"},
            method=method,
        )
        return request_json(req, 3)

    def announce(self, row):
        payload = {"request_id": row["id"], "deadline": int(row["deadline"])}
        if row.get("scope", TIMED_SCOPE) != TIMED_SCOPE:
            payload["scope"] = row["scope"]
        result = post_json(POLL_WEBHOOK, self.webhook_token, payload, idempotency_key=row["id"], timeout=8)
        message_id = result.get("message_id")
        if not snowflake(message_id):
            raise ValueError("invalid poll acknowledgement")
        return message_id

    def validate(self, row, message):
        if (message.get("id") != row["message_id"] or message.get("channel_id") != self.channel_id
                or message.get("author", {}).get("id") != self.bot_id
                or message.get("author", {}).get("bot") is not True):
            raise ValueError("unexpected approval message")
        poll = message["poll"]
        answers = poll["answers"]
        question = self.question(row)
        # Polls posted before the workflow update can still be awaiting a vote.
        legacy_question = f"Omarchy: allow {question.removeprefix('Allow ')}"
        if (poll["question"]["text"] not in (question, legacy_question) or poll.get("allow_multiselect") is not False
                or len(answers) != 2):
            raise ValueError("unexpected approval question")
        choices = {answer["poll_media"]["text"]: answer["answer_id"] for answer in answers}
        if (set(choices) != {"Approve", "Reject"} or len(set(choices.values())) != 2
                or any(type(value) is not int or value < 1 for value in choices.values())):
            raise ValueError("unexpected approval choices")
        return choices

    def vote(self, path, choices):
        def selected(label):
            # This is a private approval channel. Read one bounded page from the
            # beginning and match the configured account locally. A full page
            # is ambiguous, so leave the request pending instead of guessing.
            result = self.discord("GET", f"{path}/answers/{choices[label]}?limit=100")
            users = result["users"]
            if not isinstance(users, list) or len(users) >= 100:
                raise ValueError("incomplete account list")
            for user in users:
                if not isinstance(user, dict) or not snowflake(user.get("id")):
                    raise ValueError("invalid account")
            return any(user["id"] == self.approver_id and user.get("bot", False) is False for user in users)

        if selected("Reject"):
            return "rejected"
        return "approved" if selected("Approve") else None

    def check(self, row, *, expired=False):
        message_id = row["message_id"]
        message = self.discord("GET", f"/messages/{message_id}")
        row["stage"] = "validate"
        choices = self.validate(row, message)
        path = f"/polls/{message_id}"
        finalized = message["poll"].get("results", {}).get("is_finalized") is True
        if expired:
            row["stage"] = "cleanup"
            if not finalized:
                self.discord("POST", path + "/expire")
            return None
        # Freeze the native vote before treating it as a verdict. Re-read the voter
        # afterwards because Discord permits vote changes while a poll is open.
        if not finalized:
            row["stage"] = "reviewer"
            if self.vote(path, choices) is None:
                row["stage"] = "waiting_reviewer"
                return None
            row["stage"] = "close"
            closed = self.discord("POST", path + "/expire")
            if self.validate(row, closed) != choices:
                raise ValueError("approval choices changed")
            if closed["poll"].get("results", {}).get("is_finalized") is not True:
                row["stage"] = "waiting_finalization"
                return None
        row["stage"] = "final_reviewer"
        return self.vote(path, choices)


# Temporary startup diagnostic. The suffix digest and original deadline window
# bind this read to one expired request without putting its ID in Git.
_DIAGNOSTIC_SUFFIX = "61d5c8e2df3b8d67039de8375e3d27f059dfe289f311c173801c87b48144144e"
_DIAGNOSTIC_DEADLINE = 1797551656  # 2026-12-17 23:54:16 UTC


def expired_unifi_result(access):
    now = access.store.clock()
    if access.scope != "unifi-mcp" or not _DIAGNOSTIC_DEADLINE + 60 < now < _DIAGNOSTIC_DEADLINE + 10800:
        return "unavailable"
    with closing(sqlite3.connect(Path(access.store.path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT id, message_id, deadline FROM discord_access_windows
            WHERE spec_hash=? AND decision='pending' AND closed=1 AND expires_at IS NULL
              AND deadline BETWEEN ? AND ?
        """, (access.fingerprint, _DIAGNOSTIC_DEADLINE - 60, _DIAGNOSTIC_DEADLINE + 60)).fetchall()
    matches = [candidate for candidate in rows if uuid4(candidate["id"])
               and hashlib.sha256(candidate["id"][-6:].encode()).hexdigest() == _DIAGNOSTIC_SUFFIX]
    if len(matches) != 1 or not snowflake(matches[0]["message_id"]):
        return "unavailable"
    row = dict(matches[0], scope=access.scope)
    poll = access.poll
    message = poll.discord("GET", f"/messages/{row['message_id']}")
    choices = poll.validate(row, message)
    if message["poll"].get("results", {}).get("is_finalized") is not True:
        return "unavailable"
    # Ignore which option was selected. Never re-enter the decision path.
    result = "empty"
    for option in choices.values():
        users = poll.discord("GET", f"/polls/{row['message_id']}/answers/{option}?limit=100")["users"]
        if not isinstance(users, list) or len(users) >= 100:
            return "unavailable"
        for user in users:
            if not isinstance(user, dict) or not snowflake(user.get("id")):
                return "unavailable"
            if user["id"] == poll.approver_id and user.get("bot", False) is False:
                result = "matched"
            elif result == "empty":
                result = "unmatched"
    return result


def report_expired_unifi(access):
    try:
        result = expired_unifi_result(access)
    except Exception:
        # Never include a URL, user, credential or API error in logs.
        result = "unavailable"
    print(f"expired_unifi_diagnostic result={result}", flush=True)


class TimedAccess:
    def __init__(self, store, poll, *, scope=TIMED_SCOPE, operation=None):
        self.store, self.poll, self.scope = store, poll, scope
        self.last_report = {}
        self.report_lock = threading.Lock()
        if operation is None:
            operation = (operation_spec(TIMED_OPERATION, self.store.connection_id) if scope == TIMED_SCOPE
                         else {"upstream": PRIVILEGED_MCP[scope][1]})
        self.fingerprint = spec_digest({
            "scope": scope, "access_seconds": ACCESS_SECONDS, "operation": operation,
            "channel": poll.channel_id, "bot": poll.bot_id, "reviewer": poll.approver_id,
        })
        with self.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS discord_access_windows (
                id TEXT PRIMARY KEY, idem TEXT NOT NULL UNIQUE, spec_hash TEXT NOT NULL,
                deadline REAL NOT NULL, decision TEXT NOT NULL DEFAULT 'pending', expires_at REAL,
                message_id TEXT UNIQUE, next_check REAL NOT NULL DEFAULT 0,
                closed INTEGER NOT NULL DEFAULT 0)""")

    def receipt(self, request_id, idem):
        value = f"discord-access-receipt:{self.fingerprint}:{request_id}:{idem}"
        return hmac.new(self.store.receipt_key, value.encode(), hashlib.sha256).hexdigest()

    def submit(self, scope, idem):
        if scope != self.scope or not uuid4(idem):
            raise RequestError("invalid timed access request")
        with self.store.lock, self.store.connect() as db:
            row = db.execute("SELECT * FROM discord_access_windows WHERE idem=?", (idem,)).fetchone()
            if row is not None:
                if row["spec_hash"] != self.fingerprint:
                    raise RequestError("approval configuration changed")
                return self.admission(row["id"], idem, row["deadline"], retry=True)
            now = self.store.clock()
            db.execute("DELETE FROM discord_access_windows WHERE deadline < ?", (now - RECEIPT_RETENTION_SECONDS,))
            active, total = db.execute("""SELECT COUNT(CASE WHEN decision='pending' AND deadline>?
                THEN 1 END), COUNT(*) FROM discord_access_windows""", (now,)).fetchone()
            if active >= MAX_PENDING or total >= MAX_REQUESTS:
                raise RequestError("approval queue is full")
            request_id = str(uuid.uuid4())
            deadline = int(now) + OPERATIONS[TIMED_OPERATION]["window_seconds"]
            db.execute("INSERT INTO discord_access_windows(id, idem, spec_hash, deadline) VALUES (?, ?, ?, ?)",
                       (request_id, idem, self.fingerprint, deadline))
        return self.admission(request_id, idem, deadline, retry=False)

    def admission(self, request_id, idem, deadline, *, retry):
        return {"request_id": request_id, "receipt_token": self.receipt(request_id, idem),
                "deadline": deadline, "retry": retry}

    def status(self, request_id, receipt):
        if not uuid4(request_id) or not isinstance(receipt, str):
            raise RequestError("request unavailable")
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM discord_access_windows WHERE id=?", (request_id,)).fetchone()
        if (row is None or row["spec_hash"] != self.fingerprint
                or not hmac.compare_digest(self.receipt(request_id, row["idem"]), receipt)):
            raise RequestError("request unavailable")
        decision = row["decision"]
        now = self.store.clock()
        if decision == "pending" and now >= row["deadline"]:
            decision = "timed_out"
        if decision == "approved" and now >= row["expires_at"]:
            decision = "expired"
        return {"request_id": request_id, "scope": self.scope, "decision": decision,
                "deadline": row["deadline"], "expires_at": row["expires_at"]}

    def reconcile(self):
        now = self.store.clock()
        with self.store.connect() as db:
            rows = db.execute("""SELECT * FROM discord_access_windows
                WHERE decision='pending' AND closed=0 AND spec_hash=? AND next_check<=?
                AND (deadline>? OR (deadline>? AND message_id IS NOT NULL))
                ORDER BY next_check LIMIT ?""",
                (self.fingerprint, now, now, now - 3600, MAX_PENDING)).fetchall()
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(self.advance, ({**row, "scope": self.scope} for row in rows)))

    def report(self, stage, reason):
        now = time.monotonic()
        with self.report_lock:
            key = stage, reason
            if key in self.last_report and now - self.last_report[key] < 60:
                return
            self.last_report[key] = now
        print(f"discord_approval scope={self.scope} stage={stage} reason={reason}", flush=True)

    def advance(self, row):
        now = self.store.clock()
        with self.store.connect() as db:
            db.execute("UPDATE discord_access_windows SET next_check=? WHERE id=?",
                       (now + POLL_CHECK_SECONDS, row["id"]))
        row["stage"] = "announce"
        try:
            if row["message_id"] is None:
                # Discord's enforced nonce deduplicates only recent messages.
                if now >= row["deadline"] - OPERATIONS[TIMED_OPERATION]["window_seconds"] + POLL_POST_RETRY_SECONDS:
                    return
                message_id = self.poll.announce(row)
                row["stage"] = "store_message"
                with self.store.connect() as db:
                    db.execute("UPDATE discord_access_windows SET message_id=? WHERE id=? AND message_id IS NULL",
                               (message_id, row["id"]))
                return
            expired = now >= row["deadline"]
            row["stage"] = "message"
            decision = self.poll.check(row, expired=expired)
            if not expired and decision is None:
                self.report(row["stage"], "pending")
                return
            row["stage"] = "store_decision"
            now = self.store.clock()
            with self.store.connect() as db:
                if expired:
                    db.execute("UPDATE discord_access_windows SET closed=1 WHERE id=?", (row["id"],))
                elif decision in ("approved", "rejected"):
                    expires = now + ACCESS_SECONDS if decision == "approved" else None
                    db.execute("""UPDATE discord_access_windows SET decision=?, expires_at=?, closed=1
                        WHERE id=? AND decision='pending' AND deadline>?""",
                        (decision, expires, row["id"], now))
        except (OSError, http.client.HTTPException, ValueError, RuntimeError, TypeError, KeyError,
                AttributeError, sqlite3.Error) as error:
            # Retry using the stored message. Never infer a verdict from a failed exchange.
            self.report(row["stage"], poll_failure(error))

    def run(self):
        while True:
            try:
                self.reconcile()
            except Exception as error:
                # A worker exception propagates through executor.map. Keep this scope alive
                # without printing an upstream traceback or granting a pending request.
                self.report("reconcile", poll_failure(error))
            time.sleep(RECONCILE_PAUSE_SECONDS)


def connect_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9]{26}", value) is not None


def recipient_certificate(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise RequestError("invalid AI-Access recipient certificate")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if not re.fullmatch(
        r"-----BEGIN CERTIFICATE-----\n(?:[A-Za-z0-9+/=]{1,76}\n)+-----END CERTIFICATE-----\n?",
        value,
    ):
        raise RequestError("invalid AI-Access recipient certificate")
    return (value.removesuffix("\n") + "\n").encode("ascii")


def seal_vault_result(protected, certificate, timeout):
    # CMS AuthEnvelopedData encrypts and authenticates the result for the caller.
    # The only certificate supplied to OpenSSL is the public recipient certificate.
    # Keep both the certificate and the plaintext off the filesystem.
    try:
        with os.fdopen(os.memfd_create("ai-access-recipient", os.MFD_CLOEXEC), "w+b") as fd:
            fd.write(certificate)
            fd.flush()
            fd.seek(0)
            result = subprocess.run(
                ["/usr/bin/openssl", "cms", "-encrypt", "-aes-256-gcm", "-binary",
                 "-outform", "DER", "-recip", f"/proc/self/fd/{fd.fileno()}"],
                input=json.dumps(protected, separators=(",", ":")).encode(),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                pass_fds=(fd.fileno(),), timeout=timeout, check=True,
            )
    except (OSError, subprocess.SubprocessError):
        raise RequestError("AI-Access result encryption failed") from None
    return {"vault_read_secret": {"cms_base64": base64.b64encode(result.stdout).decode("ascii")}}


class VaultWriteIdentity:
    def __init__(self):
        with os.fdopen(os.memfd_create("ai-access-write-key", os.MFD_CLOEXEC), "w+b") as key:
            result = subprocess.run(
                ["/usr/bin/openssl", "req", "-x509", "-newkey", "ec",
                 "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc", "-subj", "/CN=AI-Access write", "-days", "365",
                 "-keyout", f"/proc/self/fd/{key.fileno()}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pass_fds=(key.fileno(),),
                timeout=CONNECTOR_TIMEOUT_SECONDS, check=True,
            )
            self.private = key.read()
        if not self.private:
            raise ValueError("invalid write identity")
        self.certificate = recipient_certificate(result.stdout.decode("ascii")).decode("ascii")

    def decrypt(self, encoded, timeout):
        if not isinstance(encoded, str):
            raise RequestError("invalid AI-Access write envelope")
        try:
            ciphertext = base64.b64decode(encoded, validate=True)
            # Reject legacy unauthenticated EnvelopedData. The outer ContentInfo
            # must be AuthEnvelopedData and the cipher must be AES-256-GCM.
            with os.fdopen(os.memfd_create("ai-access-write-key", os.MFD_CLOEXEC), "w+b") as key:
                key.write(self.private)
                key.flush()
                key.seek(0)
                info = subprocess.run(
                    ["/usr/bin/openssl", "cms", "-cmsout", "-print", "-inform", "DER"],
                    input=ciphertext, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True,
                ).stdout
                if (not info.startswith(b"CMS_ContentInfo: \n  contentType: id-smime-ct-authEnvelopedData ")
                        or b"contentEncryptionAlgorithm: \n        algorithm: aes-256-gcm " not in info):
                    raise ValueError("invalid encrypted content type")
                result = subprocess.run(
                    ["/usr/bin/openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
                     "-inkey", f"/proc/self/fd/{key.fileno()}"],
                    input=ciphertext, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    pass_fds=(key.fileno(),), timeout=timeout, check=True,
                )
            return json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RequestError("AI-Access write envelope failed authentication") from None


class VaultAccess:
    def __init__(self, store, poll, *, vault_id, connect_token, context, write=False):
        if not connect_id(vault_id):
            raise ValueError("invalid AI-Access vault binding")
        self.store, self.vault_id = store, vault_id
        self.connect_token, self.context = connect_token, context
        operations = list(VAULT_READ_PHASES)
        scope = VAULT_READ_SCOPE
        self.write_identity = None
        if write:
            operations.extend(VAULT_WRITE_METHODS)
            scope = VAULT_WRITE_SCOPE
            self.write_identity = VaultWriteIdentity()
        self.window = TimedAccess(store, poll, scope=scope, operation={
            "vault_id": vault_id, "operations": operations, "delivery": "cms-aes-256-gcm",
        })
        with self.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS ai_access_recipients (
                request_id TEXT PRIMARY KEY, cert_digest TEXT NOT NULL, expires_at REAL NOT NULL
            )""")

            if write:
                db.execute("""CREATE TABLE IF NOT EXISTS ai_access_mutations (
                    request_id TEXT NOT NULL, mutation_id TEXT NOT NULL, expires_at REAL NOT NULL,
                    PRIMARY KEY (request_id, mutation_id)
                )""")

    def request_access(self, args):
        certificate = recipient_certificate(args["recipient_certificate"])
        cert_digest = hashlib.sha256(certificate).hexdigest()
        with self.store.lock:
            request = self.window.submit(self.window.scope, args["idempotency_token"])
            with self.store.connect() as db:
                db.execute("DELETE FROM ai_access_recipients WHERE expires_at<=?", (self.store.clock(),))
                db.execute("INSERT OR IGNORE INTO ai_access_recipients VALUES (?, ?, ?)",
                           (request["request_id"], cert_digest, request["deadline"] + ACCESS_SECONDS))
                row = db.execute("SELECT cert_digest FROM ai_access_recipients WHERE request_id=?",
                                 (request["request_id"],)).fetchone()
            if row is None or not hmac.compare_digest(row["cert_digest"], cert_digest):
                raise RequestError("AI-Access request is bound to a different recipient")
        return request

    def call(self, args):
        phase = args.get("phase")
        receipt = {"phase", "request_id", "receipt_token"}
        if phase == "request" and set(args) == {"phase", "idempotency_token", "recipient_certificate"}:
            return self.request_access(args)
        if phase == "status" and set(args) == receipt:
            status = self.window.status(args["request_id"], args["receipt_token"])
            if self.write_identity is not None and status["decision"] == "approved":
                status["write_recipient_certificate"] = self.write_identity.certificate
            return status
        read = receipt | {"recipient_certificate"}
        if phase == "list_items" and set(args) == read:
            path = "items"
        elif phase == "get_item" and set(args) == read | {"item_id"} and connect_id(args["item_id"]):
            path = "items/" + args["item_id"]
        elif (phase == "get_file" and set(args) == read | {"item_id", "file_id"}
              and connect_id(args["item_id"]) and connect_id(args["file_id"])):
            path = f"items/{args['item_id']}/files/{args['file_id']}/content"
        elif self.write_identity is not None and isinstance(phase, str) and phase in VAULT_WRITE_METHODS:
            required = read | {"mutation_id", "write_secret"}
            if phase == "replace_item":
                required |= {"item_id"}
            if set(args) != required or not uuid4(args["mutation_id"]):
                raise RequestError("invalid AI-Access write arguments")
            if phase == "replace_item" and not connect_id(args["item_id"]):
                raise RequestError("invalid AI-Access item ID")
            path = "items" if phase == "create_item" else "items/" + args["item_id"]
        else:
            raise RequestError("invalid AI-Access arguments")

        approval = self.window.status(args["request_id"], args["receipt_token"])
        if approval["decision"] != "approved":
            raise RequestError("AI-Access approval is not active")
        certificate = recipient_certificate(args["recipient_certificate"])
        with self.store.connect() as db:
            binding = db.execute("SELECT cert_digest FROM ai_access_recipients WHERE request_id=?",
                                 (args["request_id"],)).fetchone()
        cert_digest = hashlib.sha256(certificate).hexdigest()
        if binding is None or not hmac.compare_digest(binding["cert_digest"], cert_digest):
            raise RequestError("AI-Access receipt is bound to a different recipient")
        remaining = approval["expires_at"] - self.store.clock()
        if remaining <= 0:
            raise RequestError("AI-Access approval expired")
        method = VAULT_WRITE_METHODS.get(phase, "GET")
        headers = {"Authorization": f"Bearer {self.connect_token}"}
        data = None
        if method != "GET":
            # Check that the bound certificate can receive the result before claiming a mutation.
            seal_vault_result({}, certificate, min(CONNECTOR_TIMEOUT_SECONDS, remaining))
            remaining = approval["expires_at"] - self.store.clock()
            if remaining <= 0:
                raise RequestError("AI-Access approval expired")
            data = self.prepare_write(args, approval["expires_at"], remaining)
            headers["Content-Type"] = "application/json"
            remaining = approval["expires_at"] - self.store.clock()
            if remaining <= 0:
                raise RequestError("AI-Access approval expired")
        request = urllib.request.Request(
            f"https://onepassword-connect:8443/v1/vaults/{self.vault_id}/{path}",
            data=data, headers=headers, method=method,
        )
        try:
            if phase == "get_file":
                raw = request_body(request, min(CONNECTOR_TIMEOUT_SECONDS, remaining), context=self.context)
                protected = {"file_base64": base64.b64encode(raw).decode("ascii")}
            else:
                result = request_json(request, min(CONNECTOR_TIMEOUT_SECONDS, remaining), context=self.context)
                if phase == "list_items":
                    if not isinstance(result, list) or any(
                        item.get("vault", {}).get("id") != self.vault_id for item in result
                    ):
                        raise RequestError("AI-Access item list failed identity verification")
                    protected = {"items": result}
                else:
                    if (not isinstance(result, dict) or not connect_id(result.get("id"))
                            or ("item_id" in args and result["id"] != args["item_id"])
                            or result.get("vault", {}).get("id") != self.vault_id):
                        raise RequestError("AI-Access item failed identity verification")
                    protected = {"item": result}
            remaining = approval["expires_at"] - self.store.clock()
            if remaining <= 0:
                raise RequestError("AI-Access approval expired")
            sealed = seal_vault_result(protected, certificate, min(CONNECTOR_TIMEOUT_SECONDS, remaining))
            if self.store.clock() >= approval["expires_at"]:
                raise RequestError("AI-Access approval expired")
            return sealed
        except (RequestError, OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
            if method != "GET":
                raise RequestError("AI-Access write could not be confirmed. Check the vault before retrying.") from None
            raise

    def prepare_write(self, args, expires_at, remaining):
        body = self.write_identity.decrypt(args["write_secret"], min(CONNECTOR_TIMEOUT_SECONDS, remaining))
        expected = {key: args[key] for key in ("phase", "request_id", "mutation_id")}
        if "item_id" in args:
            expected["item_id"] = args["item_id"]
        if not isinstance(body, dict) or {key: value for key, value in body.items() if key != "item"} != expected:
            raise RequestError("AI-Access write envelope does not match the request")
        item = body.get("item")
        if (not isinstance(item, dict) or not item
                or ("vault" in item and item["vault"] != {"id": self.vault_id})
                or ("id" in item and item["id"] != args.get("item_id"))
                or (args["phase"] == "create_item" and "id" in item)):
            raise RequestError("invalid AI-Access item")
        item["vault"] = {"id": self.vault_id}
        if "item_id" in args:
            item["id"] = args["item_id"]
        data = json.dumps(item, allow_nan=False).encode()
        with self.store.connect() as db:
            db.execute("DELETE FROM ai_access_mutations WHERE expires_at<=?", (self.store.clock(),))
            claim = db.execute("INSERT OR IGNORE INTO ai_access_mutations VALUES (?, ?, ?)",
                               (args["request_id"], args["mutation_id"], expires_at))
            if claim.rowcount != 1:
                raise RequestError("AI-Access write already attempted. Check the vault before retrying.")
        return data


def vault_read_tool(write=False):
    tool = {
        "name": VAULT_READ_TOOL,
        "description": "Request Discord approval, check the lease, or read items and attachments in AI-Access.",
        "inputSchema": {
            "type": "object", "properties": {
                "phase": {"type": "string", "enum": ["request", "status", "list_items", "get_item", "get_file"]},
                "idempotency_token": {"type": "string", "format": "uuid"},
                "request_id": {"type": "string", "format": "uuid"},
                "receipt_token": {"type": "string"},
                "recipient_certificate": {"type": "string", "description":
                                          "The same ephemeral PEM public encryption certificate for request and reads."},
                "item_id": {"type": "string", "pattern": "^[a-z0-9]{26}$"},
                "file_id": {"type": "string", "pattern": "^[a-z0-9]{26}$"},
            },
            "required": ["phase"], "additionalProperties": False,
        },
    }

    if write:
        tool["name"] = VAULT_WRITE_TOOL
        tool["description"] = "Request separate Discord approval to read, create, and edit items in AI-Access."
        properties = tool["inputSchema"]["properties"]
        properties["phase"]["enum"].extend(VAULT_WRITE_METHODS)
        properties["mutation_id"] = {"type": "string", "format": "uuid"}
        properties["write_secret"] = {"type": "string", "description": "Base64 CMS envelope encrypted to the approved write recipient."}
    return tool


class Relay:
    def __init__(self, store, flow_url, flow_token, connector_url, connector_token, *, timed=None, vault_read=None, vault_write=None):
        self.store, self.flow_url, self.flow_token = store, flow_url, flow_token
        self.connector_url, self.connector_token = connector_url, connector_token
        self.timed, self.vault_read, self.vault_write = timed, vault_read, vault_write

    def read_within_window(self, request_id, receipt):
        access = self.timed.status(request_id, receipt)
        if access["decision"] != "approved":
            raise RequestError("access window is not open")
        remaining = access["expires_at"] - self.store.clock()
        if remaining <= 0:
            raise RequestError("access window is not open")
        spec = operation_spec(TIMED_OPERATION, self.store.connection_id)
        response = post_json(self.connector_url + "/v1/actions/" + spec["tool"],
                             self.connector_token, {"input": spec["arguments"]},
                             idempotency_key="timed:" + str(uuid.uuid4()), connection_id=spec["connection_id"],
                             timeout=min(CONNECTOR_TIMEOUT_SECONDS, remaining))
        if self.store.clock() >= access["expires_at"]:
            raise RequestError("access window closed before the result arrived")
        return approved_vault_result(response, spec["expected_vault"])

    def drive(self, row):
        request_id = row["id"]
        run_id = row["run_id"]
        request = {"request_id": request_id, "operation": row["operation"],
                   "target": row["target"], "deadline": row["deadline"]}
        try:
            if row["decision"] == "timed_out":
                path = "/expire" if run_id is None else "/cancel"
                result = post_json(self.flow_url + path, self.flow_token, request if run_id is None else {"run_id": run_id},
                                   idempotency_key=request_id, timeout=10)
                if result.get("state") == "closed":
                    cleaned_run = result.get("run_id")
                    self.store.record_run(request_id, cleaned_run)
                    self.store.mark_closed(request_id, cleaned_run)
                return
            if self.store.clock() >= row["deadline"]:
                return
            if run_id is None:
                self.store.mark_start_attempt(request_id)
                result = post_json(self.flow_url + "/start", self.flow_token, request, idempotency_key=request_id, timeout=6)
                self.store.record_run(request_id, result.get("run_id"))
                return
            evidence = post_json(self.flow_url + "/observe", self.flow_token, {"run_id": run_id, **request},
                                 idempotency_key=request_id, timeout=6)
            self.store.observe(request_id, evidence)
        except (OSError, ValueError, RuntimeError, RequestError, TypeError, AttributeError, sqlite3.IntegrityError):
            # Reconciliation retries until the deadline; stalled requests alert.
            return

    def execute(self, request_id):
        row = self.store.claim(request_id)
        if row is None:
            return
        spec = row
        try:
            remaining = row["deadline"] - self.store.clock()
            if remaining <= 0:
                self.store.cancel_expired_claim(request_id)
                return
            response = post_json(self.connector_url + "/v1/actions/" + spec["tool"],
                                 self.connector_token, {"input": spec["arguments"]},
                                 idempotency_key="approval:" + request_id, connection_id=spec["connection_id"],
                                 timeout=min(CONNECTOR_TIMEOUT_SECONDS, remaining))
            result = approved_vault_result(response, spec.get("expected_vault"))
            self.store.finish(request_id, "succeeded", result)
        except urllib.error.HTTPError as error:
            self.store.finish(request_id, "indeterminate" if error.code >= 500 else "failed")
        except OSError:
            self.store.finish(request_id, "indeterminate")
        except (ValueError, RuntimeError):
            self.store.finish(request_id, "failed")

    def reconcile(self):
        if not self.flow_token:
            # The health heartbeat still checks the receipt database.
            with self.store.connect() as db:
                db.execute("SELECT 1").fetchone()
            return
        # No execution workers from the preceding cycle are still running.
        self.store.mark_interrupted_claims()
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(self.drive, self.store.runnable()))
            list(workers.map(self.execute, self.store.approved_unclaimed()))
            list(workers.map(self.drive, self.store.cleanup_batch()))


def timed_tools():
    receipt = {"request_id": {"type": "string", "format": "uuid"}, "receipt_token": {"type": "string"}}
    definitions = (
        ("request_timed_access", "Request five minutes of access via Discord. Poll timed_access_status with the private receipt.",
         {"scope": {"type": "string", "enum": [TIMED_SCOPE]},
          "idempotency_token": {"type": "string", "format": "uuid", "description": "A fresh UUIDv4 for each request."}}),
        ("timed_access_status", "Check for approval, rejection, timeout, or expiry using the private receipt.", receipt),
        ("read_approved_vault_metadata", "Read the Homelab AI-Access vault name while the approved receipt is active.", receipt),
    )
    return [{"name": name, "description": description,
             "inputSchema": {"type": "object", "properties": properties,
                             "required": list(properties), "additionalProperties": False}}
            for name, description, properties in definitions]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # Never log request bodies, receipts, tokens, or provider results.
        pass

    def answer(self, code, body, content_type="application/json"):
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self, name):
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer " + os.environ[name]
        return hmac.compare_digest(supplied, expected)

    def read_json(self, max_size=MAX_BODY):
        size = int(self.headers.get("Content-Length", "0"))
        if size < 1 or size > max_size:
            raise RequestError("invalid body")
        body = json.loads(self.rfile.read(size))
        if not isinstance(body, dict):
            raise RequestError("invalid body")
        return body

    def do_GET(self):
        if self.path == "/healthz":
            healthy = time.monotonic() - self.server.last_reconcile < RECONCILE_STALE_SECONDS
            return self.answer(200 if healthy else 503, {"ok": healthy})
        if self.path == "/metrics" and self.authorized("METRICS_TOKEN"):
            return self.answer(200, self.server.relay.store.metrics(), "text/plain; version=0.0.4")
        self.answer(404, {"error": "not found"})

    def timed_call(self, name, args):
        relay = self.server.relay
        if name == VAULT_READ_TOOL:
            if relay.vault_read is None:
                raise RequestError("AI-Access vault reads are unavailable")
            return relay.vault_read.call(args)
        if name == VAULT_WRITE_TOOL:
            if relay.vault_write is None:
                raise RequestError("AI-Access vault writes are unavailable")
            return relay.vault_write.call(args)
        if relay.timed is None:
            raise RequestError("timed approval unavailable")
        if name == "request_timed_access" and set(args) == {"scope", "idempotency_token"}:
            return relay.timed.submit(args["scope"], args["idempotency_token"])
        if set(args) == {"request_id", "receipt_token"}:
            if name == "timed_access_status":
                return relay.timed.status(args["request_id"], args["receipt_token"])
            if name == "read_approved_vault_metadata":
                return relay.read_within_window(args["request_id"], args["receipt_token"])
        raise RequestError("unknown tool or invalid arguments")

    def do_POST(self):
        try:
            if self.path == "/mcp" and self.authorized("MCP_TOKEN"):
                body = self.read_json(MAX_VAULT_WRITE_BODY)
                method, req_id = body.get("method"), body.get("id")
                params = body.get("params", {})
                if not isinstance(params, dict):
                    raise RequestError("invalid parameters")
                if (int(self.headers["Content-Length"]) > MAX_BODY
                        and (method != "tools/call" or params.get("name") != VAULT_WRITE_TOOL
                             or not isinstance(params.get("arguments"), dict)
                             or params["arguments"].get("phase") not in VAULT_WRITE_METHODS)):
                    raise RequestError("invalid body")
                if method == "notifications/initialized":
                    return self.answer(202, {})
                if method == "initialize":
                    result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                              "serverInfo": {"name": "open-flow-approval", "version": "1.0.0"}}
                elif method == "tools/list":
                    result = {"tools": [
                        {"name": "request_approval", "description": "Request a fixed approval operation",
                         "inputSchema": {"type": "object", "properties": {
                             "operation": {"type": "string", "enum": list(OPERATIONS)},
                             "idempotency_token": {"type": "string", "format": "uuid",
                                                 "description": "Generate a fresh random UUIDv4 for each request."}},
                             "required": ["operation", "idempotency_token"], "additionalProperties": False}},
                        {"name": "approval_status", "description": "Read your private approval receipt",
                         "inputSchema": {"type": "object", "properties": {
                             "request_id": {"type": "string"}, "receipt_token": {"type": "string"}},
                             "required": ["request_id", "receipt_token"], "additionalProperties": False}}]
                        if self.server.relay.flow_token else []}
                    if self.server.relay.timed is not None:
                        result["tools"].extend(timed_tools())
                    if self.server.relay.vault_read is not None:
                        result["tools"].append(vault_read_tool())
                    if self.server.relay.vault_write is not None:
                        result["tools"].append(vault_read_tool(write=True))
                elif method == "tools/call":
                    args = params.get("arguments", {})
                    if not isinstance(args, dict):
                        raise RequestError("invalid arguments")
                    if self.server.relay.flow_token and params.get("name") == "request_approval":
                        result_value = self.server.relay.store.submit("omarchy", args.get("operation"), args.get("idempotency_token"))
                    elif self.server.relay.flow_token and params.get("name") == "approval_status":
                        result_value = self.server.relay.store.get(args.get("request_id"), args.get("receipt_token"))
                    else:
                        try:
                            result_value = self.timed_call(params.get("name"), args)
                        except RequestError as error:
                            return self.answer(200, {"jsonrpc": "2.0", "id": req_id, "result": {
                                "content": [{"type": "text", "text": str(error)}], "isError": True}})
                        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
                            return self.answer(200, {"jsonrpc": "2.0", "id": req_id, "result": {
                                "content": [{"type": "text", "text": "Protected read failed."}], "isError": True}})
                    # Keep receipt tokens out of the relay's text block. Vault read
                    # results are already encrypted for the requesting client.
                    result = {"content": [{"type": "text", "text": "See the structured approval response."}],
                              "structuredContent": result_value, "isError": False}
                else:
                    raise RequestError("unknown method")
                return self.answer(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
        except (RequestError, ValueError, TypeError):
            return self.answer(400, {"error": "request unavailable"})
        self.answer(404, {"error": "not found"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--acknowledge-expired")
    args = parser.parse_args()
    required = ("MCP_TOKEN", "METRICS_TOKEN", "CONNECTOR_TOKEN", "RECEIPT_KEY")
    if any(not os.environ.get(name) for name in required):
        raise SystemExit("missing relay credential")
    connection_id = os.environ.get("HOMELAB_CONNECTION_ID")
    if not connection_id or connection_id == "homelab-ai-access":
        raise SystemExit("exact Homelab connection ID required")
    store = Store(os.environ.get("DB_PATH", "/data/approvals.sqlite3"),
                  connection_id=connection_id, receipt_key=os.environ["RECEIPT_KEY"])
    if args.acknowledge_expired:
        if not store.acknowledge_expired(args.acknowledge_expired):
            raise SystemExit("expired cleanup record unavailable")
        print("expired cleanup acknowledged")
        return
    fields = {
        "webhook_token": "DISCORD_APPROVAL_WEBHOOK_TOKEN",
        "bot_token": "DISCORD_APPROVAL_BOT_TOKEN",
        "channel_id": "DISCORD_APPROVAL_CHANNEL_ID",
        "bot_id": "DISCORD_APPROVAL_BOT_ID",
        "approver_id": "DISCORD_APPROVAL_APPROVER_ID",
    }
    config = {key: os.environ.get(variable) for key, variable in fields.items()}
    timed = None
    vault_read = None
    vault_write = None
    privileged_windows = {}
    if all(config.values()):
        try:
            discord = DiscordPoll(**config)
            timed = TimedAccess(store, discord)
            privileged_windows = {scope: TimedAccess(store, discord, scope=scope) for scope in PRIVILEGED_MCP}
        except ValueError:
            print("Discord timed access disabled by invalid configuration", flush=True)
    elif any(config.values()):
        print("Discord timed access disabled by incomplete configuration", flush=True)
    def configured_vault(vault_id, token, *, write=False):
        if timed is not None and vault_id and token:
            try:
                context = ssl.create_default_context(cafile="/run/ai-access-connect/tls.crt")
                return VaultAccess(store, discord, context=context, vault_id=vault_id, connect_token=token, write=write)
            except (OSError, ValueError, subprocess.SubprocessError):
                scope = "Read/Write" if write else "Read"
                print(f"AI-Access {scope} disabled by invalid configuration", flush=True)
        return None

    vault_id = os.environ.get("AI_ACCESS_VAULT_ID")
    read_token = os.environ.get("AI_ACCESS_CONNECT_TOKEN")
    write_token = os.environ.get("AI_ACCESS_WRITE_CONNECT_TOKEN")
    vault_read = configured_vault(vault_id, read_token)
    if write_token and write_token == read_token:
        print("AI-Access Read/Write requires a distinct Connect credential", flush=True)
    else:
        vault_write = configured_vault(vault_id, write_token, write=True)
    relay = Relay(store, "http://open-flow.mcp.svc.cluster.local:8081", os.environ.get("APPROVAL_BROKER_TOKEN"),
                  "http://open-connector.mcp.svc.cluster.local:3000", os.environ["CONNECTOR_TOKEN"],
                  timed=timed, vault_read=vault_read, vault_write=vault_write)
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    server.relay = relay
    server.last_reconcile = time.monotonic()

    def loop():
        while True:
            try:
                relay.reconcile()
                server.last_reconcile = time.monotonic()
            except (sqlite3.Error, OSError):
                # An unsuccessful cycle leaves the liveness heartbeat unchanged.
                pass
            time.sleep(RECONCILE_PAUSE_SECONDS)

    threading.Thread(target=loop, daemon=True).start()
    if timed is not None:
        threading.Thread(target=timed.run, daemon=True).start()

    for vault_access in (vault_read, vault_write):
        if vault_access is not None:
            threading.Thread(target=vault_access.window.run, daemon=True).start()

    from privileged_mcp import PrivilegedMcp, PrivilegedMcpHandler

    credentials = {"redfish-mcp": os.environ.get("REDFISH_MCP_TOKEN")}
    listeners = []
    for scope, port in (("proxmox-mcp", 8082), ("unifi-mcp", 8083), ("n8n-mcp", 8084), ("redfish-mcp", 8085)):
        gate_server = ThreadingHTTPServer(("0.0.0.0", port), PrivilegedMcpHandler)
        access = privileged_windows.get(scope)
        gate_server.gates = {}
        if access is not None and (scope not in credentials or credentials[scope]):
            gate = PrivilegedMcp(scope, PRIVILEGED_MCP[scope][1], access, RequestError, token=credentials.get(scope))
            gate_server.gates = {scope + suffix: gate for suffix in ("", ".mcp", ".mcp.svc", ".mcp.svc.cluster.local")}
            threading.Thread(target=access.run, daemon=True).start()
            listeners.append(PRIVILEGED_MCP[scope][0])
        threading.Thread(target=gate_server.serve_forever, daemon=True).start()
    if listeners:
        print(f"Privileged MCP listeners ready for {', '.join(listeners)}", flush=True)
    if "unifi-mcp" in privileged_windows:
        threading.Thread(target=report_expired_unifi, args=(privileged_windows["unifi-mcp"],), daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
