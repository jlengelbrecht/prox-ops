"""INF-01. Project fixed Loki outcomes locally and accept only pseudonymous rows."""
import collections
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode

SECOND = 10**9
WINDOW = 300 * SECOND
GRACE = 60 * SECOND
LIMIT = 64
MAX_BODY = LIMIT * 512
JOURNAL_LIMIT = 128 * 1024 * 1024
CLIENT = "wazuh-identity-reader.siem.svc"
SERVER = "wazuh-identity.siem.svc"
POD_SUFFIX = r"-[bcdfghjklmnpqrstvwxz2456789]{1,10}-[bcdfghjklmnpqrstvwxz2456789]{5}"
UUID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
AUTHENTIK_ACTIONS = {"login", "login_failed", "logout"}


class AuditTemplate(NamedTuple):
    message: str
    action: str


# Warpgate 0.30.6 audit target. Require the matching message and typed field.
WARPGATE = {
    "UserAuthenticated1": AuditTemplate(message="Authenticated", action="authenticated"),
    "UserAuthenticationFailed1": AuditTemplate(message="Authentication failed", action="authentication_failed"),
    "SessionApprovalRequested1": AuditTemplate(message="Session is awaiting administrator approval", action="requested"),
    "SessionApprovalResolved1": AuditTemplate(message="Session approval resolved", action="resolved"),
    "SessionApprovalTimedOut1": AuditTemplate(message="Session approval timed out", action="timed_out"),
    "TargetSessionStarted1": AuditTemplate(message="Target session started", action="started"),
    "TargetSessionEnded1": AuditTemplate(message="Target session ended", action="ended"),
    "AccessRoleGranted1": AuditTemplate(message="Granted access role", action="access_granted"),
    "AccessRoleRevoked1": AuditTemplate(message="Revoked access role", action="access_revoked"),
    "AdminRoleGranted1": AuditTemplate(message="Granted admin role", action="admin_granted"),
    "AdminRoleRevoked1": AuditTemplate(message="Revoked admin role", action="admin_revoked"),
}
ACTIONS = {action for _, action in WARPGATE.values()} - {"resolved"} | {"approved", "rejected"}
QUERIES = {
    "authentik": (r'{namespace="security",app="authentik",container=~"server|worker"}'
                  r' |= "Created Event" |~ `"action"\s*:\s*"(login|login_failed|logout)"`'),
    "warpgate": (r'{namespace="access",app="warpgate",container="warpgate"}'
                 r' |= "audit:" | decolorize |~ `audit: [A-Za-z ]+ _type="('
                 + "|".join(WARPGATE) + r')"`'),
    "openbao": (r'{namespace="openbao",app="openbao",container="openbao"}'
                r' |~ `"type"\s*:\s*"(request|response)"`'),
}


# These are metric queries. No log streams or parsed fields are requested
# across the Loki boundary. Only a constant outcome and a minute count survive.
MINUTE = 60 * SECOND
CONNECT_SOURCES = {
    "open_connector": ("mcp", "open-connector", "open-connector"),
    "onepassword_homelab": ("mcp", "onepassword-connect", "connect-api"),
    "onepassword_lumose": ("mcp", "onepassword-connect-lumose", "connect-api"),
    "onepassword_eso": ("external-secrets", "onepassword-connect", "connect-api"),
}
RUNTIME = {
    "action_completed", "action_failed", "action_cancelled", "action_rejected",
    "audit_failure", "http_denied", "http_failure", "probe_ok", "probe_failed",
}
CONNECT = {"read_ok", "write_ok", "access_denied", "request_failed", "probe_ok", "probe_failed"}

