"""The merge queue: one dependency update at a time, from "every check is green" to "the app is healthy".

    pick      choose the next open Renovate PR                              (GitHub, read)
    facts     what the update changes, from both renders                    (no network, no secrets)
    baseline  how the apps it touches look before the merge                 (cluster questions)
    release   check the AI's decision against the rules and let GitHub merge (the steward app)
    watch     wait until Flux applied the merge and the apps are healthy     (cluster questions)
    report    pause the queue and tell the owner when they are not           (GitHub, issues)

The AI (agent.py) only ever gives an opinion. release is code: it re-reads the PR, and what the AI
says cannot get an update past the owner's list, a failing check, a change Kubernetes refuses, a
one-way change of stored data, or an app nobody can watch. Letting an update through means one
thing: the merge-steward check on that commit turns green, and GitHub's auto-merge does the rest.

One run of merge-steward-queue.yaml is one turn, and runs never overlap, so a broken app always
points at one merge. While the pause issue is open, nothing is picked.
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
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
from classify import HOLD, NEEDS, PASS, Stage
from ghapi import GitHub, GitHubError, SplitGitHub

HERE = Path(__file__).resolve().parent
PAUSED = "steward/paused"      # on the issue that stops the queue
QUESTION = "steward/question"  # on a PR that waits for the owner
MARKER = "<!-- merge-steward-turn"
_RECORD = re.compile(r"^<!-- merge-steward-turn head=(?P<head>[0-9a-f]{40}) fp=(?P<fp>[0-9a-f]{64}|-) "
                     r"at=(?P<at>[0-9TZ:-]{20}) outcome=(?P<outcome>merged|owner|unsafe|question|retry) -->$", re.MULTILINE)
RETRY_HOURS = 6
MERGE_WAIT = 300               # seconds GitHub may take to merge once the check is green
WATCH, SETTLE, POLL = 1500, 180, 30  # seconds: all of the watch, how long health must last, between looks
MAX_NAMESPACES = 12
# The Flux source that follows main of this repository. Other sources never apply a merge made here.
SOURCE = "GitRepository/flux-system/flux-system"
_APPLIED = re.compile(r"@sha1:([0-9a-f]{40})$")
KINDS = {"Deployment": "deployments", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets"}


def stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def output(**values):
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


# Memory: one comment per PR, written by the steward app

def remembered(gh, number, policy):
    """(comment, record) of the app's own turn comment, or (None, None)."""
    for comment in gh.paginate(f"issues/{number}/comments"):
        if comment["body"].startswith(MARKER) and (comment.get("performed_via_github_app") or {}).get("id") == policy["steward_app_id"]:
            found = _RECORD.match(comment["body"])
            return comment, found.groupdict() if found else None
    return None, None


def settled(record, pr, files, now):
    """True when an earlier turn already answered for this change. A rebase does not reopen it."""
    if not record:
        return False
    if record["outcome"] == "retry":
        # As text: both are UTC in one fixed format.
        return record["at"] > stamp(now - RETRY_HOURS * 3600)
    return record["head"] == pr["head"]["sha"] or record["fp"] == steward.diff_fingerprint(pr, files)


# pick

def _diff_facts(pr, files):
    return facts.gather(files, facts.History([], ()), 0) | {"files": steward_paths(files)}


def steward_paths(files):
    return [f["filename"] for f in files] + [f["previous_filename"] for f in files if f.get("previous_filename")]


def _size(pr):
    names = {label["name"] for label in pr["labels"]}
    return next((i for i, step in enumerate(facts.STEPS) if f"update/{step}" in names), len(facts.STEPS))


def ready_checks(gh, pr, policy):
    """The checks stage for this head: PASS only when everything but the steward itself is green."""
    sha = pr["head"]["sha"]
    runs = gh.paginate(f"commits/{sha}/check-runs?filter=latest", key="check_runs")
    statuses = gh.paginate(f"commits/{sha}/status", key="statuses")
    return checks.evaluate(runs, statuses, policy)[0]


