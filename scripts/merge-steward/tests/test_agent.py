"""The investigating agent: what it can reach, what it must answer, and what leaves the runner."""

import base64
import io
import json
import urllib.error
from pathlib import Path

import pytest
import yaml

import agent
from ghapi import GitHubError

WORKFLOW = yaml.safe_load((Path(__file__).resolve().parents[3] / ".github/workflows/merge-steward-agent.yaml").read_text())


def deployment(image, **spec):
    return {"metadata": {"name": "app", "namespace": "ns"},
            "spec": {"template": {"spec": {"containers": [{"name": "app", "image": image}], **spec}}}}


CHANGES = [{"apiVersion": "apps/v1", "kind": "Deployment", "namespace": "ns", "name": "app", "release": None,
            "before": deployment("app:1.0.0", tolerations=[{"key": "a"}]),
            "after": deployment("app:1.1.0", tolerations=[{"key": "a"}, {"key": "etcd"}])}]
FILES = [{"filename": "apps/app.yaml", "status": "modified", "additions": 1, "deletions": 1, "patch": "-1.0.0\n+1.1.0"}]


class Upstream:
    api = "https://api.github.com"

    def __init__(self, routes):
        self.routes, self.asked = routes, []

    def get(self, path):
        self.asked.append(path)
        key = path.removeprefix(self.api + "/repos/")
        if key not in self.routes:
            raise GitHubError(404, path)
        return self.routes[key]


def release(tag, body="notes", **extra):
    return {"tag_name": tag, "body": body, "published_at": "2026-12-01T00:00:00Z", **extra}


@pytest.fixture
def lookups(tmp_path):
    (tmp_path / "apps").mkdir()
    (tmp_path / "apps/app.yaml").write_text("image: app:1.0.0\nDEBUGGER: off\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").write_text("remote = hidden\n")
    (tmp_path / "out").symlink_to("/etc")
    routes = {"o/r/releases?per_page=100&page=1": [
        release("v1.2.0-rc.1", prerelease=True), release("v1.10.0", "too new"), release("v1.2.0", "drops FOO"),
        release("v1.1.0", "adds BAR"), release("chart-1.1.5", "a chart"), release("v1.0.0", "old")]}
    return agent.Lookups(Upstream(routes), tmp_path, CHANGES, FILES)


def test_the_rendered_change_carries_the_values_and_not_only_the_field(lookups):
    """#2184: the review was told only that tolerations changed and asked a person to compare them."""
    text = lookups.run("rendered_change", {})
    assert text.startswith("[E1]") and "app:1.0.0 => app:1.1.0" in text and '"etcd"' in text


def test_release_notes_cover_every_version_in_between(lookups):
    text = lookups.run("release_notes", {"repo": "o/r", "after": "1.0.0", "upto": "v1.2.0"})
    assert "drops FOO" in text and "adds BAR" in text
    assert "too new" not in text and "old" not in text and "rc.1" not in text
    only = lookups.run("release_notes", {"repo": "o/r", "after": "1.0.0", "upto": "1.2.0", "tag_prefix": "chart-"})
    assert "a chart" in only and "drops FOO" not in only


def test_a_release_list_that_was_cut_short_says_so(lookups):
    routes = lookups.gh.routes
    for page in range(1, 6):
        routes[f"big/r/releases?per_page=100&page={page}"] = [release(f"v3.{600 - page * 100 + n}.0") for n in range(100)]
    ask = {"repo": "big/r", "upto": "3.9999.0"}
    assert "INCOMPLETE: only the newest 500" in lookups.run("release_notes", {**ask, "after": "2.0.0"})
    assert "INCOMPLETE" in lookups.run("release_notes", {**ask, "after": "3.590.0"})
    assert "INCOMPLETE" not in lookups.run("release_notes", {"repo": "o/r", "after": "0.1.0", "upto": "1.2.0"})


def test_a_render_of_another_commit_is_never_used(tmp_path):
    (tmp_path / "changes.json").write_text(json.dumps({"changes": CHANGES, "base": 1, "head": 1}))
    (tmp_path / "meta.json").write_text(json.dumps({"failed": 0, "head_sha": "a" * 40}))
    assert agent.load_render(tmp_path, "a" * 40) == (CHANGES, "rendered")
    with pytest.raises(agent.Superseded):
        agent.load_render(tmp_path, "b" * 40)
    assert agent.load_render(tmp_path / "none", "a" * 40)[0] is None


@pytest.mark.parametrize("path", ["../outside", "/../etc/hosts", ".git/config", "out/hosts", "missing.yaml"])
def test_only_files_of_the_checkout_can_be_read(lookups, path):
    for name, args in (("read_file", {"path": path}), ("search_repo", {"text": "root", "path": path})):
        assert lookups.run(name, args).startswith("error:")
    assert lookups.ledger == {}


