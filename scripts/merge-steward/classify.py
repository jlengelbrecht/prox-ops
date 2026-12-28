"""Policy loading plus the identity and policy stages of the merge steward.

Every function here is pure: it takes PR data that the caller already fetched and
returns Stage results. Nothing here calls GitHub.
"""

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

PASS, HOLD, NEEDS = "pass", "hold", "needs-human"
OUT_OF_SCOPE = "not a Renovate PR, out of scope"
ALL_TYPES = ["digest", "pinDigest", "pin", "patch", "minor", "major", "replacement", "rollback", "bump"]
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
# A version number standing on its own: not part of a digest, hash or longer word.
_VERSION = re.compile(r"(?<![0-9A-Za-z])v?(\d+(?:\.\d+)*)(?![0-9A-Za-z])")
# What Renovate rewrites on a line: an image digest, a commit SHA, or a dotted version. A dotted
# number only counts as a version after a field that holds one, so a delay of 0.5 or an address
# does not, and neither does a lowest or highest allowed version.
_IMAGE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}\b")
_BARE_DIGEST = re.compile(r"\bsha256:[0-9a-f]{64}\b")
_COMMIT_SHA = re.compile(r"(?<=@)[0-9a-f]{40}\b")
_DOTTED = re.compile(r"(?<![0-9A-Za-z.])v?\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.]+)*(?![0-9A-Za-z/:]|\.[0-9])")
_VERSION_FIELD = re.compile(r"""^[^#]*?(?<![\w.-])(?!(?:min|max)[_-])(?:[\w.]+[_-])*(?:tag|version|appVersion|image|uses|ref|rev)"""
                            r"""["']?(?:\s*[:=]|\s)\s*""", re.IGNORECASE)


@dataclass
class Stage:
    name: str
    verdict: str
    reason: str


def load_policy(path):
    policy = yaml.safe_load(Path(path).read_text())
    if not isinstance(policy, dict) or policy.get("version") != 1:
        raise ValueError("unsupported policy file")
    for key in ("authors", "protected_paths", "guarded_paths", "replaceable_hooks", "manual_packages",
                "pass_update_types", "ignore_checks", "release_exceptions"):
        if not isinstance(policy.get(key), list):
            raise ValueError(f"policy key {key} must be a list")
    _check_trusted_apps(policy)
    required = policy.get("required_checks")
    if not isinstance(required, list) or not required:
        raise ValueError("policy key required_checks must be a non-empty list")
    for check in required:
        if not isinstance(check, dict) or not check.get("name") or not isinstance(check.get("app_id"), int):
            raise ValueError("each required check needs a name and an integer app_id")
    if not isinstance(policy.get("steward_app_id"), int):
        raise ValueError("policy key steward_app_id must be an integer")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*\[bot\]", str(policy.get("steward_app_login") or "")):
        raise ValueError("policy key steward_app_login must be the app's bot login, ending in [bot]")
    if not isinstance(policy.get("commit_signer"), str) or not policy["commit_signer"]:
        raise ValueError("policy key commit_signer must be a login")
    deadline = policy.get("required_checks_deadline_minutes")
    if not isinstance(deadline, int) or deadline <= 0:
        raise ValueError("policy key required_checks_deadline_minutes must be a positive integer")
    for rule in policy["release_exceptions"]:
        target = rule.get("oci_repository") or {}
        if not (rule.get("package") and rule.get("file") and all(target.get(k) for k in ("namespace", "name", "url"))):
            raise ValueError("a release exception needs a package, a file and an oci_repository")
        companions = rule.get("companions", [])
        if not isinstance(companions, list) or any(not isinstance(c, dict) or set(c) != {"package", "file"}
                or not all(isinstance(v, str) and v for v in c.values()) for c in companions):
            raise ValueError("release companions need exact package/file pairs")
        allowed = set(policy["pass_update_types"]) | ({"major"} if companions else set())
        if not rule.get("update_types") or not set(rule["update_types"]) <= allowed:
            raise ValueError("a release exception may only name update types that can pass")
        re.compile(rule["tag_pattern"])
    for hook in policy["replaceable_hooks"]:
        if (not isinstance(hook, dict) or set(hook) != {"kind", "namespace", "name"} or hook["kind"] not in ("Job", "Pod")
                or not all(isinstance(v, str) and v for v in hook.values())):
            raise ValueError("each replaceable hook needs a kind (Job or Pod), a namespace and a name")
    _check_ai(policy.get("ai"))
    for rule in policy["manual_packages"]:
        if rule["update_types"] == "all":
            rule["update_types"] = list(ALL_TYPES)
    return policy


