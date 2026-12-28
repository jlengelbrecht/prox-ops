"""The facts about an update (facts.py) and who decides because of them (lanes.py)."""

import copy
import json

import pytest
import yaml

import facts
import lanes
import replay
from facts import DAY, Cluster, History, effects, gather, line_pairs, same_but_version, step
from render_pairs import pair

RULES = lanes.load()
BOT = "renovate[bot]"
NOW = 1_000 * DAY
PATH = "kubernetes/apps/media/app/app/helmrelease.yaml"
D1, D2 = "sha256:" + "a" * 64, "sha256:" + "b" * 64


# Lines

@pytest.mark.parametrize("old, new, moved", [
    ("tag: 1.2.3", "tag: 1.2.4", "patch"),
    ("tag: 1.2.3", "tag: 1.3.0", "minor"),
    ("tag: v1.2.3", "tag: v2.0.0", "major"),
    (f"image: x/y:1.2.3@{D1}", f"image: x/y:1.2.3@{D2}", "digest"),
    (f"image: python:3.12-slim@{D1}", f"image: python:3.12-slim@{D2}", "digest"),
    (f"image: x/y:main@{D1}", f"image: x/y:main@{D2}", "minor"),  # the tag names no version
    (f"image: busybox@{D1}", f"image: busybox@{D2}", "minor"),
    ("uses: a/b@" + "1" * 40 + " # v4.1.0", "uses: a/b@" + "2" * 40 + " # v4.1.1", "patch"),
    ('"aqua:cli/cli" = "2.82.0"', '"aqua:cli/cli" = "2.94.0"', "minor"),
    ("tag: 1.4.0", "tag: 1.3.9", "down"),
    ("tag: 2026.12.1-3f9c2d1", "tag: 2026.12.2-a81b77e", "patch"),
    ("tag: 5.1.4-r1-ls431", "tag: 5.1.4-r1-ls432", "patch"),
    (f"FROM x/y:v1.11.0@{D1} AS run", f"FROM x/y:v1.13.0@{D2} AS run", "minor"),
])
def test_a_version_line_and_how_far_it_moves(old, new, moved):
    assert same_but_version(old, new) and step(old, new) == moved


@pytest.mark.parametrize("old, new", [
    ("delay: 0.5", "delay: 0.9"),
    ("host: 10.0.0.1", "host: 10.0.0.2"),
    ("tag: 1.2.3", "tag: 1.2.3"),
    ("image: x/y:1.2.3", "image: x/z:1.2.4"),
    (f"image: x/y:1.2.3@{D1}", "image: x/y:1.2.4"),  # the pin is gone
    ("max_version: 1.2.3", "max_version: 1.9.0"),
    ("image: python:3.12-slim", "image: python:3.12-alpine"),
    ("image: python:3.12-slim", "image: python:3.13"),
    ("tag: 1.2.3-rc1", "tag: 1.2.3"),
])
def test_other_changes_are_not_versions(old, new):
    assert not same_but_version(old, new)


def file(old, new, path=PATH, **more):
    patch = "@@ -1 +1 @@\n" + "".join(f"-{l}\n" for l in old) + "".join(f"+{l}\n" for l in new)
    return {"filename": path, "status": "modified", "patch": patch, "additions": len(new), "deletions": len(old)} | more


@pytest.mark.parametrize("change", [
    {"status": "added"}, {"status": "renamed", "previous_filename": "x"}, {"patch": None}, {"additions": 2},
])
def test_a_diff_that_is_not_plain_line_edits_is_not_trusted(change):
    assert line_pairs([file(["tag: 1.0.0"], ["tag: 1.0.1"])])
    assert line_pairs([file(["tag: 1.0.0"], ["tag: 1.0.1"], **change)]) is None


# History

def commit(day, old, new, author=BOT, title="fix(container): update app", path=PATH):
    return {"time": day * DAY, "author": author, "title": title, "files": {path: ([old], [new])}}


def record(commits, size="minor", line="tag: 1.3.0", now=NOW):
    return History(commits, RULES["bots"]).of(PATH, line, size, now)