# Match the pinned runtime's structured outcomes. Neither an action name
# nor a caller-provided error string is evidence of an approval decision.
RUNTIME_PIPE = r'''
|~ `"msg"\s*:\s*"(action run (completed|failed|cancelled|rejected)|run audit (persistence|retention) failed|runtime request completed)"`
| json inf_kind="msg", inf_ok="ok", inf_saved="auditPersisted", inf_path="path", inf_status="status", inf_cancelled="cancelled", inf_method="method"
| label_format inf_result=`{{if .__error__}}unknown
{{- else if eq .inf_kind "runtime request completed"}}
  {{- if not (and .inf_status (eq (regexReplaceAll "^[1-5][0-9]{2}$" .inf_status "") ""))}}unknown
  {{- else if eq .inf_path "/health"}}
    {{- if and (eq .inf_method "GET") (eq .inf_status "200") (eq .inf_cancelled "false")}}probe_ok
    {{- else}}probe_failed{{end}}
  {{- else if eq .inf_status "401" "403"}}http_denied
  {{- else if hasPrefix "5" .inf_status}}http_failure
  {{- else}}skip{{end}}
{{- else if eq .inf_kind "run audit persistence failed" "run audit retention failed"}}audit_failure
{{- else if eq .inf_kind "action run rejected"}}action_rejected
{{- else if not (eq .inf_saved "true" "false")}}unknown
{{- else if and (eq .inf_kind "action run completed") (eq .inf_ok "true")}}action_completed
{{- else if and (eq .inf_kind "action run failed") (eq .inf_ok "false")}}action_failed
{{- else if and (eq .inf_kind "action run cancelled") (eq .inf_ok "false")}}action_cancelled
{{- else}}unknown{{end}}`
'''

# Match the whole completion string. Capture the verb, fixed route family
# and status only. A path, query or status phrase is never an output label.
CONNECT_PIPE = r'''
|= " completed ("
| json inf_message="log_message"
| line_format `{{.inf_message}}`
| regexp `^\S+ (?P<inf_method>GET|POST|PUT|PATCH|DELETE) (?:(?P<inf_probe>/heartbeat|/health)|/v1/\S*) completed \((?P<inf_status>[1-5][0-9]{2}): [a-zA-Z0-9 .'-]+\) in [0-9.]+(s|ms|µs|ns)$`
| label_format inf_result=`{{if or .__error__ (not .inf_status)}}unknown
{{- else if .inf_probe}}
  {{- if and (eq .inf_method "GET") (eq .inf_status "200")}}probe_ok
  {{- else}}probe_failed{{end}}
{{- else if eq .inf_status "401" "403"}}access_denied
{{- else if not (hasPrefix "2" .inf_status)}}request_failed
{{- else if eq .inf_method "GET"}}read_ok
{{- else}}write_ok{{end}}`
'''


def connector_query(source):
    namespace, app, container = CONNECT_SOURCES[source]
    selector = (f'{{namespace="{namespace}",app="{app}",container="{container}",'
                f'pod=~"{app}{POD_SUFFIX}"}}')
    pipe = RUNTIME_PIPE if source == "open_connector" else CONNECT_PIPE
    # The fixed unknown bucket makes unsupported structured outcomes visible.
    return ("sum by (inf_result) (count_over_time(" + selector + " | keep namespace, app, pod, container " + pipe +
            ' | inf_result != "skip" | drop __error__, __error_details__ | keep inf_result [1m]))')


QUERIES.update({source: connector_query(source) for source in CONNECT_SOURCES})


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def authentik(line):
    event = json.loads(line, object_pairs_hook=unique)
    if (not isinstance(event, dict) or event.get("logger") != "authentik.events.models"
            or event.get("event") != "Created Event" or event["action"] not in AUTHENTIK_ACTIONS):
        raise ValueError
    user = event.get("user")
    pk = user.get("pk") if isinstance(user, dict) else None
    # A supplied name on a failed login can never establish a subject.
    subject = str(pk) if event["action"] != "login_failed" and type(pk) is int and pk > 0 else None
    return event["action"], subject, None


# The audit target must immediately follow a known tracing span, never arbitrary log text.
HEADER = re.compile(
    r"\d\d[.]\d\d[.]\d{4} \d\d:\d\d:\d\d +(?:INFO|WARN) +"
    r"(?:(?:HTTP|SSH|MySQL|PostgreSQL|RDP|VNC|Teardown|API token)(?:\{[^{}\r\n]{1,1024}\})?:){0,3} ?"
)


