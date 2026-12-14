"""Required CodeRabbit evidence is per commit, app and completed check run."""

import json
from types import SimpleNamespace

import pytest
import yaml

import coderabbit_gate as gate
import review_job

SHA = "a" * 40
OTHER = "b" * 40


def run(**overrides):
    return {"id": 22, "name": "CodeRabbit", "app": {"id": gate.APP}, "status": "completed",
            "head_sha": SHA, "conclusion": "neutral", "output": {"title": "Review rate limited"}, **overrides}


class Repo:
    repo = "org/repo"

    def __init__(self):
        self.pr = {"number": 42, "state": "open", "draft": False,
                   "user": {"type": "User", "login": "person"},
                   "head": {"sha": SHA, "repo": {"full_name": self.repo, "fork": False}},
                   "base": {"ref": "main", "repo": {"full_name": self.repo}}}
        self.runs = [run()]
        self.posts = []

    def paginate(self, path, key=None):
        if path.endswith("/pulls") or path.startswith("pulls?"):
            return [self.pr]
        assert key == "check_runs" and "filter=all" in path
        return self.runs

    def get(self, path):
        assert path == "pulls/42"
        return self.pr

    def post(self, path, data):
        assert path == "check-runs" and data["name"] == "CodeRabbit review evidence" and data["head_sha"] == SHA
        self.posts.append(data["conclusion"])


@pytest.mark.parametrize("check", [
    None, run(status="queued"), run(status="in_progress"), run(conclusion="failure"),
    run(conclusion="cancelled"), run(conclusion="skipped"), run(output=None),
    run(output={"title": "review skipped", "summary": "Note\nResult: Rate limited - ..."}),
])
def test_only_explicit_rate_limit_can_start_review(check):
    assert gate.decision(Repo().pr, check)[0] == "blocked"


def test_latest_same_head_official_app_only():
    gh = Repo()
    gh.runs.extend([run(id=31, app={"id": 1}), run(id=32, head_sha=OTHER), run(id=33, name="Other"),
                    run(id=21, conclusion="success")])
    assert gate.latest(gh, SHA) == run()
    gate.evaluate(gh, gh, {"check_run": run(id=21, conclusion="success")})
    assert not gh.posts


def test_renovate_exemption_requires_bot_and_same_repo():
    pr = Repo().pr
    check = run(conclusion="skipped")
    pr["labels"] = [{"name": "renovate"}]
    assert gate.decision(pr, check)[0] == "blocked"
    pr["user"] = {"type": "Bot", "login": "renovate[bot]"}
    assert gate.decision(pr, check)[0] == "success"
    pr["head"]["repo"]["full_name"] = "another/repo"
    assert gate.decision(pr, check)[0] == "blocked"


def test_backfill_only_publishes_success():
    gh = Repo()
    event = {"inputs": {"pr": "0"}}
    gate.evaluate(gh, gh, event)
    assert not gh.posts
    gh.runs = [run(conclusion="success")]
    gate.evaluate(gh, gh, event)
    assert gh.posts == ["success"]


def test_fork_never_uses_model(tmp_path, monkeypatch):
    gh = Repo()
    gh.pr["head"]["repo"] = {"full_name": "fork/repo", "fork": True}
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    gate.evaluate(gh, gh, {"check_run": run()})
    assert gh.posts == ["failure"] and not (tmp_path / "output").exists()


def collect(tmp_path, monkeypatch, **overrides):
    monkeypatch.setenv("CODERABBIT_SHA", SHA)
    answer = {"risk_level": "low", "merge_recommendation": "no_concerns_found",
              "key_issues_to_review": [{"issue_header": "Assessment", "issue_content": "Tests cover the change."}],
              "security_concerns": "No", "failure_modes": [], **overrides}
    (tmp_path / "review.json").write_text(json.dumps({"review": answer}))
    review_job.collect(SimpleNamespace(out=tmp_path, status="ok", sha=SHA, model="test"))


def test_rate_limited_head_requires_independent_assessment(tmp_path, monkeypatch):
    gh = Repo()
    gh.runs = [run(output={"summary": "Result: Rate limited - Review rate limited"})]
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    gate.evaluate(gh, gh, {"check_run": run()})
    assert gh.posts == ["failure"]
    assert (tmp_path / "output").read_text() == f"pr=42\nsha={SHA}\nrun=22\n"
    assert not gate.fallback(tmp_path, SHA)[0]
    collect(tmp_path, monkeypatch)
    assert not gate.fallback(tmp_path, OTHER)[0]
    gate.finish(gh, gh, 42, SHA, 22, tmp_path)
    assert gh.posts == ["failure", "success"]
    gh.runs.append(run(id=23))
    gate.finish(gh, gh, 42, SHA, 22, tmp_path)
    gh.pr["head"]["sha"] = OTHER
    gate.finish(gh, gh, 42, SHA, 23, tmp_path)
    assert len(gh.posts) == 2


@pytest.mark.parametrize("override", [
    {"merge_recommendation": "needs_review"}, {"merge_recommendation": "changes_required"},
    {"risk_level": "high"}, {"risk_level": "bogus"}, {"security_concerns": "unsafe logging"},
    {"security_concerns": None}, {"failure_modes": ["malformed"]}, {"failure_modes": [{"what": "problem"}]},
    {"key_issues_to_review": []}, {"key_issues_to_review": [{"issue_header": "Assessment"}]},
    {"key_issues_to_review": [{"issue_header": "Assessment", "issue_content": "OK"}, "malformed"]},
])
def test_incomplete_or_concerning_answer_is_not_a_pass(tmp_path, monkeypatch, override):
    collect(tmp_path, monkeypatch, **override)
    assert not gate.fallback(tmp_path, SHA)[0]


def test_prompt_includes_each_protected_rule():
    rules = yaml.safe_load((gate.ROOT / ".coderabbit.yaml").read_text())["reviews"]["path_instructions"]
    assert rules and all(row["instructions"] in gate.instructions() for row in rules)
