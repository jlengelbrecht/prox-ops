"""Render stage: classify the rendered object diff of a PR against an allowlist.

Input is the list render_pairs.py builds from two full `flate build` renders, one of the
base and one of the PR merge ref. Each entry carries the whole object on both sides, so
the before and after documents are compared field by field. Only these changes may pass:

- a pod-template container image on a Deployment, DaemonSet, StatefulSet, ReplicaSet,
  AutoscalingRunnerSet or CronJob: same repository, a non-major tag change (or a new digest
  on the same tag), and no version skew against an unchanged app.kubernetes.io/version label
- the image of a Helm hook Job or Pod that policy replaceable_hooks names. Helm deletes and
  recreates a hook, so its immutable pod template does not matter
- an `image:` line inside a ResourceSet template, under the same image rules
- the image of the LiteLLM migration hook container and its generated config
  checksum, when both images are pinned in the same stable upstream release series
- FileFlows monthly releases and paired stable Agentgateway chart and image upgrades
- strictly matched kube-system controller patches (chart_patch.py)
- ConfigMap `data`. When the PR touches a guarded path, only `image:` lines in it
- HelmRelease `spec.chart.spec.version`, non-major
- HelmRelease `spec.values`, but only when the render shows a changed object from that
  release, so the effect of the values is classified object by object
- OCIRepository `spec.ref.tag`, non-major
- on the one OCIRepository a policy release exception names: `spec.ref.tag` and
  `spec.ref.digest`, where a 0.x minor and a prerelease also pass
- the value of a version label: `app.kubernetes.io/version`, `app.kubernetes.io/managed-by`
  or `helm.sh/chart` on the object, `app.kubernetes.io/version` on a pod template.
  Annotations never pass: external-dns hostnames and Cilium LB IPs live there.

Everything else is needs-human: any other field, any other kind, and any added or
removed object, and an object two producers render when one copy changed. A parse
problem or a failed render is needs-human too.
"""

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

import chart_patch
from classify import HOLD, NEEDS, PASS, Stage, guarded
from fold import clean

# AutoscalingRunnerSet keeps its pod template where a Deployment does.
WORKLOADS = {"Deployment", "DaemonSet", "StatefulSet", "ReplicaSet", "AutoscalingRunnerSet"}
_CRONJOB_POD = ("spec", "jobTemplate", "spec", "template", "spec")
# A hash of the release's values that the runner chart writes. The values themselves are in the diff.
_VALUES_HASH = ("metadata", "annotations", "actions.github.com/values-hash")
_IMAGE_LINE = re.compile(r"(\s*(?:- )?image:\s*)([\"']?)([^\s\"'#]+)\2\s*")
# Reason names for kinds and fields that have their own label; anything else is "changed".
KIND_FLAGS = {
    "CustomResourceDefinition": "CRD", "PersistentVolumeClaim": "PVC",
    "MutatingWebhookConfiguration": "webhook", "ValidatingWebhookConfiguration": "webhook",
    "ValidatingAdmissionPolicy": "webhook", "ValidatingAdmissionPolicyBinding": "webhook",
    "ClusterRole": "RBAC", "ClusterRoleBinding": "RBAC", "Role": "RBAC", "RoleBinding": "RBAC",
    "ServiceAccount": "RBAC",
    "NetworkPolicy": "network policy", "CiliumNetworkPolicy": "network policy",
    "CiliumClusterwideNetworkPolicy": "network policy", "CiliumEgressGatewayPolicy": "network policy",
    "CiliumLoadBalancerIPPool": "network policy", "CiliumL2AnnouncementPolicy": "network policy",
    "ExternalSecret": "external secret", "ClusterExternalSecret": "external secret",
    "SecretStore": "external secret", "ClusterSecretStore": "external secret",
    "Gateway": "routing", "HTTPRoute": "routing", "Namespace": "namespace",
    "Job": "Job template", "CronJob": "CronJob template",
}
# Pod-spec fields that widen what a pod can reach on its node or in the API.
PRIVILEGED = {"hostNetwork", "hostPID", "hostIPC", "hostUsers", "securityContext", "privileged", "capabilities",
              "hostPath", "hostPort", "allowPrivilegeEscalation", "procMount"}
