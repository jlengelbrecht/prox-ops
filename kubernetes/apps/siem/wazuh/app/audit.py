"""One bounded window from Loki. Validate selected audit records on both sides of mTLS."""
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlencode

SECOND = 1_000_000_000
WINDOW = 300 * SECOND
LIMIT = 1000
BUDGET = {"binding": 500, "denial": 2000, "activity": 600, "sensitive": 240, "review": 160}
MAX_BODY = 1024 * 1024
FEED = Path("/feed/kubernetes-audit.json")
READER = "wazuh-audit-reader"
DESTINATION = "wazuh-audit.siem.svc"
# Alloy writes compact JSON. Filter in Loki, then independently validate at both ends.
COMPLETED = '{job="kubernetes-audit"} |= `"stage":"ResponseComplete"` '
# Separate queries and budgets keep a burst of denials from consuming binding capacity.
QUERIES = {
    "binding": (COMPLETED + '|= `"resource":"clusterrolebindings"` '
                '|= `"apiGroup":"rbac.authorization.k8s.io"` |~ `"code":"2[0-9]{2}"` '
                '|~ `"verb":"(create|patch|update|delete|deletecollection)"`', 200),
    "activity": ('{job="kubernetes-audit"} |~ `"signal":"(rbac|access|pod|proxy|gitops)"`', 400),
    "sensitive": (COMPLETED + '|= `"signal":"sensitive"`', 160),
    "denial": (COMPLETED + '|~ `"code":"40[13]"`', 800),
}
PATTERNS = {
    "auditID": r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}",
    "stage": "ResponseComplete|ResponseStarted",
    "actor": "[a-f0-9]{64}",
    "code": "[1-5][0-9]{2}",
    "verb": "[a-z]{1,24}",
    "namespace": "[a-z0-9-]{0,63}",
    "apiGroup": "[a-z0-9.-]{0,253}",
    "resource": "[a-z0-9.-]{0,253}",
    "subresource": "[a-z0-9.-]{0,63}",
}


ACTORS = {"flux", "service", "node", "other", "anonymous", "delegated", "unknown"}
WRITES = {"create", "patch", "update", "delete", "deletecollection"}
RBAC = "rbac.authorization.k8s.io"
EXTENDED = {"actorClass", "signal", "podSecurity"}
PAIR_WINDOW = 120 * SECOND


# These fields are assertions from the trusted collector, never arbitrary metadata.
CONTEXT = {"dryRun", "targetClass"}
TARGETS = {"none", "gate_binding", "gate_role", "flux_role", "backup", "upgrade",
           "cluster_watch", "controller_token", "helm_storage", "newsletter_exec"}
# The same list as spec.inputs in kubernetes/apps/openbao/gate-reader/app/resourceset.yaml.
GATE_NAMESPACES = frozenset("""
ai cache cert-manager crossplane-system database default downloads external-secrets
flagger-pilot flagger-system flux-system groschen health iot kube-system mcp media network notes
observability security siem steward system-upgrade tools volsync-system
""".split())

# Match only the documented principals against the existing Alloy actor projection.
# An authenticated reader cannot submit a controller or a disposition in its payload.
CONTROLLERS = {
    hashlib.sha256((name + "kubernetes-audit-v1").encode()).hexdigest(): role
    for role, name in {
        "flux_operator": "system:serviceaccount:flux-system:flux-operator",
        "helm": "system:serviceaccount:flux-system:helm-controller",
        "kustomize": "system:serviceaccount:flux-system:kustomize-controller",
        "talos": "talos:admin",
        "apiserver": "system:apiserver",
        "controller_manager": "system:kube-controller-manager",
        "newsletter": "system:serviceaccount:media:tautulli-newsletter-sync",
    }.items()
}


