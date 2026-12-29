"""The merge queue (turn.py): whose turn it is, what may merge, and what counts as healthy."""

import base64
import copy
import json
import subprocess
from pathlib import Path

import pytest
import yaml

import agent
import lanes
import queue_record
import steward
import turn
import undo
from classify import PASS, load_policy
from ghapi import GitHubError
from test_steward import REQUIRED

ROOT = Path(__file__).resolve().parents[3]
POLICY, RULES = load_policy(ROOT / "scripts/merge-steward/policy.yaml"), lanes.load()
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/merge-steward-queue.yaml").read_text())
HEAD, BASE, MERGE, NOW = "c" * 40, "b" * 40, "d" * 40, 1_800_000_000
LABEL = POLICY["override_label"]
PATH = "kubernetes/apps/media/app/app/helmrelease.yaml"
KEY = "Deployment/media/app"
BODY = "| Package | Update | Change |\n|---|---|---|\n| x/y | patch | `1.2.3` -> `1.2.4` |\n"


def pull(number=7, **extra):
    repo = {"full_name": "o/r", "fork": False}
    return {"number": number, "state": "open", "draft": False, "merged": False, "mergeable": True, "auto_merge": {"merge_method": "squash"}, "title": "fix: x",
            "user": {"login": "renovate[bot]", "type": "Bot"}, "head": {"sha": HEAD, "ref": f"renovate/{number}", "repo": repo},
            "base": {"ref": "main", "repo": repo}, "labels": [{"name": "update/patch"}], "body": BODY, "commits": 1,
            "changed_files": 1, "created_at": "2026-12-01T00:00:00Z", **extra}


def changed(path=PATH):
    return [{"filename": path, "status": "modified", "sha": "1" * 40, "additions": 1, "deletions": 1,
             "patch": "@@ -1 +1 @@\n-tag: 1.2.3\n+tag: 1.2.4"}]


def commit():
    who = {"login": "renovate[bot]", "type": "Bot"}
    return {"sha": HEAD, "parents": [{"sha": BASE}], "author": who, "committer": {"login": "web-flow"}, "files": changed(),
            "commit": {"message": "x", "verification": {"verified": True}, "committer": {"date": "2026-12-01T00:00:00Z"}}}


class GH:
    """GitHub in memory. after_green runs once the check turned green."""
    repo, api = "o/r", "https://api.github.com"

    def __init__(self, *prs, files=None, runs=None, comments=(), issues=(), after_green=None, moved=None, reviews=(), labelled=None, admins=("owner",)):
        self.reviews, self.labelled, self.admins = reviews, labelled, admins
        self.prs = {pr["number"]: pr for pr in prs}
        self.files, self.runs = files or changed(), REQUIRED if runs is None else runs
        self.moved = moved or {"status": "identical"}
        self.comments, self.issues, self.after_green, self.writes = list(comments), list(issues), after_green, []

    def get(self, path):
        parts = path.split("?")[0].split("/")
        if parts[0] == "pulls":
            return copy.deepcopy(self.prs[int(parts[1])])
        if parts[0] == "commits":
            return {**commit(), "files": self.files}
        if parts[0] == "compare":
            return self.moved
        if parts[0] == "contents":
            return {"content": base64.b64encode(b"# the owner\n/.github/ @o\n/.sops.yaml @o\n").decode()}
        if parts[0] == "collaborators":
            return {"permission": "admin" if parts[1] in self.admins else "write"}
        raise GitHubError(404, path)

    def paginate(self, path, key=None):
        path = path.split("?")[0]
        if path == "pulls":
            return copy.deepcopy(list(self.prs.values()))
        if path == "issues":
            return self.issues
        if path.startswith("activity"):
            return [{"activity_type": "push", "after": HEAD, "actor": {"login": "renovate[bot]"}, "timestamp": "2026-12-01T00:00:00Z"}]
        kind = path.split("/")[-1]
        return {"files": self.files, "comments": self.comments, "commits": [commit()], "check-runs": self.runs, "status": []}[kind]

    def post(self, path, body):
        self.writes.append((path, body))
        if path == "check-runs" and body.get("conclusion") == "success" and self.after_green:
            self.after_green(self.prs)

    def graphql(self, query, **variables):
        if "latestOpinionatedReviews" in query:
            numbers, at = list(self.prs), variables["after"] or 0  # one PR per page
            nodes = [{"number": n, "latestOpinionatedReviews": {"nodes": [r for r in self.reviews if r.get("on", n) == n]}} for n in numbers[at:at + 1]]
            return {"repository": {"pullRequests": {"nodes": nodes, "pageInfo": {"hasNextPage": at + 1 < len(numbers), "endCursor": at + 1}}}}
        events = [{"id": "LE_1", "createdAt": self.labelled, "label": {"name": LABEL}, "actor": {"__typename": "User", "login": "owner"}}] if self.labelled else []
        return {"repository": {"pullRequest": {"timelineItems": {"filteredCount": len(events), "nodes": events}}}}

    def patch(self, path, body):
        self.writes.append((path, body))

    def delete(self, path):
        self.writes.append((path, None))

    def checks(self):
        return [body["conclusion"] for path, body in self.writes if path == "check-runs"]


def note(outcome, head=HEAD, fp="-", at=NOW, app=POLICY["steward_app_id"]):
    return {"id": 1, "performed_via_github_app": {"id": app},
            "body": f"<!-- merge-steward-turn head={head} fp={fp} at={queue_record.stamp(at)} outcome={outcome} -->\n### x"}


