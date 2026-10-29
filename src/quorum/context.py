"""What the models see, and the mechanical checks on a plan.

Models get no file-search tools. Left to search, they looked for files that didn't exist or
searched the wrong directories, spending turns and budget. Instead the planner sees the
repository's file list and the files the issue mentions; once a plan names its files, the
orchestrator reads them and hands the same bundle to every later phase.

The checks cost no tokens, so they run before any model reviews a plan: a plan that names a
missing file, touches too many files, or crosses a module boundary is sent straight back.
"""

import re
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


@dataclass(frozen=True)
class Pack:
    files: dict[str, str]  # path → contents; "" for a file still to be created

    def render(self) -> str:
        return "\n\n".join(
            f"=== {path} ===\n{text or '(new file)'}" for path, text in self.files.items()
        )

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.render())


def tracked_files(root: Path) -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files"], cwd=root, check=True, capture_output=True, text=True
    ).stdout
    return listed.split()


def pack(root: Path, paths: tuple[str, ...] | list[str]) -> Pack:
    return Pack({p: (root / p).read_text() if (root / p).is_file() else "" for p in paths})


PATHLIKE = re.compile(r"[\w./-]+\.\w+")


def seed(root: Path, issue_text: str, tracked: list[str], limit: int) -> Pack:
    """The files the issue names, as many as fit in half the context budget."""
    named = [p for p in dict.fromkeys(PATHLIKE.findall(issue_text)) if p in tracked]
    chosen: list[str] = []
    for path in named:
        if pack(root, [*chosen, path]).tokens > limit // 2:
            break
        chosen.append(path)
    return pack(root, chosen)


def module_of(path: str, depth: int) -> str:
    return "/".join(PurePosixPath(path).parts[:-1][:depth]) or "."


def check_plan(
    plan: Plan,
    root: Path,
    tracked: list[str],
    *,
    max_files: int,
    module_depth: int,
    test_dirs: tuple[str, ...],
    context_tokens: int,
) -> list[Finding]:
    def p1(title: str, detail: str = "", file: str | None = None) -> Finding:
        return Finding("P1", title, detail, file, "check")

    if plan.error:
        return [p1("the reply was not a usable plan", plan.error)]
    found: list[Finding] = []
    for path in plan.paths:
        parts = PurePosixPath(path).parts
        if path.startswith("/") or ".." in parts:
            found.append(p1(f"{path} is outside the repository", file=path))
    for path in plan.modify:
        if path not in tracked:
            found.append(
                p1(
                    f"the plan modifies {path}, which does not exist",
                    "Use a path from the repository's file list, or list it under create.",
                    path,
                )
            )
    for path in plan.create:
        if path in tracked:
            found.append(p1(f"the plan creates {path}, which already exists", file=path))
    if not plan.paths:
        found.append(p1("the plan names no files"))
    if len(plan.paths) > max_files:
        found.append(
            p1(
                f"the plan touches {len(plan.paths)} files; the limit is {max_files}",
                "A change this size needs a model with the whole repository in view.",
            )
        )
    code = [p for p in plan.paths if not any(PurePosixPath(p).is_relative_to(d) for d in test_dirs)]
    modules = sorted({module_of(p, module_depth) for p in code})
    if len(modules) > 1:
        found.append(p1("the plan crosses module boundaries: " + ", ".join(modules)))
    if not found and (tokens := pack(root, plan.paths).tokens) > context_tokens:
        found.append(
            p1(f"the plan's files come to ~{tokens} tokens; the context budget is {context_tokens}")
        )
    return found
