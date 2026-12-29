"""Taking an update back (undo.py): when, how, and that nothing but an exact revert passes the steward."""

import copy
from pathlib import Path

import pytest

import classify
import steward
import undo
from classify import PASS
from ghapi import GitHubError
from undo import Own

POLICY = classify.load_policy(Path(__file__).resolve().parents[1] / "policy.yaml")
NOW, FILE = 1_798_545_600, "kubernetes/apps/media/app/app/helmrelease.yaml"  # 2026-12-29T12:00Z
HEAD, MERGE, PARENT, BACK = "c" * 40, "d" * 40, "b" * 40, "e" * 40
OLD, NEW = "1" * 40, "2" * 40
REPO = {"full_name": "o/r"}


def update(**extra):
    return {"number": 7, "node_id": "PR_7", "state": "closed", "merged": True, "merged_at": "2026-12-29T10:00:00Z", "merge_commit_sha": MERGE,
            "user": {"login": "renovate[bot]", "type": "Bot"}, "head": {"sha": HEAD, "ref": "renovate/x", "repo": REPO},
            "base": {"ref": "main", "repo": REPO}, **extra}


def revert(**extra):
    return {"number": 9, "state": "open", "merged": False, "user": {"login": POLICY["undo_app"], "type": "Bot"}, "changed_files": 1, "labels": [],
            "head": {"sha": BACK, "ref": "revert-7-renovate/x", "repo": REPO}, "base": {"ref": "main", "repo": REPO}, **extra}


def changed(sha=OLD, name=FILE, status="modified"):
    return [{"filename": name, "status": status, "sha": sha}]


class GH:
    repo = "o/r"

    def __init__(self, pr=None, original=None, files=None, commit=None, main=NEW):
        self.pr, self.original, self.writes = pr or revert(), original or update(), []
        self.files = {9: changed() if files is None else files, 7: changed(NEW)}
        self.commit = commit if commit is not None else {"parents": [{"sha": PARENT}], "files": changed(NEW)}
        self.blobs = {PARENT: OLD, MERGE: NEW, "main": main}

    def get(self, path):
        kind, _, rest = path.partition("/")
        if kind == "pulls":
            return copy.deepcopy({7: self.original, 9: self.pr}[int(rest)])
        if kind == "commits":
            return self.commit
        if kind == "contents":
            return {"sha": self.blobs[rest.split("?ref=")[1]]}
        raise GitHubError(404, path)

    def paginate(self, path, key=None):
        return self.files[int(path.split("/")[1])]

    def post(self, path, body):
        self.writes.append((path, body))


def passes(**kw):
    gh = GH(**kw)
    return undo.undoes(gh, gh.pr, POLICY, now=lambda: NOW)


# What the steward lets through

def test_an_exact_revert_of_a_recent_update_passes(monkeypatch):
    assert passes() == 7
    monkeypatch.setattr(undo.time, "time", lambda: NOW)
    gh, app = GH(), GH()
    monkeypatch.setattr(steward.undo, "undoes", lambda *a: 7)
    assert steward.evaluate(gh, app, revert(), POLICY, 0, False) == PASS
    assert [(p, b["conclusion"], b["head_sha"]) for p, b in app.writes] == [("check-runs", "success", BACK)]


@pytest.mark.parametrize("case", [
    dict(pr=revert(user={"login": "someone", "type": "User"})),
    dict(pr=revert(user={"login": "homelab0-agents[bot]", "type": "Bot"})),
    dict(pr=revert(user={"login": POLICY["undo_app"], "type": "User"})),
    dict(pr=revert(head={"sha": BACK, "ref": "revert-7-x", "repo": {"full_name": "fork/r"}})),
    dict(pr=revert(head={"sha": BACK, "ref": "revert-7-x", "repo": None})),
    dict(pr=revert(head={"sha": BACK, "ref": "feature", "repo": REPO})),
    dict(pr=revert(base={"ref": "other", "repo": REPO})),
    dict(original=update(user={"login": "jo", "type": "User"})),       # a person's change, such as a security fix
    dict(original=update(merged=False)),
    dict(original=update(merged_at="2026-12-01T10:00:00Z")),
    dict(files=changed("9" * 40)),                                     # something else in the same file
    dict(files=changed() + changed(name="README.md"), pr=revert(changed_files=2)),
    dict(files=changed(name="README.md")),
    dict(files=changed(), pr=revert(changed_files=2)),                 # a list that is not the whole diff
    dict(files=changed(status="renamed")),
    dict(files=[], pr=revert(changed_files=0)),
    dict(commit={"parents": [{"sha": PARENT}], "files": changed(NEW, status="added")}),
    dict(commit={"parents": [{"sha": PARENT}, {"sha": MERGE}], "files": changed(NEW)}),
    dict(commit={}),
    dict(main="3" * 40),                                               # main changed the file since
])
def test_anything_else_from_that_bot_does_not(case):
    assert passes(**case) is None


def test_a_failed_read_is_not_a_pass():
    class Down(GH):
        def get(self, path):
            raise GitHubError(502, path)
    assert undo.undoes(Down(), revert(), POLICY, now=lambda: NOW) is None


