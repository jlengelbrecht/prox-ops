"""Publish a verdict: the merge-steward check run, the sticky comment and steward/* labels.

The check run and the comment are written with the GitHub App token, so their source stays
the same app and only that app can leave an approval record. Labels carry no trust and use
the workflow token, whose events do not start other workflows.
"""

import sys
from datetime import datetime
from urllib.parse import quote

import inline
from classify import HOLD, NEEDS, PASS
from fold import ADVISORY_MARKER, MARKER
from ghapi import GitHubError
from review import UNAVAILABLE_LABEL

CHECK_NAME = "merge-steward"
VERDICT_LABELS = {PASS: "steward/pass", NEEDS: "steward/needs-human", HOLD: "steward/hold"}
LABEL_COLORS = {"steward/pass": "0e8a16", "steward/needs-human": "d93f0b", "steward/hold": "fbca04"}
# Author of the sticky comment before the app took over that write.
LEGACY_COMMENT_AUTHOR = "github-actions[bot]"


def _when(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


# GitHub shows a workflow or app token only the oldest 310 events a history query matches, and
# drops the newest without saying so (#1914). Asking for labels alone stays far below that.
LABEL_EVENTS_READABLE = 300
_LABEL_EVENTS = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    timelineItems(last: 100, itemTypes: [LABELED_EVENT]) {
      filteredCount
      nodes { ... on LabeledEvent { id createdAt label { name } actor { __typename login } } }
    }
  } }
}"""


def newest_label_event(gh, number, label):
    """The newest time the label was applied to the PR as {id, created_at, login}, or None."""
    owner, name = gh.repo.split("/")
    found = gh.graphql(_LABEL_EVENTS, owner=owner, name=name, number=number)
    items = found["repository"]["pullRequest"]["timelineItems"]
    if items["filteredCount"] >= LABEL_EVENTS_READABLE:
        raise GitHubError("too many label events", f"pulls/{number}")
    applied = [n for n in items["nodes"] if (n.get("label") or {}).get("name") == label]
    if not applied and items["filteredCount"] > len(items["nodes"]):
        raise GitHubError("no such label among the newest events", f"pulls/{number}")  # not proof of absence
    if not applied:
        return None
    newest, actor = applied[-1], applied[-1].get("actor") or {}
    # GraphQL names an app without its [bot] suffix, which could equal a person's login.
    login = actor.get("login") if actor.get("__typename") == "User" else f"{actor.get('login') or 'unknown'}[bot]"
    return {"id": newest["id"], "created_at": newest["createdAt"], "login": login}


def labeller_problem(gh, login):
    """None when login is a repository admin, else why the label does not count.

    A 404 means the actor is not a collaborator at all (App actors such as renovate[bot]),
    so it counts as "not admin". Any other API error raises, and the caller fails closed.
    """
    if not login:
        return "the labeller is unknown"
    try:
        perm = gh.get(f"collaborators/{quote(login)}/permission")
    except GitHubError as err:
        if err.status == 404:
            return f"{login} is not a collaborator on this repository"
        raise
    if (perm or {}).get("permission") == "admin":
        return None
    return f"{login} is not a repository admin"


def label_postdates_head(pr, event, commits, pushes):
    """True when the label is newer than every commit of the PR and every push to its branch.

    Commits carry git dates, pushes a server time from the branch activity log. A missing date,
    a commit list cut short, or a log that does not show the head yet all fail closed.
    """
    if len(commits) != pr["commits"] or pr["head"]["sha"] not in [p.get("after") for p in pushes]:
        return False
    stamps = [((c.get("commit") or {}).get("committer") or {}).get("date") for c in commits]
    stamps += [p.get("timestamp") for p in pushes]
    return all(s and _when(s) < _when(event["created_at"]) for s in stamps)


def remove_label(gh, number, label):
    try:
        gh.delete(f"issues/{number}/labels/{quote(label, safe='')}")
    except GitHubError as err:
        if err.status != 404:
            raise


def check_payload(verdict, reason, text, detail=None):
    payload = {"name": CHECK_NAME, "output": {"title": reason[:250], "summary": text[:60000]}}
    if detail:
        payload["output"]["text"] = detail[:60000]
    if verdict == HOLD:
        payload["status"] = "in_progress"
    else:
        # Never neutral or skipped: GitHub treats both as success for a required check.
        payload.update(status="completed", conclusion="success" if verdict == PASS else "failure")
    return payload


def publish_check(app_gh, sha, verdict, reason, text, detail=None):
    """Create a new check run per evaluation; GitHub uses the latest run of a name.

    detail goes to output.text, where the steward keeps its render record.
    """
    app_gh.post("check-runs", dict(check_payload(verdict, reason, text, detail), head_sha=sha))


def set_labels(gh, number, current, verdict):
    """Leave only the label for verdict; a verdict of None clears them all."""
    want = VERDICT_LABELS.get(verdict)
    for label in VERDICT_LABELS.values():
        if label != want and label in current:
            remove_label(gh, number, label)
    if want and want not in current:
        try:
            gh.post("labels", {"name": want, "color": LABEL_COLORS[want], "description": "Merge steward verdict"})
        except GitHubError as err:
            if err.status != 422:  # 422: the label already exists
                raise
        gh.post(f"issues/{number}/labels", {"labels": [want]})


def set_unavailable_label(gh, number, current, unavailable):
    """Show that a PR's verdict was reached without its AI review."""
    if not unavailable:
        if UNAVAILABLE_LABEL in current:
            remove_label(gh, number, UNAVAILABLE_LABEL)
    elif UNAVAILABLE_LABEL not in current:
        try:
            gh.post("labels", {"name": UNAVAILABLE_LABEL, "color": "d4c5f9", "description": "Merge steward: no AI review"})
        except GitHubError as err:
            if err.status != 422:  # 422: the label already exists
                raise
        gh.post(f"issues/{number}/labels", {"labels": [UNAVAILABLE_LABEL]})


