"""A full run, offline: two scripted models take an issue on a tiny sample library to a pull
request description. The tests and git operations are real; only the model replies are canned.

What happens along the way:
- the first plan names a file that doesn't exist, and the free checks send it back;
- the revised plan is reviewed by the other model, which raises only a nit, so they agree;
- the first test run hits a known-flaky test, which is rerun alone, and passes;
- code review finds the fix trims only one end of the slug (a P1), so it's fixed and re-tested;
- the second review round agrees, and the PR description lists what's still open, and the cost.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from quorum import config, gates
from quorum.llm import Scripted
from quorum.pipeline import Log, Orchestrator, describe
from quorum.workspace import Issue, Workspace

HERE = Path(__file__).parent

ISSUE = Issue(
    7,
    "slugify leaves repeated and trailing hyphens",
    'slugify("Hello, World!") returns "hello--world-". Runs of punctuation and spaces should '
    "become one hyphen, and a slug should never start or end with one.\n\n"
    "The code is in slugkit/slugify.py.",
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
NIT = (
    "P3",
    "Say what an all-punctuation title becomes",
    'slugify("!!!") will return "". Worth a line in the docstring.',
)
ALPHA = [
    plan(["slugkit/text.py", "tests/test_slugify.py"]),  # a file that doesn't exist
    plan(FILES),
    edits("rstrip"),  # trims only the end
    findings(),  # alpha, reviewing its own diff cold, misses it
    edits(
        "strip",
        '\n\ndef test_trims_the_start():\n    assert slugify("¡Hola!") == "hola"\n',
    ),
    findings(),
]
BETA = [
    findings(NIT),
    findings(
        (
            "P1",
            "Leading hyphens survive",
            'rstrip only trims the end: slugify("¡Hola!") returns "-hola". The issue says a slug '
            "should never start with a hyphen either, and no test covers it.",
        )
    ),
    findings(NIT),
]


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