def _check_trusted_apps(policy):
    """trusted_apps names the in-repo apps whose PRs are treated like a person's (out of scope).

    Each entry is one exact app login. It may not also be an author the steward judges, and a
    pattern, a space or a missing [bot] suffix stops the steward rather than widening the list.
    """
    apps = policy.get("trusted_apps")
    if not isinstance(apps, list) or not all(isinstance(a, str) for a in apps):
        raise ValueError("policy key trusted_apps must be a list of app logins")
    authors = {a.casefold() for a in policy.get("authors") or []}
    for app in apps:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*\[bot\]", app):
            raise ValueError("each trusted_apps entry must be one exact app login ending in [bot]")
        if app.casefold() in authors:
            raise ValueError("a trusted app cannot also be a steward author")
    if len({a.casefold() for a in apps}) != len(apps):
        raise ValueError("trusted_apps lists the same login twice")


def _check_ai(ai):
    """An unknown value stops the steward rather than giving the AI an unintended role."""
    if not isinstance(ai, dict) or ai.get("verdict_authority") != "lower_only":
        raise ValueError("policy key ai.verdict_authority must be lower_only")
    lowers = ai.get("needs_human_on") or {}
    risks, recommendations = set(lowers.get("risks") or []), set(lowers.get("recommendations") or [])
    if not ("high" in risks <= {"low", "medium", "high"}
            and "changes_required" in recommendations <= {"no_concerns_found", "needs_review", "changes_required"}):
        raise ValueError("policy key ai.needs_human_on must keep high and changes_required")
    model = ai.get("model") or {}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", str(model.get("alias") or "")):
        raise ValueError("policy key ai.model.alias must be a model name")
    numbers = ("context_tokens", "max_prompt_tokens", "call_timeout_seconds", "review_timeout_seconds")
    if set(model) != {"alias", *numbers}:
        raise ValueError("policy key ai.model must have exactly alias and the four limits")
    if not all(type(model[k]) is int and model[k] > 0 for k in numbers):
        raise ValueError("policy key ai.model needs positive token limits and timeouts")
    if model["max_prompt_tokens"] >= model["context_tokens"] or model["call_timeout_seconds"] > model["review_timeout_seconds"]:
        raise ValueError("policy key ai.model has limits that cannot work together")
    scope = ai.get("review_scope") or {}
    if scope.get("renovate") not in ("verdict", "advisory", "off") or scope.get("same_repo") not in ("advisory", "off"):
        raise ValueError("policy key ai.review_scope has an unknown value")
    limits = ai.get("context_chars") or {}
    if not all(isinstance(limits.get(k), int) and limits[k] > 0 for k in ("render", "evidence", "release_notes")):
        raise ValueError("policy key ai.context_chars needs render, evidence and release_notes")
    upstream = ai.get("upstream_releases")
    if not isinstance(upstream, dict) or not all(_upstream_entry(v) for v in upstream.values()):
        raise ValueError("policy key ai.upstream_releases maps a package to a repo and an optional tag with {version}")


def _upstream_entry(entry):
    return (isinstance(entry, dict) and set(entry) <= {"repo", "tag"}
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9._-]*", str(entry.get("repo") or ""))
            and ("tag" not in entry or re.fullmatch(r"[A-Za-z0-9._/-]*\{version\}[A-Za-z0-9._-]*", str(entry["tag"]))))


