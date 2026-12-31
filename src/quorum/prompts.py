"""Every prompt the orchestrator sends. Final replies are JSON so each phase can check them."""

from quorum.plan import Plan
from quorum.review import Finding, render
from quorum.workspace import Issue

TRIAGE_BODY = 1_500  # characters of each issue that triage reads

TOOLS = """Find the code yourself with the tools: list_files, read_file and search. Paths are
relative to the repository root. A long file comes in sections: ask for each one you need. You can
make several tool calls in one turn. You have {turns} turns; on the last one you must answer."""

GRADES = """Grade each problem:
- P1: must be fixed before going on. {p1}
- P2: should be fixed, but doesn't block.
- P3: a nit.
Report only real problems; an empty list means you agree.
Reply with one JSON object and nothing else:
{{"findings": [{{"severity": "P1", "title": "...", "detail": "...", "file": "path or null"}}]}}"""

TRIAGER = """You triage a backlog of GitHub issues for an automated run that handles only small,
contained changes: inside one module, plus their tests, and small enough for a model to hold in
context. For every issue, find the
code it is about and say which files resolving it would touch, tests included.
{tools}
Name only files you have seen; anything new goes under "create". Size each issue:
- small: a local change to behaviour that is already clear from the issue.
- medium: contained, but with several parts or some design to settle.
- large: spreads across the code, needs decisions from people, or is too vague to scope.
Reply with one JSON object and nothing else, with an entry for every issue:
{{"issues": [{{"number": 1, "size": "small", "reason": "...",
  "files": {{"modify": ["path"], "create": ["path"]}}}}]}}"""

PLANNER = """You plan a small code change that resolves a GitHub issue.
{tools}
Name only files you have seen; anything new goes under "create". Keep the change small: a plan
whose files don't fit in the models' context, or that crosses module boundaries, is refused.
Reply with one JSON object and nothing else:
{{"summary": "...", "steps": ["..."], "files": {{"modify": ["path"], "create": ["path"]}},
 "tests": ["each test you'll add or change, and what it checks"]}}"""

PLAN_REVIEWER = """You review a plan for a code change, written by a different model, against
the issue it must resolve. Check the files it names, and the code around them.
{tools}
""" + GRADES.format(
    p1="The plan won't resolve the issue, will break other behaviour, misses a file it must "
    "change, or has no test that would fail without the fix."
).replace("{", "{{").replace("}", "}}")

IMPLEMENTER = """You implement an agreed plan. Read all of a file, every section,
before you change it: edits to a file you haven't fully read are refused.
{tools}
Reply with the complete new contents of each file you change, and only files the plan names,
as one JSON object and nothing else:
{{"files": [{{"path": "...", "content": "..."}}]}}
The tests must pass. If they failed last time, or reviewers raised problems, they're below."""

CODE_REVIEWER = """You review a change, written by another model, against the issue and the
agreed plan. Look past the diff: find the code that calls or depends on what changed.
{tools}
""" + GRADES.format(
    p1="A bug, part of the issue left unresolved, a test that would pass without the fix, or "
    "a break in behaviour outside the change."
).replace("{", "{{").replace("}", "}}")


def system(prompt: str, turns: int, guidelines: tuple[str, ...] = ()) -> str:
    text = prompt.format(tools=TOOLS.format(turns=turns))
    if guidelines:
        text += "\n\nMistakes to avoid:\n" + "\n".join(f"- {g}" for g in guidelines)
    return text


def issue_text(issue: Issue) -> str:
    number = f"#{issue.number} " if issue.number else ""
    return f"Issue {number}{issue.title}\n\n{issue.body}"


def triage_request(backlog: list[Issue]) -> str:
    """The backlog, with long issues cut: triage needs what an issue is about, not all of it."""
    shown = (
        issue_text(i)
        if len(i.body) <= TRIAGE_BODY
        else issue_text(Issue(i.number, i.title, i.body[:TRIAGE_BODY] + "\n(truncated)"))
        for i in backlog
    )
    return "\n\n---\n\n".join(shown)


def plan_revision(issue: Issue, plan: Plan, found: list[Finding]) -> str:
    previous = plan.render() if not plan.error else f"(unreadable: {plan.error})"
    return (
        f"{issue_text(issue)}\n\nYour previous plan:\n{previous}\n\n"
        f"Problems to fix:\n{render(found)}\n\nReply with the whole revised plan."
    )


def plan_review_request(issue: Issue, plan: Plan) -> str:
    return f"{issue_text(issue)}\n\nThe plan:\n{plan.render()}"


def implement_request(issue: Issue, plan: Plan, feedback: str) -> str:
    return f"{issue_text(issue)}\n\nThe agreed plan:\n{plan.render()}" + (
        f"\n\nFix these first:\n{feedback}" if feedback else ""
    )


def code_review_request(issue: Issue, plan: Plan, diff: str) -> str:
    return f"{issue_text(issue)}\n\nThe agreed plan:\n{plan.render()}\n\nThe diff:\n{diff}"