def warpgate(line):
    if "\n" in line or "\r" in line or line.count("audit: ") != 1 or line.count("_type=") != 1:
        raise ValueError
    header, body = line.split("audit: ")
    if not HEADER.fullmatch(header):
        raise ValueError
    match = re.match(r'([A-Za-z ]+) _type="([A-Za-z0-9]+)" ', body)
    if not match:
        raise ValueError
    message, action = WARPGATE[match[2]]
    if message != match[1]:
        raise ValueError
    fields = body[match.end():]

    def ref(name):
        values = re.findall(r"(?:^| )" + name + r"=(" + UUID + r") ", fields)
        if len(values) != 1 or fields.count(name + "=") != 1:
            raise ValueError
        return values[0]

    if action.endswith(("_granted", "_revoked")):
        # Grantee is the affected subject, not the administrator making the change.
        return action, ref("grantee_id"), ref("admin_role_id" if action.startswith("admin_") else "role_id")
    change = ref("session_id" if action in ("started", "ended") else "session")
    if action == "resolved":
        decision = re.search(r" approved=(true|false) related_users=", fields)
        if not decision or fields.count("approved=") != 1:
            raise ValueError
        action = "approved" if decision[1] == "true" else "rejected"
    return action, None if action == "authentication_failed" else ref("user_id"), change


# Request context never leaves this process. Correlate before projecting a single
# response, including failures. Do not interpret a policy decision as execution.
BAO_LIMIT = 256
BAO_ACTIONS = (
    "login_issued", "login_error", "renew_issued", "renew_error", "denied",
    "operation_error", "revoke_response", "admin_response", "write_response",
    "read_response", "other_response",
)


def bao_action(path, operation, record):
    def section(parent, name):
        obj = parent.get(name)
        if obj is None:
            return {}
        if not isinstance(obj, dict):
            raise ValueError
        return obj

    response = section(record, "response")
    auth = section(record, "auth")
    decision = section(auth, "policy_results")
    issued = section(response, "auth")
    # A failed login never establishes the identity supplied in the request.
    login = operation == "update" and re.fullmatch(r"auth/.+/login(?:/[^/]+)?", path)
    renew = operation == "update" and path in ("auth/token/renew", "auth/token/renew-self")
    error = record.get("error")
    if error is not None and not isinstance(error, str):
        raise ValueError
    # Go multierror lists each underlying error as a separate bullet.
    wrapped = (re.match(r"^[0-9]+ errors? occurred:\s*\* ", error or "")
               and re.search(r"(?m)^[ \t]*\* permission denied[ \t]*\r?$", error))
    denied = decision.get("allowed") is False or error == "permission denied" or wrapped
    # Payload keys (even "error") can be user supplied. Classify the audit
    # envelope only, never interpret or forward response.data.
    if denied or error:
        if login:
            return "login_error", None
        if renew:
            return "renew_error", None
        return ("denied" if denied else "operation_error"), None
    if not response and operation not in ("create", "update", "patch", "delete"):
        raise ValueError
    subject = auth.get("entity_id")
    if subject and (not isinstance(subject, str) or not re.fullmatch(UUID, subject)):
        raise ValueError
    if login or renew:
        if (not isinstance(issued.get("client_token"), str) or not issued["client_token"]
                or (login and subject != issued.get("entity_id"))):
            raise ValueError
        return ("login_issued" if login else "renew_issued"), subject
    if decision.get("allowed") is not True:
        raise ValueError
    if operation in ("read", "list"):
        return "read_response", subject
    if operation == "update" and path in ("auth/token/revoke", "auth/token/revoke-self",
                                         "auth/token/revoke-accessor", "auth/token/revoke-orphan"):
        return "revoke_response", subject
    if operation in ("create", "update", "patch", "delete"):
        if path.startswith(("sys/", "auth/", "identity/")):
            return "admin_response", subject
        return "write_response", subject
    return "other_response", subject


# Match only verified OpenBao audit envelopes. The correlation inputs stay
# in this process and never become Wazuh fields or metric labels.
RECOVERY = 120 * SECOND
MISSED = "warpgate_recovery_missed"
HISTORY = 600 * SECOND


