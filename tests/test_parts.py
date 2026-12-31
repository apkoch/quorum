"""The pieces on their own: budget, review loop, plan checks, the flaky-aware test gate."""

from pathlib import Path

import pytest

from quorum.budget import Budget, BudgetExceeded, Price
from quorum.ci import run_ci
from quorum.config import ConfigError, load, resolve_command
from quorum.llm import MalformedReply, ToolCall, Usage, extract_json
from quorum.plan import Plan, change_tokens, check_plan, tracked_files
from quorum.review import Finding, converge, parse_findings
from quorum.tools import MAX_OUTPUT, Toolbox, sections

PRICES = {"m": Price(input_per_mtok=1.0, output_per_mtok=10.0)}


def test_a_call_that_could_overrun_the_plan_cap_is_refused():
    budget = Budget(total=5.0, caps={"plan": 0.05}, prices=PRICES)
    budget.reserve("plan", "m", input_tokens=10_000, max_output_tokens=4_000)  # worst case $0.05
    with pytest.raises(BudgetExceeded, match="plan budget"):
        budget.reserve("plan", "m", input_tokens=10_001, max_output_tokens=4_000)
    budget.reserve("implement", "m", input_tokens=10_001, max_output_tokens=4_000)  # no cap there


def test_spending_counts_against_the_run_and_its_phase():
    budget = Budget(total=0.10, caps={"plan": 0.05}, prices=PRICES)
    budget.charge("plan", "m", Usage(10_000, 1_000))  # $0.02
    budget.charge("implement", "m", Usage(20_000, 4_000))  # $0.06
    assert budget.total_spent == pytest.approx(0.08)
    assert budget.left("plan") == (pytest.approx(0.02), "run budget")
    with pytest.raises(BudgetExceeded, match="run budget"):
        budget.reserve("review", "m", input_tokens=1_000, max_output_tokens=2_000)


def test_review_rounds_stop_at_the_first_without_a_p1():
    p1, p3 = Finding("P1", "broken"), Finding("P3", "nit")
    reviews = iter([[p1, p3], [p3]])
    outcome = converge(0, lambda d, n: next(reviews), lambda d, f: d + 1, max_rounds=3)
    assert outcome.agreed and outcome.draft == 1 and len(outcome.rounds) == 2
    assert outcome.open == [p3]


def test_the_last_round_is_never_followed_by_an_unreviewed_revision():
    revisions = []
    outcome = converge(
        0, lambda d, n: [Finding("P1", "x")], lambda d, f: revisions.append(d) or d + 1, 2
    )
    assert not outcome.agreed and revisions == [0] and outcome.draft == 1


def test_findings_need_a_known_severity():
    assert parse_findings('```json\n{"findings": []}\n```', "m") == []
    with pytest.raises(MalformedReply, match="unknown severity"):
        parse_findings('{"findings": [{"severity": "critical", "title": "x"}]}', "m")
    with pytest.raises(MalformedReply):
        extract_json("I agree with the plan.")


def plan(modify=(), create=()) -> Plan:
    return Plan("s", (), tuple(modify), tuple(create), ())


def checks(repo: Path, p: Plan, **limits) -> list[str]:
    options = dict(tokens=0, room={}, max_files=None, module_depth=2, test_dirs=("tests",))
    return [f.title for f in check_plan(p, tracked_files(repo), **{**options, **limits})]


def test_plan_checks_catch_missing_files_and_oversized_plans(repo: Path):
    assert checks(repo, plan(["slugkit/slugify.py", "tests/test_slugify.py"])) == []
    assert checks(repo, plan(["slugkit/text.py"])) == [
        "the plan modifies slugkit/text.py, which does not exist"
    ]
    assert checks(repo, plan(["slugkit/slugify.py"], ["slugkit/a.py", "slugkit/b.py"]), max_files=2)
    assert checks(repo, plan(create=["../x.py"]))[0] == "../x.py is outside the repository"


def test_a_change_must_fit_every_model_and_file_count_alone_does_not_matter(repo: Path):
    many = plan(["slugkit/slugify.py"], [f"slugkit/new_{i}.py" for i in range(9)])
    room = {"big": 1_000, "small": 100}
    assert checks(repo, many, tokens=100, room=room) == []
    assert checks(repo, many, tokens=101, room=room) == [
        "the change is too big for the models: ~101 tokens; small has room for 100"
    ]
    size = change_tokens(repo, plan(["slugkit/slugify.py", "tests/test_slugify.py"]))
    assert size > change_tokens(repo, many) > 0  # new files have no size yet
    assert change_tokens(repo, plan([str(repo / "slugkit/slugify.py")])) == 0  # not measured


def test_plans_may_not_cross_modules_but_tests_are_exempt(repo: Path):
    assert checks(repo, plan(["slugkit/slugify.py"], ["tests/test_new.py"])) == []
    assert checks(repo, plan(["slugkit/slugify.py"], ["tools/report.py"])) == [
        "the plan crosses module boundaries: slugkit, tools"
    ]


