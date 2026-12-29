"""Facts about one dependency update, gathered by code: no network, no model, no secrets.

lanes.py decides from these facts whether an update can merge on its own, needs the agent, or
needs the owner. Three sources, all of them already at hand in the render job:

- the pull request's diff: which lines change, and whether anything but a version does
- both full renders: what the cluster would get, which workloads restart, what data they hold,
  and whether that data has a backup
- the git log: how often the same line was updated before, and whether those updates were
  followed by a rollback or a fix

A fact that cannot be established is reported as missing. It is never guessed.
"""

import json
import re
import subprocess
from collections import defaultdict

import render_pairs

DAY = 86400
# How much an update may change, smallest first. A new digest under a tag that names no version
# can hold anything, so it ranks with a minor.
STEPS = ("digest", "patch", "minor", "major")

# What Renovate rewrites on a line: an image digest, a file hash, a commit SHA, or a dotted version.
# A dotted number only counts as a version after something that holds one (a version field, a FROM
# or artifact line, a mise tool, a pinned Python package), so a delay of 0.5 or an address does
# not, and neither does a lowest or highest allowed version.
_IMAGE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}\b")
_BARE_DIGEST = re.compile(r"\b(?:sha256:)?[0-9a-f]{64}\b")
_COMMIT_SHA = re.compile(r"(?<=@)[0-9a-f]{40}\b")
_DOTTED = re.compile(r"(?<![0-9A-Za-z.])v?\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.]+)*(?![0-9A-Za-z/:]|\.[0-9])")
_VERSION_FIELD = re.compile(r"""^[^#]*?(?<![\w.-])(?!(?:min|max)[_-])(?:[\w.]+[_-])*(?:tag|version|appVersion|image|imageName|uses|ref|rev)"""
                            r"""["']?(?:\s*[:=]|\s)\s*|^\s*(?:FROM\s|(?:-\s+)?artifact:\s|"(?:aqua|pipx|npm|github):[^"]+"\s*=\s*|[\w.\[\]-]+==)""", re.IGNORECASE)
_TAGGED = re.compile(r"(?:[:\s\"'=-]|^)v?\d[\w.-]*[\"']?\s*(?:@sha256:|$)")
_NUMBERS = re.compile(r"\d+")
# What follows the numbers of a version: build counters and commit hashes move, words such as -slim must not.
_COUNTER = re.compile(r"\bg?(?=[0-9a-f]*\d)[0-9a-f]{7,}\b|\d+")

_FIX = re.compile(r"^(?:fix|revert|hotfix)\b", re.IGNORECASE)
_PODS = {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "CronJob", "Job", "Pod"}
_LASTING = {"Deployment", "StatefulSet", "DaemonSet", "Cluster"}
_VERSION_LABELS = {"app.kubernetes.io/version", "app.kubernetes.io/managed-by", "helm.sh/chart", "chart"}
# Hashes a chart derives from objects that are in the render themselves, so a change shows there.
_DERIVED = re.compile(r"^(?:checksum/(?!.*secret)|actions\.github\.com/values-hash$)", re.IGNORECASE)
_CNPG = "postgresql.cnpg.io/"
_FLUX = "kustomize.toolkit.fluxcd.io/"
_FORCE = "kustomize.toolkit.fluxcd.io/force"


# The diff

def _masked_version(match):
    return "<version>" + _COUNTER.sub("#", re.sub(r"^v?\d+(?:\.\d+)+", "", match.group()))


def masked(line):
    """The line with its versions, digests and commit SHAs replaced by placeholders.

    1.2.3-slim and 1.2.3-alpine stay different: that is another image, not another version.
    """
    for pattern, mark in ((_IMAGE_DIGEST, ""), (_BARE_DIGEST, "<digest>"), (_COMMIT_SHA, "<sha>")):
        line = pattern.sub(mark, line)
    field = _VERSION_FIELD.match(line)
    return field.group() + _DOTTED.sub(_masked_version, line[field.end():]) if field else line