def found(**extra):
    return {"files": [PATH], "version_only": True, "step": "patch", "record": {"clean": 1, "trouble": []}, "rendered": True,
            "reaches_cluster": True, "blocked": [], "config": [], "unused_settings": [], "restarts": [KEY], "namespaces": ["media"], "kinds": {"media": ["Deployment"]}, "kustomizations": ["media/app"],
            "expected": {KEY: ["x/y:1.2.4"]}, "on_delete": [], "data": {"backed_up": [], "not_backed_up": []}, "stuck_rollouts": [],
            "head_sha": HEAD, "base_sha": BASE, **extra}


def said(**extra):
    return {"available": True, "head_sha": HEAD, "decision": "safe", "summary": "Only the image moves.", "revert": "Goes back.",
            "migration": "none", "take_back": "yes", "question": "", **extra}


def seen(image="x/y:1.2.3", ready=1, applied=BASE, flux="True", source=turn.SOURCE, **extra):
    return {"media": {"kustomizations": [{"name": "app", "source": source, "ready": {"status": flux}, "applied": f"main@sha1:{applied}"}],
                      "helm_releases": [{"name": "app", "ready": {"status": "True"}}],
                      "deployments": [{"name": "app", "desired": 1, "ready": ready, "available": ready, "updated": 1, "total": 1, "images": [image]},
                                      {"name": "other", "desired": 1, "ready": 1, "images": ["o:1"]}],
                      "statefulsets": [], "daemonsets": [], **extra}}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(steward, "head_age_minutes", lambda *a: 1)


# pick

def chosen(gh, **kw):
    pr, why = turn.pick(gh, POLICY, RULES, NOW, **kw)
    return pr and pr["number"], why


def test_the_smallest_and_oldest_update_goes_first():
    minor = [{"name": "update/minor"}]
    assert chosen(GH(pull(5, labels=minor), pull(9), pull(8)))[0] == 8


@pytest.mark.parametrize("pr", [
    pull(auto_merge=None), pull(draft=True), pull(user={"login": "someone", "type": "User"}), pull(mergeable=False),
    pull(mergeable=None),
])
def test_who_never_gets_a_turn(pr):
    assert chosen(GH(pr), sleep=lambda s: None)[0] is None


def test_a_pull_request_github_is_still_checking_is_asked_for_again():
    class Slow(GH):
        asked = 0

        def get(self, path):
            self.asked += 1
            return {**super().get(path), "mergeable": None if self.asked < 3 else self.last}
    for last, number in ((True, 7), (False, None)):
        gh = Slow(pull())
        gh.last = last
        assert chosen(gh, sleep=lambda s: None)[0] == number


def test_nothing_is_picked_while_paused_or_with_a_red_check_or_for_the_owner():
    assert chosen(GH(pull(), issues=[{"number": 1}])) == (None, "the queue is paused by an open issue")
    red = [*REQUIRED, {"name": "x", "app": {"id": 1}, "status": "completed", "conclusion": "failure"}]
    assert chosen(GH(pull(), runs=red))[0] is None
    assert chosen(GH(pull(), runs=[{**r, "status": "in_progress"} for r in REQUIRED]))[0] is None
    assert chosen(GH(pull(), files=changed("kubernetes/apps/rook-ceph/x/app/helmrelease.yaml")))[0] is None


def test_an_answer_stands_until_the_change_itself_changes():
    fp = steward.diff_fingerprint(pull(), changed())
    for outcome in ("question", "unsafe", "owner"):
        assert chosen(GH(pull(), comments=[note(outcome)]))[0] is None
        assert chosen(GH(pull(), comments=[note(outcome, head="e" * 40, fp=fp)]))[0] is None, "a rebase changes nothing"
        assert chosen(GH(pull(), comments=[note(outcome, head="e" * 40, fp="f" * 64)]))[0] == 7
        assert chosen(GH(pull(), comments=[note(outcome)]), only=7)[0] == 7
    assert chosen(GH(pull(), comments=[note("question", app=1)]))[0] == 7, "only the steward app's comment counts"
    assert chosen(GH(pull(), comments=[note("retry", at=NOW - 3600)]))[0] is None
    assert chosen(GH(pull(), comments=[note("retry", at=NOW - 7 * 3600)]))[0] == 7


# the owner's approval

RED = [*REQUIRED, {"name": "x", "app": {"id": 1}, "status": "completed", "conclusion": "failure"}]


def review(state="APPROVED", commit=HEAD, login="owner", kind="User", at=NOW):
    return {"state": state, "submittedAt": queue_record.stamp(at), "author": {"__typename": kind, "login": login}, "commit": {"oid": commit}}


def by_label(*prs, at=NOW, files=None, recorded=None, **kw):
    """A PR with the label, and the record steward.py leaves once it has checked who set it."""
    files = files or changed()
    fp = steward.fingerprint(recorded or files)
    record = {"id": 2, "performed_via_github_app": {"id": POLICY["steward_app_id"]},
              "body": f"<!-- merge-steward -->\n### x\n<!-- merge-steward-approval login=owner event=LE_1 fp={fp} -->"}
    kw["comments"] = [record, *kw.get("comments", ())]
    return GH(*(prs or [pull(labels=[{"name": LABEL}])]), files=files, labelled=queue_record.stamp(at), **kw)


def test_what_the_owner_approved_goes_first():
    small, labelled = pull(5), pull(9, labels=[{"name": "update/major"}, {"name": LABEL}])
    assert chosen(by_label(small, labelled)) == (9, "approved by owner")
    assert chosen(GH(small))[0] == 5
    reviews = [{**review(login="guest"), "on": 5}, {**review(), "on": 9}]
    assert chosen(GH(small, pull(9, labels=[{"name": "update/major"}]), reviews=reviews))[0] == 9, "a guest's approval gives no priority"


def test_the_newest_approval_counts():
    both = [review(at=NOW - 120), review(login="second", at=NOW)]
    assert chosen(GH(pull(), reviews=both, admins=("owner", "second"), comments=[note("unsafe", at=NOW - 60)])) == (7, "approved by second")