def test_only_settled_updates_of_the_same_line_and_size_count():
    history = [commit(900, "tag: 1.0.0", "tag: 1.1.0"), commit(910, "tag: 1.1.0", "tag: 1.1.1"),
               commit(920, "tag: 1.1.1", "tag: 1.2.0"), commit(998, "tag: 1.2.0", "tag: 1.3.0"),
               commit(930, "tag: 1.0.0", "tag: 1.1.0", path="other.yaml"),
               commit(940, "tag: 1.2.0", "tag: 1.2.0", author="person")]
    assert record(history) == {"clean": 2, "trouble": []}
    assert record(history, "patch")["clean"] == 3
    assert record(history, line="tag: 1.1.1", now=915 * DAY)["clean"] == 1  # a replay sees only what had happened by then


def test_two_images_with_the_same_version_do_not_share_a_record():
    both = commit(900, "", "") | {"files": {PATH: (["tag: 1.0.0", "tag: 1.0.0"], ["tag: 1.1.0", "tag: 1.1.0"])}}
    assert record([both], line="tag: 1.1.0")["clean"] == 1
    other = [commit(910, "tag: 4.0.0", "tag: 4.1.0"), commit(920, "tag: 4.1.0", "tag: 4.2.0")]
    assert record([both, *other], line="tag: 1.1.0")["clean"] == 1
    merged = commit(930, "", "") | {"files": {PATH: (["tag: 1.1.0", "tag: 4.2.0"], ["tag: 5.0.0", "tag: 5.0.0"])}}
    assert record([both, *other, merged], line="tag: 5.0.0")["clean"] == 0


def test_a_rollback_and_a_quick_fix_are_trouble():
    first = commit(900, "tag: 1.0.0", "tag: 1.1.0")
    back = commit(920, "tag: 1.1.0", "tag: 1.0.0", "person", "chore: back to 1.0")
    assert "rolled back by: chore: back to 1.0" in record([first, back])["trouble"][0]["what"]
    fix = commit(902, "a: 1", "a: 2", "person", "fix(app): new port")
    assert "followed by: fix(app): new port" in record([first, fix])["trouble"][0]["what"]
    assert record([first, commit(902, "a: 1", "a: 2", "person", "feat(app): port")])["trouble"] == []
    assert record([first, commit(910, "a: 1", "a: 2", "person", "fix(app): port")])["trouble"] == []


def test_trouble_is_remembered_across_a_new_tag_format():
    past = [commit(900, "tag: 4.0.1", "tag: 4.0.2"), commit(901, "a: 1", "a: 2", "person", "fix(app): tag"),
            commit(920, "tag: 4.0.2", "tag: 4.0.3-ls1"), commit(930, "tag: 4.0.3-ls1", "tag: 4.0.4-ls2")]
    found = record(past, "patch", "tag: 4.0.4-ls2")
    assert found["clean"] == 1 and len(found["trouble"]) == 1


def test_the_log_is_read_with_lines_that_look_like_headers(tmp_path):
    import subprocess

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=x", "-c", "user.email=x@x", *args], check=True, capture_output=True)
    git("init", "-q")
    (tmp_path / "a").write_text("tag: 1.0.0\n-- x\n")
    git("add", "."), git("commit", "-qm", "one")
    (tmp_path / "a").write_text("tag: 1.0.1\n++ y\n")
    git("commit", "-qam", "two")
    assert facts.read_log(tmp_path)[-1]["files"] == {"a": (["tag: 1.0.0", "-- x"], ["tag: 1.0.1", "++ y"])}


# The render

def deployment(tag="1.0.0", name="app", claim=None, strategy=None, env=()):
    pod = {"containers": [{"name": "app", "image": f"x/y:{tag}", "env": list(env)}]}
    if claim:
        pod["volumes"] = [{"name": "data", "persistentVolumeClaim": {"claimName": claim}}]
    spec = {"replicas": 1, "selector": {"app": name}, "template": {"spec": pod}}
    if strategy:
        spec["strategy"] = {"type": strategy}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": "media"}, "spec": spec}


def obj(kind, name, spec, namespace="media", api="v1", **meta):
    return {"apiVersion": api, "kind": kind, "metadata": {"name": name, "namespace": namespace, **meta}, "spec": spec}


def claim(mode="ReadWriteOnce", **spec):
    return obj("PersistentVolumeClaim", "data", {"accessModes": [mode], **spec})


