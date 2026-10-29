"""The plan, and the checks it must pass before any model reviews it.

The checks cost no tokens. A plan that names a file that doesn't exist (a common result of a
search that went wrong), touches too many files, or crosses a module boundary goes straight
back to its author. Changes that size were beyond what this approach handled well.
"""

import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from quorum.review import Finding


@dataclass(frozen=True)
class Plan:
    summary: str
    steps: tuple[str, ...]
    modify: tuple[str, ...]
    create: tuple[str, ...]
    tests: tuple[str, ...]
    error: str | None = None  # set when the planner's reply couldn't be read as a plan

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.modify + self.create))

    def render(self) -> str:
        lines = [self.summary, "", "Steps:", *(f"{i}. {s}" for i, s in enumerate(self.steps, 1))]
        lines += ["", "Modify: " + (", ".join(self.modify) or "none")]
        lines += ["Create: " + (", ".join(self.create) or "none")]
        lines += ["Tests:", *(f"- {t}" for t in self.tests)]
        return "\n".join(lines)


def tracked_files(root: Path) -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files"], cwd=root, check=True, capture_output=True, text=True
    ).stdout
    return listed.split()


def module_of(path: str, depth: int) -> str:
    return "/".join(PurePosixPath(path).parts[:-1][:depth]) or "."


def check_plan(
    plan: Plan,
    tracked: list[str],
    *,
    max_files: int,
    module_depth: int,
    test_dirs: tuple[str, ...],
) -> list[Finding]:
    def p1(title: str, detail: str = "", file: str | None = None) -> Finding:
        return Finding("P1", title, detail, file, "check")

    if plan.error:
        return [p1("the reply was not a usable plan", plan.error)]
    found: list[Finding] = []
    for path in plan.paths:
        if path.startswith("/") or ".." in PurePosixPath(path).parts:
            found.append(p1(f"{path} is outside the repository", file=path))
    for path in plan.modify:
        if path not in tracked:
            found.append(
                p1(
                    f"the plan modifies {path}, which does not exist",
                    "Find the real path with the tools, or list it under create.",
                    path,
                )
            )
    for path in plan.create:
        if path in tracked:
            found.append(p1(f"the plan creates {path}, which already exists", file=path))
    if not plan.paths:
        found.append(p1("the plan names no files"))
    if len(plan.paths) > max_files:
        found.append(p1(f"the plan touches {len(plan.paths)} files; the limit is {max_files}"))
    code = [p for p in plan.paths if not any(PurePosixPath(p).is_relative_to(d) for d in test_dirs)]
    modules = sorted({module_of(p, module_depth) for p in code})
    if len(modules) > 1:
        found.append(p1("the plan crosses module boundaries: " + ", ".join(modules)))
    return found