@pytest.mark.parametrize("approved", [lambda **kw: by_label(**kw), lambda **kw: GH(pull(), reviews=[review(at=kw.pop("at", NOW))], **kw)])
def test_an_approval_gets_past_the_owners_list_a_red_check_and_an_older_answer(approved):
    assert chosen(approved())[0] == 7
    assert chosen(approved(files=changed("kubernetes/apps/rook-ceph/x/app/helmrelease.yaml")))[0] == 7
    assert chosen(approved(runs=RED))[0] == 7
    assert chosen(approved(runs=[{**r, "status": "in_progress"} for r in REQUIRED]))[0] is None, "it waits for checks that still run"
    assert chosen(approved(issues=[{"number": 1}]))[0] is None, "and for a paused queue"
    for outcome in ("question", "unsafe", "owner", "retry"):
        assert chosen(approved(comments=[note(outcome, at=NOW - 60)]))[0] == 7
        assert chosen(approved(comments=[note(outcome, at=NOW - 60)], at=NOW - 120))[0] is None, "answered after the approval"
    assert chosen(approved(comments=[note("retry", at=NOW - 7 * 3600)], at=NOW - 8 * 3600))[0] == 7


@pytest.mark.parametrize("gh", [
    GH(pull(), reviews=[review(commit="e" * 40)]), GH(pull(), reviews=[review("CHANGES_REQUESTED")]),
    GH(pull(), reviews=[review(login="guest")]), GH(pull(), reviews=[review(login="bot", kind="Bot")], admins=("bot",)),
    by_label(admins=()), by_label(recorded=changed("other.yaml")), GH(pull(labels=[{"name": LABEL}])),
])
def test_what_is_no_approval(gh):
    gh.comments.append(note("unsafe", at=NOW - 60))
    assert chosen(gh)[0] is None
    assert judged(gh, answer=said(decision="unsafe"))[0] == "unsafe"
    assert gh.writes == []


def test_the_owners_word_counts_more_than_the_ais():
    for answer in ({}, said(decision="unsafe"), said(decision="ask_owner"), said(migration="one_way")):
        assert judged(by_label(), answer=answer) == ("approved", "Approved by owner.")
    assert judged(by_label(), before=seen(ready=0))[0] == "approved", "it may be the repair"
    assert judged(by_label(), facts=found(blocked=["Job x"]))[0] == "approved"
    for case in ({"facts": found(rendered=False)}, {"before": {"media": {}}}):
        outcome, reason = judged(by_label(), **case)
        assert outcome == "approved" and "cannot see everything" in reason


def test_an_approved_update_still_needs_a_fresh_render_and_a_look_before():
    assert judged(by_label(), before={})[0] == "retry"
    assert judged(by_label(), facts=found(head_sha="e" * 40))[0] == "retry"
    assert judged(by_label(runs=[{**r, "status": "queued"} for r in REQUIRED]))[0] == "retry"
    assert judged(by_label(moved={"status": "diverged"}))[0] == "again"
    assert judged(by_label(pull(auto_merge=None, labels=[{"name": LABEL}])))[0] == "retry"


def test_a_file_only_the_owner_lets_in_needs_a_review_and_is_asked_for_once():
    locked = changed(".github/workflows/x.yaml")
    plain = found(files=[".github/workflows/x.yaml"], reaches_cluster=False, restarts=[], namespaces=[], kinds={}, kustomizations=[], expected={})
    outcome, reason = judged(GH(pull(), files=locked), plain, before={})
    assert outcome == "question" and ".github/workflows/x.yaml" in reason
    outcome, reason = judged(by_label(files=locked), plain, before={})
    assert outcome == "question" and "with the label" in reason
    assert judged(GH(pull(), files=locked, reviews=[review()]), plain, before={})[0] == "approved"
    asked = [note("question", at=NOW - 60)]
    assert chosen(GH(pull(), files=locked, comments=asked))[0] is None
    assert chosen(GH(pull(), files=locked, comments=asked, reviews=[review()]))[0] == 7


def test_the_code_owners_file_only_names_files_and_directories():
    owned = lambda path: turn.owned(GH(pull()), changed(path), POLICY)
    assert owned(".sops.yaml") and owned(".github/a/b.yaml") and not owned(".sops.yaml.bak") and not owned("x/.github/a")
    for line in (ROOT / ".github/CODEOWNERS").read_text().splitlines():
        if line and not line.startswith("#"):
            path = line.split()[0]
            assert path.startswith("/") and not set(path) & set("*?[!\\"), "turn.owned reads no other pattern"
            assert (ROOT / path[1:]).is_dir() == path.endswith("/") or not (ROOT / path[1:]).exists()


def test_an_approved_update_merges_in_its_turn_under_its_own_title():
    gh = by_label(after_green=lambda prs: prs[7].update(merged=True, merge_commit_sha=MERGE))
    assert released(gh, answer=said(decision="unsafe", summary="It breaks.")) == ("merged", MERGE)
    assert next(b for p, b in gh.writes if p == "check-runs")["output"]["title"] == queue_record.APPROVED
    assert "Approved by owner." in gh.writes[-1][1]["body"] and "It breaks." in gh.writes[-1][1]["body"]


def test_the_watch_leaves_out_what_nobody_can_see():
    both = found(expected={KEY: ["x/y:1.2.4"], "Deployment/dark/x": ["a:1"], "Deployment/media/new": ["b:1"]})
    assert set(turn.visible(both, seen() | {"dark": {"deployments": None}})["expected"]) == {KEY, "Deployment/media/new"}
    surge = seen()
    surge["media"]["deployments"][0]["surge"] = "25%"
    assert turn.visible(found(), surge)["expected"] == {} and turn.visible(found(), seen()) == found()


