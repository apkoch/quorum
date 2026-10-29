"""The human plan gate. The models agreeing is not the last word: a person reads the plan and
whatever findings are still open, and approves it, asks for a revision, or rejects it.

(The other human gate is the pull request itself: quorum opens it and never merges.)
"""

from dataclasses import dataclass
from typing import Literal, Protocol

from quorum.context import Plan
from quorum.review import Finding, render


@dataclass(frozen=True)
class Decision:
    action: Literal["approve", "revise", "reject"]
    notes: str = ""


class Gate(Protocol):
    def plan(self, plan: Plan, findings: list[Finding], agreed: bool) -> Decision: ...


class Console:
    def plan(self, plan: Plan, findings: list[Finding], agreed: bool) -> Decision:
        status = "the models agree" if agreed else "the models did NOT agree"
        print(f"\n--- Plan ({status}) ---\n{plan.render()}\n\nOpen findings:\n{render(findings)}")
        while True:
            answer = input("\n[a]pprove, [r]evise, or re[j]ect? ").strip().lower()
            if answer in ("a", "approve"):
                return Decision("approve")
            if answer in ("j", "reject"):
                return Decision("reject", input("Why? ").strip())
            if answer in ("r", "revise"):
                return Decision("revise", input("What should change? ").strip())


class Scripted:
    """Decisions given in advance, for tests, the demo and --yes (approve everything)."""

    def __init__(self, decisions: list[Decision] | None = None):
        self.decisions = list(decisions or [])
        self.seen: list[tuple[Plan, list[Finding], bool]] = []

    def plan(self, plan: Plan, findings: list[Finding], agreed: bool) -> Decision:
        self.seen.append((plan, findings, agreed))
        return self.decisions.pop(0) if self.decisions else Decision("approve")