def same_but_version(old, new):
    """True when the lines differ only in a version, digest or SHA, and no digest pin is dropped."""
    return old != new and masked(old) == masked(new) and bool(_IMAGE_DIGEST.search(new) or not _IMAGE_DIGEST.search(old))


def _shape(line):
    """masked, without what follows the numbers of a version."""
    return re.sub(r"<version>[-+][\w.+#-]*", "<version>", masked(line))


def step(old, new):
    """How far one changed line moves: a member of STEPS, or "down"."""
    field = _VERSION_FIELD.match(old)
    before, after = ([tuple(map(int, _NUMBERS.findall(v))) for v in _DOTTED.findall(re.sub(r"[0-9a-f]{40,64}", "", line))]
                     for line in ((old[field.end():], new[field.end():]) if field else (old, new)))
    found = []
    for low, high in zip(before, after):
        if low == high:
            continue
        if high < low:
            return "down"
        at = next((i for i, (a, b) in enumerate(zip(low, high)) if a != b), 2)
        found.append(STEPS[max(3 - at, 1)])
    if found:
        return max(found, key=STEPS.index)
    return "digest" if _TAGGED.search(_IMAGE_DIGEST.sub("@sha256:", old)) or _COMMIT_SHA.search(old) else "minor"


def line_pairs(files):
    """[(path, old line, new line)] of a pull request, or None when it does more than edit lines.

    files: GitHub's list of changed files, each with its patch. A rename, an added file, or a
    patch GitHub cut short is not something the lines can speak for.
    """
    pairs = []
    for file in files:
        if file.get("status") != "modified" or file.get("previous_filename") or not file.get("patch"):
            return None
        lines = file["patch"].splitlines()
        old = [l[1:].strip() for l in lines if l.startswith("-")]
        new = [l[1:].strip() for l in lines if l.startswith("+")]
        if not old or len(old) != len(new) or (len(new), len(old)) != (file.get("additions"), file.get("deletions")):
            return None
        pairs += [(file["filename"], a, b) for a, b in zip(old, new)]
    return pairs


def changed_files(root, before, after):
    """The diff in the shape of GitHub's list of changed files."""
    files, hunk = [], False
    diff = subprocess.run(["git", "-C", str(root), "diff", "--no-color", "--no-renames", "--no-ext-diff", "--unified=0", before, after],
                          capture_output=True, text=True, errors="replace", check=True).stdout
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            files.append({"filename": line.rsplit(" b/", 1)[-1], "status": "modified", "patch": "", "additions": 0, "deletions": 0})
            hunk = False
        elif line.startswith("new file") and not hunk:
            files[-1]["status"] = "added"
        elif line.startswith("deleted file") and not hunk:
            files[-1]["status"] = "removed"
        elif line.startswith("@@") or hunk:
            hunk = True
            files[-1]["patch"] += line + "\n"
            files[-1]["additions"] += line[:1] == "+"
            files[-1]["deletions"] += line[:1] == "-"
    return files


# The git log

def read_log(root, ref="HEAD", days=400):
    """The commits of a branch, oldest first, each with the lines it removed and added per file."""
    log = subprocess.run(["git", "-C", str(root), "log", ref, "--first-parent", "--reverse", f"--since={days} days ago",
                          "--format=%x01%ct%x02%an%x02%s%x03", "-p", "--unified=0", "--no-color", "--no-renames", "--no-ext-diff"],
                         capture_output=True, text=True, errors="replace", check=True).stdout
    commits = []
    for entry in log.split("\x01")[1:]:
        head, _, body = entry.partition("\x03")
        when, author, title = head.split("\x02")
        files, path, hunk = {}, None, False
        for line in body.splitlines():
            if line.startswith("diff --git "):
                path, hunk = line.rsplit(" b/", 1)[-1], False
                files[path] = ([], [])
            elif line.startswith("@@"):
                hunk = True
            elif hunk and line[:1] in "-+" and line:
                files[path][line[0] == "+"].append(line[1:].strip())
        commits.append({"time": int(when), "author": author, "title": title, "files": files})
    return commits