def pick(gh, policy, rules, now, only=None):
    """(PR, reason). The PR is None when there is nothing to do."""
    if [i for i in gh.paginate(f"issues?state=open&labels={PAUSED}") if not i.get("pull_request")]:
        return None, "the queue is paused by an open issue"
    waiting = [pr for pr in gh.paginate("pulls?state=open")
               if review.mode(pr, policy) == review.VERDICT and pr.get("auto_merge") and not pr.get("draft")
               and policy["override_label"] not in {label["name"] for label in pr["labels"]}
               and only in (None, pr["number"])]
    for listed in sorted(waiting, key=lambda pr: (_size(pr), pr["number"])):
        number = listed["number"]
        record = None if only else remembered(gh, number, policy)[1]
        if record and record["head"] == listed["head"]["sha"] and record["outcome"] != "retry":
            continue
        pr, files = gh.get(f"pulls/{number}"), gh.paginate(f"pulls/{number}/files")
        if settled(record, pr, files, now):
            continue
        if lanes.owner_reason(_diff_facts(pr, files), classify.parse_packages(pr.get("body")), rules):
            continue
        if pr.get("mergeable") is False or ready_checks(gh, pr, policy).verdict != PASS:
            continue
        return pr, "next in line"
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

def watched(found):
    """The namespaces to look at: where objects change, and the directory the update is in."""
    if not found.get("reaches_cluster"):
        return []
    named = {m.group(1) for f in found["files"] if (m := re.match(r"kubernetes/apps/([a-z0-9-]+)/", f))}
    return sorted(set(found["namespaces"]) | named)[:MAX_NAMESPACES]


def look(ask, found):
    """{namespace: {section: rows, or None when it cannot be read}}"""
    seen = {}
    for namespace in watched(found):
        seen[namespace] = {}
        for question in ("releases", "workloads", *(["data"] if any(k.startswith(f"Cluster/{namespace}/") for k in found["expected"]) else [])):
            try:
                answer = ask(question, {"namespace": namespace})
            except agent.Refused:
                answer = {}
            for section in ("kustomizations", "helm_releases", *KINDS.values(), "postgres"):
                if section in answer:
                    seen[namespace][section] = answer[section] if isinstance(answer[section], list) else None
    return seen


def _by_name(sections, section):
    return {row["name"]: row for row in (sections or {}).get(section) or [] if row.get("name")}


def _is_ready(row):
    return (row.get("ready") or {}).get("status") == "True"


def _is_up(row):
    return (row.get("ready") or 0) >= (row.get("desired") or 0)


def unwatchable(found, seen):
    """The workloads this update restarts and nobody here can see."""
    missing = []
    for key in found["expected"]:
        kind, namespace, name = key.split("/")
        if not (seen.get(namespace) or {}).get(KINDS.get(kind, "postgres")):
            missing.append(key)
    return missing