def undone(tmp_path, monkeypatch, before, files=None, *args):
    gh = GH(pull(merged=True, node_id="x"), files=files)
    monkeypatch.setattr(turn, "GitHub", lambda *a: gh)
    monkeypatch.setattr(turn.undo, "refuse", lambda *a, **k: None)
    monkeypatch.setattr(turn.undo, "take_back", lambda *a: {"number": 9, "merge": MERGE, "why": ""})
    for name in ("GITHUB_TOKEN", "BOT_TOKEN"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    for name, text in (("facts", found()), ("baseline", before), ("watch", {"wrong": ["x"], "own": ["x"]}), ("result", said())):
        (tmp_path / f"{name}.json").write_text(json.dumps(text))
    turn.main(["undo", "--pr", "7", "--dir", str(tmp_path), *args])
    return json.loads((tmp_path / "undo.json").read_text())


def test_going_back_is_no_help_when_the_app_was_down_before(tmp_path, monkeypatch):
    assert undone(tmp_path, monkeypatch, seen())["merge"] == MERGE
    assert "not healthy before" in undone(tmp_path, monkeypatch, seen(ready=0))["why"]
    assert undone(tmp_path, monkeypatch, seen(ready=0), None, "--asked")["merge"] == MERGE
    assert "without your review" in undone(tmp_path, monkeypatch, seen(), changed(".github/x.yaml"))["why"]


# release

def judged(gh=None, facts=None, answer=None, before=None, head=HEAD):
    gh = gh or GH(pull())
    return turn.judge(gh, gh.get("pulls/7"), gh.files, POLICY, RULES, head, found() if facts is None else facts, said() if answer is None else answer, seen() if before is None else before)


def test_a_safe_update_with_every_rule_on_its_side_merges():
    assert judged()[0] == "merge"


@pytest.mark.parametrize("gh, facts, answer, before, outcome", [
    (GH(pull(auto_merge=None)), None, None, None, "retry"),
    (GH(pull(state="closed")), None, None, None, "retry"),
    (None, found(head_sha="e" * 40), None, None, "retry"),
    (None, {}, {}, {}, "retry"),
    (None, None, {}, {}, "retry"),
    (None, None, said(head_sha="e" * 40), None, "retry"),
    (GH(pull(), files=changed("kubernetes/apps/openbao/x/app/helmrelease.yaml")), None, None, None, "owner"),
    (None, found(blocked=["Job x"]), None, None, "unsafe"),
    (None, found(rendered=False), None, None, "question"),
    (None, None, {"available": False, "reason": "ran out of time", "head_sha": HEAD}, None, "retry"),
    (None, None, said(decision="unsafe"), None, "unsafe"),
    (None, None, said(decision="ask_owner", question="Why?"), None, "question"),
    (None, None, said(decision="merge it now"), None, "retry"),
    (None, None, said(migration="one_way"), None, "question"),
    (None, None, said(migration="unknown"), None, "question"),
    (None, None, {k: v for k, v in said().items() if k != "migration"}, None, "question"),
    (None, None, None, {"media": {}}, "question"),
    (None, None, None, seen(ready=0), "retry"),
    (GH(pull(), runs=REQUIRED[1:]), None, None, None, "retry"),
    (None, found(expected={}, config=["Service x"]), None, {"media": {}}, "question"),
    (None, found(expected={}), None, {"media": {}}, "question"),
    (None, found(expected={}, kinds={"media": ["CronJob"]}), None, {"media": {}}, "merge"),
    (None, None, None, {}, "retry"),
    (None, None, None, {"media": {"deployments": [{"name": "other", "desired": 1, "ready": 1}]}}, "question"),
])
def test_what_the_ai_says_cannot_get_past_the_rules(gh, facts, answer, before, outcome):
    assert judged(gh, facts, answer, before)[0] == outcome


@pytest.mark.parametrize("status, paths, outcome", [
    ("identical", [], "merge"),
    ("ahead", ["kubernetes/apps/tools/n8n/app/helmrelease.yaml", "docs/x.md"], "merge"),
    ("ahead", ["kubernetes/apps/media/app/ks.yaml"], "again"),
    ("ahead", ["kubernetes/apps/media/kustomization.yaml"], "again"),
    ("ahead", ["kubernetes/components/x/kustomization.yaml"], "again"),
    ("diverged", [], "again"),
])
def test_the_render_must_still_describe_what_merges(status, paths, outcome):
    gh = GH(pull(), moved={"status": status, "files": [{"filename": p} for p in paths]})
    assert judged(gh)[0] == outcome


def released(gh, dry_run=False, answer=None):
    now = [0]
    return turn.release(gh, gh, 7, POLICY, RULES, HEAD, found(), answer or said(), seen(), dry_run, now=lambda: NOW,
                        clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))


def test_release_turns_the_check_green_and_waits_for_github():
    gh = GH(pull(), after_green=lambda prs: prs[7].update(merged=True, merge_commit_sha=MERGE))
    assert released(gh) == ("merged", MERGE) and gh.checks() == ["success"]
    assert "outcome=merged" in gh.writes[-1][1]["body"]


def test_a_green_check_is_taken_back_when_github_does_not_merge():
    gh = GH(pull())
    assert released(gh) == ("retry", None) and gh.checks() == ["success", "failure"]


def test_a_failed_call_after_the_check_turned_green_still_takes_it_back():
    class Flaky(GH):
        calls = 0

        def get(self, path):
            if self.checks() and path.startswith("pulls/"):
                self.calls += 1
                if self.calls in (1, 2):
                    raise OSError("reset") if self.calls == 1 else GitHubError(502, path)
            return super().get(path)
    gh = Flaky(pull())
    assert released(gh) == ("retry", None) and gh.checks() == ["success", "failure"]