def routine(e):
    """Only called after select has validated the API group, scope, stage and signal."""
    actor, role = e["actorClass"], e.get("controller")
    shape = (e["resource"], e["verb"], e["targetClass"])
    ns = e["namespace"]
    if e["signal"] == "rbac" and role == "flux_operator" and actor == "service":
        if e["dryRun"] == "yes" and e["code"] == "200" and (
            (shape == ("rolebindings", "patch", "gate_binding") and ns in GATE_NAMESPACES)
            or (shape == ("roles", "patch", "gate_role") and ns == "flux-system")
            or (shape == ("clusterroles", "patch", "flux_role") and not ns)
        ):
            return "reconcile"
    if e["signal"] != "sensitive" or e["dryRun"] != "no":
        return None
    if (role == "controller_manager" and actor == "other" and ns == "kube-system"
            and e["code"] == "201" and shape == ("serviceaccounts", "create", "controller_token")):
        return "token"
    if e["code"] != "200":
        return None
    if (role in ("talos", "controller_manager", "apiserver") and actor == "other"
            and not ns and shape == ("secrets", "watch", "cluster_watch")):
        return "watch"
    if role == "talos" and actor == "other" and (
        (ns == "etcd-backup" and shape == ("secrets", "get", "backup"))
        or (ns == "system-upgrade" and shape == ("secrets", "get", "upgrade"))
    ):
        return "config"
    if (role == "helm" and actor == "delegated" and ns == "flagger-pilot"
            and shape == ("secrets", "list", "helm_storage")):
        return "storage"
    return None


def annotate(e):
    if "targetClass" not in e:
        return e
    result = e.copy()
    role = CONTROLLERS.get(e["actor"])
    if role:
        result["controller"] = role
    match = routine(result)
    if match:
        result["baseline"] = match
    return result


def possible_retry(before, after):
    # Preserve both primary records. The schedule, client and target class are hints,
    # not proof that two requests used the same pod or command.
    start, end = int(before["auditTimeNs"]), int(after["auditTimeNs"])
    return (
        0 < end - start <= SECOND
        and before["verb"] == "get" and after["verb"] == "create"
        and after["stage"] == "ResponseStarted" and after["code"] == "101"
        and all(e.get("controller") == "newsletter" and e["actorClass"] == "service"
                and e["namespace"] == "media" and e["subresource"] == "exec"
                and e["targetClass"] == "newsletter_exec" and e["dryRun"] == "no"
                and 21600 <= int(e["auditTimeNs"]) // SECOND % 86400 < 21900
                for e in (before, after))
    )


def classify(e):
    """Validate the exporter hint independently. Only link explicit actor classes."""
    code, group, resource = e["code"], e["apiGroup"], e["resource"]
    sub, verb, ns = e["subresource"], e["verb"], e["namespace"]
    actor = e.get("actorClass")
    psa = e.get("podSecurity", "none")
    ok = code.startswith("2")
    complete = e["stage"] == "ResponseComplete"
    pod_write = not group and resource == "pods" and verb in WRITES and ns and sub in ("", "ephemeralcontainers")
    if psa != "none" and not pod_write:
        return None
    if complete and code in ("401", "403"):
        return "denial"
    if complete and ok and group == RBAC and verb in WRITES and not sub:
        if resource == "clusterrolebindings" and not ns:
            return "binding"
        if (resource == "clusterroles" and not ns) or (resource in ("roles", "rolebindings") and ns):
            return "rbac"
    # Upgrades appear at both stages. Use the start of a 101 stream, even
    # when completion comes after the replay window. Ordinary 2xx uses completion.
    accepted = (e["stage"] == "ResponseStarted" and code == "101") or (complete and ok)
    if (accepted and not group and resource == "pods" and ns and sub in ("exec", "attach", "portforward")
            and verb in ("create", "get")):
        return "access"
    if accepted and not group and resource == "nodes" and sub == "proxy" and not ns:
        return "proxy"
    if not (complete and ok):
        return None
    if pod_write and (sub == "ephemeralcontainers" or psa != "none"):
        return "pod"
    if not group and (
        (resource == "secrets" and not sub and verb in ("get", "list", "watch"))
        or (resource == "serviceaccounts" and sub == "token" and verb == "create" and ns)
    ) and (actor not in ("service", "node", "flux") or (not ns and verb == "list")):
        return "sensitive"
    if (ns and verb in WRITES and not sub and (group, resource) in {
            ("kustomize.toolkit.fluxcd.io", "kustomizations"),
            ("helm.toolkit.fluxcd.io", "helmreleases"),
    } and not (actor == "flux" and verb in ("patch", "update"))):
        return "gitops"
    return None


