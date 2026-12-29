"""The merge queue: one dependency update at a time, from "every check is green" to "the app is healthy".

    pick      choose the next open Renovate PR                              (GitHub, read)
    facts     what the update changes, from both renders                    (no network, no secrets)
    baseline  how the apps it touches look before the merge                 (cluster questions)
    release   check the AI's decision against the rules and let GitHub merge (the steward app)
    watch     wait until Flux applied the merge and the apps are healthy     (cluster questions)
    undo      take the update back when what it changed does not come up      (undo.py; the bot app)
    settle    watch again, now for the old version                           (cluster questions)
    report    tell the owner, and pause the queue unless all is well again   (GitHub, issues)

The AI (agent.py) only ever gives an opinion. release is code: it re-reads the PR, and what the AI
says cannot get an update past the owner's list, a failing check, a change Kubernetes refuses, a
one-way change of stored data, or an app nobody can watch. Letting an update through means one
thing: the merge-steward check on that commit turns green, and GitHub's auto-merge does the rest.

The owner's approval, by label or by an approving review, gets an update past all of that and to the
front of the line. It still waits for its turn, is watched, and is taken back when it does not come up.

One run of merge-steward-queue.yaml is one turn, and runs never overlap, so a broken app always
points at one merge. While the pause issue is open, nothing is picked.
"""

import argparse
import base64
import json
import os
import re
import sys
import time
from pathlib import Path

import agent
import checks
import classify
import facts
import fold
import lanes
import publish
import review
import steward
import undo
from classify import HOLD, NEEDS, PASS, Stage
from ghapi import GitHub, GitHubError, SplitGitHub
from queue_record import APPROVED, MARKER, RELEASED, RETRY_HOURS, answered, remembered, stamp
from undo import Elsewhere, Own