def token_key(record):
    req = record["request"]
    digest = req.get("client_token")
    address = req.get("remote_address")
    if (not isinstance(digest, str) or not re.fullmatch(r"hmac-sha256:[0-9a-f]{64}", digest)
            or not isinstance(address, str) or not address.strip()):
        raise ValueError
    return req["namespace"]["id"], address, digest


def prior_reads(end):
    """Bounded fallback only for unresolved self-renewals. No historical rows are sent."""
    pairs, _, bad = bao_pairs(query("openbao", end, window=WINDOW + HISTORY), end, WINDOW + HISTORY)
    if bad:
        raise ValueError
    history = collections.defaultdict(list)
    for stamp, action, _, record in pairs:
        if action != "read_response":
            continue
        try:
            key = token_key(record)
        except ValueError:
            continue
        history[key].append((int(stamp), record["auth"]))
    return history


def previous_auth(reads, token, stamp):
    # Never infer the policy from a source address or an unverified login.
    matches = [auth for when, auth in reads.get(token, ()) if stamp - HISTORY <= when < stamp]
    if not matches or any(any(a.get(k) != matches[0].get(k) for k in ("policies", "entity_id", "accessor"))
                          for a in matches):
        raise ValueError
    return matches[0]


def recovery_candidate(action, record, stamp, history):
    path = record["request"]["path"]
    failure = action == "renew_error" and path == "auth/token/renew-self"
    login = action == "login_issued" and path == "auth/kubernetes/login"
    if not (failure or login):
        return None
    auth = record.get("auth") or {}
    if failure and not auth.get("policies"):
        token = token_key(record)
        prior = previous_auth(history(), token, stamp)
        if any(auth.get(k) and auth[k] != prior.get(k) for k in ("entity_id", "accessor")):
            raise ValueError
        auth = prior
    policies = auth.get("policies")
    if not isinstance(policies, list) or not policies:
        raise ValueError
    if "openbao-warpgate" not in policies:
        return None
    entity = auth.get("entity_id")
    address = record["request"].get("remote_address")
    accessor = (auth if failure else record["response"]["auth"]).get("accessor")
    if (not all(isinstance(v, str) and v.strip() for v in (entity, address, accessor))
            or not re.fullmatch(UUID, entity)):
        raise ValueError
    return (record["request"]["namespace"]["id"], entity, address), accessor


def recovery_rows(candidates, latest, end, key, pending_logins):
    """One replay-stable finding per missed deadline. Silence is inconclusive."""
    findings = []
    missing = 0
    for stamp, action, event, principal, old in candidates:
        if action != "renew_error" or end < stamp + RECOVERY:
            continue
        deadline = stamp + RECOVERY
        if any(kind == "login_issued" and who == principal and new != old and stamp < when <= deadline
               for when, kind, _, who, new in candidates):
            continue
        # A timely login response could still be in transit. An unrelated
        # newer response cannot resolve that uncertainty.
        if any(stamp < when <= deadline for when in pending_logins):
            continue
        # Require evidence that the audit stream progressed through the deadline.
        # Allow one further minute for a quiet stream before reporting a gap.
        if latest < deadline:
            if end >= deadline + GRACE:
                missing += 1
            continue
        findings.append(dict(source="openbao", action=MISSED, observed_ns=str(deadline),
                             event=tag(key, "openbao", "missed", event), reference=event))
    return findings, missing