def select(stamp, event, now):
    if not isinstance(stamp, str) or not re.fullmatch("[0-9]{19}", stamp):
        raise ValueError("invalid event time")
    if not now - WINDOW - 60 * SECOND <= int(stamp) <= now:
        raise ValueError("outside replay window")
    if not isinstance(event, dict):
        raise ValueError("invalid record")
    contextual = event.keys() == PATTERNS.keys() | EXTENDED | CONTEXT
    rich = contextual or event.keys() == PATTERNS.keys() | EXTENDED
    if not rich and event.keys() != PATTERNS.keys():
        raise ValueError("unexpected schema")
    if not rich and event["stage"] != "ResponseComplete":
        raise ValueError("unexpected legacy stage")
    if any(not isinstance(event[k], str) or not re.fullmatch(pattern, event[k])
           for k, pattern in PATTERNS.items()):
        raise ValueError("invalid audit field")
    if rich and (not all(isinstance(event[k], str) for k in EXTENDED)
                 or event["actorClass"] not in ACTORS
                 or event["podSecurity"] not in ("none", "violation", "privileged")):
        raise ValueError("invalid metadata")
    if contextual and (not all(isinstance(event[k], str) for k in CONTEXT)
                       or event["dryRun"] not in ("yes", "no", "unknown")
                       or event["targetClass"] not in TARGETS):
        raise ValueError("invalid audit context")
    signal = classify(event)
    if rich and (not signal or event["signal"] != signal):
        raise ValueError("incorrect class")
    if rich or signal in ("denial", "binding"):
        return {**event, "auditTimeNs": stamp}
    return None


def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate key")
    return data


def runtime_times(path=Path("/runtime/krt.prom")):
    # KRT-02 publishes only whole seconds. These policies are media-only.
    # An association by namespace and approximate time never identifies a user.
    try:
        text = path.read_text()
    except (OSError, UnicodeError):
        return {}
    pattern = (r'wazuh_krt_journal_timestamp_seconds\{signal="'
               r'(detect-cryptominers|fileflows-privilege-monitor|'
               r'(?:media|sonarr)-(?:runtime-socket|xmrig))"\} ([0-9]{10})')
    return {m[1]: int(m[2]) * SECOND for line in text.splitlines() if (m := re.fullmatch(pattern, line))}


def reviews(records, runtime):
    """Yield at most one predecessor per sequence and anchor, independent of arrival order."""
    previous, pending = {}, {}
    current = None
    for e in sorted(records, key=lambda row: (row["auditTimeNs"], row["auditID"])):
        ns, stamp, signal = e["namespace"], int(e["auditTimeNs"]), e.get("signal")
        # Do not let a same-timestamp write mask an earlier, eligible predecessor.
        if stamp != current:
            previous.update(pending)
            pending.clear()
            current = stamp
        if not ns or not signal or signal == "binding":
            continue
        base = dict(auditID=e["auditID"], code=e["code"], auditTimeNs=e["auditTimeNs"], namespace=ns)
        if ns == "media" and signal in ("access", "pod"):
            for policy, value in runtime.items():
                if abs(value - stamp) <= PAIR_WINDOW:
                    yield dict(base, reviewKind="runtime", runtimePolicy=policy, runtimeTimeNs=str(value))
        if e["actorClass"] not in ("other", "service", "flux"):
            continue
        key = (ns, e["actor"], e["actorClass"])
        if signal == "denial":
            if e["code"] == "403" and not e["apiGroup"] and e["resource"] == "pods":
                pending[key, "denial", e["subresource"]] = e
            continue
        for prior, target, name in (("rbac", "access", "rbac_access"), ("access", "sensitive", "access_sensitive"),
                                    ("denial", "access", "denied_access"), ("gitops", "rbac", "gitops_rbac")):
            before = previous.get((key, prior, e["subresource"]) if prior == "denial" else (key, prior))
            if signal == target and before and 0 < stamp - int(before["auditTimeNs"]) <= PAIR_WINDOW:
                review = dict(base, reviewKind=name, actor=e["actor"], priorID=before["auditID"],
                              priorTimeNs=before["auditTimeNs"])
                if name == "denied_access" and possible_retry(before, e):
                    review["baseline"] = "possible_retry"
                yield review
        pending[key, signal] = e


def identity(event):
    if "reviewKind" in event:
        return (event["auditID"], event["reviewKind"], event.get("runtimePolicy"))
    return event["auditID"]


def tls(server):
    purpose = ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH
    context = ssl.create_default_context(purpose, cafile="/tls/ca.crt")
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
    return context


def category(event):
    if "reviewKind" in event:
        return "review"
    signal = event.get("signal")
    if signal and signal not in ("denial", "binding"):
        return "sensitive" if signal == "sensitive" else "activity"
    return "denial" if event["code"] in ("401", "403") else "binding"