def test_a_turn_that_broke_before_the_ai_answered_is_noted():
    gh = GH(pull())
    assert turn.release(gh, gh, 7, POLICY, RULES, HEAD, {}, {}, {}, False, now=lambda: NOW) == ("retry", None)
    assert gh.checks() == [] and any("outcome=retry" in (b or {}).get("body", "") for _, b in gh.writes)


def test_a_new_commit_during_the_wait_leaves_no_note():
    gh = GH(pull(), after_green=lambda prs: prs[7]["head"].update(sha="e" * 40))
    assert released(gh) == ("again", None) and gh.checks() == ["success", "failure"]
    assert not [w for w in gh.writes if "comments" in w[0]]


def test_a_question_reaches_the_owner_and_merges_nothing():
    gh = GH(pull())
    assert released(gh, answer=said(decision="ask_owner", question="Is the old data needed? @someone")) == ("question", None)
    assert gh.checks() == [] and ("issues/7/labels", {"labels": [turn.QUESTION]}) in gh.writes
    body = next(b["body"] for p, b in gh.writes if p == "issues/7/comments")
    assert "Is the old data needed?" in body and "@" not in body and queue_record.RECORD.match(body)


def test_a_dry_run_writes_nothing():
    gh = GH(pull())
    assert released(gh, dry_run=True) == ("merge", None) and gh.writes == []


@pytest.mark.parametrize("error", [GitHubError(500, "x"), OSError("reset")])
def test_a_merge_is_reported_even_when_the_comment_fails(monkeypatch, error):
    gh = GH(pull(), after_green=lambda prs: prs[7].update(merged=True, merge_commit_sha=MERGE))
    monkeypatch.setattr(turn.publish, "upsert_comment", lambda *a: (_ for _ in ()).throw(error))
    assert released(gh) == ("merged", MERGE)


# watch

def wrong(now, facts=None, before=None):
    return turn.problems(facts or found(), before or seen(), now, lambda commit: commit == MERGE)


def test_an_app_from_another_source_never_applies_the_merge():
    other = "GitRepository/identity-system/homelab-identity"
    after = seen("x/y:1.2.4", applied="9" * 40, source=other)
    assert turn.problems(found(), seen(source=other), after, lambda commit: commit == MERGE) == []
    assert turn.problems(found(), seen(), seen("x/y:1.2.4", applied="9" * 40), lambda commit: commit == MERGE) != []


def test_healthy_means_applied_new_and_up():
    good = seen("x/y:1.2.4", applied=MERGE)
    assert wrong(good) == []
    assert wrong(seen("x/y:1.2.4", applied=BASE)) == ["Flux Kustomization media/app has not applied the merge"]
    assert wrong(seen("x/y:1.2.3", applied=MERGE)) == ["Deployment media/app does not have the new version yet"]
    assert wrong(seen("x/y:1.2.4", applied=MERGE, ready=0)) == ["Deployment media/app is not up on the new version"]
    assert wrong(seen("x/y:1.2.4", applied=MERGE, flux="False")) == ["Flux Kustomization media/app is not ready"]
    good["media"]["deployments"][1]["ready"] = 0
    assert wrong(good) == ["Deployment media/other was up before and is not now"]
    assert wrong({"media": {}}) and wrong({})


def blamed(now, facts=None, before=None):
    return [str(w) for w in undo.blamed(wrong(now, facts, before))]


def with_ready(section, reason, status="False", name="app"):
    after = seen("x/y:1.2.4", applied=MERGE)
    after["media"][section][0]["ready"] = {"status": status, "reason": reason}
    return after


def test_only_a_failure_of_what_the_update_changed_is_blamed_on_it():
    assert blamed(seen("x/y:1.2.4", applied=MERGE, ready=0)) == ["Deployment media/app is not up on the new version"]
    for reason in ("UpgradeFailed", "RollbackSucceeded"):
        assert blamed(with_ready("helm_releases", reason)) == ["Helm release media/app is not ready"]
    waiting = with_ready("kustomizations", "HealthCheckFailed")
    waiting["media"]["deployments"][0].update(ready=0, available=0)
    assert blamed(waiting) == ["Deployment media/app is not up on the new version"]


@pytest.mark.parametrize("now", [
    seen("x/y:1.2.3", applied=BASE),                                                     # Flux is slow
    seen("x/y:1.2.3", applied=BASE, ready=0),                                            # the old version is down
    with_ready("kustomizations", "HealthCheckFailed"),                                   # of what, and at which commit?
    *(with_ready("kustomizations", r) for r in ("DependencyNotReady", "ArtifactFailed", "ReconciliationFailed", "Progressing", None)),
    *(with_ready("helm_releases", r) for r in ("ArtifactFailed", "SourceNotReady", "DependencyNotReady", None)),
    {}, {"media": {}}, {"media": {**seen("x/y:1.2.4", applied=MERGE)["media"], "deployments": None}},  # nobody could look
])
def test_a_flux_that_cannot_work_or_a_cluster_nobody_can_read_is_not(now):
    assert wrong(now) and blamed(now) == []


def test_nothing_is_blamed_on_the_update_while_something_else_broke_too():
    crash = seen("x/y:1.2.4", applied=MERGE, ready=0)
    assert blamed(crash)
    crash["media"]["deployments"][1]["ready"] = 0
    assert blamed(crash) == [], "another app went down as well"
    for reason in ("DependencyNotReady", "ArtifactFailed"):
        after = with_ready("kustomizations", reason)
        after["media"]["deployments"][0].update(ready=0, available=0)
        assert blamed(after) == [], reason
    after = with_ready("helm_releases", "UpgradeFailed")
    after["media"]["kustomizations"][0]["applied"] = f"main@sha1:{BASE}"
    assert blamed(after) == [], "Helm failed before Flux applied the merge"
    after = seen("x/y:1.2.4", applied=MERGE, ready=0)
    del after["media"]["deployments"][1]
    assert blamed(after) == [], "another app is gone"
    assert blamed(after, found(config=["removes Deployment media/other"])), "this update removes it"
    del (fine := seen("x/y:1.2.4", applied=MERGE))["media"]["deployments"][1]
    assert wrong(fine) == [], "somebody removed another app on purpose"
    before, after = seen(), seen("x/y:1.2.4", applied=MERGE, ready=0)
    before["media"]["helm_releases"].append({"name": "other", "ready": {"status": "True"}})
    after["media"]["helm_releases"].append({"name": "other", "ready": {"status": "False", "reason": "UpgradeFailed"}})
    assert blamed(after, before=before) == []


