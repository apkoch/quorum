"""Triage: which issue to take from the backlog, and what past runs say it will cost."""

import json
import math
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from quorum import cli, config
from quorum.demo import ALPHA, BETA, FILES, HERE, ISSUE
from quorum.llm import MalformedReply, Scripted
from quorum.pipeline import RunStopped
from quorum.plan import Plan, change_tokens
from quorum.triage import PastRun, estimate, load_history, parse_scopes
from quorum.workspace import Issue, git


def past(tokens=1_000, usd=1.0, outcome="opened", issue=100, cap=5.0) -> PastRun:
    return PastRun(issue, tokens, usd, outcome, cap, 0.0)


def scoped(*items: tuple[int, str, list[str], list[str]]) -> str:
    return json.dumps(
        {
            "issues": [
                {"number": n, "size": s, "reason": "why", "files": {"modify": m, "create": c}}
                for n, s, m, c in items
            ]
        }
    )


SMALL = scoped((7, "small", FILES, []))


def problems(ranked) -> dict[int, str]:
    return {c.issue.number: "; ".join(c.problems) for c in ranked}


def test_the_smallest_single_module_issue_comes_first(orchestrator):
    backlog = [Issue(n, f"issue {n}", "") for n in (1, 2, 3, 4, 5, 7)]
    reply = scoped(
        (1, "small", ["slugkit/slugify.py"], ["tools/report.py"]),
        (2, "large", ["slugkit/slugify.py"], []),
        (3, "medium", ["slugkit/slugify.py"], []),
        (4, "small", ["slugkit/guess.py"], []),
        (7, "small", FILES, []),
    )
    run, _ = orchestrator([reply], [])
    ranked = run.triage(backlog, [])
    assert [c.issue.number for c in ranked if c.fits] == [7, 3]
    why = problems(ranked)
    assert "crosses module boundaries: slugkit, tools" in why[1]
    assert "too large" in why[2]
    assert "slugkit/guess.py, which does not exist" in why[4]
    assert "did not scope it" in why[5]


def test_the_model_with_the_smallest_context_limits_the_issue(orchestrator, settings):
    beta = replace(settings.models["beta"], context_tokens=100)
    run, _ = orchestrator([SMALL], [], models={**settings.models, "beta": beta})
    why = problems(run.triage([ISSUE], []))[7]
    assert "too big for the models" in why and "beta has room for 50" in why
    assert "alpha" not in why


def test_an_issue_likely_to_exceed_the_budget_is_passed_over(orchestrator):
    run, _ = orchestrator([SMALL], [])
    size = change_tokens(run.ws.path, Plan("", (), tuple(FILES), (), ()))
    ran_out = past(size, outcome="over budget")
    history = [ran_out, ran_out, past(size, usd=2.0)]
    with pytest.raises(RunStopped, match="no open issue fits"):
        run.pick([ISSUE], history)
    run, _ = orchestrator([SMALL], [])
    assert "likely to exceed" in problems(run.triage([ISSUE], history))[7]
    run, _ = orchestrator([SMALL], [])
    assert run.pick([ISSUE], [past(size, usd=u) for u in (1.0, 2.0, 3.0)]) == ISSUE


def test_the_estimate_is_the_median_of_similar_runs():
    def cost(history, cap=5.0):
        return estimate(1_000, history, cap, min_runs=3)

    assert cost([past(usd=1.0), past(usd=2.0)]) is None  # too few to say
    similar = [past(usd=1.0), past(tokens=500, usd=2.0), past(tokens=2_000, usd=4.5)]
    assert cost(similar).usd == 2.0
    assert cost([*similar, past(tokens=2_001, usd=9.0), past(tokens=None, usd=9.0)]).runs == 3
    assert cost([*similar, past(usd=0.1, outcome="stopped")]).runs == 3


def test_a_run_that_ran_out_counts_as_over_budget_not_as_what_it_spent():
    ran_out = past(usd=4.9, outcome="over budget")
    assert math.isinf(estimate(1_000, [ran_out, ran_out, past()], 5.0, 3).usd)
    # Under a higher cap than it had, it might have finished: it says nothing.
    assert estimate(1_000, [ran_out, ran_out, past()], 10.0, 3) is None


