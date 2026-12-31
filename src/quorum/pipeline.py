"""Issue in, pull request out.

Every model finds the code it needs with read-only search tools, within a per-phase turn cap.

0. Triage (optional): scope the open issues, and pick the smallest that stays inside one module
   and that past runs say will fit the budget.
1. Plan: one model drafts, a different model reviews, until neither raises a P1 (or rounds run
   out). Mechanical checks run first, and cost nothing. The plan phase has its own, smaller cap.
2. Human gate: a person approves, revises or rejects the plan, seeing any open findings.
3. Implement: write the change and run its module's tests, feeding failures back, until they
   pass. Nothing reaches code review before that.
4. Code review: the models review the diff until neither raises a P1 and the full suite passes.
   Each fix goes back through the module's tests first. A full-suite failure counts as a P1, so
   its fix is reviewed too, and no pull request is opened on a red suite.
5. Pull request: open findings and the cost of each phase go in its description. A human
   decides whether to merge.
"""

import json
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from quorum import prompts
from quorum.budget import Budget
from quorum.ci import CiResult, run_ci
from quorum.config import Settings, room_for_change
from quorum.gates import Gate
from quorum.llm import MalformedReply, Message, Model, assistant_turn, extract_json
from quorum.plan import Plan, change_tokens, check_plan, modules_of, tracked_files
from quorum.review import Finding, Outcome, blocking, converge, parse_findings, render
from quorum.tools import MAX_OUTPUT, SPECS, Toolbox
from quorum.triage import DRY_RUN, Candidate, PastRun, Scope, estimate, parse_scopes, rank
from quorum.workspace import Issue, Workspace

SUITE_FAILS = "the full test suite fails"


def suite_failure(finding: Finding) -> bool:
    return finding.source == "check" and finding.title.startswith(SUITE_FAILS)


class RunStopped(Exception):
    def __init__(self, phase: str, reason: str):
        super().__init__(f"{phase}: {reason}")
        self.phase, self.reason = phase, reason


def parse_plan(text: str) -> Plan:
    try:
        data = extract_json(text)
        files = data.get("files") or {}
        return Plan(
            str(data["summary"]),
            tuple(map(str, data.get("steps", []))),
            tuple(map(str, files.get("modify", []))),
            tuple(map(str, files.get("create", []))),
            tuple(map(str, data.get("tests", []))),
        )
    except (MalformedReply, KeyError, TypeError, AttributeError) as e:
        return Plan("", (), (), (), (), error=f"{type(e).__name__}: {e}")


def parse_edits(text: str, allowed: tuple[str, ...]) -> dict[str, str]:
    items = extract_json(text).get("files")
    if not isinstance(items, list) or not items:
        raise MalformedReply("the reply has no files list")
    edits: dict[str, str] = {}
    for item in items:
        path, content = item.get("path"), item.get("content")
        if not isinstance(path, str) or not isinstance(content, str):
            raise MalformedReply("each file needs a path and its full content")
        if path not in allowed:
            raise MalformedReply(f"{path} is not in the plan (allowed: {', '.join(allowed)})")
        edits[path] = content
    return edits


def show(event: dict) -> str:
    phase, kind = f"{event['phase']:<9}", event["kind"]
    if kind == "call":
        return (
            f"{phase} {event['model']:<6} {event['input_tokens']:>7,} in"
            f" {event['output_tokens']:>6,} out  ${event['usd']:.4f}"
        )
    if kind == "tool":
        args = ", ".join(str(v) for v in event["arguments"].values())
        missed = "  MISSED" if event["missed"] else ""
        return f"{phase} {event['model']:<6} {'':>7}  → {event['name']}({args}){missed}"
    if kind == "round":
        found = event["findings"]
        lines = "".join(f"\n{'':10}  {f}" for f in found)
        count = {0: "no findings", 1: "1 finding"}.get(len(found), f"{len(found)} findings")
        return f"{phase} round {event['round']}: {count}{lines}"
    if kind == "ci":
        tests = f"module tests ({', '.join(event['only'])})" if event["only"] else "full suite"
        if not event["passed"]:
            return f"{phase} {tests} FAILED: {', '.join(event['failed'])}"
        reruns = event["reruns"]
        flaky = f" (known-flaky reruns: {', '.join(reruns)})" if reruns else ""
        return f"{phase} {tests} passed{flaky}"
    if (phase.strip(), kind) == ("run", "end"):
        return f"{phase} {event['outcome']}"
    notes = event.get("notes") or event.get("reason") or ""
    return f"{phase} {kind}{': ' + notes if notes else ''}"