def test_search_never_reads_git_data_or_follows_links(lookups):
    assert "apps/app.yaml:2: DEBUGGER: off" in lookups.run("search_repo", {"text": "debugger"})
    assert "no line contains" in lookups.run("search_repo", {"text": "hidden"})
    assert "no line contains" in lookups.run("search_repo", {"text": "root:"})


@pytest.mark.parametrize("name,args", [
    ("release_notes", {"repo": "o/r/../../x", "after": "1.0", "upto": "2.0"}),
    ("list_releases", {"repo": "https://evil.example/x"}),
    ("upstream_file", {"repo": "o/r", "ref": "../../x", "path": "a"}),
    ("upstream_file", {"repo": "o/r", "ref": "v1", "path": "../../../user"}),
    ("upstream_file", {"repo": "o/r", "ref": "v1", "path": "a?ref=b"}),
    ("compare_commits", {"repo": "o/r", "base": "a b", "head": "c"})])
def test_a_request_cannot_leave_the_repository_it_names(lookups, name, args):
    assert lookups.run(name, args).startswith("error:") and lookups.gh.asked == []


def test_bad_calls_are_refused_and_leave_no_evidence(lookups):
    for name, args in (("shell", {}), ("decide", {}), ("run", {}), ("_github", {}), ("read_file", {}), ("read_file", None),
                       ("read_file", {"path": 1}), ("read_file", {"path": "a", "mode": "w"}),
                       ("list_releases", {"repo": "no/such"})):
        assert lookups.run(name, args).startswith("error:")
    assert lookups.ledger == {}


def test_long_results_are_paged_and_the_total_is_bounded(lookups):
    (lookups.root / "big.txt").write_text("x" * (agent.PAGE + 50))
    assert "continue with offset 14000" in lookups.run("read_file", {"path": "big.txt"})
    assert "left; continue" not in lookups.run("read_file", {"path": "big.txt", "offset": agent.PAGE})
    lookups.left = 0
    assert "budget is used up" in lookups.run("read_file", {"path": "big.txt"})


def test_every_lookup_that_can_be_long_can_be_continued():
    short = {"search_repo", "list_releases"}  # these are cut by count and say so
    assert {name for name, schema in agent.LOOKUPS.items() if "offset" not in schema["properties"]} == short


def test_upstream_files_and_folders(lookups):
    lookups.gh.routes["o/r/contents/CHANGELOG.md?ref=v1"] = {"encoding": "base64", "content": base64.b64encode(b"log").decode()}
    lookups.gh.routes["o/r/contents/?ref=v1"] = [{"name": "charts", "type": "dir"}, {"name": "README.md", "type": "file"}]
    assert "log" in lookups.run("upstream_file", {"repo": "o/r", "ref": "v1", "path": "CHANGELOG.md"})
    assert "charts/\nREADME.md" in lookups.run("upstream_file", {"repo": "o/r", "ref": "v1", "path": ""})


def test_open_points_come_from_the_render_and_the_update_type():
    points = agent.open_points([{"name": "app", "update": "major", "current": "1.0"}], CHANGES, "rendered")
    assert {"U1", "U2", "U3", "C1", "C2", "R1", "V1"} == set(points)
    assert "tolerations" in points["R1"] and "ns/app" in points["R1"]
    assert "R0" in agent.open_points([], None, "the render failed")


POINTS = {"U1": "What breaks?", "U2": "Is it used?"}


def answer(**changes):
    return {"decision": "safe", "summary": "Only the image moves.", "revert": "Goes back cleanly.", "migration": "none", "take_back": "yes", "question": "",
            "cluster_lookups": [], "points": [{"id": "U1", "answer": "FOO is gone.", "evidence": ["E1"]},
                                              {"id": "U2", "answer": "FOO is not set.", "evidence": ["E1"]}], **changes}


@pytest.mark.parametrize("change,why", [
    ({"decision": "merge"}, "decision must be"), ({"points": []}, "U1 has no answer"),
    ({"points": [{"id": "U1", "answer": "x", "evidence": ["E9"]}, {"id": "U2", "answer": "x", "evidence": ["E1"]}]}, "not a lookup"),
    ({"points": [{"id": "U1", "answer": "x", "evidence": []}, {"id": "U2", "answer": "x", "evidence": ["E1"]}]}, "cites no lookup"),
    ({"decision": "ask_owner"}, "needs one"), ({"question": "Please review?"}, "question is for ask_owner"),
    ({"take_back": "maybe"}, "take_back must be"), ({"revert": " "}, "revert is empty"), ({"summary": ""}, "summary is empty"), ({"points": "none"}, "must be a list")])
def test_a_decision_without_evidence_is_not_accepted(change, why):
    assert any(why in p for p in agent.problems(answer(**change), POINTS, {"E1": {}}))
    assert agent.problems(answer(), POINTS, {"E1": {}}) == []


