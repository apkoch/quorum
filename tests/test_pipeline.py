"""Whole runs on the sample repository, with scripted models."""

import json
from dataclasses import replace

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
from quorum.plan import Plan
from quorum.tools import MAX_OUTPUT
from quorum.workspace import git

AGREE = findings()
READ = IMPLEMENT[0]  # reads both files the plan changes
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


def test_edits_to_files_not_fully_read_are_refused(orchestrator):
    run, models = orchestrator([*PLANNING, edits("strip"), *ALPHA[len(PLANNING) :]], BETA)
    target = run.ws.path / "slugkit/slugify.py"
    before = target.read_text()
    write, contents = type(run.ws).write, []

    def spy(ws, files):
        contents.append(target.read_text())
        write(ws, files)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(run.ws), "write", spy)
        result = run.run(ISSUE)
    assert result.attempts == 3 and len(contents) == 2
    assert contents[0] == before  # the unread edit was never written
    assert "not fully read: slugkit/slugify.py, tests/test_slugify.py" in sent(models["alpha"])


def test_nothing_is_reviewed_until_the_tests_pass(orchestrator):
    broken = edits("lower")  # str.lower takes no argument: every slugify test fails
    run, models = orchestrator([*PLANNING, *[READ, broken] * 3], PLAN_REVIEW)
    with pytest.raises(RunStopped, match="still failing after 3 attempts"):
        run.run(ISSUE)
    assert len(models["beta"].calls) == len(PLAN_REVIEW)  # the plan review only
    assert "review" not in run.budget.spent


def test_unresolved_p1s_reach_the_pull_request(orchestrator):
    p1 = findings(("P1", "Still wrong", "details"))
    run, _ = orchestrator(
        [*PLANNING, *IMPLEMENT, AGREE, READ, edits("strip"), AGREE],
        [*PLAN_REVIEW, p1, p1],
        review=Loop("alpha", ("beta", "alpha"), 2, 10),
    )
    result = run.run(ISSUE)
    assert not result.code_review.agreed
    body = describe(ISSUE, result, run.budget, run.s)
    assert "**no agreement**" in body and "[P1] Still wrong" in body


def ci_runs(run) -> list[tuple[str, list[str], bool]]:
    return [(e["phase"], e["only"], e["passed"]) for e in run.log.events if e["kind"] == "ci"]


MODULE = ["tests/test_slugify.py"]  # what the demo's configuration maps slugkit to


def add_test_outside_the_module_map(repo) -> None:
    """It fails while slugify trims only the end, which the module's own tests don't notice."""
    (repo / "tests" / "test_titles.py").write_text(
        "from slugkit import slugify\n\n\n"
        'def test_titles():\n    assert slugify("¡Hola!") == "hola"\n'
    )
    git("add", "--all", cwd=repo)
    git("commit", "--quiet", "-m", "titles", cwd=repo)


def test_module_tests_gate_review_and_the_full_suite_gates_the_pull_request(orchestrator):
    run, _ = orchestrator(ALPHA, BETA)
    run.run(ISSUE)
    assert ci_runs(run) == [
        ("implement", MODULE, True),
        ("review", MODULE, True),  # the fix, before the next round
        ("review", [], True),  # once the models agree
    ]


def test_a_module_without_configured_tests_runs_the_full_suite_once_per_change(orchestrator):
    for configured in ({}, {"slugkit": ("tests/gone.py",)}):
        run, _ = orchestrator(ALPHA, BETA, module_tests=configured)
        run.run(ISSUE)
        assert ci_runs(run) == [("implement", [], True), ("review", [], True)]


def test_a_full_suite_failure_is_a_p1_whose_fix_is_reviewed(orchestrator, repo):
    add_test_outside_the_module_map(repo)
    run, models = orchestrator(
        [*PLANNING, *IMPLEMENT, AGREE, READ, edits("strip"), AGREE], [*PLAN_REVIEW, AGREE, AGREE]
    )
    result = run.run(ISSUE)
    assert result.code_review.agreed and len(result.code_review.rounds) == 2
    [p1] = result.code_review.rounds[0].findings
    assert (p1.severity, p1.source) == ("P1", "check") and "test_titles.py::test_titles" in p1.title
    assert "The full suite's output:" in sent(models["alpha"])
    gate = ci_runs(run)[2]
    assert gate[0] == "review" and "tests/test_titles.py" in gate[1]  # the fix must pass it too
    assert ci_runs(run)[-1] == ("review", [], True)


