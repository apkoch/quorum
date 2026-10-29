"""Issue in, pull request out.

Every model finds the code it needs with read-only search tools, within a per-phase turn cap.

1. Plan: one model drafts, a different model reviews, until neither raises a P1 (or rounds run
   out). Mechanical checks run first, and cost nothing. The plan phase has its own, smaller cap.
2. Human gate: a person approves, revises or rejects the plan, seeing any open findings.
3. Implement: write the change and run the tests, feeding failures back, until the suite is
   green. Nothing reaches code review on a red suite.
4. Code review: the models review the diff until neither raises a P1. Each fix goes back
   through the tests first.
5. Pull request: open findings and the cost of each phase go in its description. A human
   decides whether to merge.
"""

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from quorum import prompts
from quorum.budget import Budget
from quorum.ci import CiResult, run_ci
from quorum.config import Settings
from quorum.gates import Gate
from quorum.llm import MalformedReply, Message, Model, assistant_turn, extract_json
from quorum.plan import Plan, check_plan, tracked_files
from quorum.review import Finding, Outcome, blocking, converge, parse_findings, render
from quorum.tools import SPECS, Toolbox
from quorum.workspace import Issue, Workspace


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
        if not event["passed"]:
            return f"{phase} tests FAILED: {', '.join(event['failed'])}"
        reruns = event["reruns"]
        flaky = f" (known-flaky reruns: {', '.join(reruns)})" if reruns else ""
        return f"{phase} tests passed{flaky}"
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
            {"plan": settings.plan_usd},
            {name: spec.price for name, spec in settings.models.items()},
        )
        self.ci_runs: list[CiResult] = []
        self.attempts = 0
        self.tools = Toolbox(workspace.path)
        self.searches: dict[str, list[int]] = {}

    def ask(self, phase: str, model: str, prompt: str, user: str, turns: int) -> str:
        """A conversation of up to `turns` calls: the model may search before it answers, and
        the last call offers no tools, so it has to."""
        system = prompts.system(prompt, turns)
        messages: list[Message] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        for turn in range(1, turns + 1):
            last = turn == turns
            if last and turn > 1:
                messages.append({"role": "user", "content": "No turns left: answer now."})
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

    # 1. Plan

    def plan(self, issue: Issue) -> Outcome[Plan]:
        tracked = tracked_files(self.ws.path)
        author, turns = self.s.plan.author, self.s.plan.turns

        def checks(plan: Plan) -> list[Finding]:
            return check_plan(
                plan,
                tracked,
                max_files=self.s.max_files,
                module_depth=self.s.module_depth,
                test_dirs=self.s.test_dirs,
            )

        def review(plan: Plan, number: int) -> list[Finding]:
            found = checks(plan)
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

        self.checks, self.revise_plan = checks, revise
        request = prompts.issue_text(issue)
        first = parse_plan(self.ask("plan", author, prompts.PLANNER, request, turns))
        return converge(first, review, revise, self.s.plan.max_rounds)

    # 2. Human gate

    def plan_gate(self, issue: Issue, outcome: Outcome[Plan]) -> Plan:
        plan, found, agreed = outcome.draft, outcome.open, outcome.agreed
        while True:
            decision = self.gate.plan(plan, found, agreed)
            self.log("gate", decision.action, notes=decision.notes)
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
            found, agreed = self.checks(plan), False

    # 3. Implement

    def implement(self, issue: Issue, plan: Plan, phase: str, feedback: str) -> None:
        for _ in range(self.s.max_attempts):
            self.attempts += 1
            request = prompts.implement_request(issue, plan, feedback)
            reply = self.ask(
                phase, self.s.implementer, prompts.IMPLEMENTER, request, self.s.implement_turns
            )
            try:
                self.ws.write(parse_edits(reply, plan.paths))
            except MalformedReply as e:
                feedback = f"Your last reply was rejected: {e}"
                self.log(phase, "rejected", reason=str(e))
                continue
            result = run_ci(self.ws.path, self.s.test_command, self.s.flaky, self.s.max_reruns)
            self.ci_runs.append(result)
            self.log(phase, "ci", passed=result.passed, failed=result.failed, reruns=result.reruns)
            if result.passed:
                return
            feedback = f"The tests failed ({', '.join(result.failed)}):\n{result.output}"
        raise RunStopped(phase, f"the tests still fail after {self.s.max_attempts} attempts")

    # 4. Code review

    def code_review(self, issue: Issue, plan: Plan) -> Outcome[None]:
        def review(_: None, number: int) -> list[Finding]:
            request = prompts.code_review_request(issue, plan, self.ws.diff())
            found: list[Finding] = []
            for reviewer in self.s.review.reviewers:
                found += self.review_by(
                    "review", reviewer, prompts.CODE_REVIEWER, request, self.s.review.turns
                )
            self.log("review", "round", round=number, findings=[f.line() for f in found])
            return found

        def revise(_: None, found: list[Finding]) -> None:
            self.implement(issue, plan, "review", "Reviewers raised:\n" + render(found))

        return converge(None, review, revise, self.s.review.max_rounds)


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
    lines.append(f"- Tests: green; {result.attempts} implementation attempts in all")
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
