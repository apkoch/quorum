"""Whole runs on the sample repository, with scripted models."""

import json

import pytest

from quorum.budget import BudgetExceeded
from quorum.config import Loop
from quorum.demo import (
    ALPHA,
    BETA,
    FIX,
    IMPLEMENT,
    ISSUE,
    PLAN_FIRST,
    PLAN_REVIEW,
    PLAN_REVISED,
    REVIEW_1_ALPHA,
    REVIEW_2_ALPHA,
    edits,
    findings,
    plan,
    tools,
)
from quorum.gates import Decision
from quorum.pipeline import RunStopped, describe

AGREE = findings()
PLANNING = [*PLAN_FIRST, *PLAN_REVISED]


def sent(model) -> str:
    """Everything a scripted model was sent, as one string."""
    return json.dumps(model.calls)


def test_the_demo_run_ends_agreed_green_and_within_budget(orchestrator):
    run, models = orchestrator(ALPHA, BETA)
    result = run.run(ISSUE)
    assert result.plan_review.agreed and len(result.plan_review.rounds) == 2
    assert result.code_review.agreed and len(result.code_review.rounds) == 2
    assert result.attempts == 2 and all(r.passed for r in result.ci)
    assert '.strip("-")' in result.diff
    assert not models["alpha"].replies and not models["beta"].replies  # every reply was used
    assert result.searches["plan"] == [4, 1]  # four tool calls, one of them a missed path
    body = describe(ISSUE, result, run.budget, run.s)
    assert "Closes #7" in body and "[P3] Say what an all-punctuation title becomes" in body
    assert "| plan | " in body and " | 4 | 1 |" in body
    assert 0 < run.budget.total_spent < run.s.total_usd


def test_tool_results_go_back_to_the_model(orchestrator):
    run, models = orchestrator(PLANNING, PLAN_REVIEW)
    run.plan(ISSUE)
    alpha = sent(models["alpha"])
    assert "No file src/slugkit/slugify.py. Closest: slugkit/slugify.py." in alpha
    assert "def slugify(text: str)" in alpha  # the file it read next
    assert "tests/test_slugify.py" in alpha  # what list_files(tests) found


def test_the_last_turn_offers_no_tools_and_must_answer(orchestrator):
    searching = [tools(("list_files", {"path": "."}))] * 5
    run, models = orchestrator([*searching, plan(["slugkit/slugify.py"])], PLAN_REVIEW)
    outcome = run.plan(ISSUE)
    assert outcome.draft.modify == ("slugkit/slugify.py",)
    assert len(models["alpha"].calls) == 6  # the plan phase's turn cap
    assert models["alpha"].calls[-1][-1]["content"] == "No turns left: answer now."


def test_a_plan_with_a_missing_file_never_reaches_the_paid_reviewer(orchestrator):
    run, models = orchestrator(PLANNING, PLAN_REVIEW)
    outcome = run.plan(ISSUE)
    assert outcome.agreed and outcome.rounds[0].findings[0].source == "check"
    assert len(models["beta"].calls) == len(PLAN_REVIEW)  # round 1 cost beta nothing


def test_a_plan_that_goes_nowhere_stops_at_the_plan_cap(orchestrator):
    wrong = plan(["slugkit/text.py"])
    run, _ = orchestrator([wrong] * 50, [], plan_usd=0.01, plan=Loop("alpha", ("beta",), 50, 6))
    with pytest.raises(BudgetExceeded, match="plan budget"):
        run.run(ISSUE)
    assert run.budget.spent["plan"] <= 0.01
    assert set(run.budget.spent) == {"plan"}


def test_a_rejected_plan_stops_before_any_code_is_written(orchestrator):
    run, _ = orchestrator(PLANNING, PLAN_REVIEW, decisions=[Decision("reject", "too broad")])
    with pytest.raises(RunStopped, match="too broad"):
        run.run(ISSUE)
    assert "implement" not in run.budget.spent


def test_a_human_revision_goes_back_to_the_planner(orchestrator):
    alpha = [*PLANNING, plan(["slugkit/slugify.py", "tests/test_slugify.py"]), *ALPHA[5:]]
    decisions = [Decision("revise", "mention unicode"), Decision("approve")]
    run, models = orchestrator(alpha, BETA, decisions=decisions)
    run.run(ISSUE)
    assert "mention unicode" in sent(models["alpha"])
    assert "(from human)" in sent(models["alpha"])


def test_edits_outside_the_plan_are_rejected(orchestrator):
    stray = json.dumps({"files": [{"path": "slugkit/__init__.py", "content": ""}]})
    rest = [*IMPLEMENT, *REVIEW_1_ALPHA, *FIX, *REVIEW_2_ALPHA]
    run, models = orchestrator([*PLANNING, stray, *rest], BETA)
    result = run.run(ISSUE)
    assert result.attempts == 3
    assert "slugkit/__init__.py is not in the plan" in sent(models["alpha"])


def test_nothing_is_reviewed_until_the_tests_pass(orchestrator):
    broken = edits("lower")  # str.lower takes no argument: every slugify test fails
    run, models = orchestrator([*PLANNING, broken, broken, broken], PLAN_REVIEW)
    with pytest.raises(RunStopped, match="still fail after 3 attempts"):
        run.run(ISSUE)
    assert len(models["beta"].calls) == len(PLAN_REVIEW)  # the plan review only
    assert "review" not in run.budget.spent


def test_unresolved_p1s_reach_the_pull_request(orchestrator):
    p1 = findings(("P1", "Still wrong", "details"))
    run, _ = orchestrator(
        [*PLANNING, *IMPLEMENT, AGREE, edits("strip"), AGREE],
        [*PLAN_REVIEW, p1, p1],
        review=Loop("alpha", ("beta", "alpha"), 2, 10),
    )
    result = run.run(ISSUE)
    assert not result.code_review.agreed
    body = describe(ISSUE, result, run.budget, run.s)
    assert "**no agreement**" in body and "[P1] Still wrong" in body
