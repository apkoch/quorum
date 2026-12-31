"""Git and GitHub: each run works on its own branch in its own worktree, so your checkout is never
touched, and the run ends in a pull request that a human merges (or doesn't)."""

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@dataclass(frozen=True)
class Issue:
    number: int  # 0 for an issue read from a file
    title: str
    body: str

    @classmethod
    def from_github(cls, repo: Path, number: int) -> "Issue":
        shown = subprocess.run(
            ["gh", "issue", "view", str(number), "--json", "number,title,body"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        data = json.loads(shown)
        return cls(data["number"], data["title"], data["body"] or "")

    @classmethod
    def backlog(cls, repo: Path, limit: int, label: str | None = None) -> list["Issue"]:
        """The repository's open issues, newest first."""
        shown = subprocess.run(
            ["gh", "issue", "list", "--state", "open", "--limit", str(limit)]
            + ["--json", "number,title,body"]
            + (["--label", label] if label else []),
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        return [cls(i["number"], i["title"], i["body"] or "") for i in json.loads(shown)]

    @classmethod
    def from_file(cls, path: Path) -> "Issue":
        title, _, body = path.read_text().partition("\n")
        return cls(0, title.lstrip("# ").strip(), body.strip())


@dataclass(frozen=True)
class Workspace:
    repo: Path
    path: Path
    branch: str
    base: str  # commit sha

    @classmethod
    def create(cls, repo: Path, branch: str, base_ref: str) -> "Workspace":
        base = git("rev-parse", f"{base_ref}^{{commit}}", cwd=repo).strip()
        path = Path(tempfile.mkdtemp(prefix="quorum-")) / "tree"
        git("worktree", "add", "--quiet", "-b", branch, str(path), base, cwd=repo)
        return cls(repo, path, branch, base)

    def rename(self, branch: str) -> "Workspace":
        """The same worktree on a renamed branch, once triage has settled which issue it's for."""
        git("branch", "-m", branch, cwd=self.path)
        return replace(self, branch=branch)

    def write(self, files: dict[str, str]) -> None:
        for rel, text in files.items():
            target = (self.path / rel).resolve()
            if not target.is_relative_to(self.path.resolve()):
                raise ValueError(f"{rel} is outside the repository")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def diff(self) -> str:
        git("add", "--all", cwd=self.path)
        return git("diff", "--cached", self.base, cwd=self.path)

    def commit(self, message: str) -> None:
        git("add", "--all", cwd=self.path)
        git("commit", "--quiet", "-m", message, cwd=self.path)

    def open_pr(self, title: str, body: str, base_branch: str, draft: bool) -> str:
        git("push", "--quiet", "-u", "origin", self.branch, cwd=self.path)
        created = subprocess.run(
            ["gh", "pr", "create", "--base", base_branch, "--head", self.branch]
            + ["--title", title, "--body", body]
            + (["--draft"] if draft else []),
            cwd=self.path,
            check=True,
            capture_output=True,
            text=True,
        )
        return created.stdout.strip()

    def remove(self, keep_branch: bool) -> None:
        """Drop the worktree, and the branch too unless it's kept for a pull request."""
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(self.path)],
            cwd=self.repo,
            capture_output=True,
        )
        shutil.rmtree(self.path.parent, ignore_errors=True)
        if not keep_branch:
            subprocess.run(["git", "branch", "-D", self.branch], cwd=self.repo, capture_output=True)