def glob_match(pattern, path):
    """Match a path against a glob where ** spans directories and * stays in one."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.fullmatch(out, path) is not None


def name_match(pattern, name):
    """Renovate package-name syntax: "/regex/" searches, anything else is exact."""
    if len(pattern) > 1 and pattern.startswith("/") and pattern.endswith("/"):
        return re.search(pattern[1:-1], name) is not None
    return pattern == name


def parse_packages(body):
    """Read Renovate's package table (the first table in the PR body).

    Returns a list of {name, update, current}; update and current may be None.
    Release notes come after this table and are never parsed.
    """
    lines = (body or "").splitlines()
    start = next((i for i, l in enumerate(lines) if l.strip().startswith("| Package")), None)
    if start is None:
        return []
    header = [c.strip().lower() for c in lines[start].strip().strip("|").split("|")]
    rows = []
    for line in lines[start + 2:]:
        if not line.strip().startswith("|"):
            break
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        row = dict(zip(header, cells))
        link = _LINK.search(row.get("package", ""))
        name = (link.group(1) if link else row.get("package", "")).strip("` ")
        change = row.get("change", "").split("→")[0]
        version = _VERSION.search(change)
        rows.append({"name": name, "update": row.get("update") or None,
                     "current": version.group(1) if version else None})
    return rows


def _parties(pr):
    """Author login and type, head repo and base repo, from the API's PR object; None when missing."""
    user = pr.get("user") or {}
    head = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    base = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
    return user.get("login"), user.get("type"), head, base


def out_of_scope(pr, policy):
    """True only for a readable, same-repo PR opened by a person or by a named in-repo app.

    A person is a User whose login is not Renovate's under any casing. A named app is a Bot
    whose login is exactly one of policy trusted_apps. Anything else goes to identity(): an
    unreadable author or head repo, every fork, every other Bot (a retired or other dependency
    app can hold auto-merge), and a login that differs from a trusted app's only by case.
    """
    login, kind, head, base = _parties(pr)
    if not (login and head and base) or head != base:
        return False
    if kind == "Bot":
        return login in policy["trusted_apps"]
    if kind != "User":
        return False
    return login.casefold() not in {a.casefold() for a in policy["authors"]}


def _signed(commit, policy):
    verification = (commit.get("commit") or {}).get("verification") or {}
    return ((commit.get("committer") or {}).get("login") == policy["commit_signer"]
            and verification.get("verified") is True)


def _renovate_authored(commit, policy):
    author = commit.get("author") or {}
    return author.get("login") in policy["authors"] and author.get("type") == "Bot"


def is_renovate_push(commit, policy):
    """True for a commit Renovate itself made: one parent, its author, and GitHub's signature.

    Renovate commits through the GitHub API, so web-flow is the committer. A plain git push
    can forge both names but not that signature.
    """
    return len(commit.get("parents") or []) == 1 and _renovate_authored(commit, policy) and _signed(commit, policy)


def commit_problem(commits, policy):
    """Why the branch is not one Renovate-authored commit plus GitHub merges, or None.

    A person's update-branch leaves one of two shapes. A merge: GitHub-signed, authored by
    that person. A rebase: Renovate still the author, that person the committer, no
    signature. Neither says anything about the content, and git can forge the second, so
    steward.commit_stage compares the branch with Renovate's last push.
    """
    own, others = [], set()
    for commit in commits:
        parents = len(commit.get("parents") or [])
        if parents == 1 and _renovate_authored(commit, policy):
            own.append(commit)
        elif not (parents == 2 and _signed(commit, policy)):
            others.add((commit.get("author") or {}).get("login") or "unknown")
    if others:
        return "branch has commits not made by Renovate: " + ", ".join(sorted(others))
    if len(own) != 1:
        return f"branch has {len(own)} Renovate commits, expected exactly one"
    return None


def identity(pr, commits, policy):
    login, kind, head, base = _parties(pr)
    if not login or not kind:
        return Stage("identity", NEEDS, "the PR author is unreadable")
    if not head or not base:
        return Stage("identity", NEEDS, "the head repository is unreadable")
    if head != base:
        return Stage("identity", NEEDS, "head branch is not in this repository")
    if login not in policy["authors"] or kind != "Bot":
        return Stage("identity", NEEDS, f"author {login} is not the Renovate app")
    if pr["base"]["ref"] != policy["base_branch"]:
        return Stage("identity", NEEDS, f"base branch is not {policy['base_branch']}")
    problem = commit_problem(commits, policy)
    if problem:
        return Stage("identity", NEEDS, problem)
    return Stage("identity", PASS, f"opened by {login}")


def _label_update_type(labels):
    order = ["major", "minor", "patch", "pin", "pinDigest", "digest"]
    found = [t for t in order if f"update/{t}" in labels]
    return found[0] if found else None


def release_exception(packages, files, policy):
    """The exception covering the whole PR, or None. Any other package or file in the PR rules it out."""
    for rule in policy["release_exceptions"]:
        members = [rule, *rule.get("companions", [])]
        if (len(packages) == len(members) and len(files) == len(members)
                and {p["name"] for p in packages} == {m["package"] for m in members}
                and set(files) == {m["file"] for m in members}):
            return rule
    return None


