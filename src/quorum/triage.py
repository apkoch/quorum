"""Pick an issue from the backlog that this approach can handle: inside one module, and small
enough for the files it touches to fit in every model's context.

A model scopes the open issues, using the same search tools as every other phase. What it says
is then held to the checks a plan has to pass, so an issue that would be refused at the plan is
refused here, before a run is spent on it.

Past runs say what an issue is likely to cost. Every run logs its cost, how much context its
plan's files took and how it ended, so an issue is compared with earlier runs of about its size.
A run that hit its total cap would have cost more than it spent, by an unknown amount: it counts
as over budget, not as its spend. With too few similar runs there is no estimate, and the issue
isn't held back for it.
"""

import json
import math
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from quorum.llm import MalformedReply, extract_json
from quorum.plan import Plan
from quorum.workspace import Issue

SIZES = ("small", "medium", "large")
SIMILAR = 2  # a past run is similar if its change was within this factor of the issue's size
RECENT = 10  # and only this many of the latest similar runs count

# How a run ended, as its log records it.
OPENED, DRY_RUN, STOPPED, OVER_BUDGET = "opened", "dry run", "stopped", "over budget"


@dataclass(frozen=True)
class Scope:
    """What the model expects an issue to take."""

    size: str
    modify: tuple[str, ...]
    create: tuple[str, ...]
    reason: str

    @property
    def as_plan(self) -> Plan:
        return Plan(self.reason, (), self.modify, self.create, ())


def parse_scopes(text: str) -> dict[int, Scope]:
    items = extract_json(text).get("issues")
    if not isinstance(items, list):
        raise MalformedReply("the reply has no issues list")
    scopes: dict[int, Scope] = {}
    for item in items:
        try:
            files = item.get("files") or {}
            size = str(item["size"]).lower()
            scope = Scope(
                size,
                tuple(map(str, files.get("modify") or [])),
                tuple(map(str, files.get("create") or [])),
                str(item.get("reason", "")).strip(),
            )
            number = int(item["number"])
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise MalformedReply(f"unreadable issue entry: {type(e).__name__}: {e}") from e
        if size not in SIZES:
            raise MalformedReply(f"unknown size {size!r}")
        scopes[number] = scope
    return scopes


@dataclass(frozen=True)
class PastRun:
    issue: int  # 0 for an issue read from a file
    tokens: int | None  # of the files in the approved plan, or as triaged if it never got that far
    usd: float  # triage excluded: that is the cost of the backlog, not of the issue
    outcome: str
    cap: float  # the run's total cap at the time
    ended: float


def read_run(path: Path) -> PastRun | None:
    """One run's log, or None if the run never finished (or only triaged)."""
    usd, tokens, end = 0.0, None, None
    for line in path.read_text().splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # cut off when a run was killed
        phase, kind = event.get("phase"), event.get("kind")
        if kind == "call" and phase != "triage":
            usd += event["usd"]
        elif (phase, kind) in (("triage", "pick"), ("gate", "approve")) and "tokens" in event:
            tokens = event["tokens"]
        elif (phase, kind) == ("run", "end"):
            end = event
    if end is None:
        return None
    return PastRun(end["issue"], tokens, usd, end["outcome"], end["cap"], end["t"])


def load_history(runs: Path) -> list[PastRun]:
    """Finished runs, latest first."""
    found = [run for path in runs.glob("*.jsonl") if (run := read_run(path))]
    return sorted(found, key=lambda r: r.ended, reverse=True)


def similar(a: int, b: int) -> bool:
    return max(a, b) <= SIMILAR * min(a, b)


@dataclass(frozen=True)
class Estimate:
    usd: float  # the median similar run; infinite when half or more went over budget
    runs: int

    def __str__(self) -> str:
        cost = "over budget" if math.isinf(self.usd) else f"~${self.usd:.2f}"
        return f"{cost} ({self.runs} similar runs)"


def estimate(tokens: int, history: list[PastRun], cap: float, min_runs: int) -> Estimate | None:
    """What a change of this size is likely to cost, from similar past runs.

    Runs that stopped for another reason say nothing about what finishing costs, and one that ran
    out under a lower cap than today's might have finished under this one, so neither counts.
    """
    costs = []
    for run in history:
        if run.tokens is None or not similar(run.tokens, tokens):
            continue
        if run.outcome in (OPENED, DRY_RUN):
            costs.append(run.usd)
        elif run.outcome == OVER_BUDGET and run.cap >= cap:
            costs.append(math.inf)
    costs = costs[:RECENT]
    return Estimate(median(costs), len(costs)) if len(costs) >= min_runs else None


@dataclass(frozen=True)
class Candidate:
    issue: Issue
    scope: Scope | None
    estimate: Estimate | None
    problems: tuple[str, ...]  # why it was passed over; empty if it fits
    tokens: int = 0  # of the existing files it changes

    @property
    def files(self) -> tuple[str, ...]:
        return self.scope.as_plan.paths if self.scope else ()

    @property
    def fits(self) -> bool:
        return not self.problems

    def line(self) -> str:
        head = f"#{self.issue.number} {self.issue.title}"
        if not self.fits:
            return f"{head}: {'; '.join(self.problems)}"
        count = "1 file" if len(self.files) == 1 else f"{len(self.files)} files"
        cost = self.estimate or "no cost estimate yet"
        return f"{head}: {self.scope.size}, {count}, ~{self.tokens:,} tokens, {cost}"


def rank(candidates: list[Candidate]) -> list[Candidate]:
    """Those that fit first, smallest first, and the oldest issue first between equals."""

    def key(c: Candidate) -> tuple:
        size = SIZES.index(c.scope.size) if c.scope else len(SIZES)
        return (not c.fits, size, c.tokens, c.issue.number)

    return sorted(candidates, key=key)