def upsert_advisory(gh, app_gh, number, body, policy):
    """Write the advisory summary as the steward app, and remove what the workflow token wrote.

    gh only reads. The comment belongs to the app by id, as the sticky verdict comment does.
    The ones the workflow token wrote before the app took this over, and duplicates from racing
    runs, go after the new text is in place. A comment from anyone else is never touched.
    """
    comments = [c for c in gh.paginate(f"issues/{number}/comments") if c["body"].startswith(ADVISORY_MARKER)]
    mine = [c for c in comments if (c.get("performed_via_github_app") or {}).get("id") == policy["steward_app_id"]]
    legacy = [c for c in comments if (c.get("user") or {}).get("login") == LEGACY_COMMENT_AUTHOR]
    upsert_comment(app_gh, number, mine[0] if mine else None, body)
    delete_comments(app_gh, mine[1:] + legacy)


_THREADS = ("query($owner: String!, $name: String!, $number: Int!, $after: String) { repository(owner: $owner, "
            "name: $name) { pullRequest(number: $number) { reviewThreads(first: 100, after: $after) { pageInfo { "
            "hasNextPage endCursor } nodes { isResolved comments(first: 1) { nodes { databaseId } } } } } } }")


def resolved_comment_ids(gh, number):
    """Ids of the first comments of resolved review threads. Empty when GitHub cannot say.

    The REST API does not report whether a thread was resolved, so this asks GraphQL. A failure
    only means resolved threads count as open, which can hide a repeat but never post one.
    """
    owner, _, name = gh.repo.partition("/")
    resolved, after = set(), None
    try:
        for _ in range(5):
            data, _ = gh.request("POST", f"{gh.api}/graphql",
                                 {"query": _THREADS, "variables": {"owner": owner, "name": name, "number": number, "after": after}})
            threads = data["data"]["repository"]["pullRequest"]["reviewThreads"]
            for node in threads["nodes"]:
                if node["isResolved"]:
                    resolved.update(c["databaseId"] for c in node["comments"]["nodes"])
            if not threads["pageInfo"]["hasNextPage"]:
                break
            after = threads["pageInfo"]["endCursor"]
    except Exception as err:  # the type only: the message can quote the response
        print(f"PR #{number}: could not read review threads: {type(err).__name__}", file=sys.stderr)
        return set()
    return resolved


def post_inline(gh, app_gh, number, sha, anchored, findings, policy):
    """Post each anchored finding on its line as the app. Returns the positions that are on the diff.

    A finding the steward already raised counts as posted and is not repeated: the same code under
    the same key, or an unresolved comment of ours within a few lines whose text reads as the same
    point (inline.is_repeat). The model rewords a finding and moves its range from push to push, so
    neither the text nor the exact lines can be the test. GitHub refusing a line (the diff moved,
    the file is gone) leaves that finding for the summary; nothing here raises on it.
    """
    earlier = inline.steward_inline(gh.paginate(f"pulls/{number}/comments"), policy["steward_app_login"])
    resolved = resolved_comment_ids(gh, number) if earlier else set()
    placed = set()
    for anchor in anchored:
        text = findings[anchor["index"]]["text"]
        if inline.is_repeat(anchor, text, earlier, resolved):
            placed.add(anchor["index"])
            continue
        try:
            app_gh.post(f"pulls/{number}/comments", inline.payload(anchor, text, sha))
            placed.add(anchor["index"])
            earlier.append({"id": None, "path": anchor["path"], "line": anchor["end"], "start": anchor["start"],
                            "key": anchor["key"], "text": text})
        except GitHubError as err:
            print(f"PR #{number}: inline comment on {anchor['path']} refused: {err.status}", file=sys.stderr)
    return placed


def find_comments(gh, number, policy):
    """Return (sticky, stale): the app's sticky comment, and the marker comments to remove.

    The comment belongs to the app by id, which GitHub sets, not by login. Stale ones are
    those the workflow token wrote and duplicates from racing runs. Only the app's comment
    counts for an approval record, so an old record has to be applied again.
    """
    comments = [c for c in gh.paginate(f"issues/{number}/comments") if c["body"].startswith(MARKER)]
    mine = [c for c in comments
            if (c.get("performed_via_github_app") or {}).get("id") == policy["steward_app_id"]]
    legacy = [c for c in comments if (c.get("user") or {}).get("login") == LEGACY_COMMENT_AUTHOR]
    return (mine[0] if mine else None), mine[1:] + legacy


def delete_comments(gh, comments):
    """Best effort: a stale comment is ignored from now on, so a refusal does not stop the run."""
    for comment in comments:
        try:
            gh.delete(f"issues/comments/{comment['id']}")
        except GitHubError as err:
            print(f"could not delete comment {comment['id']}: {err}", file=sys.stderr)


def upsert_comment(gh, number, existing, body):
    if existing is None:
        gh.post(f"issues/{number}/comments", {"body": body})
    elif existing["body"] != body:
        gh.patch(f"issues/comments/{existing['id']}", {"body": body})