def bao_pairs(streams, end, window, pending_logins=None):
    pairs = {}
    scanned = rejected = 0
    rows = []
    for stream in streams:
        labels = stream.get("stream") if isinstance(stream, dict) else None
        if (not isinstance(labels, dict)
                or any(labels.get(k) != "openbao" for k in ("namespace", "app", "container"))
                or not isinstance(labels.get("pod"), str)
                or not re.fullmatch(r"openbao-[0-9]+", labels["pod"])):
            return [], scanned, rejected + 1
        pod = labels["pod"]
        for stamp, line in stream["values"]:
            scanned += 1
            if scanned > BAO_LIMIT:
                return [], scanned, 1  # Partial results could hide a conflicting half.
            try:
                if not end - window - GRACE <= int(stamp) <= end:
                    raise ValueError
                record = json.loads(line, object_pairs_hook=unique)
                request = record["request"]
                uid, kind = request["id"], record["type"]
                if not re.fullmatch(UUID, uid) or kind not in ("request", "response"):
                    raise ValueError
                pair = pairs.setdefault(uid, {})
                value = pod, stamp, record
                if pair.setdefault(kind, value) != value:
                    pair["conflict"] = True
            except (KeyError, ValueError, TypeError, RecursionError):
                rejected += 1

    for uid, pair in pairs.items():
        try:
            if "conflict" in pair:
                raise ValueError
            if "response" not in pair:
                # Allow time for an in-flight request, ignoring the left lookback margin.
                _, before, first = pair["request"]
                if end - window <= int(before) <= end - GRACE:
                    raise ValueError
                if (pending_logins is not None and int(before) > end - GRACE
                        and first["request"]["path"] == "auth/kubernetes/login"):
                    pending_logins.append(int(before))
                continue
            pod, stamp, record = pair["response"]
            if int(stamp) < end - window:
                continue
            origin, before, first = pair["request"]
            req, resp = first["request"], record["request"]
            if (origin != pod or not 0 <= int(stamp) - int(before) <= GRACE
                    or not all(isinstance(req[k], str) and req[k] and req[k] == resp[k]
                               for k in ("operation", "path"))
                    or not isinstance(req["namespace"]["id"], str) or not req["namespace"]["id"]
                    or req["namespace"]["id"] != resp["namespace"]["id"]):
                raise ValueError
            action, subject = bao_action(req["path"], req["operation"], record)
            rows.append((stamp, action, subject, record))
        except (KeyError, ValueError, TypeError, RecursionError):
            rejected += 1
    return rows, scanned, rejected


def bao_batch(streams, end, key):
    pending_logins = []
    pairs, scanned, rejected = bao_pairs(streams, end, WINDOW, pending_logins)
    rows, candidates = [], []
    unresolved = 0
    reads = None

    def history():
        nonlocal reads
        if reads is None:
            reads = {}
            try:
                reads = prior_reads(end)
            except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError, RecursionError):
                pass  # Missing context becomes a per-renewal coverage gap below.
        return reads

    for stamp, action, subject, record in pairs:
        try:
            uid = record["request"]["id"]
            row = {"source": "openbao", "action": action, "observed_ns": stamp,
                   "event": tag(key, "openbao", "event", uid)}
            if subject:
                row["subject"] = tag(key, "openbao", "subject", subject)
            validate(row, end)
            rows.append(row)
        except (KeyError, ValueError, TypeError, RecursionError):
            rejected += 1
            continue
        try:
            candidate = recovery_candidate(action, record, int(stamp), history)
            if candidate:
                candidates.append((int(stamp), action, row["event"], *candidate))
        except (KeyError, ValueError, TypeError, RecursionError):
            # An unattributed failure cannot be a successful recovery for another
            # renewal. An ambiguous login, however, could hide a recovery.
            if action == "renew_error":
                unresolved += 1
            else:
                rejected += 1
    if candidates and not rejected and len(rows) <= LIMIT:
        latest = max(int(r["observed_ns"]) for r in rows)
        findings, missing = recovery_rows(candidates, latest, end, key, pending_logins)
        unresolved += missing
        if len(rows) + len(findings) > LIMIT:
            rejected += 1
        else:
            rows.extend(findings)
    rows.sort(key=lambda row: row["observed_ns"])
    return rows, scanned, rejected + unresolved


def tag(key, source, kind, value):
    return hmac.digest(key, f"inf01/{source}/{kind}/{value}".encode(), "sha256").hex()


