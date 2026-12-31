"""The plan, and the checks it must pass before any model reviews it.

The checks cost no tokens. A plan that names a file that doesn't exist (a common result of a
search that went wrong), is too big for a model's context window, or crosses a module boundary
goes straight back to its author. Changes that size were beyond what this approach handled well.
"""

import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from quorum.llm import estimate_tokens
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


def modules_of(paths: tuple[str, ...], depth: int, test_dirs: tuple[str, ...]) -> list[str]:
    """The modules these paths belong to, tests aside."""
    code = [p for p in paths if not any(PurePosixPath(p).is_relative_to(d) for d in test_dirs)]
    return sorted({module_of(p, depth) for p in code})


def change_tokens(root: Path, plan: Plan) -> int:
    """The context it takes to hold the files a plan changes. A new file's size isn't known yet,
    so only existing ones count."""
    inside = (p for p in map(PurePosixPath, plan.modify) if not p.is_absolute())
    files = [root / p for p in inside if ".." not in p.parts]
    return sum(estimate_tokens(f.read_text(errors="replace")) for f in files if f.is_file())


def check_plan(
    plan: Plan,
    tracked: list[str],
    *,
    tokens: int,
    room: dict[str, int],  # model → the tokens of a change it can hold
    max_files: int | None,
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
    small = {name: limit for name, limit in room.items() if tokens > limit}
    if small:
        fits = ", ".join(f"{name} has room for {limit:,}" for name, limit in small.items())
        found.append(p1(f"the change is too big for the models: ~{tokens:,} tokens; {fits}"))
    if max_files is not None and len(plan.paths) > max_files:
        found.append(p1(f"the plan touches {len(plan.paths)} files; the limit is {max_files}"))
    modules = modules_of(plan.paths, module_depth, test_dirs)
    if len(modules) > 1:
        found.append(p1("the plan crosses module boundaries: " + ", ".join(modules)))
    return found
