"""A full run, offline: two scripted models take an issue on a tiny sample library to a pull
request description. The tests and git operations are real; only the model replies are canned.

What happens along the way:
- the planner searches for the code, missing once on a guessed path, and finds it;
- its first plan names a test file that doesn't exist, and the free checks send it back;
- the revised plan is reviewed by the other model, which raises only a nit, so they agree;
- the module's own tests pass, so the change goes to code review;
- code review finds the fix trims only one end of the slug (a P1), so it's fixed and re-tested;
- the second review round agrees, so the full suite runs: it hits a known-flaky test, which is
  rerun alone, and passes;
- the PR description lists what's still open, and the cost.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from quorum import config, gates
from quorum.llm import Scripted, ToolCall
from quorum.pipeline import Log, Orchestrator, describe
from quorum.workspace import Issue, Workspace

HERE = Path(__file__).parent

ISSUE = Issue(
    7,
    "slugify leaves repeated and trailing hyphens",
    'slugify("Hello, World!") returns "hello--world-". Runs of punctuation and spaces should '
    "become one hyphen, and a slug should never start or end with one.",
)


def plan(modify: list[str]) -> str:
    return json.dumps(
        {
            "summary": "Collapse each run of non-alphanumerics into one hyphen, and trim hyphens.",
            "steps": [
                "Match runs of non-alphanumerics, not single characters.",
                "Strip hyphens from the ends of the result.",
                "Add tests for repeated and trailing punctuation.",
            ],
            "files": {"modify": modify, "create": []},
            "tests": ['slugify("Hello, World!") == "hello-world"'],
        }
    )


def findings(*items: tuple[str, str, str]) -> str:
    return json.dumps(
        {
            "findings": [
                {"severity": s, "title": t, "detail": d, "file": "slugkit/slugify.py"}
                for s, t, d in items
            ]
        }
    )


def edits(strip: str, extra_test: str = "") -> str:
    code = (
        "import re\n\n\n"
        "def slugify(text: str) -> str:\n"
        '    """Lowercase, with each run of other characters replaced by one hyphen."""\n'
        f'    return re.sub(r"[^a-z0-9]+", "-", text.lower()).{strip}("-")\n'
    )
    tests = (
        "from slugkit import slugify\n\n\n"
        "def test_lowercases():\n"
        '    assert slugify("ABC") == "abc"\n\n\n'
        "def test_spaces_become_hyphens():\n"
        '    assert slugify("a b") == "a-b"\n\n\n'
        "def test_collapses_runs_and_trims_the_end():\n"
        '    assert slugify("Hello, World!") == "hello-world"\n' + extra_test
    )
    return json.dumps(
        {
            "files": [
                {"path": "slugkit/slugify.py", "content": code},
                {"path": "tests/test_slugify.py", "content": tests},
            ]
        }
    )


FILES = ["slugkit/slugify.py", "tests/test_slugify.py"]


def tools(*calls: tuple[str, dict]) -> tuple[ToolCall, ...]:
    return tuple(ToolCall(name, args) for name, args in calls)


NIT = (
    "P3",
    "Say what an all-punctuation title becomes",
    'slugify("!!!") will return "". Worth a line in the docstring.',
)

# Each phase's script: the tool turns a model takes, then its answer.
PLAN_FIRST = [  # alpha guesses a src/ layout, recovers, then guesses the test file's name
    tools(("read_file", {"path": "src/slugkit/slugify.py"})),
    tools(("read_file", {"path": "slugkit/slugify.py"})),
    plan(["slugkit/slugify.py", "tests/test_slug.py"]),
]
PLAN_REVISED = [tools(("list_files", {"path": "tests"})), plan(FILES)]
PLAN_REVIEW = [tools(("read_file", {"path": "slugkit/slugify.py"})), findings(NIT)]
IMPLEMENT = [
    tools(
        ("read_file", {"path": "slugkit/slugify.py"}),
        ("read_file", {"path": "tests/test_slugify.py"}),
    ),
    edits("rstrip"),  # trims only the end
]
REVIEW_1_BETA = [
    tools(("search", {"pattern": "slugify\\("})),
    findings(
        (
            "P1",
            "Leading hyphens survive",
            'rstrip only trims the end: slugify("¡Hola!") returns "-hola". The issue says a slug '
            "should never start with a hyphen either, and no test covers it.",
        )
    ),
]
REVIEW_1_ALPHA = [findings()]  # alpha, reviewing its own diff, misses it
FIX = [
    IMPLEMENT[0],  # it may only replace files it has read in this conversation
    edits("strip", '\n\ndef test_trims_the_start():\n    assert slugify("¡Hola!") == "hola"\n'),
]
REVIEW_2_BETA = [findings(NIT)]
REVIEW_2_ALPHA = [findings()]

ALPHA = [*PLAN_FIRST, *PLAN_REVISED, *IMPLEMENT, *REVIEW_1_ALPHA, *FIX, *REVIEW_2_ALPHA]
BETA = [*PLAN_REVIEW, *REVIEW_1_BETA, *REVIEW_2_BETA]


def sample_repo(parent: Path) -> Path:
    """A fresh git repository holding the sample library, one commit on main."""
    repo = parent / "slugkit"
    shutil.copytree(
        HERE / "repo", repo, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".warm")
    )
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n.warm\n")
    subprocess.run(["git", "init", "--quiet", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "quorum demo"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "demo@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "add", "--all"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "slugkit"], cwd=repo, check=True)
    return repo


def run_demo() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="quorum-demo-"))
    repo = sample_repo(tmp)

    settings = config.load(HERE / "quorum.toml")
    models = {"alpha": Scripted("alpha", list(ALPHA)), "beta": Scripted("beta", list(BETA))}
    ws = Workspace.create(repo, "quorum/issue-7", "main")
    print(f"Issue #{ISSUE.number}: {ISSUE.title}\n")
    orchestrator = Orchestrator(settings, models, ws, gates.Scripted(), Log(None, echo=True))
    try:
        result = orchestrator.run(ISSUE)
        print("\n--- Pull request description ---\n")
        print(describe(ISSUE, result, orchestrator.budget, settings))
        print("--- Diff ---\n")
        print(result.diff)
    finally:
        ws.remove(keep_branch=False)
        shutil.rmtree(tmp, ignore_errors=True)
    return 0
