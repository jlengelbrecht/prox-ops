"""Regression cases from the December Renovate backlog, with synthetic render data."""

from copy import deepcopy
from pathlib import Path

import pytest

import chart_patch
import render
from classify import NEEDS, PASS, load_policy, policy_stage
from test_classify import make_pr, table
from test_render import pod, verdict

POLICY = load_policy(Path(__file__).resolve().parents[1] / "policy.yaml")


def pair(kind, ns, name, before, after, release=None):
    return {"kind": kind, "namespace": ns, "name": name, "before": before, "after": after, "release": release}


def controller(name="reloader"):
    package, image = chart_patch.CHARTS[name]
    path = f"kubernetes/apps/kube-system/{name}/app/ocirepository.yaml"
    pr = make_pr(table(f"| {package} | patch | `2.2.19` → `2.2.21` |"))
    file = {"filename": path, "status": "modified", "additions": 1, "deletions": 1,
            "patch": "@@ -10,4 +10,4 @@\n-    tag: 2.2.19\n+    tag: 2.2.21"}

    def source(tag):
        return {"spec": {"url": f"oci://{package}", "ref": {"tag": tag}}}

    release = ["kube-system", name]
    objects = [pair("OCIRepository", *release, source("2.2.19"), source("2.2.21")),
               pair("Deployment", *release, pod(image + ":v1.4.23"), pod(image + ":v1.4.25"), release)]
    if name == "reloader":
        objects.append(pair("ClusterRole", None, "reloader-role",
                            {"metadata": {"labels": {"chart": "reloader-2.2.19_dfa9fd167fc7"}}},
                            {"metadata": {"labels": {"chart": "reloader-2.2.21_d8daf25bbedc"}}}, release))
    return pr, file, objects


@pytest.mark.parametrize("name", ["reloader", "snapshot-controller"])
def test_controller_patch_passes_both_the_diff_and_the_render(name):
    pr, file, objects = controller(name)
    assert render.classify(objects, strict=True)[0].verdict == PASS
    paths = [file["filename"]]

    def check(detail, names=paths):
        return policy_stage(pr, names, POLICY, details=[detail]).verdict

    assert check(file) == PASS
    for other in (dict(file, patch=None), dict(file, previous_filename="other"), dict(file, additions=2),
                  dict(file, status="added"), dict(file, patch=file["patch"] + "\n+    debug: true")):
        assert check(other) == NEEDS
    assert check(file, paths + ["kubernetes/apps/kube-system/other.yaml"]) == NEEDS
    pr["labels"].append({"name": "breaking"})
    assert check(file) == NEEDS


@pytest.mark.parametrize("old,new", [("2.2.19", "2.2.18"), ("2.2.19", "2.2.19"), ("2.2.19", "2.3.0"),
                                      ("1.0.2", "2.0.3"), ("1.1.2", "1.1.3-rc1"), ("1.1.2", "1.1.03")])
def test_forward_patch_is_strict(old, new):
    assert not chart_patch.forward_patch(old, new)


def test_chart_labels_do_not_mask_other_changes():
    _, _, changes = controller()
    for edit in ("rbac", "repository", "minor", "ambiguous", "label", "missing", "release", "extra"):
        data = deepcopy(changes)
        source, deploy, role = data
        if edit == "rbac":
            role["after"]["rules"] = [{"verbs": ["list"]}]
        elif edit == "repository":
            source["after"]["spec"]["url"] = "oci://other"
        elif edit == "minor":
            deploy["after"]["spec"]["template"]["spec"]["containers"][0]["image"] = "ghcr.io/stakater/reloader:v1.5.0"
        elif edit == "ambiguous":
            role["ambiguous"] = True
        elif edit == "label":
            role["after"]["metadata"]["labels"]["chart"] = "other"
        elif edit == "missing":
            data.remove(deploy)
        elif edit == "release":
            role["release"] = ["other", "reloader"]
        else:
            data.append(pair("ConfigMap", "kube-system", "other", {"data": {"a": "1"}}, {"data": {"a": "2"}}))
        assert render.classify(data, strict=True)[0].verdict == NEEDS, edit


def cron(image):
    return {"spec": {"jobTemplate": {"spec": pod(image)["spec"]}}}


def test_scheduled_image_follows_the_workload_rules():
    old, a, b = "alpine/k8s:1.37.4", "@sha256:" + "a" * 64, "@sha256:" + "b" * 64
    for image in ("alpine/k8s:1.37.5" + b, "alpine/k8s:1.38.0" + b, old + b):
        assert verdict("CronJob", cron(old + a), cron(image)).verdict == PASS
    for image in ("alpine/k8s:1.38.0", "other:1.37.5" + b, "alpine/k8s:2.0.0" + b, "alpine/k8s:latest" + b):
        assert verdict("CronJob", cron(old + a), cron(image)).verdict == NEEDS
    changed = cron("alpine/k8s:1.38.0")
    changed["spec"]["schedule"] = "@hourly"
    assert verdict("CronJob", cron(old), changed).verdict == NEEDS
    assert verdict("Job", pod(old), pod("alpine/k8s:1.38.0")).verdict == NEEDS


def hook(kind, name, image, annotation="pre-install, pre-upgrade", **spec):
    body = pod(image)["spec"] if kind == "Job" else pod(image)["spec"]["template"]["spec"]
    return {"metadata": {"namespace": "network", "name": name, "annotations": {"helm.sh/hook": annotation} if annotation else {}},
            "spec": dict(body, **spec)}


