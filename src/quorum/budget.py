"""A hard cost cap for the run, and a smaller one for the plan phase.

Before each call, its worst case (a high estimate of the input plus the whole output allowance)
must fit in what is left, so a run never spends past its cap. After the call it is charged at
its real usage. The smaller plan cap means a plan that goes nowhere costs a fraction of a run.
"""

from dataclasses import dataclass, field

from quorum.llm import Usage


@dataclass(frozen=True)
class Price:
    input_per_mtok: float  # USD per million tokens
    output_per_mtok: float

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_per_mtok + output_tokens * self.output_per_mtok) / 1e6


class BudgetExceeded(Exception):
    def __init__(self, message: str, whole_run: bool):
        super().__init__(message)
        self.whole_run = whole_run  # False if it was only a phase's own cap


@dataclass
class Budget:
    total: float
    caps: dict[str, float]  # phase → its own cap, for the phases that have one
    prices: dict[str, Price]  # model → price
    spent: dict[str, float] = field(default_factory=dict)  # phase → USD

    @property
    def total_spent(self) -> float:
        return sum(self.spent.values())

    def left(self, phase: str) -> tuple[float, str]:
        """What the phase may still spend, and which cap limits it."""
        run_left = self.total - self.total_spent
        if phase in self.caps:
            phase_left = self.caps[phase] - self.spent.get(phase, 0.0)
            if phase_left < run_left:
                return phase_left, f"{phase} budget"
        return run_left, "run budget"

    def reserve(self, phase: str, model: str, input_tokens: int, max_output_tokens: int) -> None:
        worst = self.prices[model].cost(input_tokens, max_output_tokens)
        left, which = self.left(phase)
        if worst > left:
            raise BudgetExceeded(
                f"{phase}: the next {model} call could cost up to ${worst:.4f}, "
                f"and only ${max(left, 0):.4f} is left in the {which}",
                whole_run=which == "run budget",
            )

    def charge(self, phase: str, model: str, usage: Usage) -> float:
        cost = self.prices[model].cost(usage.input_tokens, usage.output_tokens)
        self.spent[phase] = self.spent.get(phase, 0.0) + cost
        return cost