HERE = Path(__file__).resolve().parent
PAUSED = "steward/paused"      # on the issue that stops the queue
QUESTION = "steward/question"  # on a PR that waits for the owner
UNDONE = "steward/undone"      # on the issue that tells the owner an update was taken back
MERGE_WAIT = 300               # seconds GitHub may take to merge once the check is green
WATCH, SETTLE, POLL = 1500, 180, 30  # seconds: all of the watch, how long health must last, between looks
MAX_NAMESPACES = 12
# The Flux source that follows main of this repository. Other sources never apply a merge made here.
SOURCE = "GitRepository/flux-system/flux-system"
_APPLIED = re.compile(r"@sha1:([0-9a-f]{40})$")
NO_ACCESS = "there is no read access"  # what the evidence service says about a closed namespace
_NO_ANSWER = re.compile(r"did not answer|is not available|answered (?:429|5\d\d)")
ERRORS = (GitHubError, OSError, ValueError)  # one failed call to GitHub
# Why Flux says a Helm release is not ready when its upgrade failed.
FAILED = {"UpgradeFailed", "RollbackSucceeded", "RollbackFailed", "TestFailed"}
# Why something is not ready while Flux waits for it to come up. Any other reason, such as a source
# or a dependency that is not ready, has another cause than this update.
WAITS = {"HealthCheckFailed", "Progressing", "ProgressingWithRetry"}
KINDS = {"Deployment": "deployments", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets"}


def output(**values):
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def settled(record, pr, files, now):
    """True when an earlier turn already answered for this change. A rebase does not reopen it."""
    if not record:
        return False
    if record["outcome"] == "retry":
        # As text: both are UTC in one fixed format.
        return record["at"] > stamp(now - RETRY_HOURS * 3600)
    return answered(record, pr["head"]["sha"], steward.diff_fingerprint(pr, files))


# the owner's approval

_REVIEWS = """query($owner: String!, $name: String!, $after: String) { repository(owner: $owner, name: $name) {
  pullRequests(states: OPEN, first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { number latestOpinionatedReviews(last: 20, writersOnly: true) {
    nodes { state submittedAt author { __typename login } commit { oid } } } } } } }"""


def reviews(gh):
    """{number: [(login, commit, when)]}: who approves which commit now, for every open PR."""
    owner, name = gh.repo.split("/")
    found, after = {}, None
    while True:
        page = gh.graphql(_REVIEWS, owner=owner, name=name, after=after)["repository"]["pullRequests"]
        for pr in page["nodes"]:
            found[pr["number"]] = [(r["author"]["login"], (r.get("commit") or {}).get("oid"), r["submittedAt"]) for r in pr["latestOpinionatedReviews"]["nodes"]
                                   if r["state"] == "APPROVED" and (r.get("author") or {}).get("__typename") == "User"]
        if not page["pageInfo"]["hasNextPage"]:
            return found
        after = page["pageInfo"]["endCursor"]


def reviewed(gh, pr, given):
    """(login, when) of the newest approving review of this very commit by an admin, or None."""
    for login, commit, when in sorted(given.get(pr["number"], []), key=lambda review: review[2], reverse=True):
        if commit == pr["head"]["sha"] and not publish.labeller_problem(gh, login):
            return login, when
    return None


def labelled(gh, pr, files, policy):
    """(login, when) of the approval by label that steward.py checked and recorded for this change, or None."""
    number, label = pr["number"], policy["override_label"]
    if label not in {each["name"] for each in pr["labels"]}:
        return None
    login = steward.check_override(gh, pr, files, publish.find_comments(gh, number, policy)[0], policy, None, dry_run=True)[0]
    return (login, publish.newest_label_event(gh, number, label)["created_at"]) if login else None


def approved(gh, pr, files, policy, given):
    """(login, when) of the newest approval of this change by the owner, or None."""
    return max(filter(None, (labelled(gh, pr, files, policy), reviewed(gh, pr, given))), key=lambda yes: yes[1], default=None)


def owned(gh, files, policy):
    """The first changed file GitHub only lets in with the owner's review, or None. A label does not count there."""
    raw = gh.get(f"contents/.github/CODEOWNERS?ref={policy['base_branch']}")
    lines = [line.split() for line in base64.b64decode(raw["content"]).decode().splitlines() if line.strip() and not line.startswith("#")]
    paths = [path.lstrip("/") for path, *_ in lines]  # each one a file, or a directory with a / at its end; a test keeps it so
    changed = [name for f in files for name in (f["filename"], f.get("previous_filename")) if name]
    return next((name for name in changed for path in paths if name == path or (path.endswith("/") and name.startswith(path))), None)


# pick

def _size(pr):
    names = {label["name"] for label in pr["labels"]}
    return next((i for i, step in enumerate(facts.STEPS) if f"update/{step}" in names), len(facts.STEPS))


def ready_checks(gh, pr, policy):
    """(stage, what still runs) for this head: PASS only when everything but the steward itself is green."""
    sha = pr["head"]["sha"]
    runs = gh.paginate(f"commits/{sha}/check-runs?filter=latest", key="check_runs")
    statuses = gh.paginate(f"commits/{sha}/status", key="statuses")
    return checks.evaluate(runs, statuses, policy)


def mergeable(gh, number, sleep):
    """The PR once GitHub knows whether it conflicts with main. After every merge it works that out anew."""
    for left in reversed(range(5)):
        pr = gh.get(f"pulls/{number}")
        if pr.get("mergeable") is not None or not left:
            return pr
        sleep(3)


def pick(gh, policy, rules, now, only=None, sleep=time.sleep):
    """(PR, reason). The PR is None when there is nothing to do."""
    if [i for i in gh.paginate(f"issues?state=open&labels={PAUSED}") if not i.get("pull_request")]:
        return None, "the queue is paused by an open issue"
    waiting = [pr for pr in gh.paginate("pulls?state=open")
               if review.mode(pr, policy) == review.VERDICT and pr.get("auto_merge") and not pr.get("draft")
               and only in (None, pr["number"])]
    given = reviews(gh) if waiting else {}
    # Who may have the owner's approval; it is checked below, once the PR is read in full.
    claims = {pr["number"] for pr in waiting if policy["override_label"] in {label["name"] for label in pr["labels"]}
              or any(commit == pr["head"]["sha"] for _, commit, _ in given.get(pr["number"], []))}
    waiting.sort(key=lambda pr: (_size(pr), pr["number"]))
    # First what the owner approved, then everybody in turn.
    for listed, first in [(pr, True) for pr in waiting if pr["number"] in claims] + [(pr, False) for pr in waiting]:
        number = listed["number"]
        record = None if only else remembered(gh, number, policy)[1]
        if number not in claims and record and record["head"] == listed["head"]["sha"] and record["outcome"] != "retry":
            continue
        pr, files = mergeable(gh, number, sleep), gh.paginate(f"pulls/{number}/files")
        yes = approved(gh, pr, files, policy, given) if number in claims else None
        if first and not yes:
            continue
        if settled(record, pr, files, now) and not (yes and yes[1] > record["at"]):  # an approval reopens an older answer
            continue
        if not yes and lanes.owner_reason(lanes.diff_facts(files), classify.parse_packages(pr.get("body")), rules):
            continue
        if pr.get("mergeable") is not True:
            continue
        stage, running = ready_checks(gh, pr, policy)
        if running if yes else stage.verdict != PASS:
            continue
        return pr, f"approved by {yes[0]}" if yes else "next in line"
    return None, f"none of {len(waiting)} updates is ready for a turn"


# facts

def gather(base, pull, renders, now):
    """Every fact about the merge in pull (HEAD, with the base as its first parent)."""
    files = facts.changed_files(pull, "HEAD^1", "HEAD")
    history = facts.History(facts.read_log(base), lanes.load()["bots"])
    before = after = None
    unused = ()
    try:
        logs = [facts.read_render_log(Path(renders, f"flate-{side}-all.log").read_text()) for side in ("base", "pull")]
        (failed_before, unused_before), (failed_after, unused_after) = logs
        names = " ".join(f["filename"] for f in files)
        # An app that fails to render the same way on both sides hides nothing, unless this update touches it.
        if failed_before == failed_after and not any(f.split("/")[1] in names for f in failed_after):
            before, after = (json.loads(Path(renders, f"flate-{side}-all.json").read_text()) for side in ("base", "pull"))
            unused = unused_after - unused_before
    except (OSError, ValueError):
        before = after = None
    return facts.gather(files, history, now, before, after, unused)


# baseline and watch

class Outage(Exception):
    """The cluster could not be asked. That says nothing about the apps."""


def watched(found):
    """The namespaces to look at: where Flux applies the update, where objects change, and the directory it is in."""
    if not found.get("reaches_cluster"):
        return []
    named = {m.group(1) for f in found["files"] if (m := re.match(r"kubernetes/apps/([a-z0-9-]+)/", f))}
    owners = sorted({owner.split("/")[0] for owner in found["kustomizations"]})
    return list(dict.fromkeys(owners + sorted(set(found["namespaces"]) | named)))[:MAX_NAMESPACES]


def look(ask, found):
    """{namespace: {section: rows, or None when it may not be read}}. Raises Outage when nobody answers."""
    seen = {}
    for namespace in watched(found):
        seen[namespace] = {}
        for question in ("releases", "workloads", *(["data"] if any(k.startswith(f"Cluster/{namespace}/") for k in found["expected"]) else [])):
            try:
                answer = ask(question, {"namespace": namespace})
            except agent.Refused as err:
                if NO_ACCESS not in str(err):
                    raise Outage(str(err)) from None
                answer = {}
            for section in ("kustomizations", "helm_releases", *KINDS.values(), "postgres"):
                if isinstance(answer.get(section), str) and _NO_ANSWER.search(answer[section]):
                    raise Outage(f"{namespace}: {section} {answer[section]}")
                if section in answer:
                    seen[namespace][section] = answer[section] if isinstance(answer[section], list) else None
    return seen


def _by_name(sections, section):
    return {row["name"]: row for row in (sections or {}).get(section) or [] if row.get("name")}


def _is_ready(row):
    return (row.get("ready") or {}).get("status") == "True"


def _is_up(row):
    return (row.get("ready") or 0) >= (row.get("desired") or 0)


def _is_settled(row):
    """For a CNPG cluster."""
    return _is_ready(row) and row.get("settled") is True and (row.get("ready_instances") or 0) >= (row.get("instances") or 1)


def _is_rolled_out(row):
    """What kubectl rollout status waits for. While a new pod crashes, the old one still counts as ready."""
    desired, updated = row.get("desired") or 0, row.get("updated") or 0
    return not row.get("status_is_old") and updated >= desired and (row.get("available") or 0) >= desired and (row.get("total") or 0) <= updated


def unwatchable(found, seen):
    """The workloads this update restarts and nobody here can see."""
    missing = []
    for key in found["expected"]:
        kind, namespace, name = key.split("/")
        row = _by_name(seen.get(namespace), KINDS.get(kind, "postgres")).get(name)
        if not row or row.get("surge"):
            missing.append(key)
    return missing


def visible(found, before):
    """The facts without the workloads nobody can watch. Only an update the owner approved gets here with one."""
    def seen(key):
        kind, namespace, name = key.split("/")
        section = KINDS.get(kind, "postgres")
        rows = _by_name(before.get(namespace), section)
        return (before.get(namespace) or {}).get(section) is not None and not (rows.get(name) or {}).get("surge")
    return found | {"expected": {key: images for key, images in found["expected"].items() if seen(key)}}


def problems(found, before, now, contains):
    """What is wrong now and was not before. contains(commit) says whether it includes the merge.

    A failure of the new version is an Own. An Elsewhere has another cause: something else, or a
    Flux that has not applied the merge. The rest can be either and proves nothing.
    """
    wrong, folders = [], _folders(found)
    for namespace, was in before.items():
        sections = now.get(namespace) or {}
        for section, title in (("kustomizations", "Flux Kustomization"), ("helm_releases", "Helm release")):
            if was.get(section) and sections.get(section) is None:
                wrong.append(Elsewhere(f"{namespace}: the {title}s cannot be read"))
                continue
            rows = _by_name(sections, section)
            for name, old in _by_name(was, section).items():
                if namespace == "flux-system" and f"{namespace}/{name}" not in found["kustomizations"]:
                    continue  # apps of every namespace are listed there
                row = rows.get(name) or {}
                if not _is_ready(old):
                    continue
                if row.get("suspended") or not row:
                    if section == "kustomizations" and f"{namespace}/{name}" in found["kustomizations"] and not old.get("suspended"):
                        wrong.append(f"{title} {namespace}/{name}, which applies this update, is {'suspended' if row else 'gone'}")
                    continue
                applied = _APPLIED.search(row.get("applied") or "")
                if not _is_ready(row):
                    mine = f"{namespace}/{name}" in found["kustomizations"] if section == "kustomizations" else name in folders
                    reason = (row.get("ready") or {}).get("reason")
                    sort = Elsewhere if not mine else Own if section == "helm_releases" and reason in FAILED else str if reason in WAITS else Elsewhere
                    wrong.append(sort(f"{title} {namespace}/{name} is not ready"))
                elif old.get("source") == SOURCE and not (applied and contains(applied.group(1))):
                    wrong.append(Elsewhere(f"{title} {namespace}/{name} has not applied the merge"))
        for kind, section in KINDS.items():
            if was.get(section) and sections.get(section) is None:
                wrong.append(Elsewhere(f"{namespace}: the {section} cannot be read"))
                continue
            rows = _by_name(sections, section)
            for name, old in _by_name(was, section).items():
                if f"{kind}/{namespace}/{name}" not in found["expected"] and _is_up(old) and name in rows and not _is_up(rows[name]):
                    wrong.append(Elsewhere(f"{kind} {namespace}/{name} was up before and is not now"))
    for key, images in found["expected"].items():
        kind, namespace, name = key.split("/")
        section = KINDS.get(kind, "postgres")
        row = _by_name(now.get(namespace), section).get(name)
        if (now.get(namespace) or {}).get(section) is None:
            wrong.append(Elsewhere(f"{kind} {namespace}/{name} cannot be read"))
        elif row is None:
            wrong.append(f"{kind} {namespace}/{name} is not there")
        elif kind == "Cluster":
            if images and row.get("image") not in images:  # none when the operator picks it
                wrong.append(f"database {namespace}/{name} does not have the new version yet")
            elif not _is_settled(row):
                wrong.append(f"database {namespace}/{name} is not ready")
        elif key in found["on_delete"]:
            if not _is_up(row):
                wrong.append(f"{kind} {namespace}/{name} is not up")
        elif row.get("images") != images:
            wrong.append(f"{kind} {namespace}/{name} does not have the new version yet")
        elif not _is_rolled_out(row):
            wrong.append(Own(f"{kind} {namespace}/{name} is not up on the new version"))
    return wrong + (_vanished(found, before, now) if undo.blamed(wrong) else [])


def _vanished(found, before, now):
    """Other workloads that were up and are gone. Somebody may have removed one, so alone it is no problem."""
    return [Elsewhere(f"{kind} {namespace}/{name} was there before and is not now")
            for namespace, was in before.items() for kind, section in KINDS.items() for name, old in _by_name(was, section).items()
            if _is_up(old) and name not in _by_name(now.get(namespace), section) and f"{kind}/{namespace}/{name}" not in found["expected"]
            and f"removes {kind} {namespace}/{name}" not in found["config"]]


def _folders(found):
    """A Helm release is this update's when it is named after a directory the update changes."""
    return {part for file in found["files"] for part in file.split("/")[:-1]}


def unhealthy_before(found, seen):
    """What this update touches and is broken already. A merge on top would hide why."""
    down = []
    for owner in found["kustomizations"]:
        namespace, name = owner.split("/")
        row = _by_name(seen.get(namespace), "kustomizations").get(name)
        if row and (row.get("suspended") or not _is_ready(row)):
            down.append(f"Flux Kustomization {owner}")
    folders = _folders(found)
    for namespace, sections in seen.items():
        down += [f"Helm release {namespace}/{name}" for name, row in _by_name(sections, "helm_releases").items()
                 if name in folders and (row.get("suspended") or not _is_ready(row))]
    for key in found["expected"]:
        kind, namespace, name = key.split("/")
        row = _by_name(seen.get(namespace), KINDS.get(kind, "postgres")).get(name)
        healthy = _is_settled if kind == "Cluster" else _is_up if key in found["on_delete"] else _is_rolled_out
        if row and not healthy(row):
            down.append(f"{kind} {namespace}/{name}")
    return down


def unseen(found, seen):
    """The namespaces where this update changes something that matters and nothing at all can be read.

    A new version of a scheduled job is no reason to ask: there is nothing to watch until it runs.
    """
    return [n for n in found["namespaces"] if (found["config"] or set(found["kinds"][n]) - {"CronJob"})
            and not any(rows is not None for rows in (seen.get(n) or {}).values())]


def unapplied(found, seen):
    """True when nothing would show whether Flux applied the update: only settings change, and its Kustomization is out of sight."""
    owners = [owner.split("/") for owner in found["kustomizations"]]
    in_sight = bool(owners) and all(name in _by_name(seen.get(namespace), "kustomizations") for namespace, name in owners)
    return bool(found["config"]) and not found["expected"] and not in_sight


def _area(path):
    """What a change can reach: one app's directory, or everything."""
    parts = path.split("/")
    return "/".join(parts[:4]) if parts[:2] == ["kubernetes", "apps"] and len(parts) > 4 else "kubernetes" if parts[0] == "kubernetes" else path


def drifted(gh, base, branch, files):
    """True when main changed since the render in a way that could change what this update does."""
    moved = gh.get(f"compare/{base}...{branch}")
    if moved.get("status") == "identical":
        return False
    changed = moved.get("files") or []
    areas, mine = {_area(f["filename"]) for f in changed}, {_area(path) for path in lanes.diff_facts(files)["files"]}
    return moved.get("status") != "ahead" or len(changed) >= 300 or "kubernetes" in areas or bool(areas & mine)


def includes(gh, merge):
    """contains() for problems: does a commit Flux applied include this merge?"""
    known = {merge: True}

    def contains(commit):
        if commit not in known:
            try:
                if gh.get(f"compare/{merge}...{commit}").get("status") not in ("ahead", "identical"):
                    return False  # not yet; a later look asks again
            except GitHubError:
                return False
            known[commit] = True
        return True
    return contains


def watch(ask, found, before, contains, clock=time.monotonic, sleep=time.sleep):
    """[] once everything stayed healthy for SETTLE seconds, else what was still wrong at the end."""
    if not before:
        return []
    start, since = clock(), None
    while True:
        try:
            wrong = problems(found, before, look(ask, found), contains)
        except Outage as err:
            wrong = [f"the cluster could not be asked: {err}"]
        now = clock()
        since = None if wrong else (now if since is None else since)
        if since is not None and now - since >= SETTLE:
            return []
        if now - start >= WATCH:
            return wrong or ["it did not stay healthy long enough"]
        sleep(POLL)


# release

def judge(gh, pr, files, policy, rules, head, found, decision, seen):
    """(outcome, reason): merge, approved (merge, because the owner says so), owner, unsafe, question, retry (later) or again (at once, without a note).

    Every rule is read again here, from the PR as it is now.
    """
    sha, packages = pr["head"]["sha"], classify.parse_packages(pr.get("body"))
    if pr["state"] != "open" or not pr.get("auto_merge") or review.mode(pr, policy) != review.VERDICT:
        return "retry", "it is not an open Renovate update with auto-merge any more"
    if sha != head:
        return "again", "the pull request changed during its turn"
    if found.get("head_sha") != sha:
        return "retry", "its turn broke before it was rendered"
    given = reviews(gh)
    yes, locked = approved(gh, pr, files, policy, given), None if reviewed(gh, pr, given) else owned(gh, files, policy)
    if yes:
        return approved_turn(gh, pr, files, policy, found, seen, yes, locked)
    owner = lanes.owner_reason(lanes.diff_facts(files), packages, rules)
    lane, why = (lanes.OWNER, [owner]) if owner else lanes.choose(found, packages, [], rules)
    if lane == lanes.OWNER:
        return "owner", f"on the owner's list: {why[0]}"
    if lane == lanes.HOLD:
        return "unsafe", f"Kubernetes would refuse it: {why[0]}"
    if not found["rendered"]:
        return "question", "it could not be rendered, so nobody can say what the cluster would get"
    if not decision.get("available") or decision.get("head_sha") != sha:
        return "retry", f"the AI gave no decision: {decision.get('reason') or 'its turn broke'}"
    if decision.get("decision") == "unsafe":
        return "unsafe", decision["summary"]
    if decision.get("decision") == "ask_owner":
        return "question", decision["question"]
    if decision.get("decision") != "safe":
        return "retry", "the AI's answer cannot be read"
    if decision.get("migration") not in ("none", "reversible"):
        return "question", "The AI found it safe, but the new version changes stored data and the old version could not read it any more. Merge it?"
    if watched(found) and not seen:
        return "retry", "nobody could look at the apps before the merge"
    hidden = unwatchable(found, seen)
    if hidden:
        return "question", f"The AI found it safe, but this app cannot be watched after the merge: {', '.join(hidden[:3])}. Merge it?"
    blind = unseen(found, seen)
    if blind:
        return "question", f"The AI found it safe, but it changes something in {', '.join(blind[:3])}, where the queue cannot look. Merge it?"
    if unapplied(found, seen):
        return "question", "The AI found it safe, but it only changes settings and the queue cannot see whether Flux applies them. Merge it?"
    down = unhealthy_before(found, seen)
    if down:
        return "retry", f"not healthy before the update: {', '.join(down[:3])}"
    commits = gh.paginate(f"pulls/{pr['number']}/commits")
    for stage in (classify.identity(pr, commits, policy),
                  steward.commit_stage(gh, pr, files, policy, steward.head_age_minutes(commits, pr)), ready_checks(gh, pr, policy)[0]):
        if stage.verdict != PASS:
            return "retry", f"{stage.name}: {stage.reason}"
    if drifted(gh, found.get("base_sha"), pr["base"]["ref"], files):
        return "again", "main changed near this update after it was rendered"
    if locked:
        return "question", f"The AI found it safe, but it changes {locked}, and GitHub lets nothing in there without your review. Merge it?"
    return "merge", decision["summary"]


def approved_turn(gh, pr, files, policy, found, seen, yes, locked):
    """judge for an update the owner approved: only what GitHub or the watch needs still counts."""
    if locked:
        return "question", f"You approved it with the label, but it changes {locked}, and GitHub lets nothing in there without your review."
    if found["rendered"] and watched(found) and not seen:
        return "retry", "you approved it, but nobody could look at the apps before the merge"
    running = ready_checks(gh, pr, policy)[1]
    if running:
        return "retry", f"you approved it, but a check still runs: {', '.join(running[:3])}"
    if drifted(gh, found.get("base_sha"), pr["base"]["ref"], files):
        return "again", "main changed near this update after it was rendered"
    blind = not found["rendered"] or unwatchable(found, seen) or unseen(found, seen) or unapplied(found, seen)
    return "approved", f"Approved by {yes[0]}." + (" The queue cannot see everything it changes, so have a look at the app yourself." if blind else "")


HEAD = {"merged": "Merged by the queue", "owner": "Left to you", "unsafe": "Not merged: this would break something",
        "question": "One question for you", "retry": "Not merged yet"}


def comment(pr, files, outcome, reason, decision, now):
    """The turn comment. The model's text was scrubbed in agent.py and is cleaned again here."""
    fp = steward.diff_fingerprint(pr, files) or "-"
    lines = [f"{MARKER} head={pr['head']['sha']} fp={fp} at={stamp(now)} outcome={outcome} -->",
             f"### {HEAD[outcome]}", "", fold.clean(reason, 900), ""]
    if decision.get("available"):
        if decision["summary"] != reason:
            lines += [f"**What the AI found:** {fold.clean(decision['summary'], 900)}", ""]
        lines += [f"**If reverted:** {fold.clean(decision['revert'], 400)}", ""]
    if outcome == "merged" and os.environ.get("GITHUB_RUN_ID"):
        lines.append(f"To take it back later, run the workflow Merge Steward Queue with pr `{pr['number']}`, undo_run `{os.environ['GITHUB_RUN_ID']}` and no dry run.")
    if outcome in ("question", "unsafe", "owner"):
        lines.append("To merge it, approve this pull request (Files changed, Review changes, Approve). It then goes to the front of the line. "
                     "To skip it, close this pull request. A new version gets a new look.")
    elif outcome == "retry":
        lines.append(f"The queue tries again in {RETRY_HOURS} hours.")
    return "\n".join(lines)


def set_question(gh, number, current, wanted):
    if wanted and QUESTION not in current:
        ensure_label(gh, QUESTION, "d93f0b", "Merge steward: waits for an answer from the owner")
        gh.post(f"issues/{number}/labels", {"labels": [QUESTION]})
    elif not wanted and QUESTION in current:
        publish.remove_label(gh, number, QUESTION)


def ensure_label(gh, name, color, description):
    try:
        gh.post("labels", {"name": name, "color": color, "description": description})
    except GitHubError as err:
        if err.status != 422:  # 422: the label already exists
            raise


def _latest(gh, pr):
    """The PR as it is now, or as it was when GitHub does not answer."""
    try:
        return gh.get(f"pulls/{pr['number']}")
    except ERRORS:
        return pr


def _insist(call, sleep, attempts=5):
    for left in reversed(range(attempts)):
        try:
            return call()
        except ERRORS:
            if not left:
                raise
            sleep(15)


def release(gh, app_gh, number, policy, rules, head, found, decision, seen, dry_run, now=time.time, clock=time.monotonic, sleep=time.sleep):
    """Returns (outcome, merge commit or None)."""
    pr, files = gh.get(f"pulls/{number}"), gh.paginate(f"pulls/{number}/files")
    outcome, reason = judge(gh, pr, files, policy, rules, head, found, decision, seen)
    print(json.dumps({"pr": number, "outcome": outcome, "reason": fold.clean(reason, 300), "dry_run": dry_run}))
    if dry_run:
        return outcome, None
    merge, sha = None, pr["head"]["sha"]
    if outcome in ("merge", "approved"):
        stage, deadline = Stage("queue", PASS, APPROVED if outcome == "approved" else RELEASED), clock() + MERGE_WAIT
        try:
            publish.publish_check(app_gh, sha, PASS, stage.reason, fold.summary([stage], PASS, stage.reason) + f"\n\n{fold.clean(reason, 900)}")
        except ERRORS:
            deadline = clock()  # it may have arrived all the same
        while not (pr := _latest(gh, pr)).get("merged") and clock() < deadline and pr["head"]["sha"] == sha:
            sleep(10)
        if not pr.get("merged"):
            # Take the green check back, so nothing merges later while nobody watches. Then look once more.
            late = "GitHub did not merge it during its turn; a required check or review may be missing"
            _insist(lambda: publish.publish_check(app_gh, sha, NEEDS, late, fold.summary([Stage("queue", NEEDS, late)], NEEDS, late)), sleep)
            sleep(10)
            pr = _insist(lambda: gh.get(f"pulls/{number}"), sleep)
        if pr.get("merged"):
            outcome, merge = "merged", pr["merge_commit_sha"]
        else:
            outcome, reason = "retry" if pr["head"]["sha"] == sha else "again", late
    if outcome == "again":
        return outcome, None
    try:
        existing, _ = remembered(gh, number, policy)
        publish.upsert_comment(app_gh, number, existing, comment(pr, files, outcome, reason, decision, now()))
        set_question(gh, number, {label["name"] for label in pr["labels"]}, outcome == "question")
    except ERRORS as err:  # a merge must still be watched
        print(f"#{number}: the comment could not be written: {err}", file=sys.stderr)
    return outcome, merge


# report

def _open_issue(gh, title, body, labels):
    """An issue assigned to the owner, so that GitHub notifies them."""
    for name, color, text in ((PAUSED, "b60205", "Merge steward: the queue is stopped while this is open"),
                              (UNDONE, "fbca04", "Merge steward: an update was taken back")):
        if name in labels:
            ensure_label(gh, name, color, text)
    gh.post("issues", {"title": title, "body": "\n".join(body), "labels": labels, "assignees": [gh.repo.split("/")[0]]})


def report(gh, number, wrong, merged=True, back=None, left=None, now=time.time):
    """Tell the owner, and pause the queue unless the update was taken back and all is well again.

    back: what undo wrote, if it ran. left: what settle still found wrong, None when it did not finish.
    """
    listed = [f"- {fold.clean(w)}" for w in wrong[:20]]
    if merged and back and back.get("merge") and left == []:
        recent = [i for i in gh.paginate(f"issues?state=all&labels={UNDONE}&since={stamp(now() - 86400)}")
                  if not i.get("pull_request") and i["created_at"] >= stamp(now() - 86400)]
        body = [f"The queue merged #{number}, but it did not come up:" if wrong else f"#{number} was taken back because you asked for it.", "", *listed, "",
                f"It was taken back with #{back['number']}, and the old version is healthy again. Renovate leaves this version to you now; a newer one gets a new look.", ""]
        body.append("This is the second one within a day, so nothing else merges from the queue until this issue is closed." if recent else
                    "The queue goes on. There is nothing you have to do; close this issue when you have read it.")
        _open_issue(gh, f"Took back #{number}", body, [UNDONE, PAUSED] if recent else [UNDONE])
        return
    body = [f"The queue merged #{number} and the cluster did not look healthy afterwards:" if merged else
            f"The queue let #{number} through, but its turn broke before GitHub merged it. It can still merge, and nobody would watch it:", "", *listed, ""]
    if merged and back and back.get("merge"):
        body += [f"It was taken back with #{back['number']}, but the cluster is still not healthy:" if left else
                 f"It was taken back with #{back['number']}, but nobody could check whether that helped.", "", *(f"- {fold.clean(w)}" for w in (left or [])[:20]), ""]
    elif merged:
        why = (back or {}).get("why") or "the step that decides about it broke"
        body += [f"It was not taken back: {fold.clean(why, 300)}.", ""]
    body += ["Nothing else merges from the queue until this issue is closed.", ""]
    if not merged:
        body.append(f"Look at #{number}, then close this issue.")
    elif not (back or {}).get("merge"):
        body.append(f"To undo the update, use the Revert button on #{number}. Close this issue when the app is fine again.")
    else:
        body.append("Close this issue when the app is fine again.")
    _open_issue(gh, f"Merge queue paused after #{number}", body, [PAUSED])


def broken_turn(gh, number, policy):
    """After release broke: (did it merge, is there something the owner must know)."""
    pr = gh.get(f"pulls/{number}")
    if pr.get("merged"):
        return True, True
    newest = next(iter(steward.steward_runs(gh, pr["head"]["sha"], policy)), {})
    return False, pr["state"] == "open" and newest.get("conclusion") == "success" and (newest.get("output") or {}).get("title") in (RELEASED, APPROVED)


def _read(path, default):
    try:
        found = json.loads(Path(path).read_text())
        return found if isinstance(found, type(default)) else default
    except (OSError, ValueError, TypeError):
        return default


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("pick", "facts", "baseline", "release", "watch", "undo", "settle", "report"))
    parser.add_argument("--pr", type=int)
    parser.add_argument("--head", default="")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--merge", default="")
    parser.add_argument("--dir", type=Path, default=Path("."), help="where the steps of a turn keep their files")
    parser.add_argument("--facts", type=Path, help="facts.json, when it is not in --dir")
    parser.add_argument("--base", type=Path)
    parser.add_argument("--pull", type=Path)
    parser.add_argument("--renders", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--asked", action="store_true", help="undo: the owner asked for it")
    args = parser.parse_args(argv)
    policy, rules = classify.load_policy(HERE / "policy.yaml"), lanes.load()
    # From the render job itself, not by way of the runner that hosts the AI.
    found = _read(args.facts or args.dir / "facts.json", {})
    if args.step == "facts":
        found = gather(args.base, args.pull, args.renders, int(time.time())) | {"head_sha": args.head, "base_sha": args.base_sha}
        (args.dir / "facts.json").write_text(json.dumps(found))
        lane, why = lanes.choose(found, [], [], rules)
        print(json.dumps({"lane": lane, "why": why[:5], "restarts": found.get("restarts")}))
        return 0
    if args.step == "baseline":
        cluster = agent.Cluster(os.environ["EVIDENCE_URL"])
        for left in (2, 1, 0):
            try:
                seen = look(cluster, found) if found.get("rendered") else {}
                break
            except Outage as err:
                print(f"the cluster could not be asked: {err}")
                seen = {}  # release tries this update again later
                time.sleep(20 if left else 0)
        (args.dir / "baseline.json").write_text(json.dumps(seen))
        return 0
    gh = GitHub(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    if args.step == "pick":
        pr, why = pick(gh, policy, rules, time.time(), args.pr)
        print(f"{'#' + str(pr['number']) if pr else 'no turn'}: {why}")
        output(pr=pr["number"] if pr else "", head=pr["head"]["sha"] if pr else "")
    elif args.step == "release":
        app = None if args.dry_run else GitHub(os.environ["STEWARD_APP_TOKEN"], gh.repo)
        outcome, merge = release(SplitGitHub(gh, app), app, args.pr, policy, rules, args.head, found, _read(args.dir / "result.json", {}),
                                 _read(args.dir / "baseline.json", {}), args.dry_run)
        output(outcome=outcome, merge=merge or "")
    elif args.step == "watch":
        before = _read(args.dir / "baseline.json", {})
        wrong = watch(agent.Cluster(os.environ["EVIDENCE_URL"]), visible(found, before), before, includes(gh, args.merge))
        (args.dir / "watch.json").write_text(json.dumps({"wrong": wrong, "own": undo.blamed(wrong)}))
        output(healthy="false" if wrong else "true")
        print("healthy" if not wrong else "\n".join(wrong))
    elif args.step == "undo":
        update, wrong = gh.get(f"pulls/{args.pr}"), _read(args.dir / "watch.json", {})
        why = undo.refuse(gh, update, found, _read(args.dir / "result.json", {}), [Own(w) for w in wrong.get("own") or []], policy, args.asked)
        if not why and not args.asked and unhealthy_before(found, _read(args.dir / "baseline.json", {})):
            why = "the app was not healthy before the update either"
        if not why and (locked := owned(gh, gh.paginate(f"pulls/{args.pr}/files"), policy)):
            why = f"it changed {locked}, and GitHub lets nothing in there without your review"
        back = {"number": None, "merge": None, "why": why or ("a dry run" if args.dry_run else "")}
        if not why and not args.dry_run:
            back = undo.take_back(gh, GitHub(os.environ["BOT_TOKEN"], gh.repo), update)
        (args.dir / "undo.json").write_text(json.dumps(back))
        output(merge=back["merge"] or "")
        print(json.dumps(back))
    elif args.step == "settle":
        before = _read(args.dir / "baseline.json", {})
        left = watch(agent.Cluster(os.environ["EVIDENCE_URL"]), visible(undo.earlier(found), before), before, includes(gh, args.merge))
        (args.dir / "settle.json").write_text(json.dumps({"wrong": left}))
        print("healthy" if not left else "\n".join(left))
    else:
        # No result means a step broke, and then nobody knows.
        done, merged = args.merge and (args.dir / "watch.json").exists(), True
        wrong = _read(args.dir / "watch.json", {}).get("wrong", ["the result of the watch cannot be read"]) if done else ["the turn broke before the watch was done"]
        back = _read(args.dir / "undo.json", {})
        if args.asked:
            wrong = []
            if not back.get("merge"):  # nothing changed, so there is nothing to pause for
                print(f"::error::#{args.pr} was not taken back: {fold.clean(back.get('why') or 'the step broke', 300)}")
                return 1
        elif not args.merge:
            merged, tell = broken_turn(gh, args.pr, policy)
            wrong = wrong if tell else []
        if wrong or args.asked:
            report(gh, args.pr, wrong, merged, back, _read(args.dir / "settle.json", {}).get("wrong"))
        print("reported" if wrong or args.asked else "healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