def test_a_malformed_answer_is_sent_back_and_never_crashes():
    good = answer()["points"]
    for points in ([*good, {"id": []}], [*good, "x"], [good[0], good[0], good[1]], [{**good[0], "evidence": ["E1", 7]}, good[1]],
                   [{**good[0], "evidence": "E1"}, good[1]], [{**good[0], "evidence": None}, good[1]]):
        assert agent.problems(answer(points=points), POINTS, {"E1": {}})


def test_every_changed_file_is_named_in_the_first_message():
    files = [{**FILES[0], "filename": f"apps/{n}.yaml", "patch": "x" * 9000} for n in range(40)]
    text = agent.brief({"number": 1, "title": "t", "body": ""}, files, POINTS)
    assert all(f["filename"] in text for f in files) and len(text) < 2 * agent.PAGE


def call(name, args, number=1):
    return {"tool_calls": [{"id": f"c{number}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


class Script:
    def __init__(self, *replies):
        self.replies, self.seen, self.choices = list(replies), [], []

    def __call__(self, messages, tools, choice, timeout):
        self.seen, _ = messages, self.choices.append(choice)
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def test_the_loop_looks_things_up_and_returns_a_scrubbed_decision(lookups):
    leak = answer(summary="Fine. See https://evil.example and ping @someone at 10.0.0.5")
    model = Script(call("rendered_change", {}), call("decide", leak))
    result, stats = agent.investigate(model, lookups, "go", POINTS)
    assert result["available"] and result["decision"] == "safe" and stats["lookups"] == {"rendered_change": 1}
    assert not any(bad in result["summary"] for bad in ("evil.example", "@", "10.0.0.5"))
    assert result["points"][0]["evidence"] == ["E1 rendered_change "]
    text = agent.summary(1, "t", result, stats)
    assert "**safe**" in text and "FOO is gone" in text


def test_a_decision_without_lookups_is_sent_back_and_then_given_up(lookups):
    model = Script(call("decide", answer()))
    result, stats = agent.investigate(model, lookups, "go", POINTS)
    assert result == {"available": False, "reason": "no acceptable decision"} and stats["rejected_answers"] == agent.MAX_REJECTED
    assert "not a lookup you made" in model.seen[-2]["content"] and model.seen[-2]["role"] == "tool"


def test_the_loop_ends_when_the_model_never_decides(lookups):
    model = Script(call("rendered_change", {}))
    result, stats = agent.investigate(model, lookups, "go", POINTS)
    assert not result["available"] and stats["turns"] == agent.MAX_TURNS
    assert model.choices[0] == "auto" and model.choices[-1]["function"]["name"] == "decide"
    clock = iter([0, 0, 10_000, 10_000, 10_000])
    result, _ = agent.investigate(Script(call("rendered_change", {})), lookups, "go", POINTS, clock=lambda: next(clock))
    assert result["reason"] == "ran out of time"


def test_the_model_client_sends_the_key_only_as_a_header_and_hides_error_text():
    sent = []

    def ok(request, timeout):
        sent.append(request)
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": 5}}).encode())

    model = agent.Model("http://m/v1", "the-key", "alias", ok)
    assert model([], [], "auto", 5) == {"content": "hi"} and model.tokens["prompt_tokens"] == 5
    assert b"the-key" not in sent[0].data and sent[0].full_url == "http://m/v1/chat/completions"

    def refused(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "the-key is wrong", {}, None)

    with pytest.raises(RuntimeError) as err:
        agent.Model("http://m/v1", "the-key", "alias", refused)([], [], "auto", 5)
    assert str(err.value) == "model answered 401"


def test_a_rate_limit_is_waited_out_within_the_call_timeout():
    now, limited = [0], [3]

    def busy(request, timeout):
        if limited[0]:
            limited[0] -= 1
            raise urllib.error.HTTPError(request.full_url, 429, "", {}, None)
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode())

    def model():
        return agent.Model("http://m/v1", "k", "alias", busy, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))

    assert model()([], [], "auto", 300) == {"content": "hi"} and now[0] == 3 * agent.RATE_WAIT
    now[0], limited[0] = 0, 1000
    with pytest.raises(RuntimeError, match="model answered 429"):
        model()([], [], "auto", 300)
    assert 200 < now[0] < 300


def test_the_trial_cannot_write_anything():
    assert WORKFLOW[True].keys() == {"workflow_dispatch"} and WORKFLOW["permissions"] == {}
    for name, job in WORKFLOW["jobs"].items():
        assert set(job["permissions"].values()) == {"read"}, name
        assert ("secrets." in yaml.safe_dump(job)) == (name == "agent"), name
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), name
    assert WORKFLOW["jobs"]["plan"]["if"] == "github.ref_name == github.event.repository.default_branch"