def _versions_masked(line):
    for pattern, mark in ((_IMAGE_DIGEST, ""), (_BARE_DIGEST, "<digest>"), (_COMMIT_SHA, "<sha>")):
        line = pattern.sub(mark, line)
    field = _VERSION_FIELD.match(line)
    return field.group() + _DOTTED.sub("<version>", line[field.end():]) if field else line


def version_only(file):
    """True when every changed line of a file differs only in a version, a digest or a commit SHA.

    Anything GitHub will not show in full, a rename, an added or removed line, or a dropped
    digest pin is False.
    """
    if file.get("status") != "modified" or file.get("previous_filename") or not file.get("patch"):
        return False
    lines = file["patch"].splitlines()
    old = [l[1:] for l in lines if l.startswith("-")]
    new = [l[1:] for l in lines if l.startswith("+")]
    # A patch GitHub cut short does not hold every line the file's own counts promise.
    if not old or len(old) != len(new) or (len(new), len(old)) != (file.get("additions"), file.get("deletions")):
        return False
    return all(a != b and _versions_masked(a) == _versions_masked(b)
               and (_IMAGE_DIGEST.search(b) or not _IMAGE_DIGEST.search(a)) for a, b in zip(old, new))


def guarded(files, policy):
    """The changed files under policy guarded_paths."""
    return [f for f in files if any(glob_match(g, f) for g in policy["guarded_paths"])]


def policy_stage(pr, files, policy, *, details=()):
    """Hard policy: protected and guarded paths, breaking markers, then per package.

    A Job manifest has no rule here. The render flags every Job Flux would apply, and one
    that Flux does not apply cannot break it.
    """
    packages = parse_packages(pr.get("body"))
    for path in files:
        if any(glob_match(pattern, path) for pattern in policy["protected_paths"]):
            return Stage("policy", NEEDS, f"changes protected path {path}")
    by_name = {f["filename"]: f for f in details}
    for path in guarded(files, policy):
        if path not in by_name or not version_only(by_name[path]):
            return Stage("policy", NEEDS, f"changes more than a version in guarded path {path}")
    labels = {l["name"] for l in pr["labels"]}
    fallback = _label_update_type(labels)
    exception = release_exception(packages, files, policy)
    if exception and any((p["update"] or fallback) not in exception["update_types"] for p in packages):
        exception = None
    if not exception and ("breaking" in labels or "!:" in pr["title"]):
        return Stage("policy", NEEDS, "Renovate marked the update as breaking")
    if not packages:
        return Stage("policy", NEEDS, "no Renovate package table in the PR body")
    stock_litellm = any(pkg["name"] == "ghcr.io/berriai/litellm" for pkg in packages)
    if stock_litellm:
        if (len(packages) != 1 or set(files) != {"kubernetes/apps/ai/litellm/app/helmrelease.yaml"}
                or (packages[0]["update"] or fallback) not in {"digest", "patch", "minor"}):
            return Stage("policy", NEEDS, "LiteLLM automation is limited to its stock image release")
    for pkg in packages:
        kind = pkg["update"] or fallback
        if not pkg["name"] or not kind:
            return Stage("policy", NEEDS, f"cannot classify package {pkg['name'] or '?'}")
        if kind not in policy["pass_update_types"] and not (exception and kind in exception["update_types"]):
            return Stage("policy", NEEDS, f"{pkg['name']} is a {kind} update")
        if kind == "minor" and not pkg["current"]:
            return Stage("policy", NEEDS, f"{pkg['name']} minor: cannot read the current version")
        if kind == "minor" and pkg["current"].split(".")[0] == "0" and not exception:
            return Stage("policy", NEEDS, f"{pkg['name']} is a 0.x minor update")
        for rule in policy["manual_packages"]:
            patterns = (p for p in rule["match"] if not (stock_litellm and p == "/litellm/"))
            if kind in rule["update_types"] and any(name_match(p, pkg["name"]) for p in patterns):
                return Stage("policy", NEEDS, f"{pkg['name']} {kind}: {rule['reason']}")
    names = ", ".join(f"{p['name']} ({p['update'] or fallback})" for p in packages)
    return Stage("policy", PASS, f"{'release exception' if exception else 'default tier'}: {names}")
