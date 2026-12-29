"""Take back an update the merge queue merged, when what it changed does not come up.

Three questions, each answered by code:

    refuse     may this update be taken back without asking the owner?
    take_back  open GitHub's own revert pull request and let auto-merge land it
    undoes     (steward.py) is this pull request really nothing but such a revert?

Going back is only harmless when stored data and the cluster's API stay as they are. The AI says
so for the first (take_back, from what upstream writes), the render for the second. Without a clear
yes from both, nothing is undone and the owner is asked.

The bot that opens the pull request is not trusted for it. The steward turns its check green only
when the pull request puts back, byte for byte, the files one recent Renovate update changed.
"""

import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

from ghapi import GitHubError

DAYS = 7            # how long after its merge an update can still be taken back this way
LAND, POLL = 900, 15  # seconds: until the revert must be merged, between looks
MAX_FILES = 20
# What a revert would delete, downgrade or shrink.
KEEPS = re.compile(r"\b(?:CustomResourceDefinition|PersistentVolumeClaim|PersistentVolume|Namespace|Cluster)\b")
_BRANCH = re.compile(r"revert-(\d{1,6})-")


class Own(str):
    """A failure of the new version itself: a workload that runs it and is not up, or its Helm upgrade."""


class Elsewhere(str):
    """A problem the update may have nothing to do with. Next to one, nothing is blamed on the update."""


def blamed(wrong):
    """The problems that speak for taking the update back."""
    return [] if any(isinstance(w, Elsewhere) for w in wrong) else [w for w in wrong if isinstance(w, Own)]


