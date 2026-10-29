"""Every prompt the orchestrator sends. Replies are JSON so each phase can check them."""

from quorum.context import Pack, Plan
from quorum.review import Finding, render
from quorum.workspace import Issue

GRADES = """Grade each problem:
- P1: must be fixed before going on. {p1}
- P2: should be fixed, but doesn't block.
- P3: a nit.
Report only real problems; an empty list means you agree.
Reply with one JSON object and nothing else:
{{"findings": [{{"severity": "P1", "title": "...", "detail": "...", "file": "path or null"}}]}}"""

PLANNER = """You plan a small code change that resolves a GitHub issue.
You can't browse the repository. You see its file list and the files the issue mentions. Only
modify files from that list; anything else goes under "create". Keep the change small: a plan
that touches many files or crosses module boundaries is refused.
Reply with one JSON object and nothing else:
{"summary": "...", "steps": ["..."], "files": {"modify": ["path"], "create": ["path"]},
 "tests": ["each test you'll add or change, and what it checks"]}"""

PLAN_REVIEWER = """You review a plan for a code change, written by a different model, against
the issue it must resolve and the files it names.
""" + GRADES.format(
    p1="The plan won't resolve the issue, will break other behaviour, misses a file it must "
    "change, or has no test that would fail without the fix."
)

IMPLEMENTER = """You implement an agreed plan. You see the plan and the current contents of every
file it names. Reply with the complete new contents of each file you change, and only files the
plan names, as one JSON object and nothing else:
{"files": [{"path": "...", "content": "..."}]}
The test suite must pass. If it failed last time, or reviewers raised problems, they're below."""

CODE_REVIEWER = """You review a change, written by another model, against the issue and the
agreed plan. You see the diff and the full contents of the changed files.
""" + GRADES.format(
    p1="A bug, part of the issue left unresolved, a test that would pass without the fix, or "
    "a break in behaviour outside the change."
)


def issue_text(issue: Issue) -> str:
    number = f"#{issue.number} " if issue.number else ""
    return f"Issue {number}{issue.title}\n\n{issue.body}"


def plan_request(issue: Issue, tracked: list[str], seed: Pack) -> str:
    return (
        f"{issue_text(issue)}\n\nRepository files:\n"
        + "\n".join(tracked)
        + f"\n\nFiles the issue mentions:\n{seed.render() or '(none)'}"
    )


def plan_revision(issue: Issue, tracked: list[str], seed: Pack, plan: Plan, found: list[Finding]):
    previous = plan.render() if not plan.error else f"(unreadable: {plan.error})"
    return (
        plan_request(issue, tracked, seed)
        + f"\n\nYour previous plan:\n{previous}\n\nProblems to fix:\n{render(found)}"
        + "\n\nReply with the whole revised plan."
    )


def plan_review_request(issue: Issue, plan: Plan, files: Pack) -> str:
    return f"{issue_text(issue)}\n\nThe plan:\n{plan.render()}\n\nThe files:\n{files.render()}"


def implement_request(issue: Issue, plan: Plan, files: Pack, feedback: str) -> str:
    return (
        f"{issue_text(issue)}\n\nThe agreed plan:\n{plan.render()}\n\nThe files:\n{files.render()}"
        + (f"\n\nFix these first:\n{feedback}" if feedback else "")
    )


def code_review_request(issue: Issue, plan: Plan, diff: str, files: Pack) -> str:
    return (
        f"{issue_text(issue)}\n\nThe agreed plan:\n{plan.render()}\n\nThe diff:\n{diff}"
        + f"\n\nThe changed files:\n{files.render()}"
    )
