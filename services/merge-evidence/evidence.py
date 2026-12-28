"""Answers a fixed set of questions about the live cluster for the merge steward's agent.

The agent reads release notes and pull requests written by strangers, and what it writes is
public. So it gets no cluster credential. It can only ask this service, and this service can only
answer the questions in QUESTIONS.

What limits it, from the outside in:

- Only the steward runner reaches it (network policy, by the pod's service account).
- A request is GET /v1/<question> with a namespace, name or group that match strict patterns.
  Nothing from a request ends up in a Kubernetes path except those.
- Each namespace is read with its own token from OpenBao, valid for 10 minutes, for the account
  gate-reader there. OpenBao can issue it only where that account exists, so the list in
  kubernetes/apps/openbao/gate-reader is the allowlist. The account can't read Secrets,
  ConfigMaps or logs. This pod's own account has no rights in the cluster.
- Every answer is built field by field, and a text value passes only if it looks like a name, a
  version or a time (word). Environment variables, arguments, annotations, Helm values and free
  text such as status messages never leave this process.

Standard library only: the source is mounted into a stock Python image.
"""

import http.server
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
GROUP = re.compile(r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+=-]{0,299}")
HOME = "steward"             # the namespace whose gate-reader may read cluster-wide objects
TOKEN_SECONDS = 420          # reuse a 10-minute token this long
MAX_BODY = 16 * 1024 * 1024  # bytes read from one Kubernetes answer
MAX_ITEMS = 300              # entries in one section of an answer
TIMEOUT = 15


class Unavailable(Exception):
    """This cannot be answered. The text is one of ours and safe to return."""


class Missing(Exception):
    """Kubernetes has no such object or type."""


def word(value):
    """A name, version, image or time; None for nothing, '(hidden)' for any other text."""
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and WORD.fullmatch(value) else "(hidden)"


def number(value):
    return value if type(value) is int else None


def at(obj, *path):
    """obj[path], or None when any step is missing."""
    for key in path:
        if isinstance(obj, dict):
            obj = obj.get(key)
        elif isinstance(obj, list) and type(key) is int and key < len(obj):
            obj = obj[key]
        else:
            return None
    return obj


def rows(obj, *path):
    found = at(obj, *path)
    return [x for x in found if isinstance(x, dict)] if isinstance(found, list) else []


def compact(row):
    return {k: v for k, v in row.items() if v is not None and v != []}