def test_that_bot_is_trusted_for_nothing_else():
    assert not classify.out_of_scope(revert(), POLICY)
    assert POLICY["undo_app"] not in POLICY["authors"] + POLICY["trusted_apps"]


# When an update is taken back

FACTS = {"head_sha": HEAD, "rendered": True, "restarts": ["Deployment/media/app"], "config": ["Service media/app spec.ports"]}
SAID = {"available": True, "head_sha": HEAD, "migration": "none", "take_back": "yes"}
DOWN = [Own("Deployment media/app is not up on the new version")]


def refused(original=None, facts=None, said=None, wrong=DOWN, asked=False, files=None):
    gh = GH(original=original)
    gh.files[7] = files or gh.files[7]
    return undo.refuse(gh, gh.original, FACTS if facts is None else facts, SAID if said is None else said, wrong, POLICY, asked, now=lambda: NOW)


def test_an_app_that_does_not_come_up_goes_back_when_that_is_harmless():
    assert refused() is None and refused(said={**SAID, "migration": "reversible"}) is None
    assert refused(wrong=["Deployment media/other was up before and is not now"]) == "what is wrong may have another cause"
    assert refused(wrong=[]) and refused(wrong=[], asked=True) is None


@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize("case", [
    dict(said={**SAID, "migration": "one_way"}), dict(said={**SAID, "migration": "unknown"}), dict(said={**SAID, "take_back": "no"}),
    dict(said={k: v for k, v in SAID.items() if k != "take_back"}), dict(said={}), dict(said={**SAID, "head_sha": BACK}),
    dict(facts={**FACTS, "restarts": ["Cluster/media/db"]}),  # a database, even when only its version moves
    dict(facts={}), dict(facts={**FACTS, "rendered": False}), dict(facts={**FACTS, "head_sha": BACK}),
    dict(facts={**FACTS, "config": ["changes CustomResourceDefinition -/x.example.com"]}),
    dict(facts={**FACTS, "config": ["adds PersistentVolumeClaim media/new"]}),
    dict(facts={**FACTS, "config": ["adds Namespace -/new"]}), dict(facts={**FACTS, "config": ["Cluster media/db spec.storage.size"]}),
    dict(original=update(user={"login": "jo", "type": "User"})), dict(original=update(merged_at="2026-12-01T10:00:00Z")),
    dict(files=changed(status="added")),
])
def test_data_and_crds_are_never_put_at_risk_not_even_on_request(case, asked):
    assert refused(asked=asked, **case)


# How

class Bot:
    def __init__(self, fail=()):
        self.calls, self.fail = [], list(fail)

    def graphql(self, query, **variables):
        name = next(n for n in ("revertPullRequest(", "enablePullRequestAutoMerge", "disablePullRequestAutoMerge") if n in query).rstrip("(")
        self.calls.append((name, variables))
        if name in self.fail:
            self.fail.remove(name)
            raise GitHubError("a GraphQL error (UNPROCESSABLE)", "graphql")
        return {"revertPullRequest": {"revertPullRequest": {"number": 9, "id": "PR_9", "headRefOid": BACK}}}


def taken(bot, landed=None, pr=None):
    now, gh = [0], GH(pr=pr)

    def sleep(seconds):
        now[0] += seconds
        if landed is not None and now[0] >= landed:
            gh.pr.update(merged=True, merge_commit_sha="f" * 40, state="closed")
    return undo.take_back(gh, bot, update(), clock=lambda: now[0], sleep=sleep)


def test_github_writes_the_revert_and_merges_it_once_the_checks_pass():
    bot = Bot(fail=["enablePullRequestAutoMerge"])
    assert taken(bot, landed=60) == {"number": 9, "merge": "f" * 40, "why": ""}
    assert [name for name, _ in bot.calls] == ["revertPullRequest", "enablePullRequestAutoMerge", "enablePullRequestAutoMerge"]
    assert bot.calls[-1][1] == {"id": "PR_9", "head": BACK}, "only the commit GitHub wrote"


def test_a_revert_that_does_not_land_never_lands_later():
    bot = Bot()
    result = taken(bot)
    assert result["merge"] is None and "did not pass its checks" in result["why"] and bot.calls[-1][0] == "disablePullRequestAutoMerge"
    assert taken(Bot(fail=["revertPullRequest"]))["number"] is None
    assert "would not merge the revert #9 by itself (GitHub API returned a GraphQL error (UNPROCESSABLE)" in taken(Bot(fail=["enablePullRequestAutoMerge"] * 99))["why"]
    stuck = taken(Bot(fail=["disablePullRequestAutoMerge"] * 3))["why"]
    assert "may still merge" in stuck and "may still merge" not in taken(Bot(fail=["disablePullRequestAutoMerge"]))["why"]
    assert "was closed" in taken(Bot(), pr=revert(state="closed"))["why"]


def test_the_cluster_should_then_look_as_before():
    assert undo.earlier({"expected": {"a": ["x:2"]}, "expected_before": {"a": ["x:1"]}})["expected"] == {"a": ["x:1"]}