def job(tag, **annotations):
    return obj("Job", "once", {"template": {"spec": {"containers": [{"image": f"x/y:{tag}"}]}}}, api="batch/v1", annotations=annotations)


def seen(before, after):
    return effects(pair(before, after, [], []))


def test_a_new_image_is_a_restart_and_nothing_else():
    assert seen([deployment()], [deployment("1.0.1")]) == {
        "blocked": [], "config": [], "restarts": [("Deployment", "media", "app")]}


def test_anything_beyond_a_version_is_named():
    after = deployment("1.0.1")
    after["spec"]["template"]["spec"]["containers"][0]["args"] = ["--new"]
    assert seen([deployment()], [after])["config"] == ["Deployment media/app spec.template.spec.containers.0.args"]
    assert seen([deployment()], [deployment(), claim()])["config"] == ["adds PersistentVolumeClaim media/data"]
    assert seen([deployment(), claim()], [deployment()])["config"] == ["removes PersistentVolumeClaim media/data"]


def test_a_secret_the_render_cannot_show_is_named():
    def with_checksum(key, value):
        doc = deployment()
        doc["spec"]["template"]["metadata"] = {"annotations": {key: value}}
        return doc
    assert seen([with_checksum("checksum/settings", "a")], [with_checksum("checksum/settings", "b")])["config"] == []
    assert seen([with_checksum("checksum/secret", "a")], [with_checksum("checksum/secret", "b")])["config"]


def test_a_finished_job_blocks_the_update():
    found = seen([job("1.0.0")], [job("1.0.1")])
    assert "a Job's pod cannot be changed" in found["blocked"][0]
    for note in ({"helm.sh/hook": "pre-upgrade"}, {"kustomize.toolkit.fluxcd.io/force": "Enabled"}):
        again = seen([job("1.0.0", **note)], [job("1.0.1", **note)])
        assert again["blocked"] == [] and "again" in again["config"][0]


def test_a_frozen_field_blocks_the_update():
    after = deployment()
    after["spec"]["selector"] = {"app": "new"}
    assert "spec.selector cannot be changed" in seen([deployment()], [after])["blocked"][0]


def test_rollouts_that_wait_for_their_own_volume():
    workload = [("Deployment", "media", "app")]
    assert Cluster([deployment(claim="data"), claim()]).stuck_rollouts(workload) == ["media/app keeps volume data"]
    for docs in ([deployment(claim="data", strategy="Recreate"), claim()], [deployment(claim="data"), claim("ReadWriteMany")], [deployment()]):
        assert Cluster(docs).stuck_rollouts(workload) == []


def dump(host, name="main-dbdump", namespace="database"):
    pod = {"initContainers": [{"name": "dump", "env": [{"name": "PGHOST", "value": host}]}], "containers": [{"name": "backup"}]}
    return obj("CronJob", name, {"jobTemplate": {"spec": {"template": {"spec": pod}}}}, namespace)


def test_a_dump_only_covers_the_server_it_reads():
    workload = [("Cluster", "database", "main")]
    database = obj("Cluster", "main", {}, "database", "postgresql.cnpg.io/v1")
    for job, saved in ((dump("main-rw"), True), (dump("other-rw"), False), (dump("main-rw", "x-dbdump"), True),
                       (dump("main-rw.database.svc.cluster.local", namespace="ai"), True), (dump("main-rw", namespace="ai"), False),
                       (dump(None), False)):
        assert bool(Cluster([database, job]).data(workload)["backed_up"]) is saved


def test_a_dump_covers_the_server_and_not_the_app_that_uses_it():
    server, app = deployment(name="db", claim="db-data"), deployment(claim="uploads")
    server["spec"]["template"]["metadata"] = {"labels": {"app": "db", "x": "y"}}
    app["spec"]["template"]["metadata"] = {"labels": {"app": "app"}}
    docs = [server, app, claim(), obj("Service", "db-svc", {"selector": {"app": "db"}}), dump("db-svc", "app-dbdump", "media")]
    assert Cluster(docs).data([("Deployment", "media", "db")]) == {"backed_up": ["volume media/db-data"], "not_backed_up": []}
    assert Cluster(docs).data([("Deployment", "media", "app")]) == {"backed_up": [], "not_backed_up": ["volume media/uploads"]}