DB = "Cluster/media/db"


def test_a_database_is_healthy_once_its_instances_run_the_new_image():
    def now(**row):
        after = seen("x/y:1.2.3", applied=MERGE)
        after["media"]["postgres"] = [{"name": "db", "ready": {"status": "True"}, "settled": True, "instances": 2, "ready_instances": 2,
                                       "image": "pg:16.9", **row}]
        return wrong(after, found(expected={DB: images}))
    images = []
    assert now() == [], "the operator picks the image"
    images = ["pg:16.9"]
    assert now() == []
    assert now(image="pg:16.8") == ["database media/db does not have the new version yet"]
    assert now(settled=False) == now(ready_instances=1) == now(ready={"status": "False"}) == ["database media/db is not ready"]


@pytest.mark.parametrize("rows, what", [([], "gone"), ([{"name": "app", "source": turn.SOURCE, "suspended": True}], "suspended")])
def test_the_app_that_applies_the_update_must_stay(rows, what):
    after = seen("x/y:1.2.4", applied=MERGE)
    after["media"]["kustomizations"] = rows
    assert wrong(after) == [f"Flux Kustomization media/app, which applies this update, is {what}"]
    assert wrong(after, found(kustomizations=["media/other"])) == []


def test_what_is_broken_already_waits():
    def before(section, **row):
        rows = seen()
        rows["media"][section][0].update(row)
        return judged(before=rows)
    assert before("deployments", total=2)[0] == "retry", "an old rollout is stuck behind a ready pod"
    for section in ("kustomizations", "helm_releases"):
        assert before(section, ready={"status": "False"})[0] == before(section, suspended=True)[0] == "retry"
    rows = seen()
    rows["media"]["deployments"][0]["total"] = 2
    assert judged(facts=found(on_delete=[KEY]), before=rows)[0] == "merge"


def test_settings_alone_need_a_kustomization_in_sight():
    facts = found(expected={}, config=["ConfigMap x"], kinds={"media": ["ConfigMap"]})
    assert judged(facts=facts)[0] == "merge"
    hidden = seen()
    hidden["media"]["kustomizations"] = None
    assert judged(facts=facts, before=hidden)[0] == "question"
    assert judged(facts={**facts, "kustomizations": []})[0] == "question", "a shared component belongs to no single one"


def test_a_surge_cannot_be_watched():
    rows = seen()
    rows["media"]["deployments"][0]["surge"] = True
    assert judged(before=rows)[0] == "question"


def test_a_new_pod_that_crashes_behind_the_old_one_is_not_healthy():
    def now(**status):
        after = seen("x/y:1.2.4", applied=MERGE)
        after["media"]["deployments"][0].update(status)
        return wrong(after)
    assert now(total=2, available=1) == ["Deployment media/app is not up on the new version"]
    assert now(status_is_old=True) and now(available=0) and now(updated=0)
    assert now(total=1) == []


def test_the_app_that_applies_the_update_is_watched_where_it_lives():
    facts = found(kustomizations=["flux-system/app"])
    assert turn.watched(facts) == ["flux-system", "media"]
    rows = lambda ready, other: {**seen("x/y:1.2.4", applied=MERGE), "flux-system": {"kustomizations": [
        {"name": n, "source": turn.SOURCE, "ready": {"status": s}, "applied": f"x@sha1:{MERGE}"} for n, s in (("app", ready), ("other", other))]}}
    assert wrong(rows("True", "False"), facts, rows("True", "True")) == []
    assert wrong(rows("False", "True"), facts, rows("True", "True")) == ["Flux Kustomization flux-system/app is not ready"]


def test_what_was_broken_before_is_not_blamed_on_the_update():
    before, after = seen(flux="False"), seen("x/y:1.2.4", flux="False", applied=BASE)
    before["media"]["deployments"][1]["ready"] = after["media"]["deployments"][1]["ready"] = 0
    assert wrong(after, before=before) == []


def test_a_workload_that_waits_for_its_pods_to_be_deleted_counts_as_healthy():
    assert wrong(seen("x/y:1.2.3", applied=MERGE), facts=found(on_delete=[KEY])) == []


def test_the_watch_wants_health_to_last_and_gives_up_in_the_end(monkeypatch):
    def run(*looks):
        now, left = [0], list(looks)
        monkeypatch.setattr(turn, "look", lambda ask, facts: left.pop(0) if len(left) > 1 else left[0])
        result = turn.watch(None, found(), seen(), lambda c: c == MERGE, lambda: now[0], lambda s: now.__setitem__(0, now[0] + s))
        return result, now[0]

    good, bad = seen("x/y:1.2.4", applied=MERGE), seen("x/y:1.2.4", applied=MERGE, ready=0)
    assert run(good) == ([], turn.SETTLE)
    assert run(good, good, bad, good) == ([], turn.SETTLE + 3 * turn.POLL)
    result, took = run(bad)
    assert result == ["Deployment media/app is not up on the new version"] and took >= turn.WATCH


