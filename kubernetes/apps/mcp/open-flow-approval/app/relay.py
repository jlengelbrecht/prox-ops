"""Small, fail-closed approval relay. Only fixed operations in OPERATIONS are admitted."""
import argparse
import hashlib
import copy
import hmac
import html
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FILTER_NAME = "__approval_probe_no_such_vault__"
AI_ACCESS_VAULT = "AI-Access"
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
TIMED_OPERATION = "homelab_list_ai_access_vault"
TIMED_SCOPE = "homelab_vault_metadata"
ACCESS_SECONDS = 300
REVIEW_ORIGIN = "https://mcp-approvals.homelab0.org"
REVIEW_PATH = "/review/"


def uuid4(value):
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return False
    return parsed.version == 4 and str(parsed) == value


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def operation_spec(operation, connection_id):
    definition = OPERATIONS[operation]
    return {**copy.deepcopy(definition), "connection_id": connection_id}


def spec_digest(spec):
    return digest(json.dumps(spec, sort_keys=True, separators=(",", ":"), allow_nan=False))


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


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


class TimedAccess:
    def __init__(self, store, *, notification_url, notification_token):
        self.store = store
        self.notification_url = notification_url
        self.notification_token = notification_token
        with self.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS access_windows (
                id TEXT PRIMARY KEY, caller TEXT NOT NULL, idem TEXT NOT NULL,
                spec_hash TEXT NOT NULL, deadline REAL NOT NULL,
                decision TEXT NOT NULL DEFAULT 'pending', expires_at REAL,
                announced INTEGER NOT NULL DEFAULT 0, decided_by TEXT,
                UNIQUE(caller, idem))""")

    def fingerprint(self):
        return spec_digest({
            "scope": TIMED_SCOPE, "access_seconds": ACCESS_SECONDS,
            "operation": operation_spec(TIMED_OPERATION, self.store.connection_id),
        })

    def submit(self, caller, scope, idem):
        if caller != "omarchy" or scope != TIMED_SCOPE or not uuid4(idem):
            raise RequestError("invalid access request")
        with self.store.lock, self.store.connect() as db:
            now = self.store.clock()
            fingerprint = self.fingerprint()
            row = db.execute("SELECT * FROM access_windows WHERE caller=? AND idem=?", (caller, idem)).fetchone()
            if row and row["spec_hash"] != fingerprint:
                raise RequestError("access scope changed")
            if row is None:
                db.execute("DELETE FROM access_windows WHERE deadline < ?", (now - RECEIPT_RETENTION_SECONDS,))
                active, total = db.execute("""SELECT COUNT(CASE WHEN
                    (decision='pending' AND deadline>?) OR (decision='approved' AND expires_at>?)
                    THEN 1 END), COUNT(*) FROM access_windows""", (now, now)).fetchone()
                if active >= MAX_PENDING or total >= MAX_REQUESTS:
                    raise RequestError("approval queue is full")
                request_id = str(uuid.uuid4())
                deadline = now + OPERATIONS[TIMED_OPERATION]["window_seconds"]
                db.execute("""INSERT INTO access_windows (id,caller,idem,spec_hash,deadline)
                           VALUES (?,?,?,?,?)""", (request_id, caller, idem, fingerprint, deadline))
                retry = False
            else:
                request_id, deadline, retry = row["id"], row["deadline"], True
        return {"request_id": request_id, "deadline": deadline, "retry": retry,
                "receipt_token": self.receipt(request_id, idem)}

    def signature(self, payload):
        return hmac.new(self.store.receipt_key, payload.encode(), hashlib.sha256).hexdigest()

    def receipt(self, request_id, idem):
        return self.signature(f"timed-access-receipt:{request_id}:{idem}")

    def status(self, caller, request_id, receipt):
        row = self.lookup(request_id)
        if (row["caller"] != caller or not isinstance(receipt, str)
                or not hmac.compare_digest(self.receipt(request_id, row["idem"]), receipt)):
            raise RequestError("request unavailable")
        return self.state(row)

    def lookup(self, request_id):
        if not uuid4(request_id):
            raise RequestError("request unavailable")
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM access_windows WHERE id=?", (request_id,)).fetchone()
        if row is None or row["spec_hash"] != self.fingerprint():
            raise RequestError("request unavailable")
        return row

    def state(self, row):
        decision = row["decision"]
        now = self.store.clock()
        if decision == "pending" and now >= row["deadline"]:
            decision = "timed_out"
        if decision == "approved" and now >= row["expires_at"]:
            decision = "expired"
        return {"request_id": row["id"], "scope": TIMED_SCOPE, "decision": decision,
                "deadline": row["deadline"], "expires_at": row["expires_at"]}

    def csrf(self, uid, request_id):
        return self.signature(f"timed-access-review:{uid}:{request_id}")

    def decide(self, uid, request_id, csrf, decision):
        if (not valid_id(uid) or decision not in ("approved", "rejected")
                or not isinstance(csrf, str) or not hmac.compare_digest(self.csrf(uid, request_id), csrf)):
            raise RequestError("review unavailable")
        row = self.lookup(request_id)
        with self.store.lock, self.store.connect() as db:
            now = self.store.clock()
            expiry = now + ACCESS_SECONDS if decision == "approved" else None
            update = db.execute("""UPDATE access_windows SET decision=?, decided_by=?, expires_at=?
                                  WHERE id=? AND decision='pending' AND deadline>?""",
                                (decision, uid, expiry, request_id, now))
            if update.rowcount != 1:
                raise RequestError("request is no longer pending")
        return self.state(self.lookup(row["id"]))

    def announce(self):
        with self.store.connect() as db:
            rows = db.execute("""SELECT id,deadline FROM access_windows
                                 WHERE decision='pending' AND deadline>? AND announced=0 AND spec_hash=?
                                 ORDER BY deadline LIMIT 3""",
                              (self.store.clock(), self.fingerprint())).fetchall()
        for row in rows:
            payload = {"request_id": row["id"], "scope": TIMED_SCOPE, "agent": "omarchy",
                       "approval_deadline": row["deadline"], "access_seconds": ACCESS_SECONDS,
                       "review_url": REVIEW_ORIGIN + REVIEW_PATH + row["id"]}
            try:
                result = post_json(self.notification_url, self.notification_token, payload,
                                   idempotency_key=row["id"], timeout=2)
                if result != {"notify_request_id": row["id"]}:
                    continue
            except (OSError, ValueError, RuntimeError):
                continue
            with self.store.connect() as db:
                db.execute("UPDATE access_windows SET announced=1 WHERE id=?", (row["id"],))

    def metrics(self):
        with self.store.connect() as db:
            rows = db.execute("""SELECT id,announced FROM access_windows
                                 WHERE decision='pending' AND deadline>? AND spec_hash=?""",
                              (self.store.clock(), self.fingerprint())).fetchall()
        lines = [
            "# HELP mcp_timed_access_pending A tool access request is waiting for human review.",
            "# TYPE mcp_timed_access_pending gauge",
            "# HELP mcp_timed_access_unannounced A tool access request is awaiting n8n acknowledgement.",
            "# TYPE mcp_timed_access_unannounced gauge",
        ]
        for row in rows:
            metric = "mcp_timed_access_pending" if row["announced"] else "mcp_timed_access_unannounced"
            lines.append(f'{metric}{{request_id="{row["id"]}",scope="{TIMED_SCOPE}"}} 1')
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
    with urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({})).open(req, timeout=timeout) as response:
        if response.status // 100 != 2:
            raise RuntimeError("upstream request failed")
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise RuntimeError("upstream response too large")
        return json.loads(raw) if raw else {}


class Relay:
    def __init__(self, store, flow_url, flow_token, connector_url, connector_token):
        self.store, self.flow_url, self.flow_token = store, flow_url, flow_token
        self.connector_url, self.connector_token = connector_url, connector_token

    def read_within_window(self, timed, caller, request_id, receipt):
        access = timed.status(caller, request_id, receipt)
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
        # No execution workers from the preceding cycle are still running.
        self.store.mark_interrupted_claims()
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(self.drive, self.store.runnable()))
            list(workers.map(self.execute, self.store.approved_unclaimed()))
            list(workers.map(self.drive, self.store.cleanup_batch()))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # Never log request bodies, receipts, tokens, or provider results.
        pass

    def answer(self, code, body, content_type="application/json", *, referrer_policy="no-referrer"):
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", referrer_policy)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self, name):
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer " + os.environ[name]
        return hmac.compare_digest(supplied, expected)

    def read_body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size < 1 or size > MAX_BODY:
            raise RequestError("invalid body")
        return self.rfile.read(size)

    def read_json(self):
        body = json.loads(self.read_body())
        if not isinstance(body, dict):
            raise RequestError("invalid body")
        return body

    def do_GET(self):
        if self.path == "/healthz":
            healthy = time.monotonic() - self.server.last_reconcile < RECONCILE_STALE_SECONDS
            return self.answer(200 if healthy else 503, {"ok": healthy})
        if self.path == "/metrics" and self.authorized("METRICS_TOKEN"):
            metrics = self.server.relay.store.metrics()
            if self.server.timed is not None:
                metrics += self.server.timed.metrics()
            return self.answer(200, metrics, "text/plain; version=0.0.4")
        if self.server.timed is not None and self.path.startswith(REVIEW_PATH):
            return self.review()
        self.answer(404, {"error": "not found"})

    def review(self):
        timed = self.server.timed
        uids = self.headers.get_all("X-authentik-uid") or []
        groups = self.headers.get_all("X-authentik-groups") or []
        apps = self.headers.get_all("X-authentik-meta-app") or []
        if (len(uids) != 1 or not valid_id(uids[0]) or len(groups) != 1
                or "authentik Admins" not in groups[0].split("|") or apps != ["mcp-timed-access"]):
            return self.answer(403, {"error": "review access denied"})
        uid = uids[0]
        request_id = self.path.removeprefix(REVIEW_PATH)
        try:
            row = timed.lookup(request_id)
            state = timed.state(row)
            if self.command == "POST":
                if (self.headers.get_all("Origin") != [REVIEW_ORIGIN]
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    return self.answer(403, {"error": "review access denied"})
                fields = urllib.parse.parse_qs(self.read_body().decode(), strict_parsing=True, max_num_fields=2)
                csrf, = fields.get("csrf", [])
                decision, = fields.get("decision", [])
                state = timed.decide(uid, request_id, csrf, decision)
        except (TypeError, ValueError, RequestError):
            return self.answer(400, {"error": "review unavailable"})
        page = ("<!doctype html><html lang='en'><meta charset='utf-8'>"
                "<title>Review MCP access</title><h1>Review MCP access</h1>"
                "<p>Omarchy requested read access to Homelab 1Password AI-Access vault metadata."
                f" The grant lasts {ACCESS_SECONDS // 60} minutes from approval.</p>"
                f"<p>Request {html.escape(request_id)} is {html.escape(state['decision'])}.</p>")
        if state["decision"] == "pending":
            page += (f'<form method="post"><input type="hidden" name="csrf" value="{timed.csrf(uid, request_id)}">'
                     '<button name="decision" value="approved">Approve</button> '
                     '<button name="decision" value="rejected">Reject</button></form>')
        # Same-origin form submissions need a non-null Origin. Strict origin
        # keeps the request ID out of the browser's Referer header.
        return self.answer(200, page + "</html>", "text/html; charset=utf-8", referrer_policy="strict-origin")

    def timed_call(self, name, args):
        timed = self.server.timed
        if name == "request_timed_access":
            return timed.submit("omarchy", args.get("scope"), args.get("idempotency_token"))
        request_id, receipt = args.get("request_id"), args.get("receipt_token")
        if name == "timed_access_status":
            return timed.status("omarchy", request_id, receipt)
        if name == "read_approved_vault_metadata":
            return self.server.relay.read_within_window(timed, "omarchy", request_id, receipt)
        raise RequestError("unknown tool")

    def do_POST(self):
        if self.server.timed is not None and self.path.startswith(REVIEW_PATH):
            return self.review()
        try:
            if self.path == "/mcp" and self.authorized("MCP_TOKEN"):
                body = self.read_json()
                method, req_id = body.get("method"), body.get("id")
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
                             "required": ["request_id", "receipt_token"], "additionalProperties": False}}]}
                    if self.server.timed is not None:
                        result["tools"].extend(timed_tools())
                elif method == "tools/call":
                    params = body.get("params", {})
                    args = params.get("arguments", {})
                    if not isinstance(args, dict):
                        raise RequestError("invalid arguments")
                    if params.get("name") == "request_approval":
                        result_value = self.server.relay.store.submit("omarchy", args.get("operation"), args.get("idempotency_token"))
                    elif params.get("name") == "approval_status":
                        result_value = self.server.relay.store.get(args.get("request_id"), args.get("receipt_token"))
                    elif self.server.timed is not None:
                        result_value = self.timed_call(params.get("name"), args)
                    else:
                        raise RequestError("unknown tool")
                    # Open Connector v1.11 redacts keys containing "token" in audits.
                    # Keep credentials only in structuredContent, outside free-form text.
                    result = {"content": [{"type": "text", "text": "See the structured approval response."}],
                              "structuredContent": result_value, "isError": False}
                else:
                    raise RequestError("unknown method")
                return self.answer(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
        except RequestError as error:
            return self.answer(400, {"error": str(error)})
        except (OSError, RuntimeError, ValueError, TypeError):
            return self.answer(400, {"error": "request unavailable"})
        self.answer(404, {"error": "not found"})


def timed_tools():
    receipt_schema = {
        "type": "object", "additionalProperties": False, "required": ["request_id", "receipt_token"],
        "properties": {"request_id": {"type": "string", "format": "uuid"}, "receipt_token": {"type": "string"}},
    }
    return [{
        "name": "request_timed_access",
        "description": "Request a five-minute access window to read the Homelab AI-Access vault metadata.",
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["scope", "idempotency_token"],
            "properties": {"scope": {"type": "string", "enum": [TIMED_SCOPE]},
                           "idempotency_token": {"type": "string", "format": "uuid"}},
        },
    }, {
        "name": "timed_access_status",
        "description": "Check the private decision and expiry for a timed access request.",
        "inputSchema": receipt_schema,
    }, {
        "name": "read_approved_vault_metadata",
        "description": "Read the named Homelab vault metadata during your approved access window.",
        "inputSchema": receipt_schema,
    }]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--acknowledge-expired")
    args = parser.parse_args()
    required = ("MCP_TOKEN", "METRICS_TOKEN", "APPROVAL_BROKER_TOKEN", "CONNECTOR_TOKEN", "RECEIPT_KEY")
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
    relay = Relay(store, "http://open-flow.mcp.svc.cluster.local:8081", os.environ["APPROVAL_BROKER_TOKEN"],
                  "http://open-connector.mcp.svc.cluster.local:3000", os.environ["CONNECTOR_TOKEN"])
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    server.relay = relay
    server.timed = None
    notify_token = os.environ.get("TIMED_ACCESS_NOTIFICATION_TOKEN")
    if notify_token:
        server.timed = TimedAccess(
            store, notification_token=notify_token,
            notification_url="http://n8n.tools.svc.cluster.local/webhook/mcp-timed-access")
    server.last_reconcile = time.monotonic()

    def loop():
        while True:
            try:
                relay.reconcile()
                if server.timed is not None:
                    server.timed.announce()
                server.last_reconcile = time.monotonic()
            except (sqlite3.Error, OSError):
                # An unsuccessful cycle leaves the liveness heartbeat unchanged.
                pass
            time.sleep(RECONCILE_PAUSE_SECONDS)

    threading.Thread(target=loop, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