def project(source, labels, stamp, line, key):
    if labels["app"] != source:
        raise ValueError
    if source == "authentik":
        if (labels["namespace"] != "security" or labels["container"] not in ("server", "worker")
                or not re.fullmatch("authentik-" + labels["container"] + POD_SUFFIX, labels["pod"])):
            raise ValueError
        action, subject, change = authentik(line)
    elif source == "warpgate":
        if (labels["namespace"] != "access" or labels["container"] != "warpgate"
                or not re.fullmatch("warpgate" + POD_SUFFIX, labels["pod"])):
            raise ValueError
        action, subject, change = warpgate(line)
    else:
        raise ValueError

    row = dict(source=source, action=action, observed_ns=stamp,
               event=tag(key, source, "event", f'{labels["pod"]}/{stamp}/{action}/{subject}/{change}'))
    if subject:
        row["subject"] = tag(key, source, "subject", subject)
    if change:
        kind = ("target" if action in ("started", "ended") else "role" if action.endswith(("_granted", "_revoked"))
                else "approval" if action in ("requested", "approved", "rejected", "timed_out") else "auth")
        row["reference"] = tag(key, source, kind, change)
    return row


def bucket_id(source, action, stamp):
    # No source material, count, secret or external identifier in this key.
    return hashlib.sha256(f"inf01/bucket/{source}/{action}/{stamp}".encode()).hexdigest()


def bucket_end(end):
    # Allow at least 30 seconds for ingestion before reading a closed minute.
    return (end - 30 * SECOND) // MINUTE * MINUTE


def connector_batch(source, matrix, end):
    """One immutable sample per source, outcome and closed UTC minute."""
    until = bucket_end(end)
    rows, seen = [], set()
    healthy = False
    rejected = 0
    if not isinstance(matrix, list):
        raise ValueError
    for series in matrix:
        metric = series["metric"]
        if not isinstance(metric, dict) or metric.keys() != {"inf_result"}:
            raise ValueError
        action = metric["inf_result"]
        if action == "unknown":
            rejected += 1
            continue
        for seconds, count in series["values"]:
            if type(seconds) is not int or not until - 3 * MINUTE <= seconds * SECOND <= until:
                raise ValueError
            stamp = str(seconds * SECOND)
            row = dict(source=source, action=action, observed_ns=stamp, minute_count=count,
                       event=bucket_id(source, action, stamp))
            validate(row, end)
            if row["event"] in seen:
                raise ValueError
            seen.add(row["event"])
            if action == "probe_ok":
                healthy = True
                if seconds % 300:
                    continue  # One successful probe bucket every five minutes.
            rows.append(row)
    return rows, len(seen), rejected + int(not healthy)


def validate(row, now):
    if not isinstance(row, dict) or not all(type(v) is str for v in row.values()):
        raise ValueError
    source, action = row["source"], row["action"]
    fields = {"source", "action", "observed_ns", "event"}
    if source in CONNECT_SOURCES:
        fields.add("minute_count")
        stamp = row["observed_ns"]
        if (action not in (RUNTIME if source == "open_connector" else CONNECT)
                or not re.fullmatch("[1-9][0-9]{0,5}", row["minute_count"])
                or not re.fullmatch("[0-9]{19}", stamp) or int(stamp) % MINUTE
                or row["event"] != bucket_id(source, action, stamp)):
            raise ValueError
    elif source == "authentik" and action in AUTHENTIK_ACTIONS:
        if action != "login_failed" and "subject" in row:
            fields.add("subject")
    elif source == "openbao" and action == MISSED:
        fields.add("reference")
    elif source == "openbao" and action in BAO_ACTIONS:
        if action not in ("login_error", "renew_error", "denied", "operation_error") and "subject" in row:
            fields.add("subject")
    elif source == "warpgate" and action in ACTIONS:
        fields.add("reference")
        if action != "authentication_failed":
            fields.add("subject")
    else:
        raise ValueError
    if row.keys() != fields or not re.fullmatch("[0-9]{19}", row["observed_ns"]):
        raise ValueError
    if not now - WINDOW - GRACE <= int(row["observed_ns"]) <= now:
        raise ValueError
    for field in fields & {"event", "subject", "reference"}:
        if not re.fullmatch("[0-9a-f]{64}", row[field]):
            raise ValueError