def test_only_a_named_helm_hook_can_change_its_image():
    hooks = POLICY["replaceable_hooks"]
    name, old, new = "envoy-gateway-gateway-helm-certgen", "envoyproxy/gateway:v1.9.3", "envoyproxy/gateway:v1.9.5"

    def check(before, after, kind="Job", allowed=hooks):
        return render.classify([pair(kind, "network", name, before, after)], hooks=allowed, strict=True)[0].verdict

    assert check(hook("Job", name, old), hook("Job", name, new)) == PASS
    assert check(hook("Job", name, old), hook("Job", name, new), allowed=()) == NEEDS
    assert check(hook("Job", name, old, None), hook("Job", name, new, None)) == NEEDS  # not a hook: immutable
    assert check(hook("Job", "db-migrate", old), hook("Job", "db-migrate", new)) == NEEDS
    assert check(hook("Pod", name, old), hook("Pod", name, new), kind="Pod") == NEEDS  # named as a Job
    assert check(hook("Job", name, old), hook("Job", name, "envoyproxy/gateway:v2.0.0")) == NEEDS
    assert check(hook("Job", name, old), hook("Job", name, new, backoffLimit=9)) == NEEDS


def test_guarded_paths_flag_configuration_a_chart_changed():
    def check(before, after, strict):
        return render.classify([pair("ConfigMap", "network", "c", {"data": {"a": before}}, {"data": {"a": after}})],
                               strict=strict)[0].verdict

    text = "kind: EnvoyGateway\nshutdown:\n  image: envoyproxy/gateway:{}\nlevel: {}"
    assert check(text.format("v1.9.3", "info"), text.format("v1.9.5", "info"), True) == PASS
    for after in (text.format("v1.9.5", "debug"), text.format("v2.0.0", "info"), text.format("v1.9.5", "info") + "\nx: 1"):
        assert check(text.format("v1.9.3", "info"), after, True) == NEEDS
        assert check(text.format("v1.9.3", "info"), after, False) == PASS


def test_runner_image_patch_passes_with_its_values_hash():
    def runner(tag, digit, **spec):
        doc = pod("ghcr.io/actions/actions-runner:" + tag)
        doc["metadata"] = {"annotations": {"actions.github.com/values-hash": digit * 63}}
        doc["spec"].update(spec)
        return doc

    old = runner("2.339.0", "a", maxRunners=1)
    assert verdict("AutoscalingRunnerSet", old, runner("2.339.1", "b", maxRunners=1)).verdict == PASS
    assert verdict("AutoscalingRunnerSet", old, runner("2.339.1", "b", maxRunners=9)).verdict == NEEDS
    assert verdict("AutoscalingRunnerSet", old, runner("3.0.0", "b", maxRunners=1)).verdict == NEEDS

    def template(tag, extra=""):
        return {"spec": {"resourcesTemplate": f"<<- range >>\n  - image: ghcr.io/actions/actions-runner:{tag}\n{extra}"}}

    assert verdict("ResourceSet", template("2.339.0"), template("2.339.1")).verdict == PASS
    for after in (template("3.0.0"), template("2.339.1", "    privileged: true")):
        assert verdict("ResourceSet", template("2.339.0"), after).verdict == NEEDS


def test_python_requirement_behind_a_hashed_configmap_needs_a_human():
    """#2117: the package wanted Python 3.15 while the pod image stayed on 3.12, so it could not start."""
    data = {"data": {"pyproject.toml": 'requires-python = ">=3.12,<3.13"'}}
    after = {"data": {"pyproject.toml": 'requires-python = ">=3.15,<3.16"'}}
    objects = [pair("ConfigMap", "mcp", "proxmox-mcp-package-bt4gmmth47", data, None),
               pair("ConfigMap", "mcp", "proxmox-mcp-package-tkdc868777", None, after)]
    assert render.classify(objects)[0].verdict == NEEDS


def test_changed_secret_checksum_needs_a_human():
    """Secrets are not rendered, so a changed checksum is the only sign that one moved."""
    def app(digit):
        doc = pod("app:1.0.1")
        doc["spec"]["template"]["metadata"] = {"annotations": {"checksum/secret": digit * 64}}
        return doc

    assert verdict("Deployment", app("a"), app("b")).verdict == NEEDS


def test_fileflows_months_only():
    def app(tag, ns="media"):
        return dict(pod("revenz/fileflows:modded-" + tag), metadata={"namespace": ns, "name": "fileflows"})

    assert verdict("Deployment", app("26.10"), app("26.12")).verdict == PASS
    for target in (app("26.09"), app("27.01"), app("26.13"), app("26.12", "other")):
        assert verdict("Deployment", app("26.10"), target).verdict == NEEDS


def test_pinned_agentgateway_requires_matching_image_and_stable_chart():
    def chart(tag, digest):
        return {"spec": {"url": "oci://cr.agentgateway.dev/charts/agentgateway-standalone",
                         "ref": {"tag": tag, "digest": digest}}}

    def check(old="v1.7.0", new="v1.8.1", digest="sha256:" + "b" * 64, match=True):
        name = ["mcp", "agentgateway"]
        src = pair("OCIRepository", *name, chart(old, "sha256:" + "a" * 64), chart(new, digest))
        prefix = "cr.agentgateway.dev/agentgateway:"
        app = pair("Deployment", *name, pod(prefix + old), pod(prefix + new), name)
        return render.classify([src, app] if match else [src])[0].verdict

    assert check() == PASS
    assert check(match=False) == NEEDS
    # Changing only the tag must not fall through to generic OCI tag handling.
    unchanged = "sha256:" + "a" * 64
    assert check(digest=unchanged, match=False) == NEEDS
    assert check(digest=unchanged) == NEEDS
    assert check(digest="sha256:short") == NEEDS
    assert check(old="v0.7.0", new="v0.8.1") == NEEDS
    for tag in ("v1.7.0", "v1.6.0", "v2.0.0", "v1.8.0-rc.1"):
        assert check(new=tag) == NEEDS