def problems(found, before, now, contains):
    """What is wrong now and was not before. contains(commit) says whether it includes the merge."""
    wrong = []
    for namespace, was in before.items():
        sections = now.get(namespace) or {}
        for section, title in (("kustomizations", "Flux Kustomization"), ("helm_releases", "Helm release")):
            if was.get(section) and sections.get(section) is None:
                wrong.append(f"{namespace}: the {title}s cannot be read")
                continue
            rows = _by_name(sections, section)
            for name, old in _by_name(was, section).items():
                row = rows.get(name)
                if row is None or row.get("suspended") or not _is_ready(old):
                    continue
                applied = _APPLIED.search(row.get("applied") or "")
                if not _is_ready(row):
                    wrong.append(f"{title} {namespace}/{name} is not ready")
                elif old.get("source") == SOURCE and not (applied and contains(applied.group(1))):
                    wrong.append(f"{title} {namespace}/{name} has not applied the merge")
        for kind, section in KINDS.items():
            if was.get(section) and sections.get(section) is None:
                wrong.append(f"{namespace}: the {section} cannot be read")
                continue
            rows = _by_name(sections, section)
            for name, old in _by_name(was, section).items():
                if f"{kind}/{namespace}/{name}" not in found["expected"] and _is_up(old) and name in rows and not _is_up(rows[name]):
                    wrong.append(f"{kind} {namespace}/{name} was up before and is not now")
    for key, images in found["expected"].items():
        kind, namespace, name = key.split("/")
        row = _by_name(now.get(namespace), KINDS.get(kind, "postgres")).get(name)
        if row is None:
            wrong.append(f"{kind} {namespace}/{name} is not there")
        elif kind == "Cluster":
            if not _is_ready(row) or (row.get("ready_instances") or 0) < (row.get("instances") or 1):
                wrong.append(f"database {namespace}/{name} is not ready")
        elif key in found["on_delete"]:
            if not _is_up(row):
                wrong.append(f"{kind} {namespace}/{name} is not up")
        elif row.get("images") != images:
            wrong.append(f"{kind} {namespace}/{name} does not have the new version yet")
        elif not _is_up(row) or (row.get("updated") or 0) < (row.get("desired") or 0):
            wrong.append(f"{kind} {namespace}/{name} is not up on the new version")
    return wrong


def unhealthy_before(found, seen):
    """The workloads this update restarts that are down already. A merge on top would hide why."""
    down = []
    for key in found["expected"]:
        kind, namespace, name = key.split("/")
        row = _by_name(seen.get(namespace), KINDS.get(kind, "postgres")).get(name)
        if row and not (_is_ready(row) if kind == "Cluster" else _is_up(row)):
            down.append(f"{kind} {namespace}/{name}")
    return down


def unseen(found, seen):
    """The namespaces where this update changes something and nothing at all can be read."""
    return [n for n in found.get("namespaces") or [] if not any(rows is not None for rows in (seen.get(n) or {}).values())]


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
    areas, mine = {_area(f["filename"]) for f in changed}, {_area(path) for path in steward_paths(files)}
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
        wrong = problems(found, before, look(ask, found), contains)
        now = clock()
        since = None if wrong else (now if since is None else since)
        if since is not None and now - since >= SETTLE:
            return []
        if now - start >= WATCH:
            return wrong or ["it did not stay healthy long enough"]
        sleep(POLL)


# release

def judge(gh, pr, files, policy, rules, found, decision, seen):
    """(outcome, reason): merge, owner, unsafe, question, retry (later) or again (at once, without a note).

    Every rule is read again here, from the PR as it is now.
    """
    sha, packages = pr["head"]["sha"], classify.parse_packages(pr.get("body"))
    if pr["state"] != "open" or not pr.get("auto_merge") or review.mode(pr, policy) != review.VERDICT:
        return "retry", "it is not an open Renovate update with auto-merge any more"
    if found.get("head_sha") != sha or decision.get("head_sha") != sha:
        return "again", "the pull request changed during its turn"
    owner = lanes.owner_reason(_diff_facts(pr, files), packages, rules)
    lane, why = (lanes.OWNER, [owner]) if owner else lanes.choose(found, packages, [], rules)
    if lane == lanes.OWNER:
        return "owner", f"on the owner's list: {why[0]}"
    if lane == lanes.HOLD:
        return "unsafe", f"Kubernetes would refuse it: {why[0]}"
    if not found["rendered"]:
        return "question", "it could not be rendered, so nobody can say what the cluster would get"
    if not decision.get("available"):
        return "retry", f"the AI gave no decision: {decision.get('reason') or 'unknown'}"
    if decision.get("decision") == "unsafe":
        return "unsafe", decision["summary"]
    if decision.get("decision") == "ask_owner":
        return "question", decision["question"]
    if decision.get("decision") != "safe":
        return "retry", "the AI's answer cannot be read"
    if decision.get("migration") not in ("none", "reversible"):
        return "question", "The AI found it safe, but the new version changes stored data and the old version could not read it any more. Merge it?"
    hidden = unwatchable(found, seen)
    if hidden:
        return "question", f"The AI found it safe, but this app cannot be watched after the merge: {', '.join(hidden[:3])}. Merge it?"
    blind = unseen(found, seen)
    if blind and found["config"]:
        return "question", f"The AI found it safe, but it changes settings in {', '.join(blind[:3])}, where the queue cannot look. Merge it?"
    down = unhealthy_before(found, seen)
    if down:
        return "retry", f"not healthy before the update: {', '.join(down[:3])}"
    commits = gh.paginate(f"pulls/{pr['number']}/commits")
    for stage in (classify.identity(pr, commits, policy),
                  steward.commit_stage(gh, pr, files, policy, steward.head_age_minutes(commits, pr)), ready_checks(gh, pr, policy)):
        if stage.verdict != PASS:
            return "retry", f"{stage.name}: {stage.reason}"
    if drifted(gh, found.get("base_sha"), pr["base"]["ref"], files):
        return "again", "main changed near this update after it was rendered"
    return "merge", decision["summary"]