def context(server):
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH,
                                     cafile="/tls/ca.crt")
    tls.verify_mode = ssl.CERT_REQUIRED
    tls.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
    return tls


def query(source, end, *, window=WINDOW):
    lookback, limit = (window + GRACE, BAO_LIMIT) if source == "openbao" else (WINDOW, LIMIT)
    if source in CONNECT_SOURCES:
        until = bucket_end(end)
        params = urlencode(dict(query=QUERIES[source], start=until-3*MINUTE, end=until, step=60))
        kind, timeout = "matrix", 4
    else:
        params = urlencode(dict(query=QUERIES[source], start=end-lookback, end=end, direction="forward", limit=limit+1))
        kind, timeout = "streams", 10
    conn = http.client.HTTPConnection("loki.observability.svc", 3100, timeout=timeout)
    try:
        conn.request("GET", "/loki/api/v1/query_range?" + params, headers={"X-Scope-OrgID": "1"})
        response = conn.getresponse()
        body = response.read(1024 * 1024 + 1)
        if response.status != 200 or len(body) > 1024 * 1024:
            raise ValueError
        result = json.loads(body, object_pairs_hook=unique)
        if result["status"] != "success" or result.get("warnings") or result["data"]["resultType"] != kind:
            raise ValueError
        return result["data"]["result"]
    finally:
        conn.close()


def send(rows, gap=None):
    conn = http.client.HTTPSConnection(SERVER, 8447, timeout=8, context=context(False))
    try:
        headers = {"Content-Type": "application/json"}
        if gap:
            headers["X-Identity-Gap"] = gap
        conn.request("POST", "/identity", json.dumps(rows).encode(), headers)
        reply = conn.getresponse()
        if reply.status != 200:
            raise ValueError
        return int(reply.read(16))
    finally:
        conn.close()


def poll(key):
    complete = True
    for source in QUERIES:
        if source == "openbao" and os.environ.get("OPENBAO_AUDIT") != "enabled":
            continue
        if source in CONNECT_SOURCES and os.environ.get("CONNECTOR_AUDIT") != "enabled":
            continue
        end = time.time_ns() - 5 * SECOND
        try:
            streams = query(source, end)
            if source in CONNECT_SOURCES:
                batch, scanned, rejected = connector_batch(source, streams, end)
            elif source == "openbao":
                batch, scanned, rejected = bao_batch(streams, end, key)
            else:
                batch = []
                scanned = rejected = 0
                for stream in streams:
                    for stamp, line in stream["values"]:
                        scanned += 1
                        try:
                            if not end - WINDOW <= int(stamp) <= end:
                                raise ValueError
                            row = project(source, stream["stream"], stamp, line, key)
                            validate(row, end)
                            batch.append(row)
                        except (KeyError, ValueError, TypeError, RecursionError):
                            rejected += 1
            overflow = len(batch) > LIMIT if source == "openbao" else scanned > LIMIT
            gap = source if rejected or overflow else None
            written = send(batch[:LIMIT], gap=gap)
            print(f"{source} scanned={scanned} rejected={rejected} written={written}", flush=True)
            if gap:
                complete = False
        except Exception as exc:
            print("identity incomplete", source, type(exc).__name__, flush=True)
            complete = False
    return complete