def test_issues_already_run_are_not_sent_to_the_model(orchestrator):
    run, models = orchestrator([], [])
    ranked = run.triage([ISSUE], [past(issue=7, outcome="stopped")])
    assert "already run" in problems(ranked)[7]
    assert models["alpha"].calls == []
    run, _ = orchestrator([SMALL], [])
    assert run.triage([ISSUE], [past(issue=7, outcome="dry run")])[0].fits


def test_an_unreadable_scope_is_retried_once(orchestrator):
    run, _ = orchestrator(["no idea", SMALL], [])
    assert run.pick([ISSUE], []) == ISSUE
    run, _ = orchestrator(["no idea", "still none"], [])
    with pytest.raises(RunStopped, match="could not be read"):
        run.pick([ISSUE], [])
    with pytest.raises(MalformedReply, match="unknown size"):
        parse_scopes(scoped((7, "tiny", [], [])))


def test_run_next_goes_from_backlog_to_pull_request_and_is_learned_from(
    repo: Path, monkeypatch, capsys
):
    shutil.copy(HERE / "quorum.toml", repo / "quorum.toml")

    def connect(_):
        alpha = Scripted("alpha", [SMALL, *ALPHA])
        return {"alpha": alpha, "beta": Scripted("beta", list(BETA))}

    monkeypatch.setattr(config, "connect", connect)
    monkeypatch.setattr(Issue, "backlog", lambda repo, limit, label: [ISSUE])
    assert (
        cli.main(["run", "--next", "--label", "ok", "--yes", "--dry-run", "--repo", str(repo)]) == 0
    )
    out = capsys.readouterr().out
    assert "Closes #7" in out and "| triage | " in out
    assert "quorum/issue-7-" in git("branch", cwd=repo)
    assert "quorum/triage-" not in git("branch", cwd=repo)

    [run] = load_history(repo / ".quorum" / "runs")
    assert (run.issue, run.outcome, run.cap) == (7, "dry run", 5.0)
    assert run.tokens == change_tokens(repo, Plan("", (), tuple(FILES), (), ()))
    [log] = (repo / ".quorum" / "runs").glob("*.jsonl")
    events = [json.loads(line) for line in log.read_text().splitlines()]
    calls = [e for e in events if e["kind"] == "call"]
    assert run.usd == pytest.approx(sum(e["usd"] for e in calls if e["phase"] != "triage"))
    assert run.usd < sum(e["usd"] for e in calls)

    assert cli.main(["triage", "--repo", str(repo)]) == 0  # ranks, and runs nothing
    assert "Next: #7" in capsys.readouterr().out
    assert len(load_history(repo / ".quorum" / "runs")) == 1


def test_unattended_triage_needs_a_label(capsys):
    with pytest.raises(SystemExit):
        cli.main(["run", "--next", "--yes"])
    assert "--next --yes needs --label" in capsys.readouterr().err


def test_issues_already_run_do_not_use_up_the_limit(orchestrator, settings):
    backlog = [Issue(9, "newer", ""), ISSUE, Issue(6, "older", "")]
    run, models = orchestrator([SMALL], [], triage=replace(settings.triage, limit=1))
    ranked = run.triage(backlog, [past(issue=9)])
    assert [c.issue.number for c in ranked] == [7, 9] and ranked[0].fits
    assert "older" not in json.dumps(models["alpha"].calls)


@pytest.mark.parametrize(
    ("cap", "outcome"), [("plan_usd", "stopped"), ("total_usd", "over budget")]
)
def test_only_the_total_cap_is_recorded_as_over_budget(repo, settings, monkeypatch, cap, outcome):
    changes = {"plan_usd": 0.001, "total_usd": 0.001} if cap == "total_usd" else {cap: 0.001}
    monkeypatch.setattr(config, "load", lambda _: replace(settings, **changes))
    monkeypatch.setattr(config, "connect", lambda _: {})
    monkeypatch.setattr(Issue, "from_github", lambda *_: ISSUE)
    assert cli.main(["run", "--issue", "7", "--yes", "--repo", str(repo)]) == 1
    [run] = load_history(repo / ".quorum" / "runs")
    assert run.outcome == outcome