@pytest.mark.parametrize("verdict", [AGREE, findings(("P1", "Still wrong", "details"))])
def test_no_pull_request_on_a_red_suite_when_rounds_run_out(orchestrator, repo, verdict):
    add_test_outside_the_module_map(repo)
    run, _ = orchestrator(
        [*PLANNING, *IMPLEMENT, AGREE],
        [*PLAN_REVIEW, verdict],
        review=Loop("alpha", ("beta", "alpha"), 1, 10),
    )
    with pytest.raises(RunStopped, match="full test suite fails: .*test_titles"):
        run.run(ISSUE)
    assert [r for r in ci_runs(run) if not r[1]] == [("review", [], False)]  # run once, not twice


def test_guidelines_go_only_to_the_model_they_are_for(orchestrator, settings):
    beta = replace(settings.models["beta"], guidelines=("Check {callers} too.",))
    run, models = orchestrator(ALPHA, BETA, models={**settings.models, "beta": beta})
    run.run(ISSUE)
    systems = {name: {c[0]["content"] for c in m.calls} for name, m in models.items()}
    assert all(s.endswith("- Check {callers} too.") for s in systems["beta"])
    assert all(
        s.endswith("- Give every path in full, from the repository root.") for s in systems["alpha"]
    )


def test_a_refused_fix_still_carries_what_the_reviewers_raised(orchestrator):
    refused = edits("strip")  # sent without reading the files first
    alpha = [*PLANNING, *IMPLEMENT, *REVIEW_1_ALPHA, refused, *FIX, *REVIEW_2_ALPHA]
    run, models = orchestrator(alpha, BETA)
    run.run(ISSUE)
    retry = next(c for c in models["alpha"].calls if "not fully read" in c[1]["content"])
    assert "Leading hyphens survive" in retry[1]["content"]


def test_a_change_must_fit_in_the_implementers_reply(orchestrator):
    run, _ = orchestrator([], [], max_output_tokens=50)
    plan_ = Plan("s", (), ("slugkit/slugify.py", "tests/test_slugify.py"), (), ())
    assert "alpha has room for 50" in run.check(plan_)[0].title


def test_a_module_mapped_to_no_tests_runs_the_full_suite(orchestrator, repo):
    (repo / "tests" / "fixtures").mkdir()
    (repo / "tests" / "fixtures" / "titles.txt").write_text("x")
    git("add", "--all", cwd=repo)
    git("commit", "--quiet", "-m", "fixtures", cwd=repo)
    run, _ = orchestrator([], [], module_tests={"slugkit": ("tests/fixtures",)})
    only = run.module_tests(Plan("s", (), ("slugkit/slugify.py",), (), ()))
    assert only == ("tests/fixtures",)
    assert run.test("implement", only).passed and run.suite_green
    assert ci_runs(run) == [("implement", [], True)]


def test_a_conversation_stops_searching_before_its_context_is_full(orchestrator, settings):
    alpha = replace(settings.models["alpha"], context_tokens=12_000)
    reads = tools(*[("read_file", {"path": "long.py", "section": n}) for n in range(1, 9)])
    run, models = orchestrator(
        [reads, "answer"], [], models={**settings.models, "alpha": alpha}, max_output_tokens=1_000
    )
    (run.ws.path / "long.py").write_text("a line of code\n" * 3_000)
    assert run.ask("plan", "alpha", "{tools}", "go", 6) == "answer"
    last = models["alpha"].calls[-1]
    assert last[-1]["content"] == "No room left: answer now."
    results = [m["content"] for m in last if m["role"] == "tool"]
    assert len(results) == 8 and results[0].startswith("[section 1 of")
    assert results[-1].startswith("Not run")
    assert len(json.dumps(last)) // 3 + 1_000 <= 12_000
    shown = sum(r.startswith("[section") for r in results)
    assert run.tools.seen["long.py"] == set(range(1, shown + 1))  # what it wasn't shown isn't read
    assert all(len(r) <= MAX_OUTPUT for r in results)