SERVICE_ACCOUNT = {"serviceAccountName", "serviceAccount", "automountServiceAccountToken"}
# Lower index = reported first when several flags apply.
PRIORITY = ["render", "CRD", "webhook", "removed", "added", "privileged pod spec", "service account", "RBAC",
            "network policy", "external secret", "CNPG cluster", "PVC", "Job template", "CronJob template",
            "StatefulSet", "major", "version", "version skew", "image", "replicas", "routing", "namespace", "values",
            "config data", "changed"]
# Each number is at most nine digits: int() refuses a longer one (a PR can put any text in a tag), and a
# version that long is not one we can compare, which already means needs-human.
_SEMVER = re.compile(r"^v?(\d{1,9})\.(\d{1,9})(?!\d)")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_RELEASE = re.compile(r"^v?(\d{1,9})\.(\d{1,9})\.(\d{1,9})(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$")
_AGENTGATEWAY_CHART = "oci://cr.agentgateway.dev/charts/agentgateway-standalone"
_RELEASE_FIELDS = (("spec", "ref", "tag"), ("spec", "ref", "digest"))
_MISSING = object()
STALE = "the PR merge ref was stale; re-run the render (pull_request_target run)"
# Labels whose value may change silently. Other labels feed Service and policy selectors.
OBJECT_LABELS = {"app.kubernetes.io/version", "app.kubernetes.io/managed-by", "helm.sh/chart"}
TEMPLATE_LABELS = {"app.kubernetes.io/version"}


def sides(change):
    """Return (before, after) for one change; None for a side the object is absent on."""
    before, after = change["before"], change["after"]
    if not all(doc is None or isinstance(doc, dict) for doc in (before, after)):
        raise ValueError("a change does not carry whole objects")
    return before, after