HEAD = {"merged": "Merged by the queue", "owner": "Left to you", "unsafe": "Not merged: this would break something",
        "question": "One question for you", "retry": "Not merged yet"}


def comment(pr, files, outcome, reason, decision, now, label):
    """The turn comment. The model's text was scrubbed in agent.py and is cleaned again here."""
    fp = steward.diff_fingerprint(pr, files) or "-"
    lines = [f"{MARKER} head={pr['head']['sha']} fp={fp} at={stamp(now)} outcome={outcome} -->",
             f"### {HEAD[outcome]}", "", fold.clean(reason, 900), ""]
    if decision.get("available"):
        if outcome != "merged" and decision["summary"] != reason:
            lines += [f"**What the AI found:** {fold.clean(decision['summary'], 900)}", ""]
        lines += [f"**If reverted:** {fold.clean(decision['revert'], 400)}", ""]
    if outcome in ("question", "unsafe", "owner"):
        lines.append(f"To merge it, add the label `{label}`. To skip it, close this pull request. A new version gets a new look.")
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


def release(gh, app_gh, number, policy, rules, found, decision, seen, dry_run, now=time.time, clock=time.monotonic, sleep=time.sleep):
    """Returns (outcome, merge commit or None)."""
    pr, files = gh.get(f"pulls/{number}"), gh.paginate(f"pulls/{number}/files")
    outcome, reason = judge(gh, pr, files, policy, rules, found, decision, seen)
    print(json.dumps({"pr": number, "outcome": outcome, "reason": fold.clean(reason, 300), "dry_run": dry_run}))
    if dry_run:
        return outcome, None
    merge, sha = None, pr["head"]["sha"]
    if outcome == "merge":
        stage = Stage("queue", PASS, "the AI found this safe and every rule agrees")
        publish.publish_check(app_gh, sha, PASS, stage.reason, fold.summary([stage], PASS, stage.reason) + f"\n\n{fold.clean(reason, 900)}")
        deadline = clock() + MERGE_WAIT
        while not (pr := gh.get(f"pulls/{number}")).get("merged") and clock() < deadline and pr["head"]["sha"] == sha:
            sleep(10)
        if not pr.get("merged"):
            # Take the green check back, so nothing merges later while nobody watches. Then look once more.
            late = "its turn ended before GitHub merged it"
            publish.publish_check(app_gh, sha, NEEDS, late, fold.summary([Stage("queue", NEEDS, late)], NEEDS, late))
            sleep(10)
            pr = gh.get(f"pulls/{number}")
        if pr.get("merged"):
            outcome, merge = "merged", pr["merge_commit_sha"]
        else:
            outcome, reason = "retry" if pr["head"]["sha"] == sha else "again", late
    if outcome == "again":
        return outcome, None
    try:
        existing, _ = remembered(gh, number, policy)
        publish.upsert_comment(app_gh, number, existing, comment(pr, files, outcome, reason, decision, now(), policy["override_label"]))
        set_question(gh, number, {label["name"] for label in pr["labels"]}, outcome == "question")
    except GitHubError as err:  # a merge must still be watched
        print(f"#{number}: the comment could not be written: {err}", file=sys.stderr)
    return outcome, merge