def test_a_missed_path_is_counted_and_answered_with_the_nearest_real_ones(repo: Path):
    box = Toolbox(repo)
    out, missed = box.run(ToolCall("read_file", {"path": "src/slugkit/slugify.py"}))
    assert missed and out == "No file src/slugkit/slugify.py. Closest: slugkit/slugify.py."
    out, missed = box.run(ToolCall("list_files", {"path": "test"}))
    assert missed and "Closest: tests" in out
    out, missed = box.run(ToolCall("search", {"pattern": "def slugify"}))
    assert not missed and out.startswith("slugkit/slugify.py:4:def slugify")
    assert (box.calls, box.misses) == (3, 2)


def test_a_long_file_is_read_in_sections_and_tracked(repo: Path):
    text = "".join(f"line {i}\n" for i in range(1_500)) + "x" * 7_000
    (repo / "long.py").write_text(text)
    count = len(sections(text))
    assert count > 2 and "".join(sections(text)) == text
    box = Toolbox(repo)
    for n in range(1, count + 1):
        assert not box.fully_read("long.py")
        out, missed = box.run(ToolCall("read_file", {"path": "./long.py", "section": str(n)}))
        assert not missed and out.startswith(f"[section {n} of {count}]") and len(out) <= MAX_OUTPUT
        assert "(truncated)" not in out
    assert box.fully_read("long.py")
    box.new_conversation()
    assert not box.fully_read("long.py")
    out, _ = box.run(ToolCall("read_file", {"path": "long.py", "section": "99"}))
    assert out == f"No section 99 in long.py: it has sections 1 to {count}."


def test_tools_stay_inside_the_repository(repo: Path):
    out, missed = Toolbox(repo).run(ToolCall("read_file", {"path": "../../etc/passwd"}))
    assert missed and "outside the repository" in out


def write_tests(repo: Path, body: str) -> None:
    (repo / "tests" / "test_extra.py").write_text(body)


COMMAND = resolve_command(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"])
FLAKY = frozenset({"tests/test_lookup.py::test_remote_lookup"})


def test_a_known_flaky_failure_reruns_only_that_test(repo: Path):
    result = run_ci(repo, COMMAND, FLAKY, max_reruns=2)
    assert result.passed and result.reruns == {"tests/test_lookup.py::test_remote_lookup": 1}
    assert "1 passed" in result.output  # the rerun ran one test, not the suite


def test_any_other_failure_is_real_and_nothing_is_rerun(repo: Path):
    write_tests(repo, "class TestMath:\n    def test_sum(self):\n        assert 1 + 1 == 3\n")
    result = run_ci(repo, COMMAND, FLAKY, max_reruns=2)
    assert not result.passed and result.reruns == {}
    assert sorted(result.failed) == [
        "tests/test_extra.py::TestMath::test_sum",
        "tests/test_lookup.py::test_remote_lookup",
    ]


def test_a_flaky_test_that_keeps_failing_fails_the_run(repo: Path):
    write_tests(repo, "def test_down():\n    assert False\n")
    result = run_ci(repo, COMMAND, FLAKY | {"tests/test_extra.py::test_down"}, max_reruns=2)
    assert not result.passed and result.failed == ["tests/test_extra.py::test_down"]


def test_a_collection_error_is_a_real_failure(repo: Path):
    write_tests(repo, "import not_a_module\n")
    result = run_ci(repo, COMMAND, FLAKY, max_reruns=2)
    assert not result.passed


def test_config_needs_real_prices_and_a_second_model(tmp_path: Path):
    from quorum.demo import HERE

    text = (HERE / "quorum.toml").read_text()
    bad = tmp_path / "quorum.toml"
    bad.write_text(text.replace("input_per_mtok = 0.60", "input_per_mtok = 0"))
    with pytest.raises(ConfigError, match="real prices"):
        load(bad)
    bad.write_text(text.replace('reviewers = ["beta"]', 'reviewers = ["alpha"]'))
    with pytest.raises(ConfigError, match="different model"):
        load(bad)
    with pytest.raises(ConfigError, match="real prices"):
        load(Path(__file__).parent.parent / "quorum.example.toml")


def test_guidelines_and_module_tests_must_be_lists(tmp_path: Path):
    from quorum.demo import HERE

    text = (HERE / "quorum.toml").read_text()
    bad = tmp_path / "quorum.toml"
    bad.write_text(text.replace('["Give every path in full, from the repository root."]', '"x"'))
    with pytest.raises(ConfigError, match="guidelines must be a list"):
        load(bad)
    bad.write_text(text.replace('slugkit = ["tests/test_slugify.py"]', 'slugkit = "tests"'))
    with pytest.raises(ConfigError, match="'slugkit' must be a list"):
        load(bad)