def changes(before, after, path=()):
    """Yield (path, old, new) for every leaf that differs. A missing side is _MISSING;
    lists of different lengths count as one change at the list."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after), key=str):
            yield from changes(before.get(key, _MISSING), after.get(key, _MISSING), path + (key,))
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for i, (b, a) in enumerate(zip(before, after)):
            yield from changes(b, a, path + (i,))
    elif before != after:
        yield path, before, after


def _version(tag):
    m = _SEMVER.match(str(tag or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _major_change(old, new):
    """None when both parse and the change is not major (a 0.x minor counts as major),
    else a reason."""
    a, b = _version(old), _version(new)
    if not a or not b:
        return "version"  # not a version we can compare
    if a[0] != b[0] or (a[0] == 0 and a[1] != b[1]):
        return "major"
    return None


def _split_image(image):
    image = str(image)
    name, _, digest = image.partition("@")
    if ":" in name.rsplit("/", 1)[-1]:
        repo, tag = name.rsplit(":", 1)
    else:
        repo, tag = name, ""
    return repo, tag, digest


def _app_version(doc):
    return (((doc or {}).get("metadata") or {}).get("labels") or {}).get("app.kubernetes.io/version")


def _image_flag(before, after, old, new):
    old_repo, old_tag, old_digest = _split_image(old)
    new_repo, new_tag, new_digest = _split_image(new)
    if old_repo != new_repo:
        return "image"
    if old_digest and not new_digest:
        return "image"  # the digest pin was dropped
    if old_tag == new_tag:
        # Same tag: a new digest on both sides, or a digest added.
        return None if new_digest and old_digest != new_digest else "image"
    if old_repo == "revenz/fileflows" and all(
            (doc.get("metadata") or {}).get("namespace") == "media"
            and (doc.get("metadata") or {}).get("name") == "fileflows" for doc in (before, after)):
        # Renovate treats modded-YY.MM as a calendar version. Keep year changes manual.
        monthly = r"modded-([0-9]{2})\.(0[1-9]|1[0-2])"
        a, b = re.fullmatch(monthly, old_tag), re.fullmatch(monthly, new_tag)
        if a and b and a[1] == b[1] and a[2] < b[2] and not old_digest and not new_digest:
            return None
    flag = _major_change(old_tag, new_tag)
    if flag:
        return flag
    # The PR moves the image away from an unchanged chart version label that it did match.
    label = _app_version(after) if _app_version(before) == _app_version(after) else None
    if label and _version(label) == _version(old_tag) and _version(label) != _version(new_tag):
        return "version skew"
    return None


def _litellm_migration_image(doc):
    metadata = doc.get("metadata", {})
    if (metadata.get("namespace"), metadata.get("name")) != ("ai", "litellm-migrations"):
        return None
    if metadata.get("annotations", {}).get("helm.sh/hook") != "pre-install,pre-upgrade":
        return None
    containers = doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    if len(containers) != 1 or containers[0].get("name") != "prisma-migrations":
        return None
    image = containers[0].get("image")
    if isinstance(image, str) and re.fullmatch(
        r"ghcr\.io/berriai/litellm:v[0-9]+\.[0-9]+\.[0-9]+@sha256:[a-f0-9]{64}", image
    ):
        return image
    return None


def _metadata_churn(path, old, new):
    """The value of an allowlisted version label changed (never an annotation)."""
    if old is _MISSING or new is _MISSING:
        return False
    if len(path) == 3 and path[:2] == ("metadata", "labels"):
        return path[2] in OBJECT_LABELS
    if len(path) == 5 and path[:4] == ("spec", "template", "metadata", "labels"):
        return path[4] in TEMPLATE_LABELS
    return False


def _keys(value):
    """Every mapping key inside value, at any depth."""
    if isinstance(value, dict):
        return {str(k) for k in value} | set().union(*(_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(v) for v in value))
    return set()


def _pod_flag(path, new):
    """privileged pod spec or service account when the change touches one of those fields."""
    keys = {str(k) for k in path} | _keys(new)
    if keys & PRIVILEGED:
        return "privileged pod spec"
    if keys & SERVICE_ACCOUNT:
        return "service account"
    return None


def _release_exception(before, after, exceptions):
    """The exception naming this exact object, on both sides of the diff, or None."""
    for rule in exceptions:
        want = rule["oci_repository"]
        if all((doc.get("metadata") or {}).get("namespace") == want["namespace"]
               and (doc.get("metadata") or {}).get("name") == want["name"]
               and (doc.get("spec") or {}).get("url") == want["url"] for doc in (before, after)):
            return rule
    return None


def _release_order(tag):
    """Sort key for a release tag: a prerelease comes before its final release."""
    m = _RELEASE.fullmatch(str(tag))
    if not m or any(len(p) > 1 and p.startswith("0") for p in m.groups()[:3]):
        return None
    parts = (m.group(4) or "").split(".") if m.group(4) else []
    if any(p.isdigit() and len(p) > 1 and p.startswith("0") for p in parts):
        return None
    prerelease = tuple((0, len(p), p) if p.isdigit() else (1, p) for p in parts)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4) is None, prerelease)


def _release_flag(rule, path, old, new):
    """Tag and digest of an excepted release: well formed, same major, and not going backwards."""
    if path[-1] == "digest":
        if rule.get("companions") and old is _MISSING and _DIGEST.fullmatch(str(new)):
            return None
        return None if all(_DIGEST.fullmatch(str(v)) for v in (old, new)) else "changed"
    if not all(re.fullmatch(rule["tag_pattern"], str(v)) for v in (old, new)):
        return "version"
    a, b = _release_order(old), _release_order(new)
    if not a or not b:
        return "version"
    if a[0] != b[0] and "major" not in rule["update_types"]:
        return "major"
    return "version" if b < a else None


def _only_images(before, after, old, new):
    """True when two texts differ only on `image:` lines, and each image change could pass on a workload."""
    if not isinstance(old, str) or not isinstance(new, str):
        return False
    a, b = old.split("\n"), new.split("\n")
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if x == y:
            continue
        i, j = _IMAGE_LINE.fullmatch(x), _IMAGE_LINE.fullmatch(y)
        if not i or not j or i.group(1, 2) != j.group(1, 2) or _image_flag(before, after, i[3], j[3]):
            return False
    return True


def _hook_image(kind, path, before, after, hooks):
    """True for the container image of a Helm hook that the policy names, on both sides."""
    at = ("spec", "template", "spec") if kind == "Job" else ("spec",)
    if len(path) != len(at) + 3 or path[:len(at)] != at or path[-3] != "containers" or path[-1] != "image":
        return False
    metas = [doc.get("metadata") or {} for doc in (before, after)]
    return all((m.get("annotations") or {}).get("helm.sh/hook")
               and {"kind": kind, "namespace": m.get("namespace"), "name": m.get("name")} in hooks for m in metas)


def _pinned_chart_upgrade(before, after):
    """The pinned chart tag and digest must advance together in the same repository."""
    specs = [doc.get("spec", {}) for doc in (before, after)]
    refs = [spec.get("ref", {}) for spec in specs]
    if (specs[0].get("url") != _AGENTGATEWAY_CHART
            or specs[0]["url"] != specs[1].get("url")
            or not all(isinstance(ref, dict) and set(ref) == {"tag", "digest"}
                       and _DIGEST.fullmatch(str(ref["digest"])) for ref in refs)
            or refs[0]["digest"] == refs[1]["digest"]):
        return False
    a, b = (_release_order(ref["tag"]) for ref in refs)
    return bool(a and b and a[3] and b[3] and b > a and not _major_change(refs[0]["tag"], refs[1]["tag"]))


def field_flag(kind, path, old, new, before, after, rendered, exceptions=(), hooks=(), strict=False):
    """None when the change is on the allowlist, else the reason flag."""
    if _metadata_churn(path, old, new):
        return None
    if (kind == "CronJob" and len(path) == 8 and path[:5] == _CRONJOB_POD
            and path[5] in ("containers", "initContainers") and path[7] == "image"):
        return "image" if old is _MISSING or new is _MISSING else _image_flag(before, after, old, new)
    if kind in ("Job", "Pod") and _hook_image(kind, path, before, after, hooks):
        return "image" if old is _MISSING or new is _MISSING else _image_flag(before, after, old, new)
    if kind == "AutoscalingRunnerSet" and path == _VALUES_HASH:
        return None if all(re.fullmatch(r"[0-9a-f]{32,64}", str(v)) for v in (old, new)) else "changed"
    if kind == "ResourceSet" and path == ("spec", "resourcesTemplate"):
        return None if _only_images(before, after, old, new) else "changed"
    if kind == "Job":
        old_image, new_image = _litellm_migration_image(before), _litellm_migration_image(after)
        if old_image and new_image and old_image != new_image:
            if path == ("spec", "template", "spec", "containers", 0, "image"):
                return _image_flag(before, after, old_image, new_image)
            if (path == ("metadata", "annotations", "checksum/config")
                    and all(re.fullmatch(r"[a-f0-9]{64}", str(v)) for v in (old, new))
                    and not _image_flag(before, after, old_image, new_image)):
                return None
    if kind in WORKLOADS:
        if (len(path) == 6 and path[:4] == ("spec", "template", "spec", "containers") or
                len(path) == 6 and path[:4] == ("spec", "template", "spec", "initContainers")) and path[5] == "image":
            if old is _MISSING or new is _MISSING:
                return "image"
            return _image_flag(before, after, old, new)
        if path[:3] == ("spec", "template", "spec") and len(path) > 3:
            return _pod_flag(path, new) or ("StatefulSet" if kind == "StatefulSet" else "changed")
        if path[:2] == ("spec", "replicas"):
            return "replicas"
        return "StatefulSet" if kind == "StatefulSet" else "changed"
    if kind == "ConfigMap" and path[:1] == ("data",):
        return "config data" if strict and not _only_images(before, after, old, new) else None
    if kind == "HelmRelease" and path == ("spec", "chart", "spec", "version"):
        return _major_change(old, new)
    if kind == "HelmRelease" and path[:2] == ("spec", "values"):
        return None if rendered else "values"
    if kind == "OCIRepository" and path in _RELEASE_FIELDS:
        rule = _release_exception(before, after, exceptions)
        if rule:
            return _release_flag(rule, path, old, new)
        # Inspect the entire pinned ref even when the diff contains only a tag.
        if (before.get("spec") or {}).get("url") == _AGENTGATEWAY_CHART:
            return None if rendered and _pinned_chart_upgrade(before, after) else "changed"
    if kind == "OCIRepository" and path == ("spec", "ref", "tag"):
        return _major_change(old, new)
    if kind == "Cluster" and str((after or {}).get("apiVersion", "")).startswith("postgresql.cnpg.io/"):
        return "CNPG cluster"
    return KIND_FLAGS.get(kind, "changed")


def object_flags(kind, before, after, rendered=False, exceptions=(), hooks=(), strict=False):
    """Flags for one object. rendered: the render shows a changed object from this HelmRelease."""
    if before is None and after is None:
        return []
    if before is None:
        return ["added"]
    if after is None:
        return ["removed"]
    flags = []
    for path, old, new in changes(before, after):
        flag = field_flag(kind, path, old, new, before, after, rendered, exceptions, hooks, strict)
        if flag:
            flags.append(flag if flag != "changed" else f"changed {'.'.join(map(str, path))[:60]}")
    return flags


def _rank(flag):
    flag = "changed" if flag.startswith("changed ") else flag
    return PRIORITY.index(flag) if flag in PRIORITY else len(PRIORITY)


def classify(*reports, exceptions=(), hooks=(), strict=False):
    """reports: lists of changes from render_pairs.py. Returns (Stage, Counter of changed kinds).

    exceptions and hooks: the policy's release_exceptions and replaceable_hooks. Without them
    none applies. strict: the PR touches a guarded path, so changed configuration is flagged.
    """
    found, counts, proof = _scan(reports, exceptions, hooks, strict)
    if proof:
        return Stage("render", PASS, proof), counts
    if not found:
        changed = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "no rendered changes"
        return Stage("render", PASS, changed), counts
    flag, obj = min(found, key=lambda f: _rank(f[0]))
    where = f"{obj['kind']} {obj.get('namespace') or '-'}/{obj['name']}"
    others = len({(f, o["kind"], o["name"]) for f, o in found}) - 1
    more = f" (+{others} more)" if others else ""
    return Stage("render", NEEDS, f"{flag}: {where}{more}"), counts


def _agentgateway_image(objects, source):
    """Match the release, deployment and both app tags. A label change alone is insufficient."""
    if (source.get("namespace"), source["name"]) != ("mcp", "agentgateway"):
        return False
    for obj in objects:
        if (obj.get("release") != ["mcp", "agentgateway"] or obj["kind"] != "Deployment"
                or obj["name"] != "agentgateway" or obj.get("namespace") != "mcp"):
            continue
        for path, old, new in changes(*sides(obj)):
            if (path == ("spec", "template", "spec", "containers", 0, "image")
                    and all(tag == "cr.agentgateway.dev/agentgateway:" + source[side]["spec"]["ref"]["tag"]
                            for tag, side in ((old, "before"), (new, "after")))):
                return True
    return False


def _scan(reports, exceptions=(), hooks=(), strict=False):
    """Return flags, counts by kind and any verified controller patch."""
    objects = [obj for report in reports for obj in report]
    proof = chart_patch.verified(objects, changes)
    if proof:
        return [], Counter(obj["kind"] for obj in objects), proof
    found, counts = [], Counter()
    # HelmReleases with at least one changed rendered object.
    rendered = {tuple(obj["release"]) for report in reports for obj in report if obj.get("release")}
    for report in reports:
        for obj in report:
            kind = obj["kind"]
            counts[kind] += 1
            if kind == "CustomResourceDefinition":
                found.append(("CRD", obj))  # flagged by kind; the body is not needed
                continue
            if obj.get("ambiguous"):
                found.append(("changed an object two producers render", obj))
                continue
            before, after = sides(obj)
            was_rendered = (obj.get("namespace"), obj["name"]) in rendered
            if kind == "OCIRepository":
                was_rendered = bool(before and after and _agentgateway_image(objects, obj))
            found += [(flag, obj) for flag in object_flags(kind, before, after, was_rendered, exceptions, hooks, strict)]
    return found, counts, None


def rules(policy, files):
    """The keyword arguments classify needs for a PR that changes these paths."""
    return {"exceptions": policy["release_exceptions"], "hooks": policy["replaceable_hooks"],
            "strict": bool(guarded(files, policy))}


def _load(directory):
    """The changes in the render artifact. Raises on anything that is not the expected shape."""
    data = json.loads((Path(directory) / "changes.json").read_text())
    if not isinstance(data, dict) or not isinstance(data.get("changes"), list):
        raise ValueError("changes.json is not a render result")
    # A render of nothing on either side would read as "no rendered changes".
    if not all(type(data.get(side)) is int and data[side] > 0 for side in ("base", "head")):
        raise ValueError("changes.json does not record a render of both sides")
    return data["changes"]


def from_artifact(directory, head_sha, **rules):
    """Classify the render job's artifact for head_sha. rules: what classify takes, from rules().

    Returns None when the artifact belongs to another commit (a newer push superseded
    it), so the caller leaves the verdict to the newer run. Any other problem is
    needs-human.
    """
    try:
        meta = json.loads((Path(directory) / "meta.json").read_text())
    except (OSError, ValueError):
        return Stage("render", NEEDS, "render evidence unavailable")
    if meta.get("head_sha") != head_sha:
        return None
    if meta.get("stale") is True:
        # GitHub had not rebuilt the merge ref for this head within the render job's wait.
        return Stage("render", HOLD, STALE)
    if meta.get("failed") != 0:
        return Stage("render", NEEDS, "render failed (flate exited non-zero)")
    try:
        return classify(_load(directory), **rules)[0]
    except Exception as err:  # fail closed
        return Stage("render", NEEDS, f"render failed ({type(err).__name__})")


def object_lines(directory, limit=40, **rules):
    """One line per flag found in the artifact, for the AI review's context. Empty on any problem."""
    try:
        found, counts, _ = _scan([_load(directory)], **rules)
    except Exception:  # the review goes on without it; the verdict comes from the render stage
        return []
    lines = [f"flagged: {flag}: {obj['kind']} {obj.get('namespace') or '-'}/{obj['name']}" for flag, obj in found]
    return lines[:limit] + [f"changed: {n} {k}" for k, n in sorted(counts.items())]


def main(argv=None):
    """Classify render_pairs.py output locally and print the result."""
    parser = argparse.ArgumentParser()
    parser.add_argument("reports", nargs="+", help="render_pairs.py output files")
    parser.add_argument("--failed", action="store_true", help="the render exited non-zero")
    args = parser.parse_args(argv)
    try:
        if args.failed:
            raise RuntimeError("render failed")
        reports = []
        for path in args.reports:
            with open(path) as handle:
                reports.append(json.load(handle)["changes"])
        stage, counts = classify(*reports)
    except Exception as err:  # fail closed
        stage, counts = Stage("render", NEEDS, f"render failed ({type(err).__name__})"), Counter()
    print(json.dumps({"verdict": stage.verdict, "reason": clean(stage.reason), "counts": dict(counts)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