@dataclass
class Log:
    """Every call and decision, one JSON object a line: the run's cost, phase by phase."""

    path: Path | None
    echo: bool = False
    events: list[dict] = field(default_factory=list)

    def __call__(self, phase: str, kind: str, **data: object) -> None:
        event = {"t": round(time.time(), 3), "phase": phase, "kind": kind, **data}
        self.events.append(event)
        if self.echo:
            print(show(event))
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(event) + "\n")


@dataclass
class Result:
    plan: Plan
    plan_review: Outcome[Plan]
    attempts: int
    ci: list[CiResult]
    code_review: Outcome[None]
    diff: str
    searches: dict[str, list[int]]  # phase → [tool calls, misses]


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        models: dict[str, Model],
        workspace: Workspace,
        gate: Gate,
        log: Log,
    ):
        self.s, self.models, self.ws, self.gate, self.log = settings, models, workspace, gate, log
        self.budget = Budget(
            settings.total_usd,
            {"triage": settings.triage_usd, "plan": settings.plan_usd},
            {name: spec.price for name, spec in settings.models.items()},
        )
        self.ci_runs: list[CiResult] = []
        self.attempts = 0
        self.suite_green = False  # has the full suite passed on the change as it stands?
        self.suite_failures: tuple[
            str, ...
        ] = ()  # test files that failed there: gated from then on
        self.tools = Toolbox(workspace.path)
        self.searches: dict[str, list[int]] = {}

    def ask(self, phase: str, model: str, prompt: str, user: str, turns: int) -> str:
        """A conversation of up to `turns` calls: the model may search before it answers, and
        the last call offers no tools, so it has to."""
        self.tools.new_conversation()
        system = prompts.system(prompt, turns, self.s.models[model].guidelines)
        messages: list[Message] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        full = False
        for turn in range(1, turns + 1):
            last = turn == turns or full
            if last and turn > 1:
                left = "room" if full else "turns"
                messages.append({"role": "user", "content": f"No {left} left: answer now."})
            tokens = len(json.dumps(messages)) // 3 + 1 + (0 if last else 600)  # 600: tool specs
            self.budget.reserve(phase, model, tokens, self.s.max_output_tokens)
            reply = self.models[model].complete(
                messages, self.s.max_output_tokens, None if last else SPECS
            )
            cost = self.budget.charge(phase, model, reply.usage)
            self.log(
                phase,
                "call",
                model=model,
                input_tokens=reply.usage.input_tokens,
                output_tokens=reply.usage.output_tokens,
                usd=round(cost, 6),
            )
            if not reply.tool_calls or last:
                return reply.text
            messages.append(assistant_turn(reply))
            for call in reply.tool_calls:
                if full := full or not self.room_for_result(model, messages):
                    output = "Not run: there is no room left in your context."
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
                    continue
                output, missed = self.tools.run(call)
                stats = self.searches.setdefault(phase, [0, 0])
                stats[0] += 1
                stats[1] += missed
                self.log(
                    phase,
                    "tool",
                    model=model,
                    name=call.name,
                    arguments=call.arguments,
                    missed=missed,
                )
                messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
        raise AssertionError("unreachable: the last turn always answers")

    def room_for_result(self, model: str, messages: list[Message]) -> bool:
        """Whether one more tool result, and then the answer, still fit in the model's window."""
        used = len(json.dumps(messages)) // 3 + MAX_OUTPUT // 2  # high: a result may be escaped
        return used + self.s.max_output_tokens <= self.s.models[model].context_tokens

    def review_by(self, phase: str, model: str, prompt: str, request: str, turns: int):
        """One reviewer's findings. An unreadable review gets one retry, then counts as a P1."""
        for _ in range(2):
            try:
                return parse_findings(self.ask(phase, model, prompt, request, turns), model)
            except MalformedReply as e:
                error = str(e)
        return [Finding("P1", f"{model}'s review could not be read", error, None, "check")]

    def run(self, issue: Issue) -> Result:
        plan_review = self.plan(issue)
        plan = self.plan_gate(issue, plan_review)
        self.implement(issue, plan, "implement", "")
        code_review = self.code_review(issue, plan)
        diff = self.ws.diff()
        self.ws.commit(f"{issue.title}\n\nPlanned, written and reviewed by quorum.")
        return Result(
            plan, plan_review, self.attempts, self.ci_runs, code_review, diff, self.searches
        )

    def check(self, plan: Plan) -> list[Finding]:
        """The free checks, which triage and the plan phase share."""
        return check_plan(
            plan,
            tracked_files(self.ws.path),
            tokens=change_tokens(self.ws.path, plan),
            room=room_for_change(self.s),
            max_files=self.s.max_files,
            module_depth=self.s.module_depth,
            test_dirs=self.s.test_dirs,
        )

    # 0. Triage

    def triage(self, backlog: list[Issue], history: list[PastRun]) -> list[Candidate]:
        """The backlog, best first. Issues with an earlier run are passed over unread, so
        triaging again before a pull request is merged doesn't pick the same issue twice."""
        tried = {run.issue for run in history if run.outcome != DRY_RUN}
        fresh = [i for i in backlog if i.number not in tried][: self.s.triage.limit]
        backlog = [i for i in backlog if i.number in tried] + fresh
        scopes = self.scope(fresh) if fresh else {}
        available = self.budget.total - self.budget.total_spent  # triage spends from the run

        def assess(issue: Issue) -> Candidate:
            if issue.number in tried:
                return Candidate(issue, None, None, ("already run; use --issue to run it again",))
            scope = scopes.get(issue.number)
            if scope is None:
                return Candidate(issue, None, None, ("the model did not scope it",))
            tokens = change_tokens(self.ws.path, scope.as_plan)
            problems = [f.title for f in self.check(scope.as_plan)]
            if scope.size == "large":
                problems.insert(0, f"too large: {scope.reason}" if scope.reason else "too large")
            cost = estimate(tokens, history, self.s.total_usd, self.s.triage.min_runs)
            if cost and cost.usd > available:
                problems.append(f"likely to exceed the ${available:.2f} left: {cost}")
            return Candidate(issue, scope, cost, tuple(problems), tokens)

        ranked = rank([assess(i) for i in backlog])
        for candidate in ranked:
            self.log(
                "triage",
                "fits" if candidate.fits else "skip",
                issue=candidate.issue.number,
                files=list(candidate.files),
                tokens=candidate.tokens,
                notes=candidate.line(),
            )
        return ranked

    def scope(self, backlog: list[Issue]) -> dict[int, Scope]:
        """The model's scope for each issue. An unreadable reply gets one retry."""
        request = prompts.triage_request(backlog)
        for _ in range(2):
            try:
                return parse_scopes(
                    self.ask(
                        "triage",
                        self.s.triage.author,
                        prompts.TRIAGER,
                        request,
                        self.s.triage.turns,
                    )
                )
            except MalformedReply as e:
                error = str(e)
        raise RunStopped("triage", f"the reply could not be read: {error}")

    def pick(self, backlog: list[Issue], history: list[PastRun]) -> Issue:
        ranked = self.triage(backlog, history)
        if not ranked or not ranked[0].fits:
            raise RunStopped("triage", "no open issue fits")
        best = ranked[0]
        self.log("triage", "pick", files=list(best.files), tokens=best.tokens, notes=best.line())
        return best.issue

    # 1. Plan

    def plan(self, issue: Issue) -> Outcome[Plan]:
        author, turns = self.s.plan.author, self.s.plan.turns

        def review(plan: Plan, number: int) -> list[Finding]:
            found = self.check(plan)
            if not blocking(found):  # the free checks come first; a paid review only if they pass
                request = prompts.plan_review_request(issue, plan)
                for reviewer in self.s.plan.reviewers:
                    if reviewer != author:
                        found += self.review_by(
                            "plan", reviewer, prompts.PLAN_REVIEWER, request, turns
                        )
            self.log("plan", "round", round=number, findings=[f.line() for f in found])
            return found

        def revise(plan: Plan, found: list[Finding]) -> Plan:
            request = prompts.plan_revision(issue, plan, found)
            return parse_plan(self.ask("plan", author, prompts.PLANNER, request, turns))

        self.revise_plan = revise
        request = prompts.issue_text(issue)
        first = parse_plan(self.ask("plan", author, prompts.PLANNER, request, turns))
        return converge(first, review, revise, self.s.plan.max_rounds)

    # 2. Human gate

    def plan_gate(self, issue: Issue, outcome: Outcome[Plan]) -> Plan:
        plan, found, agreed = outcome.draft, outcome.open, outcome.agreed
        while True:
            decision = self.gate.plan(plan, found, agreed)
            self.log(
                "gate",
                decision.action,
                notes=decision.notes,
                files=list(plan.paths),
                tokens=change_tokens(self.ws.path, plan),
            )
            if decision.action == "reject":
                raise RunStopped("plan gate", decision.notes or "rejected")
            if decision.action == "approve":
                failing = [f for f in found if f.source == "check" and f.severity == "P1"]
                if failing:
                    raise RunStopped(
                        "plan gate", "approved, but the plan fails a check: " + failing[0].title
                    )
                return plan
            note = Finding("P1", "requested by the human reviewer", decision.notes, None, "human")
            plan = self.revise_plan(plan, [*found, note])
            found, agreed = self.check(plan), False

    # 3. Implement

    def module_tests(self, plan: Plan) -> tuple[str, ...]:
        """The tests that gate code review: the module's, the plan's own, and any that failed in
        the full suite. Empty means the full suite, for a module whose tests aren't configured
        (or are configured wrongly): a gap in the configuration must not mean fewer tests."""
        mapped: list[str] = []
        for module in modules_of(plan.paths, self.s.module_depth, self.s.test_dirs):
            paths = self.s.module_tests.get(module, ())
            if not paths or not all((self.ws.path / p).exists() for p in paths):
                return ()
            mapped += paths
        own = [
            p
            for p in plan.paths
            if any(PurePosixPath(p).is_relative_to(d) for d in self.s.test_dirs)
            and any(PurePosixPath(p).match(name) for name in ("test_*.py", "*_test.py"))
            and (self.ws.path / p).exists()
        ]
        return tuple(dict.fromkeys([*mapped, *own, *self.suite_failures]))

    def test(self, phase: str, only: tuple[str, ...]) -> CiResult:
        """Run these tests, or the full suite if none are named."""
        result = run_ci(self.ws.path, self.s.test_command, self.s.flaky, self.s.max_reruns, only)
        if only and result.empty:  # a module mapped to no tests: the same as not mapped
            return self.test(phase, ())
        self.ci_runs.append(result)
        self.log(
            phase,
            "ci",
            only=list(only),
            passed=result.passed,
            failed=result.failed,
            reruns=result.reruns,
        )
        if not only:
            self.suite_green = result.passed
        return result

    def implement(self, issue: Issue, plan: Plan, phase: str, feedback: str) -> None:
        problem = ""  # with the last attempt; what the reviewers raised still stands beside it
        for _ in range(self.s.max_attempts):
            self.attempts += 1
            fix = "\n\n".join(part for part in (feedback, problem) if part)
            request = prompts.implement_request(issue, plan, fix)
            reply = self.ask(
                phase, self.s.implementer, prompts.IMPLEMENTER, request, self.s.implement_turns
            )
            try:
                edits = parse_edits(reply, plan.paths)
                unread = [
                    path
                    for path in edits
                    if (self.ws.path / path).is_file() and not self.tools.fully_read(path)
                ]
                if unread:
                    raise MalformedReply(
                        f"you must read every section of a file before you replace it; "
                        f"not fully read: {', '.join(unread)}"
                    )
                self.ws.write(edits)
                self.suite_green = False
            except MalformedReply as e:
                problem = f"Your last reply was rejected: {e}"
                self.log(phase, "rejected", reason=str(e))
                continue
            result = self.test(phase, self.module_tests(plan))
            if result.passed:
                return
            problem = f"The tests failed ({', '.join(result.failed)}):\n{result.output}"
        raise RunStopped(phase, f"still failing after {self.s.max_attempts} attempts. {problem}")

    # 4. Code review

    def code_review(self, issue: Issue, plan: Plan) -> Outcome[None]:
        def review(_: None, number: int) -> list[Finding]:
            request = prompts.code_review_request(issue, plan, self.ws.diff())
            found: list[Finding] = []
            for reviewer in self.s.review.reviewers:
                found += self.review_by(
                    "review", reviewer, prompts.CODE_REVIEWER, request, self.s.review.turns
                )
            if not blocking(found):  # the slow check comes last, once the models have agreed
                found += self.full_suite()
            self.log("review", "round", round=number, findings=[f.line() for f in found])
            return found

        def revise(_: None, found: list[Finding]) -> None:
            feedback = "Reviewers raised:\n" + render(found)
            if any(suite_failure(f) for f in found):
                feedback += f"\n\nThe full suite's output:\n{self.ci_runs[-1].output}"
            self.implement(issue, plan, "review", feedback)

        outcome = converge(None, review, revise, self.s.review.max_rounds)
        # Rounds can run out with a P1 still open. A human may weigh that, but not a red suite.
        if failing := [f for f in outcome.open if suite_failure(f)]:
            raise RunStopped("review", failing[0].title)
        if failing := self.full_suite():
            raise RunStopped("review", failing[0].title)
        return outcome

    def full_suite(self) -> list[Finding]:
        """A P1 if the full suite fails. Not rerun if it already passed on the same change."""
        if self.suite_green:
            return []
        result = self.test("review", ())
        if result.passed:
            return []
        files = (test.split("::")[0] for test in result.failed)
        self.suite_failures = tuple(dict.fromkeys(f for f in files if (self.ws.path / f).is_file()))
        return [Finding("P1", f"{SUITE_FAILS}: {', '.join(result.failed)}", source="check")]