# report

def report(gh, number, wrong):
    """Pause the queue: an open issue, assigned to the owner so that GitHub notifies them."""
    owner = gh.repo.split("/")[0]
    body = "\n".join([
        f"The queue merged #{int(number)} and the cluster did not look healthy afterwards:", "",
        *(f"- {fold.clean(w)}" for w in wrong[:20]), "",
        "Nothing else merges from the queue until this issue is closed.", "",
        f"To undo the update, use the Revert button on #{int(number)}. Close this issue when the app is fine again."])
    ensure_label(gh, PAUSED, "b60205", "Merge steward: the queue is stopped while this is open")
    gh.post("issues", {"title": f"Merge queue paused after #{int(number)}", "body": body, "labels": [PAUSED], "assignees": [owner]})


def _read(path, default):
    try:
        found = json.loads(Path(path).read_text())
        return found if isinstance(found, type(default)) else default
    except (OSError, ValueError, TypeError):
        return default


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("pick", "facts", "baseline", "release", "watch", "report"))
    parser.add_argument("--pr", type=int)
    parser.add_argument("--head", default="")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--merge", default="")
    parser.add_argument("--dir", type=Path, default=Path("."), help="where the steps of a turn keep their files")
    parser.add_argument("--base", type=Path)
    parser.add_argument("--pull", type=Path)
    parser.add_argument("--renders", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    policy, rules = classify.load_policy(HERE / "policy.yaml"), lanes.load()
    found = _read(args.dir / "facts.json", {})
    if args.step == "facts":
        found = gather(args.base, args.pull, args.renders, int(time.time())) | {"head_sha": args.head, "base_sha": args.base_sha}
        (args.dir / "facts.json").write_text(json.dumps(found))
        lane, why = lanes.choose(found, [], [], rules)
        print(json.dumps({"lane": lane, "why": why[:5], "restarts": found.get("restarts")}))
        return 0
    if args.step == "baseline":
        seen = look(agent.Cluster(os.environ["EVIDENCE_URL"]), found) if found.get("rendered") else {}
        (args.dir / "baseline.json").write_text(json.dumps(seen))
        return 0
    gh = GitHub(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    if args.step == "pick":
        pr, why = pick(gh, policy, rules, time.time(), args.pr)
        print(f"{'#' + str(pr['number']) if pr else 'no turn'}: {why}")
        output(pr=pr["number"] if pr else "", head=pr["head"]["sha"] if pr else "")
    elif args.step == "release":
        app = None if args.dry_run else GitHub(os.environ["STEWARD_APP_TOKEN"], gh.repo)
        outcome, merge = release(SplitGitHub(gh, app), app, args.pr, policy, rules, found, _read(args.dir / "result.json", {}),
                                 _read(args.dir / "baseline.json", {}), args.dry_run)
        output(outcome=outcome, merge=merge or "")
    elif args.step == "watch":
        wrong = watch(agent.Cluster(os.environ["EVIDENCE_URL"]), found, _read(args.dir / "baseline.json", {}), includes(gh, args.merge))
        (args.dir / "watch.json").write_text(json.dumps(wrong))
        print("healthy" if not wrong else "\n".join(wrong))
    else:
        # No result means a step broke after the merge may have happened, and then nobody knows.
        done = args.merge and (args.dir / "watch.json").exists()
        wrong = _read(args.dir / "watch.json", ["the result of the watch cannot be read"]) if done else ["the turn broke before the watch was done"]
        if wrong:
            report(gh, args.pr, wrong)
        print("paused" if wrong else "healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