def deliver(kind, end):
    query, limit = QUERIES[kind]
    query = urlencode(dict(query=query, start=end - WINDOW, end=end, direction="backward", limit=limit + 1))
    loki = http.client.HTTPConnection("loki.observability.svc", 3100, timeout=10)
    try:
        loki.request("GET", "/loki/api/v1/query_range?" + query, headers={"X-Scope-OrgID": "1"})
        response = loki.getresponse()
        raw = response.read(2 * MAX_BODY + 1)
        if response.status != 200 or len(raw) > 2 * MAX_BODY:
            raise ValueError("Loki unavailable or response too large")
        result = json.loads(raw)
    finally:
        loki.close()
    if result.get("warnings") or result["status"] != "success" or result["data"]["resultType"] != "streams":
        raise ValueError("audit query failed")
    records = []
    scanned = rejected = 0
    for stream in result["data"]["result"]:
        if stream["stream"].get("job") != "kubernetes-audit":
            raise ValueError("unexpected stream")
        for stamp, line in stream["values"]:
            scanned += 1
            try:
                selected = select(stamp, json.loads(line, object_pairs_hook=unique), end)
            except (TypeError, ValueError, RecursionError):
                rejected += 1
                continue
            if selected and category(selected) == kind:
                records.append(selected)
            else:
                rejected += 1
    records.sort(key=lambda r: r["auditTimeNs"])
    payload = json.dumps(records[-limit:], separators=(",", ":")).encode()
    if len(payload) > MAX_BODY:
        raise ValueError("oversized batch")
    client = http.client.HTTPSConnection(DESTINATION, 8443, timeout=10, context=tls(False))
    try:
        client.request("POST", "/audit", payload, {"Content-Type": "application/json"})
        reply = client.getresponse()
        if reply.status == 429:
            raise CapacityError
        if reply.status != 200:
            raise ValueError("receiver unavailable")
        written = int(reply.read(16))
    finally:
        client.close()
    print(f"audit {kind} scanned={scanned} matched={len(records)} written={written} rejected={rejected}", flush=True)
    if rejected or scanned > limit:
        raise ValueError("degraded coverage")


def poll():
    end = time.time_ns() - 5 * SECOND
    failure = None
    for kind in QUERIES:
        try:
            deliver(kind, end)
        except Exception as exc:
            # Always try the remaining classes, even on query overflow or a storage error.
            print("audit delivery incomplete", kind, type(exc).__name__, flush=True)
            failure = exc
    if failure is not None:
        raise failure


def run_reader():
    while True:
        try:
            poll()
            Path("/health/delivered").touch()
        except Exception as exc:
            # Never log response text, event payloads or exception arguments.
            print("audit window incomplete", type(exc).__name__, flush=True)
        time.sleep(30)


class CapacityError(Exception):
    pass


