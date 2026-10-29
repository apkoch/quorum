"""Whole runs on the sample repository, with scripted models."""

import json

import pytest

from quorum.budget import BudgetExceeded
from quorum.demo import ALPHA, BETA, FILES, ISSUE, edits, findings, plan
from quorum.gates import Decision
from quorum.pipeline import RunStopped, describe

AGREE = findings()


def test_the_demo_run_ends_agreed_green_and_within_budget(orchestrator):
    run, models = orchestrator(ALPHA, BETA)
    result = run.run(ISSUE)
    assert result.plan_review.agreed and len(result.plan_review.rounds) == 2
    assert result.code_review.agreed and len(result.code_review.rounds) == 2
    assert result.attempts == 2 and all(r.passed for r in result.ci)
    assert '.strip("-")' in result.diff
    assert not models["alpha"].replies and not models["beta"].replies  # every reply was used
    body = describe(ISSUE, result, run.budget, run.s)
    assert "Closes #7" in body and "[P3] Say what an all-punctuation title becomes" in body
    assert 0 < run.budget.total_spent < run.s.total_usd


def test_a_plan_with_a_missing_file_never_reaches_the_paid_reviewer(orchestrator):
    run, models = orchestrator(ALPHA[:2], BETA[:1], plan_usd=1.0)
    outcome = run.plan(ISSUE)
    assert outcome.agreed
    assert len(models["beta"].calls) == 1  # round 1 was settled by the free check alone
    assert outcome.rounds[0].findings[0].source == "check"


def test_a_plan_that_goes_nowhere_stops_at_the_plan_cap(orchestrator):
    wrong = plan(["slugkit/text.py"])
    run, _ = orchestrator([wrong] * 50, [], plan_usd=0.01, plan=run_loop(rounds=50))
    with pytest.raises(BudgetExceeded, match="plan budget"):
        run.run(ISSUE)
    assert run.budget.spent["plan"] <= 0.01
    assert set(run.budget.spent) == {"plan"}


def run_loop(rounds: int, reviewers=("beta",)):
    from quorum.config import Loop

    return Loop("alpha", reviewers, rounds)


def test_a_rejected_plan_stops_before_any_code_is_written(orchestrator):
    run, models = orchestrator(ALPHA[:2], BETA[:1], decisions=[Decision("reject", "too broad")])
    with pytest.raises(RunStopped, match="too broad"):
        run.run(ISSUE)
    assert len(models["alpha"].calls) == 2 and "implement" not in run.budget.spent


def test_a_human_revision_goes_back_to_the_planner(orchestrator):
    alpha = [*ALPHA[:2], plan(FILES), *ALPHA[2:]]
    decisions = [Decision("revise", "mention unicode"), Decision("approve")]
    run, models = orchestrator(alpha, BETA, decisions=decisions)
    run.run(ISSUE)
    revision_request = models["alpha"].calls[2][1]["content"]
    assert "mention unicode" in revision_request and "(from human)" in revision_request


def test_edits_outside_the_plan_are_rejected(orchestrator):
    stray = json.dumps({"files": [{"path": "slugkit/__init__.py", "content": ""}]})
    run, models = orchestrator([*ALPHA[:2], stray, *ALPHA[2:]], BETA)
    result = run.run(ISSUE)
    assert result.attempts == 3
    assert "slugkit/__init__.py is not in the plan" in models["alpha"].calls[3][1]["content"]


def test_nothing_is_reviewed_until_the_tests_pass(orchestrator):
    broken = edits("lower")  # str.lower takes no argument: every slugify test fails
    run, models = orchestrator([*ALPHA[:2], broken, broken, broken], BETA[:1])
    with pytest.raises(RunStopped, match="still fail after 3 attempts"):
        run.run(ISSUE)
    assert len(models["beta"].calls) == 1  # the plan review only
    assert "review" not in run.budget.spent


def test_unresolved_p1s_reach_the_pull_request(orchestrator):
    p1 = findings(("P1", "Still wrong", "details"))
    run, _ = orchestrator(
        [*ALPHA[:3], AGREE, edits("strip"), AGREE],
        [BETA[0], p1, p1],
        review=run_loop(rounds=2, reviewers=("beta", "alpha")),
    )
    result = run.run(ISSUE)
    assert not result.code_review.agreed
    body = describe(ISSUE, result, run.budget, run.s)
    assert "**no agreement**" in body and "[P1] Still wrong" in body
