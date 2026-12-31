"""quorum run | quorum triage | quorum demo"""

import argparse
import re
import sys
import time
from pathlib import Path

from quorum import config, gates
from quorum.budget import Budget, BudgetExceeded
from quorum.pipeline import Log, Orchestrator, RunStopped, describe
from quorum.triage import DRY_RUN, OPENED, OVER_BUDGET, STOPPED, load_history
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
    """`quorum run`, and `quorum triage`, which stops once the backlog is ranked."""
    repo = args.repo.resolve()
    triage_only = args.command == "triage"
    try:
        settings = config.load(args.config or repo / "quorum.toml")
        models = config.connect(settings)
    except config.ConfigError as e:
        print(f"quorum: {e}", file=sys.stderr)
        return 2
    issue, backlog, history = None, [], []
    runs = repo / ".quorum" / "runs"
    if triage_only or args.next:
        history = load_history(runs)
        limit = settings.triage.limit + len({run.issue for run in history})  # triage skips those
        backlog = Issue.backlog(repo, limit, args.label)
        branch = f"quorum/triage-{int(time.time())}"
    else:
        issue = (
            Issue.from_file(args.issue_file)
            if args.issue_file
            else Issue.from_github(repo, args.issue)
        )
        branch = branch_for(issue)
    ws = Workspace.create(repo, branch, settings.base_branch)
    log = Log(runs / f"{ws.branch.replace('/', '-')}.jsonl", echo=True)
    gate = gates.Scripted() if triage_only or args.yes else gates.Console()
    orchestrator = Orchestrator(settings, models, ws, gate, log)
    opened = False

    def end(outcome: str) -> None:
        """What later triage learns from. A run that never settled on an issue isn't recorded."""
        if issue:
            log("run", "end", outcome=outcome, issue=issue.number, cap=settings.total_usd)

    try:
        if triage_only:
            ranked = orchestrator.triage(backlog, history)
            fits = [c for c in ranked if c.fits]
            print(f"\nNext: {fits[0].line()}" if fits else "\nNo open issue fits.")
        else:
            if issue is None:
                issue = orchestrator.pick(backlog, history)
                ws = orchestrator.ws = ws.rename(branch_for(issue))
            result = orchestrator.run(issue)
            body = describe(issue, result, orchestrator.budget, settings)
            if args.dry_run:
                print(f"\n{body}\nDry run: branch {ws.branch} kept, nothing pushed.")
            else:
                print(f"\nOpened {ws.open_pr(issue.title, body, settings.base_branch, args.draft)}")
            opened = True
            end(DRY_RUN if args.dry_run else OPENED)
    except (RunStopped, BudgetExceeded) as e:
        # The plan's smaller cap says nothing about what the whole run would have cost.
        ran_out = isinstance(e, BudgetExceeded) and e.whole_run
        end(OVER_BUDGET if ran_out else STOPPED)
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
    source.add_argument("--next", action="store_true", help="triage the backlog and pick one")
    source.add_argument("--issue-file", type=Path, help="a markdown file: title line, then body")
    go.add_argument("--yes", action="store_true", help="approve the plan without asking")
    go.add_argument("--dry-run", action="store_true", help="print the PR instead of opening it")
    go.add_argument("--draft", action="store_true", help="open the PR as a draft")
    look = sub.add_parser("triage", help="rank the open issues, and run none of them")
    for command in (go, look):
        command.add_argument("--repo", type=Path, default=Path.cwd())
        command.add_argument("--config", type=Path, help="default: <repo>/quorum.toml")
        command.add_argument("--label", help="triage only the open issues with this label")
    sub.add_parser("demo", help="a scripted run on a sample repository: no API keys, no network")
    args = parser.parse_args(argv)
    if args.command == "demo":
        from quorum.demo import run_demo

        return run_demo()
    if args.command == "run" and args.label and not args.next:
        parser.error("--label only applies with --next")
    if args.command == "run" and args.next and args.yes and not args.label:
        parser.error(
            "--next --yes needs --label: otherwise anyone who can open an issue can have code "
            "written and run here with nobody looking"
        )
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