def test_look_keeps_only_what_it_could_read():
    def ask(question, params):
        if question == "workloads":
            raise agent.Refused("the cluster service says: there is no read access to this namespace")
        return {"asked_at": "x", "kustomizations": [{"name": "app"}], "helm_releases": "not readable: x"}
    assert turn.look(ask, found()) == {"media": {"kustomizations": [{"name": "app"}], "helm_releases": None}}
    assert turn.look(ask, found(reaches_cluster=False)) == {}


def test_an_outage_is_not_a_closed_namespace(monkeypatch):
    def down(question, params):
        raise agent.Refused("the cluster could not be read")
    with pytest.raises(turn.Outage):
        turn.look(down, found())
    for why in ("did not answer", "answered 503", "answered 429"):
        with pytest.raises(turn.Outage):
            turn.look(lambda *a: {"kustomizations": f"not readable: Kubernetes {why}"}, found())
    assert turn.look(lambda *a: {"kustomizations": "not readable: Kubernetes answered 403"}, found()) == {"media": {"kustomizations": None}}
    now = [0]
    result = turn.watch(down, found(), seen(), lambda c: True, lambda: now[0], lambda s: now.__setitem__(0, now[0] + s))
    assert "could not be asked" in result[0]


def test_only_a_commit_that_contains_the_merge_counts():
    class Compare:
        def get(self, path):
            if path.endswith("e" * 40):
                raise GitHubError(404, path)
            return {"status": "ahead" if path.endswith("1" * 40) else "behind"}
    contains = turn.includes(Compare(), MERGE)
    assert contains(MERGE) and contains("1" * 40) and not contains("2" * 40) and not contains("e" * 40)


# report

def reported(tmp_path, monkeypatch, *args, gh=None):
    gh = gh or GH(pull(), runs=[])
    monkeypatch.setattr(turn, "GitHub", lambda *a: gh)
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    turn.main(["report", "--pr", "7", "--dir", str(tmp_path), *args])
    return [body for path, body in gh.writes if path == "issues"]


def test_an_unhealthy_app_pauses_the_queue_and_so_does_not_knowing(tmp_path, monkeypatch):
    merged = ("--merge", MERGE)
    assert reported(tmp_path, monkeypatch, *merged)[0]["labels"] == [turn.PAUSED], "no result"
    (tmp_path / "watch.json").write_text('{"wrong": ["Deployment media/app is not up"], "own": []}')
    issue, = reported(tmp_path, monkeypatch, *merged)
    assert issue["assignees"] == ["o"] and "media/app is not up" in issue["body"]
    (tmp_path / "watch.json").write_text("{")
    assert reported(tmp_path, monkeypatch, *merged)
    (tmp_path / "watch.json").write_text('{"wrong": [], "own": []}')
    assert reported(tmp_path, monkeypatch, *merged) == []


def test_an_update_taken_back_tells_the_owner_and_only_a_second_one_pauses(tmp_path, monkeypatch):
    def told(settled='{"wrong": []}', issues=(), back='{"number": 9, "merge": "x", "why": ""}', wrong='["Deployment media/app is not up"]', *args):
        for name, text in (("watch", f'{{"wrong": {wrong}, "own": []}}'), ("undo", back), ("settle", settled)):
            (tmp_path / f"{name}.json").write_text(text)
        return reported(tmp_path, monkeypatch, "--merge", MERGE, *args, gh=GH(pull(), issues=issues))[0]
    fine = told()
    assert fine["labels"] == [turn.UNDONE] and "#9" in fine["body"] and "media/app is not up" in fine["body"] and fine["assignees"] == ["o"]
    long_ago, today = {"created_at": "2020-01-01T00:00:00Z"}, {"created_at": "2999-01-01T00:00:00Z"}
    assert told(issues=[long_ago])["labels"] == [turn.UNDONE]
    assert told(issues=[today])["labels"] == [turn.UNDONE, turn.PAUSED]
    still = told(settled='{"wrong": ["Deployment media/app is not there"]}')
    assert still["labels"] == [turn.PAUSED] and "still not healthy" in still["body"] and "is not there" in still["body"]
    assert told(settled="")["labels"] == [turn.PAUSED], "nobody knows whether it helped"
    refused = told(back='{"number": null, "merge": null, "why": "it may have changed stored data"}')
    assert refused["labels"] == [turn.PAUSED] and "It was not taken back: it may have changed stored data" in refused["body"]
    assert "Revert button" in refused["body"] and "the step that decides about it broke" in told(back="")["body"]


def test_an_undo_the_owner_asked_for_pauses_nothing_when_it_is_refused(tmp_path, monkeypatch):
    (tmp_path / "undo.json").write_text('{"number": null, "merge": null, "why": "x"}')
    assert reported(tmp_path, monkeypatch, "--merge", "", "--asked") == []
    (tmp_path / "undo.json").write_text('{"number": 9, "merge": "x", "why": ""}')
    (tmp_path / "settle.json").write_text('{"wrong": []}')
    assert "because you asked" in reported(tmp_path, monkeypatch, "--merge", "", "--asked")[0]["body"]


def test_a_broken_release_pauses_only_when_something_merged_or_still_can(tmp_path, monkeypatch):
    green = {"id": 1, "name": turn.publish.CHECK_NAME, "app": {"id": POLICY["steward_app_id"]}, "conclusion": "success",
             "output": {"title": queue_record.RELEASED}}
    broke = lambda gh: reported(tmp_path, monkeypatch, "--merge", "", gh=gh)
    assert broke(GH(pull(), runs=[])) == []
    assert "The queue merged #7" in broke(GH(pull(merged=True)))[0]["body"]
    assert "before GitHub merged it" in broke(GH(pull(), runs=[green]))[0]["body"]
    green["output"]["title"] = queue_record.APPROVED
    assert "before GitHub merged it" in broke(GH(pull(), runs=[green]))[0]["body"]


# facts

