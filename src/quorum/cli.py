"""quorum run | quorum demo"""

import argparse
import re
import sys
import time
from pathlib import Path

from quorum import config, gates
from quorum.budget import Budget, BudgetExceeded
from quorum.pipeline import Log, Orchestrator, RunStopped, describe
from quorum.workspace import Issue, Workspace


def costs(budget: Budget) -> str:
    phases = ", ".join(f"{p} ${usd:.4f}" for p, usd in budget.spent.items()) or "nothing"
    return f"Spent ${budget.total_spent:.4f} of ${budget.total:.2f}: {phases}."


def branch_for(issue: Issue) -> str:
    name = (
        f"issue-{issue.number}" if issue.number else re.sub(r"[^a-z0-9]+", "-", issue.title.lower())
    )
    return f"quorum/{name.strip('-')[:40]}-{int(time.time())}"


def run(args: argparse.Namespace) -> int:
    repo = args.repo.resolve()
    try:
        settings = config.load(args.config or repo / "quorum.toml")
        models = config.connect(settings)
    except config.ConfigError as e:
        print(f"quorum: {e}", file=sys.stderr)
        return 2
    issue = (
        Issue.from_file(args.issue_file) if args.issue_file else Issue.from_github(repo, args.issue)
    )
    ws = Workspace.create(repo, branch_for(issue), settings.base_branch)
    log = Log(repo / ".quorum" / "runs" / f"{ws.branch.replace('/', '-')}.jsonl", echo=True)
    gate = gates.Scripted() if args.yes else gates.Console()
    orchestrator = Orchestrator(settings, models, ws, gate, log)
    opened = False
    try:
        result = orchestrator.run(issue)
        body = describe(issue, result, orchestrator.budget, settings)
        if args.dry_run:
            print(f"\n{body}\nDry run: branch {ws.branch} kept, nothing pushed.")
        else:
            print(f"\nOpened {ws.open_pr(issue.title, body, settings.base_branch, args.draft)}")
        opened = True
    except (RunStopped, BudgetExceeded) as e:
        print(f"\nRun stopped. {e}\n{costs(orchestrator.budget)}")
        return 1
    finally:
        ws.remove(keep_branch=opened)
        print(f"Run log: {log.path}")
    print(costs(orchestrator.budget))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="quorum", description="Issue in, pull request out, on a fixed budget."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    go = sub.add_parser("run", help="take an issue to a pull request")
    source = go.add_mutually_exclusive_group(required=True)
    source.add_argument("--issue", type=int, help="a GitHub issue number (read with gh)")
    source.add_argument("--issue-file", type=Path, help="a markdown file: title line, then body")
    go.add_argument("--repo", type=Path, default=Path.cwd())
    go.add_argument("--config", type=Path, help="default: <repo>/quorum.toml")
    go.add_argument("--yes", action="store_true", help="approve the plan without asking")
    go.add_argument("--dry-run", action="store_true", help="print the PR instead of opening it")
    go.add_argument("--draft", action="store_true", help="open the PR as a draft")
    sub.add_parser("demo", help="a scripted run on a sample repository: no API keys, no network")
    args = parser.parse_args(argv)
    if args.command == "demo":
        from quorum.demo import run_demo

        return run_demo()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