def _age_days(pr, now):
    merged = datetime.strptime(pr["merged_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (now - merged.timestamp()) / 86400


def _blobs(gh, paths, ref):
    return {path: gh.get(f"contents/{quote(path)}?ref={ref}")["sha"] for path in paths}


def _is_update(pr, policy):
    """A merged Renovate update of this repository."""
    who = pr.get("user") or {}
    return bool(pr.get("merged") and pr.get("merge_commit_sha") and who.get("login") in policy["authors"] and who.get("type") == "Bot"
                and pr["base"]["ref"] == policy["base_branch"])


def undoes(gh, pr, policy, now=time.time):
    """The number of the update this pull request takes back exactly, or None.

    Exactly: the same files, each as it was before the update, and none changed on main since.
    """
    who, repos = pr.get("user") or {}, [((pr.get(side) or {}).get("repo") or {}).get("full_name") for side in ("head", "base")]
    branch = _BRANCH.match((pr.get("head") or {}).get("ref") or "")
    if who.get("login") != policy["undo_app"] or who.get("type") != "Bot" or not branch or not repos[0] or repos[0] != repos[1] \
            or pr["base"]["ref"] != policy["base_branch"]:
        return None
    try:
        update = gh.get(f"pulls/{branch.group(1)}")
        if not _is_update(update, policy) or _age_days(update, now()) > DAYS:
            return None
        merge = gh.get(f"commits/{update['merge_commit_sha']}")
        files = gh.paginate(f"pulls/{pr['number']}/files")
        theirs = {f["filename"] for f in merge["files"]}
        if len(merge["parents"]) != 1 or len(files) != pr["changed_files"] or not 0 < len(files) <= MAX_FILES \
                or any(f["status"] != "modified" for f in [*files, *merge["files"]]) or {f["filename"] for f in files} != theirs:
            return None
        before = _blobs(gh, theirs, merge["parents"][0]["sha"])
        if {f["filename"]: f["sha"] for f in files} != before:
            return None
        if _blobs(gh, theirs, policy["base_branch"]) != _blobs(gh, theirs, update["merge_commit_sha"]):
            return None
    except (GitHubError, KeyError, TypeError, ValueError):
        return None  # then it is judged like any other bot's pull request, and that never passes
    return update["number"]


def refuse(gh, update, found, decision, wrong, policy, asked=False, now=time.time):
    """Why this update is not taken back on its own, or None.

    asked: the owner asked for it, so it does not matter what is wrong. What a revert would do
    to the data still does.
    """
    if not _is_update(update, policy):
        return "it is not a merged Renovate update"
    if _age_days(update, now()) > DAYS:
        return f"it was merged more than {DAYS} days ago"
    sha = update["head"]["sha"]
    if found.get("head_sha") != sha or not found.get("rendered") or decision.get("head_sha") != sha or not decision.get("available"):
        return "what the queue found out about it is not at hand"
    if not asked and not any(isinstance(w, Own) for w in wrong):
        return "what is wrong may have another cause"
    if decision.get("migration") not in ("none", "reversible"):
        return "it may have changed stored data in a way the old version cannot read"
    if decision.get("take_back") != "yes":
        return "the AI could not say that going back to the old version is harmless"
    kept = [c for c in found["config"] if KEEPS.search(c)] + [r for r in found["restarts"] if r.startswith("Cluster/")]
    if kept:
        return f"going back would touch more than the app: {kept[0]}"
    if any(f["status"] != "modified" for f in gh.paginate(f"pulls/{update['number']}/files")):
        return "it added, removed or renamed files"
    return None


_REVERT = """mutation($id: ID!, $body: String!) {
  revertPullRequest(input: {pullRequestId: $id, body: $body}) { revertPullRequest { number id headRefOid } } }"""
_MERGE = """mutation($id: ID!, $head: GitObjectID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH, expectedHeadOid: $head}) { clientMutationId } }"""
_STOP = """mutation($id: ID!) { disablePullRequestAutoMerge(input: {pullRequestId: $id}) { clientMutationId } }"""


def take_back(gh, bot, update, clock=time.monotonic, sleep=time.sleep):
    """{number, merge, why}: the revert pull request and its merge commit. merge is None when it did not land.

    Branch protection decides, as for any other pull request: every required check has to pass.
    """
    number = update["number"]
    body = f"The merge queue takes back #{number}: what it changed did not come up. This puts back exactly the files that update changed."
    try:
        opened = bot.graphql(_REVERT, id=update["node_id"], body=body)["revertPullRequest"]["revertPullRequest"]
    except (GitHubError, OSError, KeyError, TypeError) as err:
        return {"number": None, "merge": None, "why": f"GitHub could not open the revert ({err})"}
    deadline, armed, refusal = clock() + LAND, False, ""
    while True:
        try:
            if not armed:
                bot.graphql(_MERGE, id=opened["id"], head=opened["headRefOid"])
                armed = True
        except (GitHubError, OSError) as err:
            refusal = str(err)  # GitHub refuses until it has looked at the new pull request; the next round asks again
        try:
            pr = gh.get(f"pulls/{opened['number']}")
            if pr.get("merged"):
                return {"number": opened["number"], "merge": pr["merge_commit_sha"], "why": ""}
            if pr["state"] != "open":
                return {"number": opened["number"], "merge": None, "why": f"the revert #{opened['number']} was closed"}
        except (GitHubError, OSError):
            pass
        if clock() >= deadline:
            break
        sleep(POLL)
    stopped = False
    for _ in range(3):  # nothing should merge later, when nobody is looking
        try:
            bot.graphql(_STOP, id=opened["id"])
            stopped = True
            break
        except (GitHubError, OSError):
            sleep(5)
    try:
        pr = gh.get(f"pulls/{opened['number']}")
    except (GitHubError, OSError):
        pr = {}
    merge = pr.get("merge_commit_sha") if pr.get("merged") else None
    late = f"the revert #{opened['number']} did not pass its checks in time" if armed else f"GitHub would not merge the revert #{opened['number']} by itself ({refusal})"
    if armed and not stopped:
        late += "; it may still merge by itself, so close it if you do not want that"
    return {"number": opened["number"], "merge": merge, "why": "" if merge else late}


def earlier(found):
    """The facts of the update turned round: what the cluster should look like once it is taken back."""
    return found | {"expected": found.get("expected_before") or {}}
