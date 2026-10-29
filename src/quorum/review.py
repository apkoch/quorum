"""Graded findings, and the loop that passes a draft between models until they agree.

Severities follow the P1/P2/P3 convention: a P1 must be fixed before going on, a P2 should be,
a P3 is a nit. Agreement means a round in which no reviewer raises a P1.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from quorum.llm import MalformedReply, extract_json

SEVERITIES = ("P1", "P2", "P3")
T = TypeVar("T")


@dataclass(frozen=True)
class Finding:
    severity: str
    title: str
    detail: str = ""
    file: str | None = None
    source: str = ""  # the model that raised it; "check" for mechanical checks, "human" for you

    def line(self) -> str:
        where = f" ({self.file})" if self.file else ""
        detail = f": {self.detail}" if self.detail else ""
        return f"[{self.severity}] {self.title}{where}{detail} (from {self.source})"


def parse_findings(text: str, source: str) -> list[Finding]:
    items = extract_json(text).get("findings")
    if not isinstance(items, list):
        raise MalformedReply("the reply has no findings list")
    findings = []
    for item in items:
        if not isinstance(item, dict):
            raise MalformedReply(f"a finding is not an object: {item!r}")
        severity = str(item.get("severity", "")).upper()
        if severity not in SEVERITIES:
            raise MalformedReply(f"unknown severity {severity!r}")
        findings.append(
            Finding(
                severity,
                str(item.get("title", "")).strip() or "(untitled)",
                str(item.get("detail", "")).strip(),
                item.get("file") or None,
                source,
            )
        )
    return findings


def blocking(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == "P1"]


def render(findings: list[Finding]) -> str:
    return "\n".join(f"- {f.line()}" for f in findings) or "- none"


@dataclass(frozen=True)
class Round:
    number: int
    findings: list[Finding]


@dataclass(frozen=True)
class Outcome(Generic[T]):
    draft: T
    agreed: bool
    rounds: list[Round]

    @property
    def open(self) -> list[Finding]:
        """The last round's findings: what the human reviewer is left to weigh."""
        return self.rounds[-1].findings if self.rounds else []


def converge(
    draft: T,
    review: Callable[[T, int], list[Finding]],
    revise: Callable[[T, list[Finding]], T],
    max_rounds: int,
) -> Outcome[T]:
    """Review, revise, repeat: stop at the first round without a P1, or when rounds run out.

    The last round is never followed by a revision, since nobody would review it.
    """
    rounds: list[Round] = []
    for number in range(1, max_rounds + 1):
        findings = review(draft, number)
        rounds.append(Round(number, findings))
        if not blocking(findings):
            return Outcome(draft, True, rounds)
        if number < max_rounds:
            draft = revise(draft, findings)
    return Outcome(draft, False, rounds)
