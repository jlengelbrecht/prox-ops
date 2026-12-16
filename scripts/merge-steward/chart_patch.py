"""Narrow evidence for isolated kube-system patch releases.

Both the GitHub file diff and the trusted render must identify the same release.
A generic green render, even from the steward app, is insufficient.
"""

import re

CHARTS = {
    "snapshot-controller": ("ghcr.io/piraeusdatastore/helm-charts/snapshot-controller",
                            "registry.k8s.io/sig-storage/snapshot-controller"),
    "reloader": ("ghcr.io/stakater/charts/reloader", "ghcr.io/stakater/reloader"),
}
_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


def forward_patch(old, new):
    if not isinstance(old, str) or not isinstance(new, str):
        return False
    a, b = _VERSION.fullmatch(old), _VERSION.fullmatch(new)
    return bool(a and b and a.groups()[:2] == b.groups()[:2] and int(a[3]) < int(b[3]))


def evidence(name, old, new):
    return f"verified kube-system patch {name} {old} to {new}"


def expected(files, packages):
    if len(files) != 1 or len(packages) != 1 or packages[0]["update"] != "patch":
        return None
    file = files[0]
    if (file.get("status") != "modified" or file.get("previous_filename")
            or file.get("additions") != 1 or file.get("deletions") != 1):
        return None
    edits = [line for line in (file.get("patch") or "").splitlines() if line.startswith(("+", "-"))]
    if len(edits) != 2 or not edits[0].startswith("-    tag: ") or not edits[1].startswith("+    tag: "):
        return None
    old, new = edits[0].removeprefix("-    tag: "), edits[1].removeprefix("+    tag: ")
    if forward_patch(old, new):
        for name, (package, _) in CHARTS.items():
            if (file["filename"] == f"kubernetes/apps/kube-system/{name}/app/ocirepository.yaml"
                    and packages[0]["name"] == package):
                return evidence(name, old, new)
    return None


def verified(objects, changes):
    """Return proof only for an exact tag bump, controller image patch and matching version labels."""
    sources = [obj for obj in objects if obj["kind"] == "OCIRepository"]
    if len(sources) != 1 or sources[0]["name"] not in CHARTS or sources[0].get("namespace") != "kube-system":
        return None
    source = sources[0]
    name = source["name"]
    package, image = CHARTS[name]
    if any(obj.get("ambiguous") or not obj.get("before") or not obj.get("after") for obj in objects):
        return None
    if source["before"].get("spec", {}).get("url") != f"oci://{package}":
        return None
    edits = list(changes(source["before"], source["after"]))
    if len(edits) != 1 or edits[0][0] != ("spec", "ref", "tag"):
        return None
    _, old, new = edits[0]
    if not forward_patch(old, new):
        return None
    image_patch = None
    versions = []
    for obj in objects:
        if obj is source:
            continue
        if obj["kind"] not in {"Deployment", "ServiceAccount", "PodMonitor", "Role", "RoleBinding",
                               "ClusterRole", "ClusterRoleBinding"} or obj.get("release") != ["kube-system", name]:
            return None
        for path, a, b in changes(obj["before"], obj["after"]):
            if not isinstance(a, str) or not isinstance(b, str):
                return None
            if (obj["kind"] == "Deployment" and obj["name"] == name and obj.get("namespace") == "kube-system"
                    and path == ("spec", "template", "spec", "containers", 0, "image")):
                if not all(value.startswith(image + ":v") for value in (a, b)):
                    return None
                version = tuple(value.removeprefix(image + ":v") for value in (a, b))
                if image_patch or not forward_patch(*version):
                    return None
                image_patch = version
            elif path[:-1] in (("metadata", "labels"), ("spec", "template", "metadata", "labels")):
                if name == "reloader" and path[-1] == "chart":
                    if not all(re.fullmatch(r"reloader-" + re.escape(tag) + r"_[a-f0-9]{12}", value)
                               for tag, value in ((old, a), (new, b))):
                        return None
                elif path[-1] == "app.kubernetes.io/version" or (name == "reloader" and path[-1] == "version"):
                    if not a.startswith("v") or not b.startswith("v"):
                        return None
                    versions.append((a[1:], b[1:]))
                else:
                    return None
            else:
                return None
    if not image_patch or any(pair != image_patch for pair in versions):
        return None
    return evidence(name, old, new)
