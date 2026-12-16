"""Regression cases from the December Renovate backlog, with synthetic render data."""

from copy import deepcopy
from pathlib import Path

import pytest

import chart_patch
import render
from classify import HOLD, NEEDS, PASS, load_policy, policy_stage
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
def test_controller_requires_both_diff_and_exact_render_proof(name):
    pr, file, objects = controller(name)
    result = render.classify(objects)[0]
    assert result.verdict == PASS
    paths = [file["filename"]]

    def check(detail, proof=result.reason):
        return policy_stage(pr, paths, [], POLICY, details=[detail], proof=proof).verdict

    assert check(file) == PASS
    assert policy_stage(pr, paths, [], POLICY, details=[file], awaiting_render=True).verdict == HOLD
    extra = dict(POLICY, protected_paths=POLICY["protected_paths"] + paths)
    assert policy_stage(pr, paths, [], extra, details=[file], proof=result.reason).verdict == NEEDS
    for proof in (None, "no rendered changes", result.reason.replace("2.2.21", "2.2.22")):
        assert check(file, proof) == NEEDS
    for other in (dict(file, patch=None), dict(file, previous_filename="other"), dict(file, additions=2),
                  dict(file, status="added"), dict(file, patch=file["patch"].replace("2.2.21", "2.3.0"))):
        assert check(other) == NEEDS
    assert policy_stage(pr, paths + ["other"], [], POLICY, details=[file], proof=result.reason).verdict == NEEDS
    assert policy_stage(pr, paths, [], extra, details=[file], awaiting_render=True).verdict == NEEDS
    assert policy_stage(pr, paths, paths, POLICY, details=[file], awaiting_render=True).verdict == NEEDS
    pr["labels"].append({"name": "breaking"})
    assert policy_stage(pr, paths, [], POLICY, details=[file], awaiting_render=True).verdict == NEEDS
    assert check(file) == NEEDS


@pytest.mark.parametrize("old,new", [("2.2.19", "2.2.18"), ("2.2.19", "2.2.19"), ("2.2.19", "2.3.0"),
                                      ("1.0.2", "2.0.3"), ("1.1.2", "1.1.3-rc1"), ("1.1.2", "1.1.03")])
def test_forward_patch_is_strict(old, new):
    assert not chart_patch.forward_patch(old, new)


def test_chart_labels_do_not_mask_other_changes():
    pr, file, changes = controller()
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
        result = render.classify(data)[0]
        proof = result.reason if result.verdict == PASS else None
        assert policy_stage(pr, [file["filename"]], [], POLICY, details=[file], proof=proof).verdict == NEEDS, edit


def cron(image):
    return {"spec": {"jobTemplate": {"spec": pod(image)["spec"]}}}


def test_scheduled_utility_patch_is_image_only():
    old, new = "alpine/k8s:1.37.2", "alpine/k8s:1.37.4"
    a, b = "@sha256:" + "a" * 64, "@sha256:" + "b" * 64
    assert verdict("CronJob", cron(old), cron(new)).verdict == PASS
    assert verdict("CronJob", cron(old + a), cron(new + b)).verdict == PASS
    for image in (new, new + a, new + "@sha256:bad", "other:1.37.4" + b, "alpine/k8s:1.38.0" + b):
        assert verdict("CronJob", cron(old + a), cron(image)).verdict == NEEDS
    changed = cron(new)
    changed["spec"]["schedule"] = "@hourly"
    assert verdict("CronJob", cron(old), changed).verdict == NEEDS
    assert verdict("Job", pod(old), pod(new)).verdict == NEEDS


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