def test_a_render_that_failed_without_saying_where_is_refused(tmp_path):
    log = tmp_path / "x.log"
    log.write_text("warning\nexit 0\n")
    assert facts.read_render_log(log.read_text()) == (set(), set())
    log.write_text("  ✗ HelmRelease media/app failed\nexit 1\n")
    assert facts.read_render_log(log.read_text()) == ({"media/app"}, set())
    log.write_text("panic\nexit 2\n")
    with pytest.raises(ValueError):
        facts.read_render_log(log.read_text())


def test_a_render_that_takes_too_long_is_left_out(tmp_path, monkeypatch):
    real, calls = replay.subprocess.run, []

    def run(command, **kw):
        if command[0] != "docker":
            return real(command, **kw)
        calls.append(command[1])
        if command[1] == "run":
            raise replay.subprocess.TimeoutExpired(command, 600)
        return real(["true"], **kw)
    monkeypatch.setattr(replay.subprocess, "run", run)
    replay.render("HEAD", tmp_path, "sha256:0")
    assert calls == ["run", "kill"] and not list(tmp_path.glob("*.gz"))
    with pytest.raises(ValueError):
        facts.read_render_log((tmp_path / "HEAD.log").read_text())


def test_data_and_its_backups():
    workload = [("Deployment", "media", "app")]
    database = obj("Cluster", "main", {}, "database", "postgresql.cnpg.io/v1")
    env = [{"name": "DB", "value": "postgres://main-rw.database.svc/app"}]
    docs = [deployment(claim="data", env=env), claim(), database]
    assert Cluster(docs).data(workload) == {"backed_up": [], "not_backed_up": ["database database/main", "volume media/data"]}
    docs += [obj("ReplicationSource", "data", {"sourcePVC": "data"}), dump("main-rw")]
    assert Cluster(docs).data(workload) == {"backed_up": ["database database/main", "volume media/data"], "not_backed_up": []}
    share = [deployment(claim="data"), claim(volumeName="nas"), {"kind": "PersistentVolume", "apiVersion": "v1",
             "metadata": {"name": "nas"}, "spec": {"nfs": {"server": "x"}}}]
    assert Cluster(share).data(workload) == {"backed_up": [], "not_backed_up": []}


# Lanes

PACKAGES = [{"name": "docker.io/x/y", "update": "patch", "current": "1.0.0"}]


def judged(old="tag: 1.0.0", new="tag: 1.0.1", before=None, after=None, commits=(), packages=PACKAGES, failing=(), path=PATH, unused=()):
    before, after = before or [deployment()], after or [deployment("1.0.1")]
    found = gather([file([old], [new], path)], History(list(commits), RULES["bots"]), NOW, before, after, unused)
    json.dumps(found)
    return lanes.choose(found, packages, list(failing), RULES)


MINOR = [dict(PACKAGES[0], update="minor")]


def test_a_plain_patch_is_fast_and_a_minor_needs_history():
    assert judged()[0] == "fast"
    assert judged(new="tag: 1.1.0", packages=MINOR) == ("agent", ["no clean earlier minors of this"])
    past = [commit(900, "tag: 0.8.0", "tag: 0.9.0"), commit(910, "tag: 0.9.0", "tag: 1.0.0")]
    assert judged(new="tag: 1.1.0", packages=MINOR, commits=past)[0] == "fast"
    # Nothing in the cluster changes, so there is nothing to break there.
    assert judged(new="tag: 1.1.0", packages=MINOR, before=[deployment()], after=[deployment()])[0] == "fast"


def test_recent_trouble_goes_to_the_agent():
    past = [commit(950, "tag: 0.9.0", "tag: 1.0.0"), commit(951, "a: 1", "a: 2", "person", "fix(app): port")]
    assert judged(commits=past)[0] == "agent"
    old = [dict(c, time=c["time"] - 200 * DAY) for c in past]
    assert judged(commits=old)[0] == "fast"