def condition(obj, kind="Ready"):
    """{status, reason, since} of one condition. Its message is free text and is left out."""
    for c in rows(obj, "status", "conditions"):
        if c.get("type") == kind:
            return compact({"status": word(c.get("status")), "reason": word(c.get("reason")),
                            "since": word(c.get("lastTransitionTime"))})
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to wherever it points."""

    def redirect_request(self, *args):
        return None


def _fetch(request, context, limit):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect, urllib.request.HTTPSHandler(context=context))
    with opener.open(request, timeout=TIMEOUT) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise Unavailable("the answer from the cluster is too large")
    return json.loads(body) if body else {}


class OpenBao:
    """Short gate-reader tokens, one namespace at a time."""

    def __init__(self, url, context, jwt_file, fetch=_fetch, clock=time.monotonic):
        self.url, self.context, self.jwt_file, self.fetch, self.clock = url, context, jwt_file, fetch, clock
        self.lock, self.tokens = threading.Lock(), {}

    def _post(self, path, body, token=None):
        headers = {"Content-Type": "application/json", **({"X-Vault-Token": token} if token else {})}
        request = urllib.request.Request(f"{self.url}/v1/{path}", json.dumps(body).encode(), headers, method="POST")
        return self.fetch(request, self.context, 1_000_000)

    def token(self, namespace):
        with self.lock:
            known = self.tokens.get(namespace)
            if known and self.clock() < known[1]:
                return known[0]
            started = self.clock()
            try:
                with open(self.jwt_file) as handle:
                    jwt = handle.read().strip()
                login = self._post("auth/kubernetes/login", {"role": "merge-evidence", "jwt": jwt})["auth"]["client_token"]
            except (OSError, ValueError, KeyError, TypeError):
                raise Unavailable("OpenBao did not accept this service's login") from None
            try:
                token = self._post("kubernetes/creds/gate-reader", {"kubernetes_namespace": namespace},
                                   login)["data"]["service_account_token"]
            except urllib.error.HTTPError as err:
                raise Unavailable("OpenBao is not available" if err.code in (429, 502, 503, 504)
                                  else "there is no read access to this namespace") from None
            except (OSError, ValueError, KeyError, TypeError):
                raise Unavailable("OpenBao did not answer") from None
            finally:
                try:
                    self._post("auth/token/revoke-self", {}, login)
                except (OSError, ValueError):
                    pass  # it expires after 10 minutes anyway
            self.tokens[namespace] = (token, started + TOKEN_SECONDS)
            return token


class Kubernetes:
    def __init__(self, url, context, bao, fetch=_fetch):
        self.url, self.context, self.bao, self.fetch = url, context, bao, fetch

    def get(self, namespace, path, accept="application/json"):
        """One GET with the token of that namespace. Callers build path from checked names only."""
        request = urllib.request.Request(self.url + path, headers={
            "Authorization": f"Bearer {self.bao.token(namespace)}", "Accept": accept})
        try:
            return self.fetch(request, self.context, MAX_BODY)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                raise Missing from None
            raise Unavailable(f"Kubernetes answered {int(err.code)}") from None
        except (OSError, ValueError):
            raise Unavailable("Kubernetes did not answer") from None

    def items(self, namespace, api, plural):
        base = f"/api/{api}" if "/" not in api else f"/apis/{api}"
        found = self.get(namespace, f"{base}/namespaces/{namespace}/{plural}?limit=500")
        return rows(found, "items"), bool(at(found, "metadata", "continue"))


# One function per kind of object: what of it may be said.

def _images(pod_spec):
    return sorted({word(c.get("image")) or "(none)" for key in ("initContainers", "containers") for c in rows(pod_spec, key)})


def _workload(obj):
    status, daemon = at(obj, "status") or {}, at(obj, "status", "desiredNumberScheduled") is not None
    return compact({
        "name": word(at(obj, "metadata", "name")),
        "desired": number(status.get("desiredNumberScheduled") if daemon else at(obj, "spec", "replicas")),
        "ready": number(status.get("numberReady") if daemon else status.get("readyReplicas")) or 0,
        "updated": number(status.get("updatedNumberScheduled") if daemon else status.get("updatedReplicas")),
        # Pods of the old version count as ready too, so a rollout is only over when total is updated.
        "available": number(status.get("numberAvailable") if daemon else status.get("availableReplicas")) or 0,
        "total": None if daemon else number(status.get("replicas")),
        # With a surge, old pods keep every node available and the status does not tell them apart.
        "surge": at(obj, "spec", "updateStrategy", "rollingUpdate", "maxSurge") not in (None, 0, "0", "0%") or None,
        "status_is_old": (number(status.get("observedGeneration")) or 0) < (number(at(obj, "metadata", "generation")) or 0) or None,
        "images": _images(at(obj, "spec", "template", "spec"))})


def _pod(obj):
    states = rows(obj, "status", "containerStatuses") + rows(obj, "status", "initContainerStatuses")
    reasons = {word(at(s, "state", "waiting", "reason")) for s in states}
    reasons |= {word(at(s, "lastState", "terminated", "reason")) for s in states}
    return compact({
        "name": word(at(obj, "metadata", "name")), "phase": word(at(obj, "status", "phase")),
        "ready": at(condition(obj), "status"), "started": word(at(obj, "status", "startTime")),
        "restarts": sum(number(s.get("restartCount")) or 0 for s in states),
        "running": sorted({word(s.get("image")) or "(none)" for s in rows(obj, "status", "containerStatuses")}),
        "reasons": sorted(r for r in reasons if r)})


def _warning(obj):
    if obj.get("type") != "Warning":
        return None
    return compact({"object": f"{word(at(obj, 'involvedObject', 'kind'))}/{word(at(obj, 'involvedObject', 'name'))}",
                    "reason": word(obj.get("reason")), "count": number(obj.get("count")),
                    "last": word(obj.get("lastTimestamp") or obj.get("eventTime"))})


def _depends(obj):
    return [f"{word(d.get('namespace')) or '-'}/{word(d.get('name'))}" for d in rows(obj, "spec", "dependsOn")]


def _release(obj):
    return compact({
        "name": word(at(obj, "metadata", "name")), "ready": condition(obj),
        "suspended": at(obj, "spec", "suspend") is True or None, "attempted": word(at(obj, "status", "lastAttemptedRevision")),
        "history": [compact({"chart": word(h.get("chartVersion")), "app": word(h.get("appVersion")), "status": word(h.get("status")),
                             "action": word(h.get("action")), "deployed": word(h.get("lastDeployed"))})
                    for h in rows(obj, "status", "history")[:6]],
        "depends_on": _depends(obj)})


def _kustomization(obj):
    source = [at(obj, "spec", "sourceRef", "kind"), at(obj, "spec", "sourceRef", "namespace") or at(obj, "metadata", "namespace"),
              at(obj, "spec", "sourceRef", "name")]
    return compact({"name": word(at(obj, "metadata", "name")), "ready": condition(obj),
                    "source": word("/".join(source)) if all(isinstance(part, str) for part in source) else None,
                    "applied": word(at(obj, "status", "lastAppliedRevision")),
                    "suspended": at(obj, "spec", "suspend") is True or None, "depends_on": _depends(obj)})


def _claim(obj):
    return compact({"name": word(at(obj, "metadata", "name")), "phase": word(at(obj, "status", "phase")),
                    "size": word(at(obj, "status", "capacity", "storage")), "class": word(at(obj, "spec", "storageClassName"))})


def _volume_backup(obj):
    return compact({"name": word(at(obj, "metadata", "name")), "volume": word(at(obj, "spec", "sourcePVC")),
                    "last_success": word(at(obj, "status", "lastSyncTime")),
                    "last_result": word(at(obj, "status", "latestMoverStatus", "result")),
                    "paused": at(obj, "spec", "paused") is True or None})


def _cronjob(obj):
    return compact({"name": word(at(obj, "metadata", "name")), "last_success": word(at(obj, "status", "lastSuccessfulTime")),
                    "last_run": word(at(obj, "status", "lastScheduleTime")),
                    "suspended": at(obj, "spec", "suspend") is True or None})


def _postgres(obj):
    return compact({
        "name": word(at(obj, "metadata", "name")), "image": word(at(obj, "status", "image")),
        "major_version": number(at(obj, "status", "pgDataImageInfo", "majorVersion")),
        "instances": number(at(obj, "status", "instances")), "ready_instances": number(at(obj, "status", "readyInstances")),
        "settled": at(obj, "status", "phase") == "Cluster in healthy state",  # not while instances are replaced
        "ready": condition(obj), "last_backup": word(at(obj, "status", "lastSuccessfulBackup"))})


def _node(obj):
    info = at(obj, "status", "nodeInfo") or {}
    return compact({"name": word(at(obj, "metadata", "name")), "ready": at(condition(obj), "status"),
                    "unschedulable": at(obj, "spec", "unschedulable") is True or None, "arch": word(info.get("architecture")),
                    "kubelet": word(info.get("kubeletVersion")), "kernel": word(info.get("kernelVersion")),
                    "runtime": word(info.get("containerRuntimeVersion")),
                    "gpus": word(at(obj, "status", "allocatable", "nvidia.com/gpu"))})


def _crd(obj):
    return compact({
        "name": word(at(obj, "metadata", "name")), "kind": word(at(obj, "spec", "names", "kind")),
        "versions": [compact({"name": word(v.get("name")), "served": v.get("served") is True, "storage": v.get("storage") is True,
                              "deprecated": v.get("deprecated") is True or None}) for v in rows(obj, "spec", "versions")],
        "stored_versions": [word(v) for v in at(obj, "status", "storedVersions") or [] if isinstance(v, str)]})


FLUX, HELM = "kustomize.toolkit.fluxcd.io/v1", "helm.toolkit.fluxcd.io/v2"
SECTIONS = {
    "workloads": [("deployments", "apps/v1", "deployments", _workload), ("statefulsets", "apps/v1", "statefulsets", _workload),
                  ("daemonsets", "apps/v1", "daemonsets", _workload), ("pods", "v1", "pods", _pod), ("warnings", "v1", "events", _warning)],
    "releases": [("helm_releases", HELM, "helmreleases", _release), ("kustomizations", FLUX, "kustomizations", _kustomization)],
    "data": [("volumes", "v1", "persistentvolumeclaims", _claim),
             ("volume_backups", "volsync.backube/v1alpha1", "replicationsources", _volume_backup),
             ("scheduled_jobs", "batch/v1", "cronjobs", _cronjob), ("postgres", "postgresql.cnpg.io/v1", "clusters", _postgres)],
}


def _listed(found, more, project):
    shown = [row for row in map(project, found) if row]
    cut = more or len(shown) > MAX_ITEMS
    return shown[:MAX_ITEMS] + ([{"note": "the list was cut short"}] if cut else [])


def namespaced(question):
    def answer(kube, namespace, name=""):
        kube.bao.token(namespace)  # no access is one clear answer, not one per section
        result = {}
        for title, api, plural, project in SECTIONS[question]:
            try:
                found, more = kube.items(namespace, api, plural)
            except Missing:
                result[title] = []
                continue
            except Unavailable as err:
                result[title] = f"not readable: {err}"
                continue
            if name:
                found = [o for o in found if name in str(at(o, "involvedObject", "name") or at(o, "metadata", "name"))]
            result[title] = _listed(found, more, project)
        return result
    return answer


def cluster(kube):
    nodes = kube.get(HOME, "/api/v1/nodes?limit=500")
    return {"kubernetes": word(at(kube.get(HOME, "/version"), "gitVersion")),
            "nodes": _listed(rows(nodes, "items"), bool(at(nodes, "metadata", "continue")), _node)}


def crds(kube, group):
    """Served and stored versions of every CRD in one API group."""
    base = "/apis/apiextensions.k8s.io/v1/customresourcedefinitions"
    # Names first, without the schemas: all of them together are tens of megabytes.
    listed = kube.get(HOME, base + "?limit=2000", "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1")
    names = [n for n in (at(o, "metadata", "name") for o in rows(listed, "items"))
             if isinstance(n, str) and GROUP.fullmatch(n) and n.partition(".")[2] == group]
    found = [kube.get(HOME, f"{base}/{name}") for name in names[:60]]
    return {"crds": _listed(found, len(names) > 60 or bool(at(listed, "metadata", "continue")), _crd)}


# question: (function, {parameter: (pattern, required)})
QUESTIONS = {
    **{q: (namespaced(q), {"namespace": (NAME, True), "name": (NAME, False)}) for q in SECTIONS},
    "cluster": (cluster, {}),
    "crds": (crds, {"group": (GROUP, True)}),
}


def ask(kube, target):
    """(status, answer) for a request target such as /v1/workloads?namespace=media."""
    if len(target) > 600:
        return 400, {"error": "the request is too long"}
    path, _, query = target.partition("?")
    question, params = QUESTIONS.get(path.removeprefix("/v1/"), (None, {})) if path.startswith("/v1/") else (None, {})
    if question is None:
        return 404, {"error": "there is no such question"}
    try:
        given = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), max_num_fields=4)
    except ValueError:
        return 400, {"error": "the query cannot be read"}
    args = dict(given)
    if len(args) != len(given) or not set(args) <= set(params) or any(need and k not in args for k, (_, need) in params.items()):
        return 400, {"error": "the parameters are not the ones this question takes"}
    if any(not params[k][0].fullmatch(v) for k, v in args.items()):
        return 400, {"error": "a parameter is not a valid name"}
    try:
        return 200, {"asked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **question(kube, **args)}
    except Missing:
        return 404, {"error": "the cluster has no such object"}
    except Unavailable as err:
        return 503, {"error": str(err)}


def handler(kube, slots):
    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 20
        server_version, sys_version = "merge-evidence", ""

        def do_GET(self):
            started = time.monotonic()
            if self.path == "/healthz":
                return self._send(200, {"ok": True})
            if not slots.acquire(timeout=30):
                return self._send(503, {"error": "busy"})
            try:
                status, answer = ask(kube, self.path)
            except Exception as err:  # the type only: a message can quote what was read
                print(f"error {type(err).__name__}", file=sys.stderr, flush=True)
                status, answer = 500, {"error": "this could not be answered"}
            finally:
                slots.release()
            self._send(status, answer)
            asked = self.path if status == 200 else "(not answered)"
            print(f"{status} {time.monotonic() - started:.1f}s {asked}", flush=True)

        def _send(self, status, answer):
            body = json.dumps(answer, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def main():
    bao = OpenBao(os.environ["BAO_ADDR"], ssl.create_default_context(cafile=os.environ["BAO_CACERT"]), os.environ["BAO_JWT_FILE"])
    host = f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ['KUBERNETES_SERVICE_PORT']}"
    kube = Kubernetes(host, ssl.create_default_context(cafile=os.environ["KUBE_CACERT"]), bao)
    server = http.server.ThreadingHTTPServer(("0.0.0.0", 8080), handler(kube, threading.BoundedSemaphore(3)))
    server.daemon_threads = True
    print("ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