def describe(issue: Issue, result: Result, budget: Budget, settings: Settings) -> str:
    """The pull request description: what was agreed, what's still open, and what it cost."""

    def agreement(outcome: Outcome, who: str) -> str:
        rounds = len(outcome.rounds)
        word = "round" if rounds == 1 else "rounds"
        status = "agreed" if outcome.agreed else "**no agreement**"
        return f"{status} after {rounds} {word} ({who})"

    reruns = {t: n for r in result.ci for t, n in r.reruns.items()}
    lines = [f"Closes #{issue.number}\n" if issue.number else ""]
    lines += ["## Plan", "", result.plan.render(), "", "## How this was made", ""]
    plan_who = f"{settings.plan.author} drafted; {', '.join(settings.plan.reviewers)} reviewed"
    lines.append(f"- Plan: {agreement(result.plan_review, plan_who)}, then approved by a human")
    lines.append(f"- Tests: full suite green; {result.attempts} implementation attempts in all")
    if reruns:
        lines.append(
            "- Known-flaky tests rerun: " + ", ".join(f"`{t}` ×{n}" for t, n in reruns.items())
        )
    review_who = f"reviewed by {', '.join(settings.review.reviewers)}"
    lines.append(f"- Code review: {agreement(result.code_review, review_who)}")
    lines += ["", "## Open findings", "", render(result.code_review.open), "", "## Cost", ""]
    lines += ["| Phase | USD | Searches | Missed |", "|---|---|---|---|"]
    for phase, usd in budget.spent.items():
        calls, misses = result.searches.get(phase, [0, 0])
        lines.append(f"| {phase} | {usd:.4f} | {calls} | {misses} |")
    total_calls = sum(c for c, _ in result.searches.values())
    total_misses = sum(m for _, m in result.searches.values())
    lines.append(
        f"| **total** | **{budget.total_spent:.4f}** of {settings.total_usd:.2f}"
        f" | {total_calls} | {total_misses} |"
    )
    lines += ["", "quorum never merges. That call is yours."]
    return "\n".join(lines).strip() + "\n"