@pytest.mark.parametrize("change, reason", [
    (dict(new="tag: 2.0.0"), "major"),
    (dict(packages=[dict(PACKAGES[0], update="major")]), "major"),
    (dict(packages=[dict(PACKAGES[0], update=None)]), "major or unknown"),
    (dict(new="other: 1"), "more than versions"),
    (dict(old="tag: 1.0.1", new="tag: 1.0.0"), "major or unknown"),
    (dict(path="kubernetes/apps/kube-system/cilium/app/ocirepository.yaml"), "shared by every app"),
    (dict(after=[deployment("1.0.1"), claim()]), "changes configuration"),
    (dict(unused=["HelmRelease media/app: port"]), "ignores a setting"),
    (dict(before=[deployment(claim="data"), claim()], after=[deployment("1.0.1", claim="data"), claim()]), "rollout can hang"),
])
def test_what_keeps_an_update_off_the_fast_lane(change, reason):
    lane, why = judged(**change)
    assert lane == "agent" and any(reason in w for w in why)


def test_a_minor_of_an_app_without_a_backup_is_not_fast():
    past = [commit(900, "tag: 0.8.0", "tag: 0.9.0"), commit(910, "tag: 0.9.0", "tag: 1.0.0")]
    docs = [[deployment(tag, claim="data", strategy="Recreate"), claim()] for tag in ("1.0.0", "1.1.0")]
    lane, why = judged(new="tag: 1.1.0", packages=MINOR, commits=past, before=docs[0], after=docs[1])
    assert lane == "agent" and why == ["no backup of volume media/data"]


def test_an_update_that_is_already_on_main_is_not_fast():
    found = gather([], History([], RULES["bots"]), NOW, [deployment()], [deployment()])
    assert lanes.choose(found, PACKAGES, [], RULES)[0] == "agent"


def test_an_update_without_a_render_is_never_fast():
    found = gather([file(["tag: 1.0.0"], ["tag: 1.0.1"])], History([], RULES["bots"]), NOW)
    assert lanes.choose(found, PACKAGES, [], RULES) == ("agent", ["could not be rendered"])


def test_failures_hold_and_the_owners_list_comes_first():
    assert judged(failing=["Flux Local Test"]) == ("hold", ["failing check: Flux Local Test"])
    assert judged(before=[job("1.0.0")], after=[job("1.0.1")])[0] == "hold"
    assert judged(path="kubernetes/apps/openbao/openbao/app/x.yaml", failing=["x"]) == ("owner", ["OpenBao and the HSM"])


@pytest.mark.parametrize("path, name, update, lane", [
    ("kubernetes/apps/rook-ceph/x.yaml", "x", "digest", "owner"),
    (PATH, "quay.io/ceph/ceph", "patch", "owner"),
    (PATH, "docker.io/library/postgres", "major", "owner"),
    (PATH, "docker.io/library/postgres", "patch", "fast"),
    ("services/merge-evidence/x", "x", "patch", "owner"),
    (".github/workflows/merge-steward.yaml", "x", "patch", "owner"),
    ("talos/talenv.yaml", "siderolabs/talos", "minor", "owner"),
    ("talos/talenv.yaml", "siderolabs/talos", "patch", "fast"),
])
def test_the_owners_list(path, name, update, lane):
    assert judged(path=path, packages=[{"name": name, "update": update, "current": "1.0.0"}])[0] == lane


@pytest.mark.parametrize("break_it", [
    lambda r: r.pop("shared"), lambda r: r["fast"].update(clean_minors=0), lambda r: r["owner"][0].pop("from"),
    lambda r: r["owner"][0].update({"path": ["x"]}), lambda r: r.update(version=2),
    lambda r: r["owner"][0].update(paths="kubernetes/apps/rook-ceph/**"), lambda r: r.update(shared="terraform/**"),
    lambda r: r.update(bots=[]), lambda r: r.update(owner={"x": 1}), lambda r: r["owner"].append("x"), lambda r: r.update(fast=3),
])
def test_a_damaged_rules_file_stops_everything(tmp_path, break_it):
    rules = copy.deepcopy(yaml.safe_load(lanes.RULES.read_text()))
    break_it(rules)
    (tmp_path / "lanes.yaml").write_text(yaml.safe_dump(rules))
    with pytest.raises(ValueError):
        lanes.load(tmp_path / "lanes.yaml")