class History:
    """What became of earlier updates of the same line in the same file.

    bots: the commit authors whose commits are dependency updates.
    An update counts as clean once SETTLE days passed without trouble. Trouble is the old line
    coming back within ROLLBACK days, or a person's fix or revert commit in that file within SETTLE days.
    """

    SETTLE, ROLLBACK, MEMORY = 3, 30, 365

    def __init__(self, commits, bots):
        self.commits, self.bots = commits, frozenset(bots)
        self.updates, self.touched = defaultdict(list), defaultdict(list)
        for commit in commits:
            for path, (old, new) in commit["files"].items():
                self.touched[path].append(commit)
                if commit["author"] in self.bots and len(old) == len(new):
                    moves = defaultdict(set)
                    for a, b in zip(old, new):
                        if a != b and _shape(a) == _shape(b):
                            moves[_shape(b)].add((a, b))
                    for key, lines in moves.items():
                        self.updates[path, key].append((commit, lines))

    def _trouble(self, path, commit, lines, now):
        for later in self.touched[path]:
            age = later["time"] - commit["time"]
            if later is commit or age < 0 or later["time"] >= now:
                continue
            removed, added = later["files"][path]
            if age <= self.ROLLBACK * DAY and any(new in removed and old in added for old, new in lines):
                return f"rolled back by: {later['title']}"
            if age <= self.SETTLE * DAY and later["author"] not in self.bots and _FIX.match(later["title"]):
                return f"followed by: {later['title']}"
        return None

    def of(self, path, line, size, now):
        """{clean, trouble} for the updates before now that led to this line.

        line: the line as it is before the new update. Clean updates are followed back from it, so
        two images in one file rarely share a record (only if both reach the same version, since
        a tag line does not name its image). Only updates that moved at least as far as size count. Trouble counts for every line of the same shape,
        whatever follows its version numbers.
        """
        clean, trouble, current = 0, [], line
        for commit, lines in reversed(self.updates[path, _shape(line)]):
            when = commit["time"]
            if when >= now or now - when > self.MEMORY * DAY:
                continue
            problem = self._trouble(path, commit, lines, now)
            if problem:
                trouble.append({"update": commit["title"], "what": problem, "days_ago": (now - when) // DAY})
            earlier = {old for old, new in lines if new == current}
            if len(earlier) > 1:  # two lines became the same one, so what came before is unclear
                current = None
            elif earlier:
                was = earlier.pop()
                plain, moved, current = same_but_version(was, current), step(was, current), was
                if not problem and plain and now - when >= self.SETTLE * DAY and moved in STEPS and STEPS.index(moved) >= STEPS.index(size):
                    clean += 1
        return {"clean": clean, "trouble": trouble[::-1]}


# The render

def _changes(before, after, path=()):
    """Yield (path, old, new) for every leaf that differs; None stands for a missing side."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after), key=str):
            yield from _changes(before.get(key), after.get(key), path + (key,))
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for i, (b, a) in enumerate(zip(before, after)):
            yield from _changes(b, a, path + (i,))
    elif before != after:
        yield path, before, after


def _only_version(path, old, new):
    """True when a changed field holds nothing but a new version."""
    key = str(path[-1]) if path else ""
    if len(path) > 1 and path[-2] in ("labels", "annotations") and (key in _VERSION_LABELS or _DERIVED.match(key)):
        return True
    if not isinstance(old, str) or not isinstance(new, str):
        return False
    before, after = old.splitlines(), new.splitlines()
    if len(before) != len(after):
        return False
    if len(before) == 1:
        # A digest or SHA speaks for itself; a bare number needs a field that holds a version.
        return same_but_version(f"{key}: {old}", f"{key}: {new}")
    return all(a == b or same_but_version(a, b) for a, b in zip(before, after))


def _meta(doc, field):
    return ((doc.get("metadata") or {}).get(field)) or {}


def _pod_spec(doc):
    spec = doc.get("spec") or {}
    if doc["kind"] == "CronJob":
        spec = (spec.get("jobTemplate") or {}).get("spec") or {}
    return spec if doc["kind"] == "Pod" else ((spec.get("template") or {}).get("spec") or {})


def _name(change):
    return f"{change['kind']} {change['namespace'] or '-'}/{change['name']}"


def effects(pairs):
    """Sort a render's changes. Returns {blocked, config, restarts}.

    blocked: changes Kubernetes refuses, so the update cannot land as it is
    config: every change that is more than a version, in words
    restarts: the workloads whose pods are replaced
    """
    blocked, config, restarts = [], [], []
    for change in pairs["changes"]:
        name, kind, before, after = _name(change), change["kind"], change["before"], change["after"]
        if before is None or after is None:
            config.append(f"{'adds' if before is None else 'removes'} {name}")
            continue
        if change.get("ambiguous"):
            config.append(f"{name} is rendered twice")
            continue
        if kind == "CustomResourceDefinition":
            config.append(f"changes {name}")
            continue
        fields = list(_changes(before, after))
        if kind == "Cluster" and before["apiVersion"].startswith(_CNPG) and any(p[:2] == ("spec", "imageName") for p, _, _ in fields):
            restarts.append((kind, change["namespace"], change["name"]))
        if kind in _PODS and any(p[:2] == ("spec", "template") or p[:2] == ("spec", "jobTemplate") for p, _, _ in fields):
            restarts.append((kind, change["namespace"], change["name"]))
        notes = _meta(after, "annotations")
        if kind == "Job" and any(p[:2] == ("spec", "template") for p, _, _ in fields):
            if "helm.sh/hook" in notes:
                config.append(f"runs the Helm hook {name} again")
            elif str(notes.get(_FORCE, "")).lower() == "enabled":
                config.append(f"runs {name} again")
            else:
                blocked.append(f"{name} already exists and a Job's pod cannot be changed")
        frozen = {"Deployment": ("selector",), "DaemonSet": ("selector",),
                  "StatefulSet": ("selector", "serviceName", "volumeClaimTemplates")}.get(kind, ())
        for path, old, new in fields:
            if len(path) > 1 and path[0] == "spec" and path[1] in frozen:
                blocked.append(f"{name} spec.{path[1]} cannot be changed on an existing object")
            elif not _only_version(path, old, new):
                config.append(f"{name} {'.'.join(map(str, path))}")
    return {"blocked": sorted(set(blocked)), "config": config, "restarts": restarts}


class Cluster:
    """What one render says about data, backups and rollouts."""

    def __init__(self, docs):
        self.by = {(d["kind"], _meta(d, "namespace") or None, _meta(d, "name")): d for d in docs}
        self.docs = docs
        self.saved = {(_meta(d, "namespace"), (d.get("spec") or {}).get("sourcePVC"))
                      for d in docs if d["kind"] == "ReplicationSource"}
        # The db-dump components name their job <app>-dbdump, and tell it which server to dump.
        self.dumped = {self._server(d) for d in docs if d["kind"] == "CronJob" and _meta(d, "name").endswith("-dbdump")}
        self.databases = [d for d in docs if d["kind"] == "Cluster" and d["apiVersion"].startswith(_CNPG)]

    @staticmethod
    def _server(job):
        """(namespace, Service) of the database server a dump job reads."""
        pod = _pod_spec(job)
        hosts = {e.get("value") for c in (pod.get("initContainers") or []) + (pod.get("containers") or [])
                 for e in c.get("env") or [] if e.get("name") in ("PGHOST", "DB_HOST")}
        name, _, rest = ((hosts.pop() if len(hosts) == 1 else None) or "").partition(".")
        return rest.split(".")[0] or _meta(job, "namespace"), name

    def _is_dumped(self, workload):
        """True for a database server that a dump job reads. An app that uses it keeps other data."""
        kind, namespace, name = workload
        if kind == "Cluster":
            return bool(self.dumped & {(namespace, f"{name}-{role}") for role in ("rw", "ro", "r")})
        labels = (((self.by[workload].get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}
        services = (self.by.get(("Service", *server)) for server in self.dumped if server[0] == namespace)
        return any(selector and selector.items() <= labels.items()
                   for selector in (((s or {}).get("spec") or {}).get("selector") for s in services))

    def expected(self, workloads):
        """{"Kind/namespace/name": images} of the workloads that keep running, as they should look after the update."""
        found = {}
        for workload in workloads:
            if workload in self.by and workload[0] in _LASTING:
                doc = self.by[workload]
                pod = _pod_spec(doc)
                images = {c.get("image") for c in (pod.get("initContainers") or []) + (pod.get("containers") or [])}
                if workload[0] == "Cluster":
                    images = {doc["spec"].get("imageName")}
                found["/".join(filter(None, workload))] = sorted(filter(None, images))
        return found

    def owners(self, files):
        """["namespace/name"] of the Flux Kustomizations that apply these files: the one with the deepest path."""
        paths = {f"{_meta(d, 'namespace') or 'flux-system'}/{_meta(d, 'name')}": str((d.get("spec") or {}).get("path") or "").strip("./") + "/"
                 for d in self.docs if d["kind"] == "Kustomization" and d["apiVersion"].startswith(_FLUX)}
        found = set()
        for file in files:
            fits = {name: len(path) for name, path in paths.items() if len(path) > 1 and file.startswith(path)}
            found |= {name for name, length in fits.items() if length == max(fits.values())}
        return sorted(found)

    def on_delete(self, workloads):
        """The ones Kubernetes leaves running until somebody deletes their pods."""
        return ["/".join(filter(None, w)) for w in workloads
                if w in self.by and ((self.by[w].get("spec") or {}).get("updateStrategy") or {}).get("type") == "OnDelete"]

    def _claims(self, workload):
        """[(claim name, claim object or None)] of the volumes a workload keeps."""
        kind, namespace, name = workload
        doc = self.by[workload]
        found = [(v["persistentVolumeClaim"].get("claimName"),) for v in _pod_spec(doc).get("volumes") or []
                 if v.get("persistentVolumeClaim")]
        claims = [(c, self.by.get(("PersistentVolumeClaim", namespace, c))) for c, in found]
        for template in (doc.get("spec") or {}).get("volumeClaimTemplates") or []:
            claims.append((f"{template['metadata']['name']}-{name}-0", template))
        return claims

    def _shared_storage(self, claim):
        """True for a claim on a network share, which no single app owns."""
        volume = self.by.get(("PersistentVolume", None, ((claim or {}).get("spec") or {}).get("volumeName")))
        return bool(volume and ("nfs" in volume["spec"] or "smb" in str((volume["spec"].get("csi") or {}).get("driver"))))

    def _settings(self, workload):
        """The workload with the ConfigMaps and ExternalSecrets it reads, as text."""
        _, namespace, _ = workload
        text = json.dumps(self.by[workload])
        for doc in self.docs:
            if doc["kind"] not in ("ConfigMap", "ExternalSecret") or _meta(doc, "namespace") != namespace:
                continue
            target = ((doc.get("spec") or {}).get("target") or {}).get("name") or _meta(doc, "name")
            if f'"{target}"' in text:
                text += json.dumps(doc)
        return text

    def data(self, workloads):
        """{backed_up, not_backed_up}: the data that the restarted workloads write."""
        safe, unsafe = set(), set()
        for workload in workloads:
            if workload not in self.by or workload[0] in ("Job", "CronJob"):
                continue
            kind, namespace, app = workload
            if kind == "Cluster":
                (safe if self._is_dumped(workload) else unsafe).add(f"database {namespace}/{app}")
                continue
            dumped = self._is_dumped(workload)
            for name, claim in self._claims(workload):
                if not self._shared_storage(claim):
                    (safe if dumped or (namespace, name) in self.saved else unsafe).add(f"volume {namespace}/{name}")
            text = self._settings(workload)
            for database in self.databases:
                home, name = _meta(database, "namespace"), _meta(database, "name")
                if re.search(rf"\b{re.escape(name)}-rw\b" + ("" if home == namespace else rf"\.{re.escape(home)}\b"), text):
                    (safe if self._is_dumped(("Cluster", home, name)) else unsafe).add(f"database {home}/{name}")
        return {"backed_up": sorted(safe), "not_backed_up": sorted(unsafe)}

    def stuck_rollouts(self, workloads):
        """Deployments that start the new pod first although only one node can hold their volume."""
        found = []
        for workload in workloads:
            doc = self.by.get(workload)
            if not doc or workload[0] != "Deployment" or not (doc["spec"].get("replicas", 1)):
                continue
            strategy = doc["spec"].get("strategy") or {}
            if strategy.get("type") == "Recreate" or str((strategy.get("rollingUpdate") or {}).get("maxUnavailable")) in ("1", "100%"):
                continue
            for name, claim in self._claims(workload):
                modes = ((claim or {}).get("spec") or {}).get("accessModes") or []
                if modes and not {"ReadWriteMany", "ReadOnlyMany"} & set(modes):
                    found.append(f"{workload[1]}/{workload[2]} keeps volume {name}")
        return found


def read_render_log(text):
    """(objects that failed to render, settings a chart does not read) from flate's messages.

    The last line of text is "exit <status>".
    A render that failed without naming what failed is refused: its output may be cut short.
    """
    failed, unused, release = set(), set(), None
    *lines, status = text.splitlines()
    for line in lines:
        if match := re.search(r"✗\s+\w+\s+(\S+/\S+)\s", line):
            failed.add(match.group(1))
        if match := re.search(r"\[StaleValues\] (HelmRelease \S+): ", line):
            release = match.group(1)
        elif "[" in line:
            release = None
        elif release:
            unused |= {f"{release}: {key.strip()}" for key in line.split(",") if key.strip()}
    if status != "exit 0" and not failed:
        raise ValueError(f"the render failed ({status}) and does not say where")
    return failed, unused


def gather(files, history, now, before=None, after=None, unused=()):
    """Every fact about one update, ready for JSON.

    before, after: the full render of each side, or None when it could not be rendered.
    unused: settings the new chart version no longer reads.
    """
    pairs = line_pairs(files)
    only = bool(pairs) and all(same_but_version(a, b) for _, a, b in pairs)
    size, record = None, {"clean": 0, "trouble": []}
    if only:
        steps = [step(a, b) for _, a, b in pairs]
        size = "down" if "down" in steps else max(steps, key=STEPS.index)
        if size in STEPS:
            each = [history.of(path, old, step(old, new), now) for path, old, new in pairs]
            trouble = {json.dumps(t, sort_keys=True): t for r in each for t in r["trouble"]}
            record = {"clean": min(r["clean"] for r in each), "trouble": list(trouble.values())}
    facts = {"files": [f["filename"] for f in files], "version_only": only, "step": size, "record": record,
             "rendered": before is not None and after is not None}
    if facts["rendered"]:
        changed = render_pairs.pair(before, after, [], [])
        found = effects(changed)
        cluster = Cluster(after)
        gone = [(c["kind"], c["namespace"], c["name"]) for c in changed["changes"] if c["after"] is None]
        facts |= {"reaches_cluster": bool(changed["changes"]), "blocked": found["blocked"], "config": found["config"], "unused_settings": sorted(unused),
                  "restarts": ["/".join(filter(None, w)) for w in found["restarts"]],
                  "namespaces": sorted({c["namespace"] for c in changed["changes"] if c["namespace"]}),
                  "kinds": {n: sorted({c["kind"] for c in changed["changes"] if c["namespace"] == n})
                            for n in {c["namespace"] for c in changed["changes"] if c["namespace"]}},
                  "kustomizations": cluster.owners(facts["files"]) if changed["changes"] else [],
                  "expected": cluster.expected(found["restarts"]), "expected_before": Cluster(before).expected(found["restarts"] + gone), "on_delete": cluster.on_delete(found["restarts"]),
                  "data": cluster.data(found["restarts"]), "stuck_rollouts": cluster.stuck_rollouts(found["restarts"])}
    return facts