class Journal:
    """Keep one prior generation and reconstruct deduplication after pod replacement."""
    def __init__(self, path):
        self.path = path
        self.previous = path.with_suffix(".previous")
        # Delay disk access until the first heartbeat. A storage fault should
        # fail delivery without taking the dashboard out of service.
        self.dirty = True
        self.seen = {}
        self.recent = {}
        # Keep the latest source time even after the short dedup window expires.
        self.latest = {"denial": 0, "binding": 0}

    def observe(self, entries):
        for stamp, kind in entries:
            if kind not in self.latest:
                continue
            self.latest[kind] = max(self.latest[kind], stamp // SECOND)

    def publish(self, target=Path("/journal/journal.prom")):
        # A failed metric write must never turn a durable commit into a retry.
        try:
            temp = target.with_suffix(".tmp")
            temp.write_text(
                f'wazuh_audit_journal_timestamp_seconds{{signal="100101"}} {self.latest["denial"]}\n'
                f'wazuh_audit_journal_timestamp_seconds{{signal="100102"}} {self.latest["binding"]}\n'
                f'wazuh_audit_journal_success_timestamp_seconds {int(time.time())}\n'
            )
            temp.replace(target)
        except OSError:
            print("audit journal metrics unavailable", flush=True)

    def recover(self, now):
        seen = {}
        recent = {}
        self.path.touch(exist_ok=True)
        for source in (self.previous, self.path):
            if source.exists():
                with source.open("r+b") as lines:
                    for line in lines:
                        if not line.endswith(b"\n"):
                            # A killed writer may leave a partial final record.
                            lines.truncate(lines.tell() - len(line))
                            break
                        event = json.loads(line, object_pairs_hook=unique)
                        seen[identity(event)] = (int(event["auditTimeNs"]), category(event))
                        if "signal" in event and int(event["auditTimeNs"]) >= now - WINDOW - 60 * SECOND:
                            recent[event["auditID"]] = event
                    # A prior write may have failed on fsync after complete lines.
                    os.fsync(lines.fileno())
        self.observe(seen.values())
        self.seen = seen
        self.recent = recent
        self.dirty = False

    def commit(self, batch, now):
        if not isinstance(batch, list) or len(batch) > LIMIT:
            raise ValueError("invalid batch")
        if self.dirty:
            self.recover(now)
        self.seen = {k: t for k, t in self.seen.items() if t[0] >= now - WINDOW - 60 * SECOND}
        self.recent = {k: v for k, v in self.recent.items() if k in self.seen}
        fresh = {}
        for record in batch:
            if not isinstance(record, dict):
                raise ValueError("invalid record")
            fields = record.copy()
            event = select(fields.pop("auditTimeNs"), fields, now)
            if event is None:
                raise ValueError("not an audit detection")
            key = event["auditID"]
            if key in fresh and fresh[key] != event:
                raise ValueError("conflicting audit ID")
            if key not in self.seen:
                fresh[key] = event
        remaining = BUDGET.copy()
        for _, kind in self.seen.values():
            remaining[kind] -= 1
        accepted = {}
        for key, event in fresh.items():
            kind = category(event)
            if remaining[kind] > 0:
                accepted[key] = annotate(event)
                remaining[kind] -= 1
        primary = len(accepted)
        window = self.recent | {k: v for k, v in accepted.items() if "signal" in v}
        overflow = primary < len(fresh)
        for review in reviews(window.values(), runtime_times()):
            key = identity(review)
            if key in self.seen or key in accepted:
                continue
            if remaining["review"] <= 0:
                overflow = True
                break
            remaining["review"] -= 1
            accepted[key] = review
        if not accepted:
            if overflow:
                raise CapacityError
            return 0
        # Do not accept another append until we know the journal ends on a
        # complete record. Any exception leaves dirty set for recovery.
        self.dirty = True
        if self.path.exists() and self.path.stat().st_size >= 4 * MAX_BODY:
            self.path.replace(self.previous)
        payload = b"".join(json.dumps(v, separators=(",", ":")).encode() + b"\n"
                           for v in accepted.values())
        with self.path.open("ab", buffering=0) as output:
            if os.write(output.fileno(), payload) != len(payload):
                raise OSError("short journal write")
            os.fsync(output.fileno())
        durable = {k: (int(v["auditTimeNs"]), category(v)) for k, v in accepted.items()}
        self.seen.update(durable)
        self.observe(durable.values())
        self.dirty = False
        self.recent = window
        if overflow:
            # Keep durable progress but signal incomplete coverage for retry and alerting.
            raise CapacityError
        return primary


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if (self.path != "/audit" or not 0 < size <= MAX_BODY or "Transfer-Encoding" in self.headers
                    or self.headers.get_content_type() != "application/json"):
                raise ValueError("invalid request")
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("incomplete request")
            count = self.server.journal.commit(json.loads(data, object_pairs_hook=unique), time.time_ns())
        except CapacityError:
            self.send_error(429)
            return
        except (TypeError, KeyError, ValueError, RecursionError):
            self.send_error(400)
            return
        self.server.journal.publish()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(count).encode())


class Receiver(HTTPServer):
    # Never block the accept loop indefinitely on a partial TLS handshake.
    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(5)
        try:
            secured = self.context.wrap_socket(conn, server_side=True)
            if secured.getpeercert()["subject"] != ((("commonName", READER),),):
                secured.close()
                raise ssl.SSLError("unexpected client")
            return secured, addr
        except Exception:
            conn.close()
            raise

    def handle_error(self, *args):
        print("audit receiver failed", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["read"]:
        run_reader()
    elif sys.argv[1:] == ["receive"]:
        os.umask(0o027)
        with Receiver(("0.0.0.0", 8443), Handler) as server:
            server.context = tls(True)
            server.journal = Journal(FEED)
            server.serve_forever()
    else:
        sys.exit(2)