def test_facts_come_from_the_merge_and_both_renders(tmp_path):
    repo, renders = tmp_path / "repo", tmp_path / "renders"
    renders.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x@example.com", "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True)
    (repo / PATH).parent.mkdir(parents=True)
    git("init", "-q", "-b", "main")
    for tag in ("1.2.3", "1.2.4"):
        (repo / PATH).write_text(f"tag: {tag}\n")
        git("add", ".")
        git("commit", "-qm", tag)
        doc = lambda name: {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": "media"},
                            "spec": {"template": {"spec": {"containers": [{"name": "a", "image": f"x/y:{tag}"}]}}}}
        side = "base" if tag == "1.2.3" else "pull"
        (renders / f"flate-{side}-all.json").write_text(json.dumps([doc("app")] + ([doc("old")] if side == "base" else [])))
        (renders / f"flate-{side}-all.log").write_text("\nexit 0\n")
    result = turn.gather(repo, repo, renders, NOW)
    assert undo.earlier(result)["expected"] == {KEY: ["x/y:1.2.3"], "Deployment/media/old": ["x/y:1.2.3"]}, "what it removed must come back"
    assert result["expected"] == {KEY: ["x/y:1.2.4"]} and result["namespaces"] == ["media"] and result["step"] == "patch"
    (renders / "flate-pull-all.log").write_text("\nexit 1\n")
    assert turn.gather(repo, repo, renders, NOW)["rendered"] is False


def test_the_owner_of_a_file_is_the_kustomization_with_the_deepest_path():
    flux = lambda name, path: {"apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization",
                               "metadata": {"name": name, "namespace": "flux-system"}, "spec": {"path": path}}
    cluster = turn.facts.Cluster([flux("cluster-apps", "./kubernetes/apps"), flux("app", "./kubernetes/apps/media/app/app"), flux("ap", "./kubernetes/apps/media/ap")])
    assert cluster.owners([PATH]) == ["flux-system/app"]
    assert cluster.owners(["kubernetes/apps/media/app/ks.yaml", "README.md"]) == ["flux-system/cluster-apps"]


# The workflow

def test_each_job_holds_only_what_it_needs():
    jobs = WORKFLOW["jobs"]
    assert WORKFLOW["permissions"] == {} and WORKFLOW["concurrency"]["cancel-in-progress"] is False
    writes = {name: {k for k, v in job["permissions"].items() if v == "write"} for name, job in jobs.items()}
    assert writes == {"pick": set(), "render": set(), "agent": set(), "watch": set(), "release": {"pull-requests", "issues"}, "undo": set(), "settle": set(), "report": {"issues"}}
    secrets = {name: {w for w in ("STEWARD_APP_PRIVATE_KEY", "MERGE_STEWARD_LLM_KEY", "BOT_APP_PRIVATE_KEY") if w in yaml.safe_dump(job)} for name, job in jobs.items()}
    assert secrets == {"pick": set(), "render": set(), "agent": {"MERGE_STEWARD_LLM_KEY"}, "watch": set(),
                       "release": {"STEWARD_APP_PRIVATE_KEY"}, "undo": {"BOT_APP_PRIVATE_KEY"}, "settle": set(), "report": set()}
    token = next(s for s in jobs["undo"]["steps"] if "create-github-app-token" in s.get("uses", ""))["with"]
    assert {k: v for k, v in token.items() if k.startswith("permission-")} == {"permission-contents": "write", "permission-pull-requests": "write"}
    assert not {"owner", "repositories"} & set(token), "only this repository"
    assert jobs["undo"]["runs-on"] == "ubuntu-latest", "never on the runner that hosts the AI"
    assert jobs["agent"]["environment"] == "merge-steward-review" and jobs["release"]["environment"] == "merge-steward"
    for name, job in jobs.items():
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), name
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False, name


def test_a_broken_turn_is_noted_and_a_dry_run_reports_nothing():
    jobs = WORKFLOW["jobs"]
    assert jobs["release"]["needs"] == ["pick", "render", "agent"] and jobs["release"]["if"].startswith("!cancelled()")
    assert "!(github.event_name == 'workflow_dispatch' && inputs.dry_run)" in jobs["report"]["if"]


def test_the_facts_never_pass_through_the_runner_of_the_ai():
    for name in ("release", "watch"):
        steps = WORKFLOW["jobs"][name]["steps"]
        assert [s["with"]["name"] for s in steps if "download-artifact" in s.get("uses", "")] == ["queue-render", "queue-decision"]
        assert any("--facts" in s.get("run", "") for s in steps)


def test_an_undo_follows_a_failed_watch_or_the_owners_request():
    jobs = WORKFLOW["jobs"]
    assert "needs.watch.outputs.healthy == 'false'" in jobs["undo"]["if"] and "github.ref_name ==" in jobs["undo"]["if"]
    assert "!inputs.undo_run" in jobs["pick"]["if"], "it is no turn"
    assert jobs["settle"]["if"] == "!cancelled() && needs.undo.outputs.merge != ''"
    for name in ("undo", "settle"):
        for step in jobs[name]["steps"]:
            if step.get("with", {}).get("name") in ("queue-render", "queue-decision") and "download" in step["uses"]:
                assert step["with"]["run-id"] == "${{ inputs.undo_run || github.run_id }}"


def test_the_queue_is_off_until_switched_on_and_by_hand_a_dry_run():
    assert "vars.MERGE_STEWARD_QUEUE == 'true'" in WORKFLOW["jobs"]["pick"]["if"]
    assert WORKFLOW[True]["workflow_dispatch"]["inputs"]["dry_run"]["default"] is True
    assert queue_record.remembered(GH(pull(), comments=[note("merged")]), 7, POLICY)[1]["outcome"] == "merged"
    assert turn.ready_checks(GH(pull()), pull(), POLICY)[0].verdict == PASS