class Journal:
    """One bounded append-only input. Never retire a file the manager may still need."""
    def __init__(self, path):
        self.path = path
        self.gaps = dict.fromkeys(QUERIES, 0)
        self.seen = None
        self.latest = dict.fromkeys(QUERIES, 0)
        self.missed = 0

    def sync_directory(self):
        fd = os.open(self.path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def recover(self, now):
        seen = {}
        self.path.touch(exist_ok=True)
        with self.path.open("r+b") as f:
            for line in f:
                if not line.endswith(b"\n"):
                    f.truncate(f.tell() - len(line))
                    break
                row = json.loads(line, object_pairs_hook=unique)["identity"]
                stamp, source = int(row["observed_ns"]), row["source"]
                self.observe(row)
                if stamp >= now - WINDOW - GRACE:
                    seen[row["event"]] = (stamp, source)
            os.fsync(f.fileno())
        self.sync_directory()
        self.seen = seen

    def commit(self, rows, now):
        if not isinstance(rows, list) or len(rows) > LIMIT:
            raise ValueError
        batch = {}
        for row in rows:
            validate(row, now)
            if batch.setdefault(row["event"], row) != row:
                raise ValueError
        if self.seen is None:
            self.recover(now)
        self.seen = {k: v for k, v in self.seen.items() if v[0] >= now - WINDOW - GRACE}
        fresh = [v for k, v in batch.items() if k not in self.seen]
        if not fresh:
            return 0
        counts = collections.Counter(source for _, source in self.seen.values())
        counts.update(v["source"] for v in fresh)
        if max(counts.values()) > LIMIT * 2:
            raise ValueError
        payload = b"".join(json.dumps({"identity": v}, separators=(",", ":")).encode() + b"\n" for v in fresh)
        if self.path.stat().st_size + len(payload) > JOURNAL_LIMIT:
            raise ValueError
        seen, self.seen = self.seen, None
        with self.path.open("ab", buffering=0) as f:
            if os.write(f.fileno(), payload) != len(payload):
                raise OSError
            os.fsync(f.fileno())
        self.sync_directory()
        for row in fresh:
            stamp, source = int(row["observed_ns"]), row["source"]
            seen[row["event"]] = (stamp, source)
            self.observe(row)
        self.seen = seen
        return len(fresh)

    def observe(self, row):
        stamp = int(row["observed_ns"]) // SECOND
        if row["action"] == MISSED:
            self.missed = max(self.missed, stamp)
        else:
            source = row["source"]
            self.latest[source] = max(self.latest[source], stamp)

    def publish(self, path=Path("/signals/identity.prom")):
        tmp = path.with_suffix(".tmp")
        metrics = [f"wazuh_identity_heartbeat_seconds {int(time.time())}\n",
                   f"wazuh_identity_journal_bytes {self.path.stat().st_size}\n"]
        metrics.append(f"wazuh_identity_warpgate_missed_seconds {self.missed}\n")
        for source in QUERIES:
            metrics.append(f'wazuh_identity_latest_seconds{{signal="{source}"}} {self.latest[source]}\n')
            metrics.append(f'wazuh_identity_gap_seconds{{signal="{source}"}} {self.gaps[source]}\n')
        tmp.write_text("".join(metrics))
        tmp.chmod(0o644)
        tmp.replace(path)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if (self.path != "/identity" or self.headers.get_content_type() != "application/json"
                    or "Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length")) != 1
                    or not 0 < size <= MAX_BODY):
                raise ValueError
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError
            gap = self.headers.get("X-Identity-Gap")
            if gap is not None and gap not in QUERIES:
                raise ValueError
            count = self.server.journal.commit(json.loads(data, object_pairs_hook=unique), time.time_ns())
            if gap:
                self.server.journal.gaps[gap] = int(time.time())
            self.server.journal.publish()
        except (KeyError, TypeError, ValueError, RecursionError):
            self.send_error(400)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(count).encode())


class Receiver(HTTPServer):
    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(5)
        try:
            secure = self.tls.wrap_socket(conn, server_side=True)
            if secure.getpeercert().get("subjectAltName") != (("DNS", CLIENT),):
                secure.close()
                raise ssl.SSLError
            return secure, addr
        except Exception:
            conn.close()
            raise

    def handle_error(self, *args):
        print("identity receiver unavailable", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["read"]:
        secret = Path("/key/password").read_bytes()
        if not re.fullmatch(rb"[A-Za-z0-9]{64}", secret):
            sys.exit("invalid identity key")
        while True:
            if poll(secret):
                Path("/health/delivered").touch()
            time.sleep(30)
    elif sys.argv[1:] == ["receive"]:
        os.umask(0o027)
        with Receiver(("0.0.0.0", 8447), Handler) as server:
            server.tls = context(True)
            server.journal = Journal(Path("/identity/events.json"))
            server.serve_forever()
    else:
        sys.exit(2)
