"""Replay past and open updates through facts.py and lanes.py. Run it before changing lanes.yaml.

    python replay.py --out DIR [--main REF] [--pr 1234 ...]

It merges nothing. It writes to DIR, and fetches the open PRs into this clone. It needs git, docker, and a logged-in gh. Every past
update is judged with the history of its own day, from full renders of the commit before it and
the commit it became. Every open one is judged as if merged into main now. Renders are kept in
DIR per flate version, so a second run takes a minute; a first run renders about 600 commits.

known_bad.yaml names the past updates that did cause trouble, found by reading the fixes that
followed. One of them on the fast lane is a failure, and the exit code says so.
"""

import argparse
import collections
import gzip
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import yaml

import classify
import facts
import lanes

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
UPDATE = re.compile(r"^\w+(?:\([^)]*\))?!?: ?(?:update|upgrade|pin)\b", re.IGNORECASE)
_FLATE = re.compile(r'FLATE_VERSION: "[^"@]+@(sha256:[0-9a-f]{64})"')


def run(*args, check=True):
    return subprocess.run(args, capture_output=True, text=True, errors="replace", check=check).stdout


def git(*args, **kw):
    return run("git", "-C", str(ROOT), *args, **kw)


def pull_requests(numbers):
    """The PRs by number: body, state, and the names of the checks that failed on the head."""
    owner, name = json.loads(run("gh", "repo", "view", "--json", "nameWithOwner"))["nameWithOwner"].split("/")
    found = {}

    def batch(part):
        fields = ("number title body state headRefOid commits(last:1){nodes{commit{statusCheckRollup{contexts(first:100){nodes{"
                  "... on CheckRun{name conclusion startedAt} ... on StatusContext{name:context conclusion:state}}}}}}}")
        query = f'{{repository(owner:"{owner}",name:"{name}"){{' + " ".join(f"p{n}:pullRequest(number:{n}){{{fields}}}" for n in part) + "}}"
        return json.loads(run("gh", "api", "graphql", "-f", f"query={query}"))["data"]["repository"].values()

    with ThreadPoolExecutor(6) as pool:
        for part in pool.map(batch, [numbers[i:i + 15] for i in range(0, len(numbers), 15)]):
            for pr in part:
                rollup = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] or {"contexts": {"nodes": []}}
                last = {}
                for check in sorted(rollup["contexts"]["nodes"], key=lambda c: c.get("startedAt") or ""):
                    last[check["name"]] = check["conclusion"]
                pr["failing"] = sorted(n for n, c in last.items() if not n.startswith("merge-steward")
                                       and c in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"))
                found[pr["number"]] = pr
    return found


def plan(main, bots, only):
    """[{pr, kind, before, after, time, title}]; after is None for a PR that conflicts with main."""
    if git("rev-parse", "--is-shallow-repository").strip() != "false":
        sys.exit("this clone is shallow, so earlier updates are missing: run git fetch --unshallow")
    updates = []
    for line in git("log", main, "--first-parent", "--format=%H%x02%P%x02%ct%x02%an%x02%s").splitlines():
        sha, parents, when, author, title = line.split("\x02")
        number = re.search(r"\(#(\d+)\)$", title)
        if author in bots and number and UPDATE.match(title):
            updates.append({"pr": int(number.group(1)), "kind": "past", "before": parents.split()[0], "after": sha,
                            "time": int(when), "title": title})
    listed = json.loads(run("gh", "pr", "list", "--state", "open", "--limit", "300", "--json", "number,title,author,headRefOid"))
    base = git("rev-parse", main).strip()
    for pr in listed:
        if f"{pr['author']['login'].removeprefix('app/')}[bot]" not in bots:
            continue
        git("fetch", "-q", "origin", f"refs/pull/{pr['number']}/head")
        merged = subprocess.run(["git", "-C", str(ROOT), "merge-tree", "--write-tree", base, pr["headRefOid"]], capture_output=True, text=True)
        after = merged.stdout.split()[0] if merged.returncode == 0 else None  # a tree is all a render needs
        updates.append({"pr": pr["number"], "kind": "open", "before": base, "after": after, "time": int(time.time()), "title": pr["title"],
                        "head": pr["headRefOid"]})
    return [u for u in updates if not only or u["pr"] in only]


def render(tree, out, image):
    """Render one commit or tree once, into out/<tree>.json.gz and .log. A CRD keeps a hash of its schema.

    Clear out after changing what is kept here: two shapes of the same object compare as a change.
    """
    target, log = out / f"{tree}.json.gz", out / f"{tree}.log"
    if target.exists():
        return
    with tempfile.TemporaryDirectory(dir=out) as source:
        archive = subprocess.Popen(["git", "-C", str(ROOT), "archive", tree], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", source], stdin=archive.stdout, check=True)
        archive.wait()
        run("git", "-C", source, "init", "-q")
        name = f"replay-{tree[:12]}"
        command = [
            "docker", "run", "--rm", "--name", name, "-u", f"{Path(source).stat().st_uid}:{Path(source).stat().st_gid}", "-e", "HOME=/tmp",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "512", "--memory", "6g",
            "--tmpfs", "/tmp:exec,mode=1777", "-v", f"{source}:/w:ro", "-v", f"{ROOT}/tests/flate/supply.yaml:/supply.yaml:ro", "-w", "/w",
            f"ghcr.io/home-operations/flate@{image}", "build", "all", "-o", "json", "--path", "kubernetes/flux/cluster", "--no-progress",
            "--supply", "/supply.yaml", "--allow-missing-kinds", "Secret,CustomResourceDefinition", "--skip-kinds", "Secret"]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:  # judge treats the tree as one that does not render
            run("docker", "kill", name, check=False)
            log.write_text("exit timeout\n")
            return
    log.write_text(f"{done.stderr}\nexit {done.returncode}\n")
    try:
        docs = json.loads(done.stdout)
    except ValueError:
        return
    for doc in docs:
        if doc["kind"] == "CustomResourceDefinition":
            doc["spec"] = {"schema": hashlib.sha256(json.dumps(doc["spec"], sort_keys=True).encode()).hexdigest()}
    part = target.with_suffix(".part")
    with gzip.open(part, "wt", compresslevel=3) as handle:
        json.dump(docs, handle)
    part.rename(target)


def read_log(path):
    """(objects that failed to render, settings a chart does not read) from flate's messages.

    A render that failed without naming what failed is refused: its output may be cut short.
    """
    failed, unused, release = set(), set(), None
    *lines, status = path.read_text().splitlines()
    for line in lines:
        if match := re.search(r"✗\s+\w+\s+(\S+/\S+)\s", line):
            failed.add(match.group(1))
        if match := re.search(r"\[StaleValues\] (HelmRelease \S+): ", line):
            release = match.group(1)
        elif "[" in line:
            release = None
        elif release:
            unused |= {f"{release}: {key.strip()}" for key in line.split(",") if key.strip()}
    if status != "exit 0" and not failed:
        raise ValueError(f"{path.name}: the render failed ({status}) and does not say where")
    return failed, unused


def changed_files(before, after):
    """The diff in the shape of GitHub's list of changed files."""
    files, hunk = [], False
    for line in git("diff", "--no-color", "--no-renames", "--no-ext-diff", "--unified=0", before, after).splitlines():
        if line.startswith("diff --git "):
            files.append({"filename": line.rsplit(" b/", 1)[-1], "status": "modified", "patch": "", "additions": 0, "deletions": 0})
            hunk = False
        elif line.startswith("new file") and not hunk:
            files[-1]["status"] = "added"
        elif line.startswith("deleted file") and not hunk:
            files[-1]["status"] = "removed"
        elif line.startswith("@@") or hunk:
            hunk = True
            files[-1]["patch"] += line + "\n"
            files[-1]["additions"] += line[:1] == "+"
            files[-1]["deletions"] += line[:1] == "-"
    return files


def _start(main, out):
    global HISTORY, RULES, OUT
    RULES, OUT = lanes.load(), out
    HISTORY = facts.History(facts.read_log(ROOT, main, days=3650), RULES["bots"])


def judge(update):
    if update["after"] is None:
        return update | {"lane": lanes.HOLD, "why": ["conflicts with main"], "facts": None}
    files, before, after, unused = changed_files(update["before"], update["after"]), None, None, ()
    try:
        (failed_before, unused_before), (failed_after, unused_after) = (read_log(OUT / f"{update[s]}.log") for s in ("before", "after"))
        names = " ".join(f["filename"] for f in files)
        # An app that fails to render the same way on both sides hides nothing, unless this update touches it.
        if failed_before == failed_after and not any(f.split("/")[1] in names for f in failed_after):
            before, after = (json.load(gzip.open(OUT / f"{update[s]}.json.gz")) for s in ("before", "after"))
            unused = unused_after - unused_before
    except (OSError, ValueError, EOFError):
        before = after = None
    found = facts.gather(files, HISTORY, update["time"], before, after, unused)
    lane, why = lanes.choose(found, classify.parse_packages(update["body"]), update["failing"], RULES)
    return update | {"lane": lane, "why": why, "facts": found}


def report(results, bad):
    lines = []
    for kind in ("past", "open"):
        rows = [r for r in results if r["kind"] == kind]
        count = collections.Counter(r["lane"] for r in rows)
        lines += [f"## {kind}: {len(rows)}", "", ", ".join(f"{lane} {count[lane]}" for lane in (lanes.FAST, lanes.AGENT, lanes.HOLD, lanes.OWNER)), ""]
    lines += ["## Known bad updates", "", "| PR | Lane | What happened |", "|---|---|---|"]
    lines += [f"| #{r['pr']} | {r['lane']} | {bad[r['pr']]} |" for r in results if r["pr"] in bad]
    lines += ["", "## Open updates", "", "| Lane | PR | Title | Why |", "|---|---|---|---|"]
    for r in sorted((r for r in results if r["kind"] == "open"), key=lambda r: (r["lane"], r["pr"])):
        lines.append(f"| {r['lane']} | #{r['pr']} | {r['title'].replace('|', '/')} | {'; '.join(r['why']).replace('|', '/')} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--main", default="origin/main")
    parser.add_argument("--pr", type=int, action="append", default=[])
    parser.add_argument("--jobs", type=int, default=5, help="renders at once; each may use 6 GB")
    args = parser.parse_args(argv)
    if not shutil.which("docker") or not shutil.which("gh"):
        parser.error("docker and gh are needed")
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    image = _FLATE.search((ROOT / ".github/workflows/flux-local.yaml").read_text()).group(1)
    renders = args.out / f"renders-{image.removeprefix('sha256:')[:12]}"
    renders.mkdir(exist_ok=True)
    updates = plan(args.main, lanes.load()["bots"], set(args.pr))
    prs = pull_requests([u["pr"] for u in updates])
    moved = {u["pr"] for u in updates if u["kind"] == "open" and u["head"] != prs[u["pr"]]["headRefOid"]}
    if moved:
        print(f"left out, pushed to just now: {sorted(moved)}", file=sys.stderr)
        updates = [u for u in updates if u["pr"] not in moved]
    for update in updates:
        pr = prs[update["pr"]]
        # A merged PR passed its required checks, so only an open one can be held back by them.
        update |= {"body": pr["body"], "failing": pr["failing"] if update["kind"] == "open" else []}
    trees = list(dict.fromkeys(u[side] for u in updates for side in ("before", "after") if u[side]))
    with ThreadPoolExecutor(args.jobs) as pool:
        for done, _ in enumerate(pool.map(lambda tree: render(tree, renders, image), trees), 1):
            if done % 50 == 0:
                print(f"rendered {done} of {len(trees)}", file=sys.stderr)
    with ProcessPoolExecutor(initializer=_start, initargs=(args.main, renders)) as pool:
        results = list(pool.map(judge, updates, chunksize=4))
    bad = {entry["pr"]: entry["what"] for entry in yaml.safe_load((HERE / "known_bad.yaml").read_text())}
    (args.out / "results.json").write_text(json.dumps([{k: v for k, v in r.items() if k != "body"} for r in results], indent=1))
    (args.out / "report.md").write_text(report(results, bad))
    print(report(results, bad))
    return 1 if any(r["pr"] in bad and r["lane"] == lanes.FAST for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
